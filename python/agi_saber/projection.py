"""Durable outbox workers for memory projections."""

from __future__ import annotations

import asyncio
from uuid import uuid4


class ProjectionWorker:
    def __init__(self, store, target: str, projector, batch_size: int = 100, max_attempts: int = 10, interval: float = 0.5) -> None:
        self.store = store
        self.target = target
        self.projector = projector
        self.batch_size = batch_size
        self.max_attempts = max_attempts
        self.interval = interval
        self.worker_id = f"python-{target}-{uuid4().hex[:8]}"
        self._stop = asyncio.Event()

    async def run_once(self) -> int:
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
        while not self._stop.is_set():
            await self.run_once()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
            except TimeoutError:
                pass

    def stop(self) -> None:
        self._stop.set()


class Neo4jProjector:
    def __init__(self, uri: str, user: str, password: str) -> None:
        from neo4j import AsyncGraphDatabase
        self.driver = AsyncGraphDatabase.driver(uri, auth=(user, password))

    async def apply(self, payload: dict) -> None:
        async with self.driver.session() as session:
            await session.run(
                "MERGE (m:Memory {id: $id}) SET m.user_id=$user_id,m.content=$content,m.version=$version,"
                "m.category=$category,m.updated_at=$updated_at,m.deleted_at=$deleted_at",
                id=int(payload["id"]), user_id=str(payload.get("user_id", "")),
                content=str(payload.get("content", "")), version=int(payload.get("version", 1)),
                category=str(payload.get("category", "general")), updated_at=str(payload.get("updated_at", "")),
                deleted_at=payload.get("deleted_at"),
            )

    async def close(self) -> None:
        await self.driver.close()


class MilvusProjector:
    collection = "long_term_memory_vectors"

    def __init__(self, uri: str, dimension: int, embedder=None) -> None:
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
