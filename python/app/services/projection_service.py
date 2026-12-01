"""长期记忆投影：消费持久化 outbox，更新 Milvus 与 Neo4j。"""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4


class ProjectionWorker:
    """按目标领取事件；成功后确认，失败后交由仓储安排重试。"""
    def __init__(self, store, target: str, projector, batch_size: int = 100, max_attempts: int = 10, interval: float = 0.5) -> None:
        """设置事件来源、投影目标和重试参数。"""
        self.store = store
        self.target = target
        self.projector = projector
        self.batch_size = batch_size
        self.max_attempts = max_attempts
        self.interval = interval
        self.worker_id = f"python-{target}-{uuid4().hex[:8]}"
        self._stop = asyncio.Event()
        self.failed = False

    async def run_once(self) -> int:
        """处理一批已加锁事件，单条失败不影响同批其他事件。"""
        events = self.store.claim_outbox(self.target, self.batch_size, self.worker_id)
        processed = 0
        for event in events:
            try:
                await self.projector.apply(event["payload"])
                self.store.mark_outbox_processed(event["id"])
                processed += 1
            except Exception as error:
                self.store.fail_outbox(event["id"], str(error), self.max_attempts)
        return processed

    async def run(self) -> None:
        """持续消费事件，直到收到停止信号；致命错误置 failed 供就绪探针读取。"""
        # 用停止事件等待下一轮，服务关闭时可以立即唤醒，而非固定休眠。
        while not self._stop.is_set():
            try:
                await self.run_once()
            except Exception:
                self.failed = True
                import logging
                logging.getLogger(__name__).exception("投影 worker 轮询失败：%s", self.target)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
            except TimeoutError:
                pass

    def stop(self) -> None:
        """唤醒并停止投影循环。"""
        self._stop.set()


class Neo4jProjector:
    """按 memory id 幂等合并图节点，重复投影不会生成副本。"""
    def __init__(self, uri: str, user: str, password: str) -> None:
        """创建 Neo4j 异步驱动。"""
        from neo4j import AsyncGraphDatabase
        self.driver = AsyncGraphDatabase.driver(uri, auth=(user, password))

    async def apply(self, payload: dict) -> None:
        """把长期记忆幂等投影为图节点。"""
        async with self.driver.session() as session:
            await session.run(
                "MERGE (m:Memory {id: $id}) SET m.user_id=$user_id,m.content=$content,m.version=$version,"
                "m.category=$category,m.updated_at=$updated_at,m.deleted_at=$deleted_at",
                id=int(payload["id"]), user_id=str(payload.get("user_id", "")),
                content=str(payload.get("content", "")), version=int(payload.get("version", 1)),
                category=str(payload.get("category", "general")), updated_at=str(payload.get("updated_at", "")),
                deleted_at=payload.get("deleted_at"),
            )

    async def verify(self) -> None:
        """真实执行一次 Cypher，readiness 不再只相信配置。"""
        async with self.driver.session() as session:
            await session.run("RETURN 1")

    async def close(self) -> None:
        """关闭 Neo4j 驱动。"""
        await self.driver.close()


class MilvusProjector:
    """维护长期记忆向量集合，字段与持久化记录的版本信息一致。"""
    collection = "long_term_memory_vectors"

    def __init__(self, uri: str, dimension: int, embedder=None) -> None:
        """连接 Milvus，并按需创建长期记忆集合。"""
        from pymilvus import MilvusClient
        self.client = MilvusClient(uri=uri)
        self.dimension = dimension
        self.embedder = embedder
        if not self.client.has_collection(self.collection):
            from pymilvus import DataType
            schema = MilvusClient.create_schema(auto_id=False, enable_dynamic_field=False)
            schema.add_field(field_name="memory_id", datatype=DataType.INT64, is_primary=True)
            schema.add_field(field_name="user_id", datatype=DataType.VARCHAR, max_length=256)
            schema.add_field(field_name="version", datatype=DataType.INT64)
            schema.add_field(field_name="content_hash", datatype=DataType.VARCHAR, max_length=64)
            schema.add_field(field_name="embedding", datatype=DataType.FLOAT_VECTOR, dim=dimension)
            indexes = MilvusClient.prepare_index_params()
            indexes.add_index(field_name="embedding", index_type="AUTOINDEX", metric_type="COSINE")
            self.client.create_collection(
                collection_name=self.collection, schema=schema, index_params=indexes,
            )

    async def apply(self, payload: dict) -> None:
        """补齐向量后按记忆标识写入 Milvus；失效记忆直接从集合删除。"""
        if payload.get("deleted_at") or payload.get("superseded"):
            self.client.delete(self.collection, ids=[int(payload["id"])])
            return
        # outbox 可以携带已有向量；缺失时再调用 embedding 服务补齐。
        embedding = payload.get("embedding") or []
        if len(embedding) != self.dimension and self.embedder is not None:
            embedding = await asyncio.to_thread(self.embedder.embed, str(payload.get("content", "")))
        if len(embedding) != self.dimension:
            raise ValueError(f"memory embedding dimension must be {self.dimension}")
        self.client.upsert(self.collection, [{
            "memory_id": int(payload["id"]), "embedding": embedding,
            "user_id": str(payload.get("user_id", "")),
            "version": int(payload.get("version", 1)),
            "content_hash": str(payload.get("content_hash", "")),
        }])

    def search(self, user_id: str, query: str, top_k: int) -> list[int]:
        """按用户过滤向量候选，返回待 PostgreSQL 核验的记忆标识。"""
        if self.embedder is None:
            return []
        vector = self.embedder.embed(query)
        if len(vector) != self.dimension:
            return []
        hits = self.client.search(
            collection_name=self.collection, data=[vector], limit=top_k,
            filter=f"user_id == {json.dumps(str(user_id))}", output_fields=["memory_id"],
        )[0]
        return [int(hit.get("entity", {}).get("memory_id", hit["id"])) for hit in hits]
