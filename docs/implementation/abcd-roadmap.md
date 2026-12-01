# AGI-saber A/B/C/D 架构、模块拆分与排期

更新日期：2026-12-01。本文描述当前真实代码结构；目标值与实测值分开记录，没有真实模型和外部索引时只报告本地模式结果。

## 1. 项目边界

面向小团队的文档与任务助手：用户注册登录后，可对话、上传文档、检索知识库、生成带引用回答或报告、管理长期记忆，并由服务端记录每次运行的计划、步骤、事件和工具审计。

- HTTP 入口：FastAPI，统一 `/api/*` 契约，Vue 前端沿用旧接口。
- 事实存储：PostgreSQL 保存用户、文档、记忆、outbox、运行与工具审计；本地开发用 SQLite 和 `.data` 目录等价替代。
- 派生索引：Elasticsearch / Milvus / Neo4j 只做检索加速，缺失时降级为进程内词项检索。
- 模型：OpenAI 兼容接口；未配置密钥时返回明确标识的 Mock 回答，不伪造模型输出。
- 不在本期范围：模型微调/QLoRA、多租户计费、Kubernetes 编排、跨地域高可用。

## 2. 整体架构

```text
Vue 3 / API Client
        │  Bearer JWT + X-Request-ID
        ▼
FastAPI 中间件（限流 / 链路 ID / 访问日志 / Prometheus 指标）
        │
        ├── 认证：bcrypt + JWT
        ├── 文档：上传 → 解析（页偏移）→ 分块 → 向量/词项索引
        ├── 对话：AgentService
        │      ├── Planner（规则 / LLM / hybrid，计划校验）
        │      ├── GraphRuntime（依赖调度、并行、竞速、超时、重试）
        │      ├── 节点：research / generate / review / answer / save_document / tool_call
        │      └── RunRepository（计划、步骤、事件、快照、恢复）
        ├── RAG：QueryRewriter → 多查询召回 → Reranker → CitationVerifier
        ├── 记忆：写入治理（去重/冲突/注入隔离）→ 召回预算 → 衰减合并 → outbox 投影
        └── 工具：Policy → 参数校验 → 审批 → 幂等 → 限流/熔断 → 审计 → 指标
        │
        ▼
PostgreSQL / SQLite       Elasticsearch / Milvus / Neo4j（可选）
```

### 请求级状态机

```text
created → planning → running → completed
                    ├→ waiting_approval → running（审批后恢复）
                    ├→ failed → running（显式 resume）
                    ├→ timed_out → running（显式 resume）
                    └→ cancelled
```

同一 `run_id` 绑定 `user_id`；查询、取消、恢复都校验所有者。每个节点完成即落 `agent_run_steps`，每次计划/节点/审批状态变化落 `agent_run_events`。恢复时只重放未完成节点，已成功副作用节点跳过。

### 可信回答链

1. 多轮历史做指代消解，保留原查询并扩展关键词变体。
2. 多查询召回合并候选池（`4 * top_k`），按分块去重。
3. 本地精排使用 `0.7 * 检索分 + 0.3 * 词项覆盖`；LLM listwise 失败自动回退。
4. 生成提示只允许授权候选；回答中的 `[chunk:idx]` 必须全部落在候选集合，缺失或越界直接拒答。
5. 来源返回 `document_id / version_id / chunk_id / page / start`，可回溯到原文页码。

### 记忆治理链

写入前做精确去重、近似合并、冲突替代、提示注入隔离；每条记忆带 `confidence / source_trust / valid_until / last_confirmed / conflict_group`。召回过滤隔离、被替代、过期和超预算记录；后台按天衰减、TTL 淘汰、近似合并、数量上限淘汰，并通过 outbox 投影到 Milvus，死信可对账重放。

### 工具安全链

`ToolPolicy` 三张清单（allow / deny / approval）→ 参数类型与 enum/长度/数值/数组约束 → 用户归属隔离 → 审批单（token 绑定 user/tool/params_digest）→ 幂等键（同 key 只真实执行一次）→ 每用户每工具分钟级限流 → 连续失败熔断 → 并发信号量 → 脱敏审计与低基数指标。审计只存 16 位摘要，不落参数和结果原文。

## 3. 模块拆分与代码地图

| 主线 | 职责 | 主要代码 | 对外接口 |
| --- | --- | --- | --- |
| A Harness | 计划、调度、状态、恢复、超时 | `services/planner.py`、`services/graph_runtime.py`、`services/agent_service.py`、`crud/runs.py` | `/api/plan/preview`、`/api/runs*`、`/api/chat/cancel` |
| B 可信 RAG | 改写、召回、精排、引用、评估 | `services/rag_service.py`、`services/rag_stages.py`、`utils/file_parser.py`、`evaluation/rag.py` | `/api/upload`、`/api/rag/query`（既有）、聊天 `use_rag` |
| C 记忆治理 | 冲突、置信度、衰减、投影对账 | `services/memory_service.py`、`services/projection_service.py`、`crud/store.py` | `/api/memory*`、`/api/projection/*` |
| D 工具与观测 | 策略、审批、幂等、审计、限流、指标 | `services/tool_service.py`、`services/tool_audit.py`、`core/metrics.py`、`core/tracing.py` | `/api/tools*`、`/metrics`、`/readyz` |
| 装配 | 配置、依赖注入、环境划分 | `core/settings.py`、`core/container.py`、`main.py` | 启动入口 |

## 4. 排期（14 周，约每周 14 小时，匹配 3 个多月 / 日均 2 小时）

| 周次 | 目标 | 交付物 | 状态 |
| --- | --- | --- | --- |
| 1–2 | 环境、配置分层、现状基线 | `.venv`、配置校验、README、基线测试 | 已完成 |
| 3–5 | A：计划与运行生命周期 | Planner、运行仓储、steps/events、resume、超时 | 已完成（Postgres 容器连通） |
| 6–8 | B：引用链与检索质量 | 改写、精排、引用校验、页码来源、RAG 评估 | 已完成（真实索引评测待做） |
| 9–10 | C：记忆治理与投影 | 冲突/置信度/衰减、consolidate、对账接口 | 已完成（Milvus/Neo4j 容器连通；投影待 embedding key） |
| 11–12 | D：工具安全与可观测 | 审批、幂等、审计、熔断、限流、指标、readiness | 已完成（多实例限流待做） |
| 13 | 全量回归与 HTTP 联调 | 105 项测试、启动冒烟、报告任务 5 节点验证 | 已完成 |
| 14 | 部署演练与材料 | Docker Compose、真实模型复测、简历量化 | 部分完成：容器联调已实测；真实模型待密钥 |

## 5. 工程质量门禁

- 配置：YAML + 环境变量展开；Pydantic 对端口、分块重叠、重试范围、阈值做强校验，非法配置启动即失败。
- 日志：JSON 访问日志带 `request_id`；`log_event` 绑定 `run_id/node_id/tool_name`；不打印正文与密钥。
- 指标：`agi_http_*`、`agi_rate_limited_total`、`agi_tool_*`、`agi_runs_total`、`agi_rag_*`、`agi_agent_steps_total`，标签低基数。
- 健康检查：`/healthz` 只报进程存活；`/readyz` 检查 Postgres、LLM 配置、投影 worker，异常返回 503。
- 错误兜底：审批、工具不可用、限流有专门异常类型；模型/精排/改写失败均回退本地策略。
- 测试：单元 + API 合同 + 故障注入（超时、审批、幂等、熔断、恢复、跨实例持久化）。
- 评估：固定数据集 + SHA256 + JSON/CSV；脚本可复现，不把目标值写成实测值。

## 6. 当前实测口径

- 全量测试：`105 passed`（Python 3.13，约 9 秒）。
- HTTP 冒烟：注册、同步聊天、计划预览、运行列表/步骤/事件、`/metrics`、`/readyz` 均通过；报告任务实测 5 个节点全部 `done`，12 条事件。
- RAG 评估：18 条合成样例，本地检索 `Recall@3=1.0 / MRR=1.0 / nDCG@3=1.0 / 引用支撑率=1.0 / 拒答率=1.0`。该数据集刻意简单，只证明脚本和指标链路可用，**不代表业务准确率**。
- Agent 评估：10 条确定性样例，`任务成功率=1.0 / 计划有效率=1.0 / 动作匹配率=1.0 / 平均步骤=4.8`。同样只证明评估链路，不是模型能力结论。
- 容器联调：Docker Desktop 4.101 + WSL2，7 个依赖容器 `healthy`、API `Up`；PostgreSQL 16 张表 + API 用户写入、Milvus 集合读写检索删除、ES 索引读写检索删除、Neo4j 节点读写删除均通过；`/api/status` 四库 `connected`。
- 未实测：真实 LLM 改写/精排/生成、Elasticsearch/Milvus 真实向量混合检索、PostgreSQL 并发恢复、Milvus 记忆投影真实写入、多实例限流。

## 7. 阻塞与风险

1. 未提供 `LLM_API_KEY / EMBEDDING_API_KEY / TAVILY_API_KEY`，真实模型指标无法产出；容器里的 `is_mock=true`。面试材料不得引用合成数据的 1.0。
2. 本机 Docker Hub 直连 `auth.docker.io` 会 EOF，依赖 `https://docker.1ms.run` 镜像加速；MinIO 官方镜像已下架，Milvus 对象存储改用 SeaweedFS。换网络/换机器时需要重新确认镜像可得性。
3. 单进程限流、进程内指标和内存审计只在单实例成立；多实例需要 Redis 限流与集中指标。
4. 文档写入层的幂等由“已完成步骤跳过”保证，尚未接入文档库自身幂等键；进程在写入后、落步骤前崩溃仍可能重复写入。
5. 报告生成在无模型时使用模板；有模型时才走真实生成，两者的质量不可比。
6. `/readyz` 目前只检查 PostgreSQL、LLM 配置和投影 worker，不覆盖 Milvus/ES/Neo4j；四库状态看 `/api/status`。

