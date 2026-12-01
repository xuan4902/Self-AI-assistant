# AGI-saber Python 架构说明

更新日期：2026-12-01。当前仓库的业务后端、测试、评估和容器入口都是 Python；仓库内已不再保留 Go 源码或 Go 构建文件。

## 1. 运行入口

```text
python/app/main.py:create_default_app()
  ├── 读取 AGI_CONFIG（默认 config/config.yaml）
  ├── 装配 BackendServices（app/core/container.py）
  ├── 注册认证路由与业务路由
  └── 挂载请求中间件、/healthz、/readyz、/metrics
```

常用启动命令：

```powershell
cd python
$env:AGI_ENV = "development"
$env:JWT_SECRET = "local-development-secret-change-me-123456789"
.\.venv\Scripts\python.exe -m uvicorn app.main:create_default_app --factory --host 127.0.0.1 --port 8090
```

运行环境使用 `config/config.docker.yaml`，通过 `AGI_CONFIG` 注入；Docker Compose 的 `api` 服务就是 Python 进程。

## 2. 代码分层

| 目录 | 职责 |
| --- | --- |
| `python/app/api/v1/` | 认证、聊天、文档/RAG、Agent、工具、记忆、运行等 HTTP/SSE 路由 |
| `python/app/core/` | 配置、服务装配、数据库连接、JWT、限流、指标、链路追踪、异常处理 |
| `python/app/services/` | Planner、GraphRuntime、Agent、RAG、混合检索、记忆、投影、工具、Skill |
| `python/app/crud/` | 用户、运行、文档、记忆、审计的 PostgreSQL/SQLite 仓储 |
| `python/app/models/`、`schemas/` | 领域对象与 Pydantic 请求/响应模型 |
| `python/app/evaluation/` | RAG 与 Agent 的离线评估脚本 |
| `python/app/tests/` | 单元测试、API 合同测试、故障注入测试 |

## 3. 一次聊天请求怎么走

```text
HTTP / SSE
  → 中间件：request_id、限流、JSON 日志、Prometheus 指标
  → JWT 鉴权，解析 user_id
  → AgentService
      → Planner：生成受约束计划（动作白名单、依赖、超时、幂等键）
      → GraphRuntime：按依赖调度节点，支持并行、竞速、超时、重试
      → 节点：research / generate / review / answer / save_document / tool_call
      → RunRepository：落计划、步骤、事件、快照
  → 返回文本或 SSE 事件
```

运行状态：

```text
created → planning → running → completed
                    ├→ waiting_approval → running
                    ├→ failed → running（resume）
                    ├→ timed_out → running（resume）
                    └→ cancelled
```

`resume` 只重放未完成节点；有副作用的节点依赖幂等键，避免重复写入。

## 4. 数据与检索

| 组件 | 角色 | 降级行为 |
| --- | --- | --- |
| PostgreSQL | 用户、文档、记忆、运行、工具审计的事实源 | 本地开发用 SQLite / 本地文档目录 |
| Elasticsearch | `rag_chunks` 的 BM25 关键词召回 | 连接失败时只保留本地检索或 Milvus 路径 |
| Milvus | `rag_chunks` 与长期记忆向量召回 | 未配置 embedding key 时不产生新向量 |
| Neo4j | 长期记忆图投影 | 投影不可用时保留 PostgreSQL 状态 |
| Kafka | 事件总线（容器层已启动） | 应用侧当前没有消费者，`/api/status` 标为 disconnected |
| SeaweedFS | Milvus 的 S3 兼容对象存储 | 替代已下架的 MinIO 镜像 |

长期记忆写入先落 PostgreSQL 的 `memory_outbox`，再由投影 worker 派生到 Milvus / Neo4j；派生索引坏了可以从事实源重建。

## 5. 配置与验证

- `config/config.yaml`：本地开发，host 使用 `localhost`，默认 SQLite + 进程内检索。
- `config/config.docker.yaml`：容器运行，host 使用 compose 服务名。
- `/healthz`：进程存活。
- `/readyz`：PostgreSQL、LLM 配置、投影 worker；异常返回 503。
- `/api/status`：需要 Bearer JWT，返回 PostgreSQL / Milvus / Elasticsearch / Neo4j / Kafka 的实际连接状态。

测试与构建：

```powershell
cd python
.\.venv\Scripts\python.exe -m pytest -q
cd ..\web
npm run build
```

当前基线：`105 passed`；Docker Compose 下 PostgreSQL、Milvus、Elasticsearch、Neo4j 已完成真实读写探针，详见 `docs/implementation/deployment.md`。
