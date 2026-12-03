// 极简 Markdown 渲染：只支持聊天里常见的几种标记，先转义再做替换，避免 XSS。
// 支持：围栏代码块、行内代码、**粗体**、*斜体*、# 标题、有序/无序列表、> 引用、换行分段。

const ESCAPES = {
  "&": "&amp;",
  "<": "&lt;",
  ">": "&gt;",
  '"': "&quot;",
  "'": "&#39;",
};

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (char) => ESCAPES[char]);
}

function inline(text) {
  let out = escapeHtml(text);
  out = out.replace(/`([^`]+)`/g, "<code>$1</code>");
  out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  out = out.replace(/__([^_]+)__/g, "<strong>$1</strong>");
  out = out.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
  return out;
}

export function renderMarkdown(source) {
  const lines = String(source ?? "").split(/\r?\n/);
  const html = [];
  let inCode = false;
  let code = [];
  let listType = null;
  let items = [];

  const flushList = () => {
    if (!items.length) return;
    html.push(
      `<${listType}>${items.map((item) => `<li>${inline(item)}</li>`).join("")}</${listType}>`,
    );
    items = [];
    listType = null;
  };

  for (const raw of lines) {
    const line = raw.replace(/\s+$/, "");

    if (line.trimStart().startsWith("```")) {
      if (inCode) {
        html.push(`<pre><code>${escapeHtml(code.join("\n"))}</code></pre>`);
        code = [];
        inCode = false;
      } else {
        flushList();
        inCode = true;
      }
      continue;
    }
    if (inCode) {
      code.push(raw);
      continue;
    }

    if (!line.trim()) {
      flushList();
      continue;
    }

    const heading = line.match(/^(#{1,4})\s+(.*)$/);
    if (heading) {
      flushList();
      const level = Math.min(heading[1].length + 2, 6);
      html.push(`<h${level}>${inline(heading[2])}</h${level}>`);
      continue;
    }

    const ordered = line.match(/^\s*(\d+)[.)、]\s+(.*)$/);
    const bullet = line.match(/^\s*[-*+]\s+(.*)$/);
    if (ordered) {
      if (listType !== "ol") {
        flushList();
        listType = "ol";
      }
      items.push(ordered[2]);
      continue;
    }
    if (bullet) {
      if (listType !== "ul") {
        flushList();
        listType = "ul";
      }
      items.push(bullet[1]);
      continue;
    }

    if (line.startsWith(">")) {
      flushList();
      html.push(`<blockquote>${inline(line.replace(/^>\s?/, ""))}</blockquote>`);
      continue;
    }

    flushList();
    html.push(`<p>${inline(line)}</p>`);
  }

  flushList();
  if (inCode) html.push(`<pre><code>${escapeHtml(code.join("\n"))}</code></pre>`);
  return html.join("");
}
