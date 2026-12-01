"""同步对话与 SSE 接口共用的请求结构。"""

from pydantic import BaseModel


class ChatRequest(BaseModel):
    """描述一次对话请求及其检索选项。"""
    message: str = ""
    use_rag: bool = False
    explicit: bool = False
