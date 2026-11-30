from app.services.document_service import DocumentLibrary
from app.services.rag_service import RAGEngine, TextSplitter


def test_splitter_preserves_overlap_without_empty_chunks():
    chunks = TextSplitter(size=12, overlap=3).split("alpha beta gamma delta epsilon")
    assert len(chunks) >= 2
    assert all(chunk.content.strip() for chunk in chunks)
    assert chunks[0].content[-3:] == chunks[1].content[:3]


def test_rag_ingests_searches_and_deletes_document():
    rag = RAGEngine(chunk_size=24, chunk_overlap=4, top_k=3)
    ingested = rag.ingest("Python 使用 FastAPI 提供 HTTP 服务。Milvus 用于向量检索。")
    assert ingested.chunk_count > 0
    assert ingested.indexed_count == ingested.chunk_count
    assert len(ingested.doc_hash) == 16

    answer, results = rag.query("FastAPI HTTP")
    assert results
    assert "FastAPI" in results[0].chunk.content
    assert "FastAPI" in answer

    rag.delete(ingested.doc_hash)
    assert rag.query("FastAPI")[0] == "知识库为空，请先上传文档。"


def test_document_library_creates_versions_and_can_ingest(tmp_path):
    rag = RAGEngine(chunk_size=32, chunk_overlap=4, top_k=2)
    library = DocumentLibrary(tmp_path, rag=rag)
    first = library.write({"title": "方案", "content_md": "第一版内容", "ingest_to_rag": True})
    second = library.write({
        "document_id": first["document"]["id"],
        "title": "方案", "content_md": "第二版 FastAPI 内容",
    })

    assert first["created"] is True
    assert second["created"] is False
    assert second["version"]["version"] == 2
    assert library.list()[0]["latest_version"] == 2
    doc, version = library.get(first["document"]["id"])
    assert doc["id"] == first["document"]["id"]
    assert version["content_md"] == "第二版 FastAPI 内容"
    ingested = library.ingest(doc["id"], version["id"])
    assert ingested.doc_hash


def test_rag_uses_hybrid_index_when_available():
    class Hybrid:
        def __init__(self):
            self.indexed = []

        def index(self, doc_hash, rows):
            self.indexed.extend(rows)

        def search(self, query, top_k):
            return [{"id": 99, "content": "外部混合检索结果", "score": 0.9}]

        def delete(self, doc_hash):
            pass

    hybrid = Hybrid()
    rag = RAGEngine(hybrid=hybrid)
    rag.ingest("本地内容")
    answer, results = rag.query("任何问题")
    assert hybrid.indexed
    assert results[0].chunk.id == 99
    assert "外部混合检索结果" in answer
