"""集中注册第一版对话、RAG 和 Agent 路由。"""

from fastapi import FastAPI

from app.api.v1 import agent, chat, conversations, rag
from app.core.container import BackendServices
from app.core.security import TokenIssuer


def register_business_routes(app: FastAPI, issuer: TokenIssuer, services: BackendServices) -> None:
    """把各业务模块的路由挂载到应用。"""
    chat.register_routes(app, issuer, services)
    conversations.register_routes(app, issuer, services)
    rag.register_routes(app, issuer, services)
    agent.register_routes(app, issuer, services)
