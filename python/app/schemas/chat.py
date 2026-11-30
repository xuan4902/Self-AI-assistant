"""Chat request contract shared by sync and SSE endpoints."""

from pydantic import BaseModel


class ChatRequest(BaseModel):
    message: str = ""
    use_rag: bool = False
    explicit: bool = False
