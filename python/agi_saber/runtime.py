"""Application service composition for FastAPI and tests."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from agi_saber.agent import Agent
from agi_saber.config import Settings
from agi_saber.documents import DocumentLibrary, PostgresDocumentLibrary
from agi_saber.llm import LLMClient
from agi_saber.hybrid import EmbeddingClient, HybridIndex
from agi_saber.memory import MemoryService
from agi_saber.persistence import PostgresStore
from agi_saber.projection import MilvusProjector, Neo4jProjector, ProjectionWorker
from agi_saber.rag import RAGEngine
from agi_saber.skills import SkillService
from agi_saber.tools import ToolRegistry, tavily_tool


@dataclass
class BackendServices:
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

    def status(self, user_id: str) -> dict:
        state = self.memory.state(user_id)
        previews = [{"id": item["id"], "content": item["content"][:60]} for item in self.rag.chunks()]
        llm_cfg = _section(self.settings, "llm")
        embedding = _section(self.settings, "embedding")
        return {
            "rag_loaded": self.rag.loaded, "rag_mode": self.rag.mode, "rag_chunks": previews,
            "rag": {"loaded": self.rag.loaded, "mode": self.rag.mode, "chunks": previews},
            "short_term_count": len(state["short_term"]), "long_term_count": len(state["long_term"]),
            "preferences": state["preference"], "tools_count": len(self.tools.all()),
            "sub_agents_count": 4, "llm_model": llm_cfg.get("model", ""),
            "embedding_model": embedding.get("model", ""), "is_mock": not self.llm.available,
            "infrastructure": dict(self.infrastructure),
        }


def build_services(settings: Settings, data_dir: Path | str = ".data") -> BackendServices:
    rag_cfg = _section(settings, "rag")
    memory_cfg = _section(settings, "memory")
    llm_cfg = _section(settings, "llm")
    search_cfg = _section(settings, "search")
    sandbox_cfg = _section(settings, "sandbox")
    llm = LLMClient(
        str(llm_cfg.get("api_url", "")), str(llm_cfg.get("api_key", "")),
        str(llm_cfg.get("model", "")), str(llm_cfg.get("fast_model", "")),
        float(llm_cfg.get("temperature", 1.0)),
    )
    postgres_store = PostgresStore.connect(settings.postgres) if settings.postgres else None
    hybrid = HybridIndex.connect(settings) if (_section(settings, "elasticsearch") or _section(settings, "milvus")) else None
    rag = RAGEngine(
        int(rag_cfg.get("chunk_size", 200)), int(rag_cfg.get("chunk_overlap", 50)),
        int(rag_cfg.get("top_k", 3)),
        store=postgres_store,
        hybrid=hybrid,
    )
    memory = MemoryService(int(memory_cfg.get("short_term_max_turns", 5)), store=postgres_store)
    tools = ToolRegistry()
    tools.register(tavily_tool(str(search_cfg.get("api_key", "")), str(search_cfg.get("api_url") or "https://api.tavily.com/search")))
    skills = SkillService(llm, postgres_store)
    root = Path(data_dir)
    documents = PostgresDocumentLibrary(postgres_store, rag) if postgres_store else DocumentLibrary(root / "documents", rag)
    agent = Agent(rag, memory, tools, llm, skills, documents)
    infrastructure = {"postgres": "connected" if postgres_store else "disconnected", "milvus": "disconnected", "elasticsearch": "disconnected",
         "kafka": "disconnected", "neo4j": "disconnected", "sandbox": str(sandbox_cfg.get("backend", "disabled")) if sandbox_cfg.get("enabled") else "disabled",
         "skillhub": "enabled" if _section(settings, "skillhub").get("enabled", True) else "disabled"}
    if hybrid:
        infrastructure.update(hybrid.status)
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
                infrastructure["milvus"] = "connected"
            except Exception:
                pass
        neo4j_cfg = _section(settings, "neo4j")
        if neo4j_cfg.get("enabled", True):
            try:
                projector = Neo4jProjector(str(neo4j_cfg.get("uri", "bolt://localhost:7687")), str(neo4j_cfg.get("user", "neo4j")), str(neo4j_cfg.get("password", "")))
                workers.append(ProjectionWorker(postgres_store, "neo4j", projector))
                infrastructure["neo4j"] = "connected"
            except Exception:
                pass
    return BackendServices(
        rag, memory, tools, skills, documents, agent, llm,
        infrastructure, settings, workers,
    )


def _section(settings: Settings, name: str) -> dict:
    value = getattr(settings, name, {})
    return value if isinstance(value, dict) else {}
