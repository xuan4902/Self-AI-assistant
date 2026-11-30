"""RAG document management request contracts."""

from pydantic import BaseModel


class DeleteDocumentRequest(BaseModel):
    doc_hash: str


class IngestDocumentRequest(BaseModel):
    version_id: str = ""
