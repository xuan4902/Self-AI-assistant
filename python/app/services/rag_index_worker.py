"""RAG 索引 outbox worker：PostgreSQL 提交后再异步追平 ES/Milvus。"""

from __future__ import annotations

import asyncio
import logging
from uuid import uuid4

logger = logging.getLogger(__name__)


class RAGIndexWorker:
    """消费 rag_index_jobs；单条失败只重试该文档，不阻塞其他任务。"""

    target = "rag_index"

    def __init__(self, store, hybrid, batch_size: int = 100, max_attempts: int = 10,
                 interval: float = 0.5) -> None:
        """保存任务源、索引后端和重试参数。"""
        self.store = store
        self.hybrid = hybrid
        self.batch_size = batch_size
        self.max_attempts = max_attempts
        self.interval = interval
        self.worker_id = f"python-rag-{uuid4().hex[:8]}"
        self._stop = asyncio.Event()
        self.failed = False

    async def run_once(self) -> int:
        """领取并处理一批任务；embedding/HTTP 放到线程池，避免阻塞事件循环。"""
        if self.hybrid is None:
            return 0
        jobs = self.store.claim_rag_jobs(self.batch_size, self.worker_id)
        processed = 0
        for job in jobs:
            try:
                if job["action"] == "delete":
                    await asyncio.to_thread(self.hybrid.delete, str(job["doc_hash"]))
                else:
                    await asyncio.to_thread(
                        self.hybrid.index, str(job["doc_hash"]), list(job.get("payload") or []),
                    )
                self.store.mark_rag_job_processed(int(job["id"]))
                processed += 1
            except Exception as error:
                logger.exception("RAG 索引任务失败：%s", job)
                self.store.fail_rag_job(int(job["id"]), str(error), self.max_attempts)
        return processed

    async def run(self) -> None:
        """持续消费，直到服务关闭。"""
        while not self._stop.is_set():
            try:
                await self.run_once()
            except Exception:
                self.failed = True
                logger.exception("RAG 索引 worker 轮询失败")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval)
            except TimeoutError:
                pass

    def stop(self) -> None:
        """唤醒并停止循环。"""
        self._stop.set()
