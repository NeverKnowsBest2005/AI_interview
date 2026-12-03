"""文档解析、存储与上传接口的测试。

上传接口用 Starlette 的 UploadFile 直接调用处理函数，不启服务器；
`main.store` 临时换成临时库的 MemoryStore，避免往 data/memory.db 里写测试数据。
"""

import asyncio
import io
import os
import tempfile
import unittest
from pathlib import Path

from starlette.datastructures import Headers, UploadFile

import main
from documents import DocumentError, extract_text
from memory import MemoryStore


def make_docx(paragraphs: list[str], table: list[list[str]] | None = None) -> bytes:
    import docx

    document = docx.Document()
    for line in paragraphs:
        document.add_paragraph(line)
    if table:
        rows = len(table)
        cols = len(table[0])
        grid = document.add_table(rows=rows, cols=cols)
        for r, row in enumerate(table):
            for c, value in enumerate(row):
                grid.cell(r, c).text = value

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def make_pdf(text: str) -> bytes:
    """手搓一个只有一个文本对象的 PDF；xref 偏移算准，pypdf 才肯好好解析。"""
    stream = f"BT /F1 18 Tf 72 720 Td ({text}) Tj ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]

    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n{body}\nendobj\n".encode("latin-1")

    xref_at = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode("latin-1")
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode("latin-1")
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_at}\n%%EOF\n"
    ).encode("latin-1")
    return bytes(out)


class ExtractTests(unittest.TestCase):
    def test_docx_paragraphs_and_tables(self) -> None:
        data = make_docx(
            ["王小明", "八年后端经验，负责过支付网关。"],
            [["技能", "Kafka / Redis"], ["项目", "清结算系统"]],
        )
        result = extract_text("简历.docx", data)
        self.assertEqual(result["suffix"], ".docx")
        self.assertIn("王小明", result["text"])
        self.assertIn("Kafka", result["text"])
        self.assertIn("清结算系统", result["text"])
        self.assertEqual(result["chars"], len(result["text"]))

    def test_pdf_text(self) -> None:
        result = extract_text("resume.pdf", make_pdf("Hello resume 2024"))
        self.assertIn("Hello resume", result["text"])

    def test_plain_text_encodings(self) -> None:
        utf8 = extract_text("a.txt", "中文简介".encode("utf-8"))
        self.assertEqual(utf8["text"], "中文简介")

        gbk = extract_text("b.md", "中文简介".encode("gb18030"))
        self.assertEqual(gbk["text"], "中文简介")

    def test_rejects_bad_input(self) -> None:
        with self.assertRaises(DocumentError):
            extract_text("virus.exe", b"x")
        with self.assertRaises(DocumentError):
            extract_text("empty.docx", b"")
        with self.assertRaises(DocumentError):
            extract_text("legacy.doc", b"x")
        with self.assertRaises(DocumentError):
            extract_text("broken.pdf", b"%PDF-1.4 not really a pdf")

    def test_normalizes_whitespace(self) -> None:
        result = extract_text("notes.txt", b"a  \r\n\r\n\r\n\r\nb\x00")
        self.assertEqual(result["text"], "a\n\nb")


class DocumentStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = MemoryStore(":memory:")

    def tearDown(self) -> None:
        self.store.close()

    def test_add_list_and_context(self) -> None:
        summary = self.store.add_document("s1", "简历.pdf", "八年经验，熟悉 Kafka。")
        self.assertEqual(summary["filename"], "简历.pdf")
        self.assertNotIn("text", summary)  # 列表接口不带全文
        self.assertIn("八年", summary["preview"])

        listed = self.store.list_documents("s1")
        self.assertEqual(len(listed), 1)

        context = self.store.documents_text("s1")
        self.assertIn("简历.pdf", context)
        self.assertIn("Kafka", context)

        self.assertEqual(self.store.list_documents("other"), [])

    def test_same_name_overwrites(self) -> None:
        first = self.store.add_document("s1", "简历.pdf", "旧版本")
        second = self.store.add_document("s1", "简历.pdf", "新版本，多了 Flink")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(self.store.list_documents("s1")[0]["chars"], len("新版本，多了 Flink"))
        self.assertIn("Flink", self.store.get_document(second["id"])["text"])

    def test_delete_and_reset(self) -> None:
        doc = self.store.add_document("s1", "a.txt", "内容")
        self.assertTrue(self.store.delete_document(doc["id"]))
        self.assertFalse(self.store.delete_document(doc["id"]))

        self.store.add_document("s1", "b.txt", "内容")
        self.store.reset("s1")
        self.assertEqual(self.store.list_documents("s1"), [])

    def test_context_is_truncated(self) -> None:
        self.store.add_document("s1", "long.txt", "字" * 50000)
        context = self.store.documents_text("s1")
        self.assertLessEqual(len(context), 12000)

    def test_stats_counts_documents(self) -> None:
        self.store.add_document("s1", "a.txt", "内容")
        self.assertEqual(self.store.stats()["documents"], 1)


class UploadEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        db = Path(self.tmp.name) / "test.db"
        self.original_store = main.store
        main.store = MemoryStore(db)

    def tearDown(self) -> None:
        main.store.close()
        main.store = self.original_store
        self.tmp.cleanup()

    def upload(self, filename: str, data: bytes, session_id: str = "s1"):
        upload = UploadFile(file=io.BytesIO(data), filename=filename, headers=Headers({}))
        return asyncio.run(main.upload_document(file=upload, session_id=session_id))

    def test_upload_docx(self) -> None:
        payload = self.upload("简历.docx", make_docx(["王小明，八年后端经验。"]))
        document = payload["document"]
        self.assertEqual(document["filename"], "简历.docx")
        self.assertGreater(document["chars"], 0)
        self.assertEqual(document["warnings"], [])

        listed = main.list_documents("s1")["documents"]
        self.assertEqual(len(listed), 1)

        full = main.get_document("s1", document["id"])
        self.assertIn("王小明", full["text"])

    def test_upload_rejects_other_session_and_bad_type(self) -> None:
        payload = self.upload("简历.docx", make_docx(["内容"]))
        document_id = payload["document"]["id"]

        with self.assertRaises(main.HTTPException) as ctx:
            main.get_document("other", document_id)
        self.assertEqual(ctx.exception.status_code, 404)

        with self.assertRaises(main.HTTPException) as ctx:
            self.upload("tool.exe", b"MZ")
        self.assertEqual(ctx.exception.status_code, 400)

    def test_upload_requires_session_and_limits_size(self) -> None:
        with self.assertRaises(main.HTTPException) as ctx:
            self.upload("a.txt", b"hello", session_id="  ")
        self.assertEqual(ctx.exception.status_code, 400)

        original_limit = main.MAX_UPLOAD_BYTES
        try:
            main.MAX_UPLOAD_BYTES = 16
            with self.assertRaises(main.HTTPException) as ctx:
                self.upload("a.txt", b"x" * 64)
            self.assertEqual(ctx.exception.status_code, 413)
        finally:
            main.MAX_UPLOAD_BYTES = original_limit

    def test_delete_document(self) -> None:
        payload = self.upload("a.txt", "简介".encode("utf-8"))
        document_id = payload["document"]["id"]
        self.assertEqual(main.delete_document(document_id), {"ok": True})
        with self.assertRaises(main.HTTPException):
            main.delete_document(document_id)


if __name__ == "__main__":
    unittest.main()

