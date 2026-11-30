"""Extract text from uploaded text and PDF files."""

from io import BytesIO
from pathlib import Path


def parse_upload(filename: str, raw: bytes) -> tuple[str, str, int, bool]:
    """Return text, parser name, page count, and whether OCR is needed."""
    if Path(filename).suffix.lower() == ".pdf":
        try:
            from pypdf import PdfReader
            reader = PdfReader(BytesIO(raw))
            text = "\n\n".join(page.extract_text() or "" for page in reader.pages).strip()
            return text, "pdf", len(reader.pages), len(text) < 20
        except Exception:
            return "", "pdf", 0, True
    return raw.decode("utf-8", errors="replace"), "text", 0, False
