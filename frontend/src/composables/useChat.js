import { reactive, ref } from "vue";
import {
  deleteDocument,
  fetchDocuments,
  fetchHistory,
  resetSession,
  streamChat,
  uploadDocument,
} from "../api";

// 会话 id 存在 localStorage 里，刷新页面后还能接上同一段对话
const SESSION_KEY = "interview_session_id";

function createId() {
  if (crypto.randomUUID) return crypto.randomUUID();
  return "s-" + Date.now() + "-" + Math.random().toString(36).slice(2, 10);
}

let seq = 0;
const nextId = () => `m-${++seq}`;

export function useChat() {
  const messages = ref([]);
  const streaming = ref(false);
  const status = ref("");
  const attachments = ref([]); // 已上传的简历/简介，服务端按会话存
  const uploading = ref(false);
  const sessionId = ref(localStorage.getItem(SESSION_KEY) || createId());
  localStorage.setItem(SESSION_KEY, sessionId.value);

  let controller = null;

  // 页面打开时把这个会话已有的消息和附件拉回来
  async function load() {
    await loadAttachments();
    if (messages.value.length) return;
    try {
      const data = await fetchHistory(sessionId.value);
      messages.value = data.messages.map((m) => ({
        id: nextId(),
        role: m.role,
        content: m.content,
        reasoning: "",
        streaming: false,
      }));
    } catch {
      // 后端没开就保持空列表，等用户真正发消息时再报错
    }
  }

  async function loadAttachments() {
    try {
      const data = await fetchDocuments(sessionId.value);
      attachments.value = data.documents || [];
    } catch {
      // 后端没开就保持空列表
    }
  }

  // 上传简历：后端抽文字存库，之后每一轮对话都会带进 system prompt
  const ALLOWED_SUFFIXES = [".pdf", ".docx", ".doc", ".txt", ".md"];
  const MAX_UPLOAD_BYTES = 10 * 1024 * 1024;

  async function upload(file) {
    if (!file || uploading.value) return;

    const name = (file.name || "").toLowerCase();
    if (!ALLOWED_SUFFIXES.some((suffix) => name.endsWith(suffix))) {
      status.value = "只支持 PDF、DOCX、TXT、Markdown";
      return;
    }
    if (file.size > MAX_UPLOAD_BYTES) {
      status.value = "文件超过 10MB 上限";
      return;
    }

    uploading.value = true;
    status.value = `正在解析 ${file.name}…`;
    try {
      const document = await uploadDocument(file, sessionId.value);
      attachments.value = [
        document,
        ...attachments.value.filter((item) => item.id !== document.id),
      ];
      const warning = document.warnings?.length ? `；${document.warnings.join("；")}` : "";
      status.value = `已上传 ${document.filename}（${document.chars} 字）${warning}`;

      // 上传成功后自动发一句，面试官会带着材料开始提问
      if (!streaming.value) {
        await send(`我上传了《${document.filename}》，请先浏览，然后基于这份材料来面试我。`);
      }
    } catch (err) {
      status.value = "上传失败：" + err.message;
    } finally {
      uploading.value = false;
    }
  }

  async function removeAttachment(documentId) {
    try {
      await deleteDocument(documentId);
    } catch {
      // 后端没开就只清本地
    }
    attachments.value = attachments.value.filter((item) => item.id !== documentId);
  }

  async function send(text) {
    if (!text.trim() || streaming.value) return;

    controller = new AbortController();
    streaming.value = true;
    status.value = "连接中…";

    messages.value.push({
      id: nextId(),
      role: "user",
      content: text,
      reasoning: "",
      streaming: false,
    });

    // 用 reactive 包一层，流式追加内容时模板才会跟着刷新
    const reply = reactive({
      id: nextId(),
      role: "assistant",
      content: "",
      reasoning: "",
      streaming: true,
    });
    messages.value.push(reply);

    const startedAt = performance.now();
    let firstTokenAt = 0;
    const markFirstToken = () => {
      if (!firstTokenAt) firstTokenAt = performance.now();
    };

    try {
      for await (const event of streamChat({
        content: text,
        sessionId: sessionId.value,
        signal: controller.signal,
      })) {
        if (event.type === "session") {
          // 后端确认了会话 id，存起来供刷新页面后使用
          sessionId.value = event.session_id;
          localStorage.setItem(SESSION_KEY, sessionId.value);
        } else if (event.type === "reasoning") {
          markFirstToken();
          reply.reasoning += event.text;
          status.value = "思考中…";
        } else if (event.type === "content") {
          markFirstToken();
          reply.content += event.text;
          status.value = "生成中…";
        } else if (event.type === "error") {
          throw new Error(event.message);
        }
      }

      if (!reply.content) reply.content = "（后端没有返回内容）";
      const total = ((performance.now() - startedAt) / 1000).toFixed(1);
      const first = firstTokenAt ? ((firstTokenAt - startedAt) / 1000).toFixed(1) : "-";
      status.value = `完成 · 首字 ${first}s · 总耗时 ${total}s`;
    } catch (err) {
      if (err.name === "AbortError") {
        status.value = "已停止";
      } else {
        status.value = "请求失败";
        reply.content =
          (reply.content ? reply.content + "\n\n" : "") + "请求失败：" + err.message;
      }
    } finally {
      reply.streaming = false;
      streaming.value = false;
      controller = null;
    }
  }

  function stop() {
    controller?.abort();
  }

  async function reset() {
    if (streaming.value) controller?.abort();

    try {
      await resetSession(sessionId.value);
    } catch {
      // 后端没开也不影响本地开新对话
    }

    sessionId.value = createId();
    localStorage.setItem(SESSION_KEY, sessionId.value);
    messages.value = [];
    attachments.value = [];
    status.value = "已开始新对话";
  }

  return {
    messages,
    attachments,
    streaming,
    uploading,
    status,
    load,
    send,
    stop,
    reset,
    upload,
    removeAttachment,
  };
}
