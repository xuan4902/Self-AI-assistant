"""服务装配中心：把配置、仓储和领域服务连接成一套可运行后端。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from app.services.agent_service import Agent
from app.core.settings import Settings
from app.services.document_service import DocumentLibrary, PostgresDocumentLibrary
from app.services.llm_service import LLMClient
from app.services.hybrid_service import EmbeddingClient
from app.services.memory_service import MemoryService
from app.services.projection_service import MilvusProjector, Neo4jProjector, ProjectionWorker
from app.services.rag_service import RAGEngine
from app.services.rag_stages import QueryRewriter, Reranker
from app.services.skill_service import SkillService
from app.services.tool_audit import ToolAuditStore
from app.services.tool_service import ToolPolicy, ToolRegistry, tavily_tool
from app.core.database import connect_hybrid_index, connect_postgres
from app.crud.runs import MemoryRunRepository, PostgresRunRepository, SQLiteRunRepository


logger = logging.getLogger(__name__)


@dataclass
class BackendServices:
    """保存应用级单例服务，路由只依赖该容器，不自行创建基础设施连接。"""
    rag: RAGEngine
    memory: MemoryService
    tools: ToolRegistry
    skills: SkillService
    documents: DocumentLibrary
    agent: Agent
    llm: LLMClient
    infrastructure: dict[str, str]
    settings: Settings
    workers: list[ProjectionWorker]
    store: object | None = None

    def status(self, user_id: str) -> dict:
        """汇总用户记忆、RAG、模型、工具和基础设施状态。"""
        state = self.memory.state(user_id)
        previews = [{"id": item["id"], "content": item["content"][:60]} for item in self.rag.chunks(user_id)]
        llm_cfg = _section(self.settings, "llm")
        embedding = _section(self.settings, "embedding")
        return {
            "rag_loaded": self.rag.loaded, "rag_mode": self.rag.mode, "rag_chunks": previews,
            "rag": {"loaded": self.rag.loaded, "mode": self.rag.mode, "chunks": previews},
            "short_term_count": len(state["short_term"]), "long_term_count": len(state["long_term"]),
            "preferences": state["preference"], "tools_count": len(self.tools.all(user_id)),
            "sub_agents_count": 1, "llm_model": llm_cfg.get("model", ""),
            "embedding_model": embedding.get("model", ""), "is_mock": not self.llm.available,
            "infrastructure": dict(self.infrastructure),
            "projection": self.memory.projection_status(),
            "workers": [worker.target for worker in self.workers],
        }

    def readiness(self) -> dict:
        """返回各依赖的就绪状态；本地模式明确标注 optional 而非伪报成功。"""
        checks: dict[str, str] = {}
        if self.store is not None:
            try:
                with self.store.connection() as connection:
                    connection.execute("SELECT 1")
                checks["postgres"] = "ok"
            except Exception:
                checks["postgres"] = "error"
        else:
            checks["postgres"] = "optional-local"
        checks["llm"] = "ok" if self.llm.available else "unconfigured"
        checks["projection_workers"] = "ok" if all(not worker.failed for worker in self.workers) else "error"
        return checks

    @property
    def ready(self) -> bool:
        """数据库或模型出现明确错误时视为未就绪。"""
        return not any(value == "error" for value in self.readiness().values())


def build_services(settings: Settings, data_dir: Path | str = ".data") -> BackendServices:
    """按配置装配服务；可选基础设施不可用时保留本地能力。"""
    rag_cfg = _section(settings, "rag")
    memory_cfg = _section(settings, "memory")
    llm_cfg = _section(settings, "llm")
    search_cfg = _section(settings, "search")
    sandbox_cfg = _section(settings, "sandbox")
    tools_cfg = _section(settings, "tools")
    harness_cfg = _section(settings, "harness")
    llm = LLMClient(
        str(llm_cfg.get("api_url", "")), str(llm_cfg.get("api_key", "")),
        str(llm_cfg.get("model", "")), str(llm_cfg.get("fast_model", "")),
        float(llm_cfg.get("temperature", 1.0)),
    )
    # PostgreSQL 是持久化源；连接失败时文档、RAG 和记忆仍可用本地实现启动。
    postgres_store = connect_postgres(settings)
    hybrid = connect_hybrid_index(settings)
    rewrite_cfg = rag_cfg.get("rewrite") or {}
    rerank_cfg = rag_cfg.get("rerank") or {}
    rag = RAGEngine(
        int(rag_cfg.get("chunk_size", 200)), int(rag_cfg.get("chunk_overlap", 50)),
        int(rag_cfg.get("top_k", 3)),
        store=postgres_store,
        hybrid=hybrid,
        rewriter=QueryRewriter(llm, int(rewrite_cfg.get("num_queries", 3))) if rewrite_cfg.get("enabled", False) else None,
        reranker=Reranker(llm, int(rerank_cfg.get("preview_len", 200))) if rerank_cfg.get("enabled", False) else None,
    )
    consolidation = memory_cfg.get("consolidation") or {}
    memory = MemoryService(
        int(memory_cfg.get("short_term_max_turns", 5)), store=postgres_store,
        config={
            **consolidation,
            "max_items": int(memory_cfg.get("max_items", 200)),
            "max_tokens": int(memory_cfg.get("max_tokens", 800)),
        },
    )
    audit = ToolAuditStore(postgres_store)
    policy = ToolPolicy(
        allow=tools_cfg.get("allowed_tools") or [],
        deny=tools_cfg.get("denied_tools") or [],
        approval=tools_cfg.get("approval_tools") or [],
    )
    tools = ToolRegistry(
        timeout_seconds=float(tools_cfg.get("timeout_seconds", 10)),
        policy=policy, audit=audit,
        failure_threshold=int(tools_cfg.get("failure_threshold", 5)),
        cooldown_seconds=float(tools_cfg.get("cooldown_seconds", 30)),
    )
    tools.register(tavily_tool(str(search_cfg.get("api_key", "")), str(search_cfg.get("api_url") or "https://api.tavily.com/search")))
    skills = SkillService(llm, postgres_store)
    root = Path(data_dir)
    documents = PostgresDocumentLibrary(postgres_store, rag) if postgres_store else DocumentLibrary(root / "documents", rag)
    if postgres_store:
        runs = PostgresRunRepository(postgres_store)
    else:
        runs = SQLiteRunRepository(root / "runs.sqlite3")
    agent = Agent(
        rag, memory, tools, llm, skills, documents, runs=runs,
        graph_settings=harness_cfg, rag_settings=rag_cfg,
    )
    infrastructure = {"postgres": "connected" if postgres_store else "disconnected", "milvus": "disconnected", "elasticsearch": "disconnected",
         "kafka": "disconnected", "neo4j": "disconnected", "sandbox": str(sandbox_cfg.get("backend", "disabled")) if sandbox_cfg.get("enabled") else "disabled",
         "skillhub": "enabled" if _section(settings, "skillhub").get("enabled", True) else "disabled"}
    if hybrid:
        infrastructure.update(hybrid.status)
    # 投影 worker 只负责派生索引，业务写入先落 PostgreSQL outbox。
    workers: list[ProjectionWorker] = []
    if postgres_store:
        milvus_cfg = _section(settings, "milvus")
        embedding_cfg = _section(settings, "embedding")
        embedder = EmbeddingClient(
            str(embedding_cfg.get("api_url", "")), str(embedding_cfg.get("api_key", "")),
            str(embedding_cfg.get("model", "")),
        )
        if embedder.available:
            try:
                projector = MilvusProjector(
                    f"http://{milvus_cfg.get('host', 'localhost')}:{milvus_cfg.get('port', 19530)}",
                    int(rag_cfg.get("rag_milvus_dim", 2048)), embedder,
                )
                workers.append(ProjectionWorker(postgres_store, "milvus", projector))
                memory.vector_index = projector
                infrastructure["milvus"] = "connected"
            except Exception:
                logger.exception("Milvus 投影初始化失败，保留本地记忆召回")
        neo4j_cfg = _section(settings, "neo4j")
        if neo4j_cfg.get("enabled", True):
            try:
                projector = Neo4jProjector(str(neo4j_cfg.get("uri", "bolt://localhost:7687")), str(neo4j_cfg.get("user", "neo4j")), str(neo4j_cfg.get("password", "")))
                workers.append(ProjectionWorker(postgres_store, "neo4j", projector))
                infrastructure["neo4j"] = "connected"
            except Exception:
                logger.exception("Neo4j 投影初始化失败，保留关系库状态")
    return BackendServices(
        rag, memory, tools, skills, documents, agent, llm,
        infrastructure, settings, workers, postgres_store,
    )


def _section(settings: Settings, name: str) -> dict:
    """读取字典形式的配置段，并兼容 Pydantic 子模型。"""
    value = getattr(settings, name, {})
    if hasattr(value, "model_dump"):
        return value.model_dump()
    return value if isinstance(value, dict) else {}
