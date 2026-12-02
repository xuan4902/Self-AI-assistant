"""同步对话与 SSE 接口共用的请求结构。"""

from pydantic import BaseModel, Field, field_validator


class ChatRequest(BaseModel):
    """描述一次对话请求及其检索选项；空消息和超长消息在入口就被拒绝。"""
    message: str = Field(default="", min_length=1, max_length=4000)
    use_rag: bool = False
    explicit: bool = False
    conversation_id: str = Field(default="", max_length=64)

    @field_validator("message")
    @classmethod
    def non_blank(cls, value: str) -> str:
        """纯空白消息与空字符串一样拒绝，避免进入业务层。"""
        value = value.strip()
        if not value:
            raise ValueError("message must not be blank")
        return value
