from app.services.document_service import DocumentLibrary
from app.services.hybrid_service import EmbeddingDimensionError, HybridIndex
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
            return [{"id": 99, "content": "外部混合检索结果", "score": 0.9, "page": 2, "start_offset": 40}]

        def delete(self, doc_hash):
            pass

    hybrid = Hybrid()
    rag = RAGEngine(hybrid=hybrid)
    rag.ingest("本地内容")
    answer, results = rag.query("任何问题")
    assert hybrid.indexed
    assert results[0].chunk.id == 99
    assert results[0].source["page"] == 2
    assert results[0].source["start_offset"] == 40
    assert "外部混合检索结果" in answer


def test_embedding_dimension_mismatch_fails_fast():
    class Embedder:
        available = True

        def embed(self, text):
            return [0.1, 0.2, 0.3]

    class Milvus:
        def has_collection(self, name):
            return False

    try:
        HybridIndex(milvus=Milvus(), embedding=Embedder(), dimension=2)
    except EmbeddingDimensionError as error:
        assert "rag_milvus_dim 2" in str(error)
    else:
        raise AssertionError("dimension mismatch must fail")


def test_external_result_wins_over_high_local_similarity():
    class Hybrid:
        def index(self, doc_hash, rows):
            pass

        def search(self, query, top_k, user_id=None):
            return [{"id": 1, "content": "外部低分结果", "score": 0.016, "doc_hash": "remote", "chunk_idx": 0, "page": 3}]

        def delete(self, doc_hash):
            pass

    rag = RAGEngine(hybrid=Hybrid(), top_k=3, chunk_size=20, chunk_overlap=4)
    rag.ingest("FastAPI 异步接口的高相似本地文档")
    _, results = rag.query("FastAPI 异步接口")
    assert results[0].chunk.content == "外部低分结果"
    assert results[0].source["page"] == 3


def test_rag_layer_fuses_backend_rankings_by_chunk_identity():
    class Hybrid:
        def index(self, doc_hash, rows):
            pass

        def search_channels(self, query, top_k, user_id=None):
            return [
                [{"id": "a", "content": "ES 第一", "doc_hash": "d1", "chunk_idx": 0, "page": 2, "start_offset": 10}],
                [{"id": "b", "content": "Milvus 第一", "doc_hash": "d2", "chunk_idx": 0, "page": 5, "start_offset": 40},
                 {"id": "a", "content": "两边都命中", "doc_hash": "d1", "chunk_idx": 0, "page": 2, "start_offset": 10}],
            ]

        def delete(self, doc_hash):
            pass

    rag = RAGEngine(hybrid=Hybrid(), top_k=2, rrf_k=60)
    _, results = rag.query("融合")
    assert results[0].source["document_id"] == ""
    assert results[0].chunk.content == "ES 第一"
    assert results[0].source["page"] == 2
    assert results[1].chunk.content == "Milvus 第一"
