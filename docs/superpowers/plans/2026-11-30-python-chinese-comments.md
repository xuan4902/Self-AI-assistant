# Python Chinese Comments Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace English explanatory comments in `python/app` with concise Chinese descriptions and document runtime functions and methods.

**Architecture:** Comments follow the existing domain-oriented style: state responsibility, data flow, isolation rule or fallback behavior only when useful. Protocol names and code identifiers remain unchanged. Runtime modules are covered; test names and test bodies are not padded with redundant docstrings.

**Tech Stack:** Python 3.13, FastAPI, Pydantic, pytest

## Global Constraints

- Do not change runtime behavior, signatures, route paths or response structures.
- Do not describe language migration or translation history in comments.
- Keep standard technical names such as HTTP, SSE, RAG, JWT, PostgreSQL, Milvus, Neo4j and Elasticsearch.
- Use one short Chinese sentence for ordinary functions; add detail only for non-obvious state or persistence semantics.

---

### Task 1: Package, API and Core Comments

**Files:**
- Modify: `python/app/__init__.py`
- Modify: `python/app/api/__init__.py`
- Modify: `python/app/api/v1/__init__.py`
- Modify: `python/app/api/v1/agent.py`
- Modify: `python/app/api/v1/auth.py`
- Modify: `python/app/api/v1/chat.py`
- Modify: `python/app/api/v1/rag.py`
- Modify: `python/app/api/v1/routes.py`
- Modify: `python/app/core/__init__.py`
- Modify: `python/app/core/container.py`
- Modify: `python/app/core/database.py`
- Modify: `python/app/core/dependencies.py`
- Modify: `python/app/core/exception.py`
- Modify: `python/app/core/security.py`
- Modify: `python/app/core/settings.py`
- Modify: `python/app/main.py`

- [x] Translate remaining English explanatory docstrings.
- [x] Add short Chinese docstrings to runtime functions and methods.
- [x] Compile the edited modules with `python -m compileall -q app`.

### Task 2: CRUD, Schemas, Models and Utilities

**Files:**
- Modify: `python/app/crud/__init__.py`
- Modify: `python/app/crud/store.py`
- Modify: `python/app/crud/users.py`
- Modify: `python/app/models/__init__.py`
- Modify: `python/app/schemas/__init__.py`
- Modify: `python/app/schemas/chat.py`
- Modify: `python/app/schemas/rag.py`
- Modify: `python/app/utils/__init__.py`
- Modify: `python/app/utils/file_parser.py`
- Modify: `python/app/utils/sse.py`

- [x] Translate remaining module and function docstrings.
- [x] Document repository operations and utility return values in concise Chinese.
- [x] Compile the edited modules with `python -m compileall -q app`.

### Task 3: Service Comments

**Files:**
- Modify: `python/app/services/__init__.py`
- Modify: `python/app/services/agent_service.py`
- Modify: `python/app/services/document_service.py`
- Modify: `python/app/services/graph_runtime.py`
- Modify: `python/app/services/hybrid_service.py`
- Modify: `python/app/services/llm_service.py`
- Modify: `python/app/services/memory_service.py`
- Modify: `python/app/services/projection_service.py`
- Modify: `python/app/services/rag_service.py`
- Modify: `python/app/services/skill_service.py`
- Modify: `python/app/services/tool_service.py`

- [x] Add short Chinese docstrings to service methods, including constructors where they establish state or external connections.
- [x] Preserve existing domain comments and remove English prose.
- [x] Run `python -m pytest app/tests -q`, `python -m compileall -q app`, comment scans and `git diff --check`.

