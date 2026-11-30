# AGI-saber Python backend

This directory is the production backend for AGI-saber. It implements authentication, chat and SSE, documents, RAG, memory and projections, tools, skills, task graph execution, snapshots, and status APIs. The Vue frontend keeps using the existing `/api/*` contract.

## Run locally

Use Python 3.12 or newer and an existing AGI-saber PostgreSQL database with the `users` table created by the Go backend.

```powershell
cd python
python -m pip install -e '.[test]'
$env:JWT_SECRET = 'replace-with-at-least-32-bytes-secret'
python -m uvicorn agi_saber.app:create_default_app --factory --port 8090
```

The service reads `../config/config.yaml`. Set `AGI_CONFIG` to select another configuration file. Optional Milvus, Elasticsearch, Kafka and Neo4j services degrade independently when unavailable.

Run the tests with `python -m pytest tests -q`. To run the full container stack, set `JWT_SECRET` and use `docker compose --profile app up -d --build`.
