# 部署与调试

更新日期：2026-12-01。本机验证范围：Windows + Python 3.13 虚拟环境、105 项测试、Docker Desktop 4.101 + WSL2 下的 Compose 全栈启动，以及 PostgreSQL / Milvus / Elasticsearch / Neo4j 的真实连接与读写探针。

## 1. 环境划分

| 维度 | 开发环境 | 运行环境 |
| --- | --- | --- |
| 启动条件 | `AGI_ENV=development` | 不设置 `AGI_ENV`（默认 production） |
| 用户库 | `.data/users.sqlite3` | PostgreSQL |
| 运行库 | `.data/runs.sqlite3` | PostgreSQL `agent_runs` 等表 |
| 文档 | `.data/documents` | PostgreSQL + 文件/对象存储 |
| 检索 | 进程内词项检索 | Elasticsearch + Milvus，缺失时降级 |
| 记忆投影 | 不启用 worker | outbox + Milvus/Neo4j worker |
| 模型 | Mock（无密钥） | 真实 LLM / Embedding |

开发模式用于接口联调和前端对接；跨进程恢复、投影一致性和混合检索必须用运行环境验证。

## 2. 开发环境启动（已验证）

```powershell
cd "E:\code\AI\AGI项目\AGI-saber\python"
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
$env:AGI_ENV = 'development'
$env:JWT_SECRET = 'local-development-secret-change-me-123456789'
.\.venv\Scripts\python.exe -m uvicorn app.main:create_default_app --factory --host 127.0.0.1 --port 8090
```

验证：

```powershell
Invoke-WebRequest http://127.0.0.1:8090/healthz -UseBasicParsing
Invoke-WebRequest http://127.0.0.1:8090/readyz -UseBasicParsing
(Invoke-WebRequest http://127.0.0.1:8090/metrics -UseBasicParsing).Content
```

`/readyz` 在开发模式下把 PostgreSQL 标为 `optional-local`，返回纯文本 `ok`；只有真实错误才返回 503 JSON。

## 3. 运行环境（Docker Compose，已实测）

本机前置：Docker Desktop 4.101 安装在 `D:\Docker\Docker`，数据目录 `D:\DockerData`，WSL 3.0.5 + WSL2；Docker Engine 29.10.1，Compose v5.8.1。镜像加速使用 `https://docker.1ms.run`（本机直连 Docker Hub 的 `auth.docker.io` 会 EOF）。

```powershell
cd "E:\code\AI\AGI项目\AGI-saber"
$env:JWT_SECRET = (py -c "import secrets; print(secrets.token_urlsafe(48))")
$env:LLM_API_KEY = '...'
$env:EMBEDDING_API_KEY = '...'
docker compose --profile app up -d --build
docker compose ps
Invoke-WebRequest http://127.0.0.1:8090/readyz -UseBasicParsing
```

已启动 8 个容器：`postgres`、`milvus-standalone`、`milvus-etcd`、`milvus-s3`（SeaweedFS）、`elasticsearch`、`kafka`、`neo4j`、`agi-saber-api-1`。

**MinIO 替换说明**：MinIO 官方镜像已从 Docker Hub 下架，`quay.io/minio/minio` 匿名拉取返回 401，因此 Milvus 的对象存储改用 `chrislusf/seaweedfs:latest`，compose 服务名 `s3`，S3 API 映射到宿主机 `9000`。Milvus 只要求标准 S3 接口，这不改变 Milvus 本身的版本与协议。

启动后检查：

1. `docker compose ps` 全部 `healthy`；API 容器为 `Up`。
2. `/readyz` 返回 `ok`；若 503，按 JSON `checks` 逐项排查 Postgres、LLM 配置、投影 worker。
3. `/api/status`（Bearer token）里 `postgres / milvus / elasticsearch / neo4j` 应为 `connected`。注意 `/readyz` 目前**不覆盖** Milvus/ES/Neo4j，四库连通以 `/api/status` 和直连探针为准。
4. `/metrics` 出现 `agi_http_requests_total`、`agi_tool_calls_total` 等指标。
5. `docker compose logs -f agi-saber-api-1` 查看 JSON 访问日志与投影异常。

数据库表由仓储初始化逻辑创建：`agent_runs`、`agent_run_steps`、`agent_run_events`、`tool_audit`、`tool_approvals`、`tool_idempotency`，以及用户/文档/记忆/outbox 表。本机实测 PostgreSQL 16.16 共 16 张表；API 注册用户后 `users` 表落库成功。升级旧库时保留 `ALTER TABLE` 的状态约束迁移；执行前备份。

### 3.1 四库联调实测记录

| 依赖 | 命令/动作 | 结果 |
| --- | --- | --- |
| PostgreSQL 16.16 | `psql -U aiagent -d aiagent` 查表；API 注册用户 | 16 张表；`users` 写入成功 |
| Milvus 2.4.17 | `MilvusClient` 建 8 维集合 → insert 2 条 → search → drop | 检索命中 2 条；集合删除成功 |
| Elasticsearch 8.17 | 建 `integration_probe` 索引 → 写文档 → `match` 检索 → 删索引 | 命中 1 条，score 0.575；集群 `green` |
| Neo4j 5.15 | `cypher-shell` `CREATE` → `MATCH` → `DELETE` | 写入 1、读到 1、删除 1 |
| 后端 | `/healthz`、`/readyz`、`/metrics`、`/api/status` | 均 200；四库状态 `connected` |

## 4. 配置校验

启动期强校验以下值，非法即失败：

- `server.port` 1–65535
- `auth.jwt_secret` ≥ 32 字节
- `rag.chunk_size ≥ 20`、`chunk_overlap < chunk_size`
- `rag.top_k`、`rewrite.num_queries`、`rerank.preview_len` 范围
- `memory.consolidation` 阈值在 0–1、`ttl_days ≥ 1`
- `harness.max_retries`、`step_timeout_ms`、`max_total_ms` 范围
- `tools.failure_threshold`、`cooldown_seconds`、`max_concurrency`

`${VAR}` 为空字符串时会被当作“未配置”，避免把字面量 `${VAR}` 发给模型。

## 5. 诊断顺序

1. 启动失败先看配置校验错误与 `JWT_SECRET` 长度。
2. `/healthz` 只代表进程存活；`/readyz` 才检查依赖。
3. 单请求问题用响应头 `X-Request-ID` 查 JSON 日志。
4. 任务问题用 `run_id` 查 `/api/runs/{id}`、`/steps`、`/events`；恢复用 `/resume`。
5. RAG 未命中先看文档归属、版本、`source.chunk_id/page`，再看 ES/Milvus 状态。
6. 工具 429/超时/白名单拒绝查 `tool_call` 日志、`tools.remote_allowed_hosts`、`/api/tools/audit`。
7. 投影延迟查 `memory_outbox` 的 `status/attempts/last_error`；死信用 `/api/projection/reconcile` 重放。

## 6. 已验证范围与仍未验证项

已实测：

- Docker Desktop 4.101 + WSL2 下 Compose 全栈启动，7 个依赖容器全部 `healthy`，API 容器 `Up`。
- PostgreSQL 建表与 API 用户写入；Milvus 集合创建/写入/检索/删除；Elasticsearch 索引创建/写入/检索/删除；Neo4j 节点写入/读取/删除。
- `/healthz`、`/readyz`、`/metrics`、`/api/status` 均 200，四库状态 `connected`。
- 修复 ES 单节点索引副本数：`rag_chunks` 设 `number_of_replicas=0` 后集群从 `yellow` 变 `green`。

仍未验证：

- 真实模型下的改写、精排、生成和引用忠实度；容器里 `LLM_API_KEY / EMBEDDING_API_KEY` 为空，`/api/status` 的 `is_mock=true`，Milvus 记忆投影 worker 只启用了 Neo4j，未产生真实向量。
- PostgreSQL 运行仓储的并发恢复演练、`agent_runs` 约束迁移在旧库上的行为。
- Kafka 只在容器层 `healthy`，应用侧没有消费者，`/api/status` 仍显示 `kafka=disconnected`。
- 单进程限流、进程内指标和内存审计不适用于多实例；水平扩展需 Redis 限流与集中观测。
- 文档写入幂等依赖“已完成步骤跳过”，未接文档库自身幂等键。

