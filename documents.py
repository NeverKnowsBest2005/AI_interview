"""把用户上传的简历/简介文档转成纯文本，供 agent 读取。

支持 PDF（pypdf）、DOCX（python-docx）、TXT / Markdown。
旧版 .doc 是二进制格式，python-docx 读不了，会返回一句可读的提示让用户另存。

解析失败一律抛 DocumentError，消息直接给前端展示，所以用中文写。
"""

from __future__ import annotations

import io
import re
from pathlib import Path

# 单文件上限 10MB：简历一般几百 KB，10MB 足够宽松，又能挡住误传的大文件
MAX_UPLOAD_BYTES = 10 * 1024 * 1024

# 解析后最多保留 20 万字符，防止 PDF 里塞了整本书把库和 prompt 都撑爆
MAX_TEXT_CHARS = 200_000

SUPPORTED_SUFFIXES = {".pdf", ".docx", ".doc", ".txt", ".md"}

# 控制字符里只保留换行和制表符，其余（\x00 之类）会让 SQLite 和 JSON 都别扭
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class DocumentError(Exception):
    """给前端展示的解析错误。"""


def extract_text(filename: str, data: bytes) -> dict:
    """解析上传文件，返回 {"filename", "suffix", "chars", "text", "warnings"}。"""
    suffix = Path(filename or "").suffix.lower()
    if suffix not in SUPPORTED_SUFFIXES:
        raise DocumentError(
            f"不支持的文件类型 {suffix or '（没有扩展名）'}，请上传 PDF、DOCX、TXT 或 Markdown"
        )
    if not data:
        raise DocumentError("文件是空的")

    if suffix == ".pdf":
        text = _from_pdf(data)
    elif suffix == ".docx":
        text = _from_docx(data)
    elif suffix == ".doc":
        raise DocumentError("旧版 .doc 无法直接读取，请在 Word 里另存为 .docx 或 PDF 后再上传")
    else:
        text = _from_plain(data)

    text = _normalize(text)[:MAX_TEXT_CHARS]
    if not text:
        raise DocumentError("没有从文档里读到文字；如果是扫描件，请上传可复制文字的 PDF 或 DOCX")

    warnings: list[str] = []
    if suffix == ".pdf" and len(text) < 40:
        warnings.append("PDF 里的文字很少，可能是扫描件，识别效果会受影响")
    return {
        "filename": filename,
        "suffix": suffix,
        "chars": len(text),
        "text": text,
        "warnings": warnings,
    }


def _from_pdf(data: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - 依赖没装时给出可操作的提示
        raise DocumentError("服务端缺少 pypdf，无法解析 PDF，请先安装依赖") from exc

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            # 很多简历 PDF 只是“限制编辑”，空密码仍能读；读不了再让用户解锁
            if not reader.decrypt(""):
                raise DocumentError("PDF 已加密，请去掉打开密码后再上传")
        pages = [(page.extract_text() or "") for page in reader.pages]
    except DocumentError:
        raise
    except Exception as exc:
        raise DocumentError(f"PDF 解析失败：{exc}") from exc
    return "\n\n".join(pages)


def _from_docx(data: bytes) -> str:
    try:
        import docx
    except ImportError as exc:  # pragma: no cover
        raise DocumentError("服务端缺少 python-docx，无法解析 DOCX，请先安装依赖") from exc

    try:
        document = docx.Document(io.BytesIO(data))
    except Exception as exc:
        raise DocumentError(f"DOCX 解析失败：{exc}") from exc

    parts = [paragraph.text for paragraph in document.paragraphs]
    # 简历里的经历、技能经常放在表格里，按行拼上，否则会整段丢失
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells]
            line = " | ".join(cell for cell in cells if cell)
            if line:
                parts.append(line)
    return "\n".join(parts)


def _from_plain(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", errors="replace")


def _normalize(text: str) -> str:
    """统一换行、去掉行尾空白、把连续空行压成一个，控制字符清掉。"""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL_CHARS.sub("", text)
    lines = [line.rstrip() for line in text.split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()
