"""RAG 文档管理请求结构。"""

from pydantic import BaseModel


class DeleteDocumentRequest(BaseModel):
    """按内容摘要删除 RAG 文档。"""
    doc_hash: str


class IngestDocumentRequest(BaseModel):
    """指定需要摄取的文档版本。"""
    version_id: str = ""
