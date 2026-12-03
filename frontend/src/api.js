// 后端地址，和 uvicorn 启动的端口保持一致
const BASE = "http://127.0.0.1:8000/api";

// 把 SSE 流拆成一个个事件对象，调用方用 for await 逐条消费
export async function* streamChat({ content, sessionId, signal }) {
  const resp = await fetch(BASE, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ content, session_id: sessionId }),
    signal,
  });

  if (!resp.ok) throw new Error(`HTTP ${resp.status}：${await resp.text()}`);
  if (!resp.body) throw new Error("当前浏览器不支持流式读取");

  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;

    // stream: true 保证多字节汉字被切开时也能正确拼接
    buffer += decoder.decode(value, { stream: true });

    let cut;
    while ((cut = buffer.indexOf("\n\n")) !== -1) {
      const frame = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);

      const event = parseFrame(frame);
      if (event) yield event;
    }
  }
}

// 一帧 SSE 里取 data: 行，按 JSON 解析
function parseFrame(frame) {
  const line = frame.split("\n").find((l) => l.startsWith("data:"));
  if (!line) return null;

  const payload = line.slice(5).trim();
  if (!payload) return null;

  try {
    return JSON.parse(payload);
  } catch {
    return null;
  }
}

export async function fetchHistory(sessionId) {
  const resp = await fetch(`${BASE}/history/${encodeURIComponent(sessionId)}`);
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  return resp.json();
}

export async function resetSession(sessionId) {
  await fetch(`${BASE}/reset`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ session_id: sessionId }),
  });
}

// 上传简历/简介：浏览器自己带 multipart 边界，不要手动设 Content-Type
export async function uploadDocument(file, sessionId) {
  const form = new FormData();
  form.append("file", file);
  form.append("session_id", sessionId);

  const resp = await fetch(`${BASE}/documents`, { method: "POST", body: form });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
  return data.document;
}

export async function fetchDocuments(sessionId) {
  const resp = await fetch(`${BASE}/documents/${encodeURIComponent(sessionId)}`);
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  return resp.json();
}

export async function deleteDocument(documentId) {
  const resp = await fetch(`${BASE}/documents/${documentId}`, { method: "DELETE" });
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  return resp.json();
}
