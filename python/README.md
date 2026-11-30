# AGI-saber Python backend

This directory is the production backend for AGI-saber. It implements authentication, chat and SSE, documents, RAG, memory and projections, tools, skills, task graph execution, snapshots, and status APIs. The Vue frontend keeps using the existing `/api/*` contract.

## Layout

```text
app/
├── main.py              FastAPI entrypoint, lifespan and route registration
├── core/                settings, security, connections, exceptions and dependencies
├── api/v1/              auth, chat, RAG and agent/tool endpoints
├── schemas/             Pydantic chat and RAG request models
├── services/            LLM, RAG, memory, documents, Agent, tools and projections
├── crud/                PostgreSQL repositories using the existing Go schema
├── models/              reserved for ORM models if an ORM is introduced
├── utils/               upload parsing and SSE encoding
└── tests/               unit and HTTP contract tests
```

PostgreSQL access currently uses psycopg SQL repositories; no ORM or Redis
adapter is required by the existing Go implementation. The `api/v1` modules
keep the public `/api/*` paths used by the Vue frontend.

## Run locally

Use Python 3.12 or newer and an existing AGI-saber PostgreSQL database with the `users` table created by the Go backend.

```powershell
cd python
python -m pip install -e '.[test]'
$env:JWT_SECRET = 'replace-with-at-least-32-bytes-secret'
python -m uvicorn app.main:create_default_app --factory --port 8090
```

The service reads `../config/config.yaml`. Set `AGI_CONFIG` to select another configuration file. Optional Milvus, Elasticsearch, Kafka and Neo4j services degrade independently when unavailable.

Run the tests with `python -m pytest app/tests -q`. To run the full container stack, set `JWT_SECRET` and use `docker compose --profile app up -d --build`.
