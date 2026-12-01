# 部署与调试

更新日期：2026-12-01。本机验证范围：Windows + Python 3.13 虚拟环境、开发模式 HTTP 冒烟、105 项测试。容器与外部索引未联调，原因见文末。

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

## 3. 运行环境（Docker Compose）

前置：Docker Desktop 已安装并启用 Compose；`JWT_SECRET`、模型密钥通过环境变量注入，不写入镜像。

```powershell
cd "E:\code\AI\AGI项目\AGI-saber"
$env:JWT_SECRET = (py -c "import secrets; print(secrets.token_urlsafe(48))")
$env:LLM_API_KEY = '...'
$env:EMBEDDING_API_KEY = '...'
docker compose --profile app up -d --build
docker compose ps
Invoke-WebRequest http://127.0.0.1:8090/readyz -UseBasicParsing
```

启动后检查：

1. `/readyz` 返回 `ok`；若 503，按 JSON `checks` 逐项排查 Postgres、LLM 配置、投影 worker。
2. `/metrics` 出现 `agi_http_requests_total`、`agi_tool_calls_total` 等指标。
3. `docker compose logs -f api` 查看 JSON 访问日志与投影异常。

数据库表由仓储初始化逻辑创建：`agent_runs`、`agent_run_steps`、`agent_run_events`、`tool_audit`、`tool_approvals`、`tool_idempotency`，以及既有用户/文档/记忆/outbox 表。升级旧库时保留 `ALTER TABLE` 的状态约束迁移；执行前备份。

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

## 6. 当前限制与未验证项

- 本机未发现 Docker CLI，以上容器步骤未实际执行；不得声称容器联调通过。
- PostgreSQL 运行仓储、`agent_runs` 约束迁移、`tool_audit` DDL 仅在代码层验证。
- Milvus 投影删除、Elasticsearch 混合检索、Neo4j 图检索未联调。
- 单进程限流、进程内指标和内存审计不适用于多实例；水平扩展需 Redis 限流与集中观测。
- 文档写入幂等依赖“已完成步骤跳过”，未接文档库自身幂等键。
- 真实模型下的改写、精排、生成与引用忠实度未测；合成数据集的 1.0 不作为业务指标。

