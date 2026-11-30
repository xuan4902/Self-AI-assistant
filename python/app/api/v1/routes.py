"""Register existing version 1 chat, RAG, and agent routes."""

from fastapi import FastAPI
from app.core.container import BackendServices
from app.core.security import TokenIssuer
from app.api.v1 import chat, rag, agent


def register_business_routes(app: FastAPI, issuer: TokenIssuer, services: BackendServices) -> None:
    chat.register_routes(app, issuer, services)
    rag.register_routes(app, issuer, services)
    agent.register_routes(app, issuer, services)
