"""从上传的文本或 PDF 文件中提取正文，并保留页边界供引用定位。"""

from __future__ import annotations

from io import BytesIO
from pathlib import Path


def parse_upload(filename: str, raw: bytes) -> tuple[str, str, int, bool]:
    """返回正文、解析器、页数以及是否需要 OCR。"""
    text, parser, pages, needs_ocr, _ = parse_pages(filename, raw)
    return text, parser, pages, needs_ocr


def parse_pages(filename: str, raw: bytes, max_pages: int = 200,
                max_bytes: int = 20 * 1024 * 1024) -> tuple[str, str, int, bool, list[int]]:
    """返回正文、解析器、页数、OCR 提示和累计页结束偏移。"""
    if len(raw) > max_bytes:
        raise ValueError("file is too large")
    if Path(filename).suffix.lower() == ".pdf":
        try:
            from pypdf import PdfReader
            reader = PdfReader(BytesIO(raw))
            if len(reader.pages) > max_pages:
                raise ValueError(f"PDF pages exceed limit: {len(reader.pages)} > {max_pages}")
            page_texts = [page.extract_text() or "" for page in reader.pages]
        except ValueError:
            raise
        except Exception:
            return "", "pdf", 0, True, []
        text = "\n\n".join(page_texts).strip()
        offsets: list[int] = []
        cursor = 0
        for index, page_text in enumerate(page_texts):
            cursor += len(page_text) + (2 if index < len(page_texts) - 1 else 0)
            offsets.append(cursor)
        return text, "pdf", len(page_texts), len(text) < 20, offsets
    return raw.decode("utf-8", errors="replace"), "text", 0, False, []
