# AGI-saber Python 后端

FastAPI 后端，沿用 `/api/*` 契约。代码按 `api / schemas / services / crud / core` 分层，A/B/C/D 的架构、模块清单与排期见 `../docs/implementation/abcd-roadmap.md`。

## 1. Windows 本地开发（Python 3.12+）

在仓库根目录打开 PowerShell：

```powershell
cd python
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
```

设置开发环境变量并启动：

```powershell
$env:AGI_ENV = 'development'
$env:JWT_SECRET = 'local-development-secret-change-me-123456789'
.\.venv\Scripts\python.exe -m uvicorn app.main:create_default_app --factory --host 127.0.0.1 --port 8090
```

`AGI_ENV=development` 时：

- 用户库：`../.data/users.sqlite3`
- 运行状态：`../.data/runs.sqlite3`
- 文档：`../.data/documents`

不需要 PostgreSQL / Milvus / Elasticsearch 即可跑通认证、对话、计划预览、运行查询、基础 RAG 和记忆治理。模型未配置密钥时返回明确标识的 Mock 回答。

另开 PowerShell 验证：

```powershell
Invoke-WebRequest http://127.0.0.1:8090/healthz -UseBasicParsing
Invoke-WebRequest http://127.0.0.1:8090/readyz -UseBasicParsing
(Invoke-WebRequest http://127.0.0.1:8090/metrics -UseBasicParsing).Content
```

## 2. 环境变量

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `JWT_SECRET` | 是 | 至少 32 字节；生产必须随机生成 |
| `AGI_ENV` | 否 | `development` 使用 SQLite；缺省为生产模式 |
| `AGI_CONFIG` | 否 | 指定 YAML，默认 `../config/config.yaml` |
| `LLM_API_KEY` | 可选 | 未配置时使用 Mock 回答 |
| `EMBEDDING_API_KEY` | 可选 | 向量检索与 Milvus 投影需要 |
| `TAVILY_API_KEY` | 可选 | `search_web` 真实搜索需要 |
| `GITHUB_TOKEN` | 可选 | 预留；当前 Skill 只有 7 个内置模板，没有 GitHub 抓取 |

配置里的 `${VAR}` 会在启动时展开；非法端口、`chunk_overlap >= chunk_size`、负数重试等会在启动期直接报错。

## 3. 依赖

- 必需：`pip install -e ".[test]"`
- 外部服务客户端：`pip install -e ".[infra,test]"`，用于 PostgreSQL / Milvus / Elasticsearch / Neo4j 联调。
- 生产入口默认使用 PostgreSQL 用户仓储；没有数据库时请显式使用开发模式。

## 4. 测试与评估

```powershell
# 全量测试（当前 118 passed, 1 skipped；集成测试需 Docker）
.\.venv\Scripts\python.exe -m pytest -q

# RAG：204 条模板冻结集
.\.venv\Scripts\python.exe -m app.evaluation.rag `
  --dataset evaluation/rag_cases_v2.json `
  --out ..\.data\eval\rag_v2_baseline.json --top-k 3

# 开启改写 / 精排消融
.\.venv\Scripts\python.exe -m app.evaluation.rag --rewrite `
  --dataset evaluation/rag_cases_v2.json `
  --out ..\.data\eval\rag_v2_rewrite.json --top-k 3
.\.venv\Scripts\python.exe -m app.evaluation.rag --rewrite --rerank `
  --dataset evaluation/rag_cases_v2.json `
  --out ..\.data\eval\rag_v2_both.json --top-k 3

# PostgreSQL 集成测试（当前 1 passed；RAG outbox 原子性 + 事件序号）
$env:RUN_INTEGRATION='1'
.\.venv\Scripts\python.exe -m pytest -q app/tests/test_integration_postgres.py

# 全量质量门禁（当前 mypy 0 errors，覆盖率 77.27%）
.\.venv\Scripts\python.exe -m mypy app --ignore-missing-imports --no-error-summary
.\.venv\Scripts\python.exe -m ruff check app evaluation
.\.venv\Scripts\python.exe -m pytest -q --cov=app --cov-report=term --cov-fail-under=70
.\.venv\Scripts\python.exe -m pip_audit .

# Agent：10 条确定性样例
.\.venv\Scripts\python.exe -m app.evaluation.agent `
  --dataset evaluation/agent_cases.json `
  --out evaluation/results/agent-baseline.json
```

输出 JSON + CSV，含数据集 SHA256、阶段配置和逐题明细。`rag_cases_v2.json` 是 204 条模板生成冻结集，不是人工标注集；基线 MRR 0.8242、nDCG 0.8685，`+hybrid` 因没有 embedding key 未运行，不能仅凭 ES/Milvus 容器在线就宣称混合检索有效。引用支撑率只在数据集带 `answer/citations` 标注时计算，无标注返回 `None`。

## 5. 关键接口

公开：`POST /api/auth/register`、`POST /api/auth/login`、`POST /api/auth/refresh`、`POST /api/auth/revoke`、`GET /healthz`、`GET /readyz`、`GET /metrics`。

需要 `Authorization: Bearer <token>`：

| Method | Path | 说明 |
| --- | --- | --- |
| `POST` | `/api/chat` | 同步对话，返回 `status / plan / run_id / steps` |
| `POST` | `/api/chat/stream` | SSE，事件含 `plan / node_* / token / done` |
| `POST` | `/api/chat/cancel` | 按 `run_id` 取消 |
| `POST` | `/api/plan/preview` | 只生成并校验计划 |
| `GET` | `/api/runs` | 当前用户运行列表 |
| `GET` | `/api/runs/{id}/steps` | 节点级执行记录 |
| `GET` | `/api/runs/{id}/events` | 计划/节点/完成事件 |
| `POST` | `/api/runs/{id}/resume` | 从未完成节点恢复 |
| `GET` | `/api/memory/conflicts` | 冲突记忆组 |
| `POST` | `/api/memory/consolidate` | 衰减、淘汰、合并 |
| `GET` | `/api/projection/status` | outbox 积压、死信、延迟 |
| `POST` | `/api/projection/reconcile` | 死信重新入队 |
| `GET` | `/api/tools/audit` | 脱敏工具审计 |
| `POST` | `/api/tools/call` | 手动调用；敏感工具返回 202 审批 |
| `GET` | `/api/tools/approvals/{id}` | 审批单状态 |
| `POST` | `/api/tools/approvals/{id}/grant` | 批准 |
| `POST` | `/api/tools/approvals/{id}/deny` | 拒绝 |

## 6. 排障顺序

1. 启动失败先看配置校验错误，再确认 `JWT_SECRET` ≥ 32 字节。
2. `/healthz` 只代表进程存活；`/readyz` 返回 503 时看 JSON 里的 `checks`。
3. 请求失败用响应头 `X-Request-ID` 查 JSON 日志；任务问题用 `run_id` 查运行、步骤和事件。
4. RAG 未命中先查文档归属、版本和 `source.chunk_id/page`，再查 ES/Milvus 状态。
5. 工具 429/超时/白名单拒绝时查 `tool_call` 日志、`tools.remote_allowed_hosts` 与审计表。
6. 投影延迟查 `memory_outbox` 的 `status / attempts / last_error`，事实状态以 PostgreSQL 为准。

## 7. 当前限制

- 已在 Docker Compose 中连通 PostgreSQL/Milvus/ES/Neo4j/Redis/SeaweedFS S3 并完成读写探针；但无 embedding key，真实向量召回和混合检索消融尚未运行。
- 限流已支持 Redis 原子滑动窗口，多实例事件序号、幂等和 outbox 也有数据库约束；但尚未做多副本压力测试。
- 文档写入幂等依赖“已完成步骤跳过”，尚未接入文档库自身幂等键。
- 真实模型下的改写、精排、生成和引用忠实度尚未测量。

