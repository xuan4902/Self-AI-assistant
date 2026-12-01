# AGI-saber Python 后端迁移设计

> 状态（2026-12-01）：迁移已完成，旧 Go 源码、`go.mod`、`go.sum` 与 Go 配置已从仓库删除；本文保留为迁移设计记录。当前实现以 `docs/architecture/PYTHON_ARCHITECTURE.md` 和 `README.md` 为准。

日期：2026-11-30

## 目标和范围

将现有 Go 后端完整迁移到 Python，保留 Vue 3 前端、现有 HTTP 路径、请求和响应字段、SSE 事件、PostgreSQL 数据及外部服务配置。迁移按模块推进；只有兼容测试通过的模块才进入切换范围。最终 Python 进程独立承担全部后端功能，移除 Go 运行依赖。

## 现状与约束

- 当前后端约 141 个 Go 文件、约 2 万行，入口为 `cmd/server/main.go`。
- HTTP 包括认证、同步和 SSE 聊天、取消、上传、文档库、记忆治理、工具、Skill、快照、状态和健康检查。
- Agent 支持路由、ReAct、任务图并行/竞速/重试/replan、子 Agent、沙箱与 MCP 工具。
- RAG 使用 PostgreSQL 原文、Milvus 向量、Elasticsearch BM25、Neo4j 图检索，支持降级。
- 长期记忆以 PostgreSQL 为权威存储，outbox 投影到 Milvus 和 Neo4j，并有定期对账。
- 当前 `web/` 直接消费 `/api/*` 与 `route`、`memory`、`sandbox_ready`、`step`、`tool_call`、`rag_result`、`token`、`done` SSE 事件。
- 本地未安装 Go，迁移期间 Go 回归基线需在具有 Go 的 CI 或开发环境运行。

## 技术选择

- Python 3.12+；FastAPI + Pydantic v2 + Uvicorn 提供 HTTP、认证依赖和 SSE。
- `httpx` 访问兼容 OpenAI 的模型、Embedding、Tavily 与 HTTP MCP。
- `psycopg` 和连接池执行现有 SQL，保留表名、字段、事务和 bcrypt/JWT 行为；数据库变更使用显式迁移脚本。
- `pymilvus`、`elasticsearch`、`neo4j`、`aiokafka` 连接现有服务；Docker SDK 用于沙箱。
- `pytest`、FastAPI TestClient/HTTPX、真实 PostgreSQL 的集成测试验证行为；测试替身只用于外部模型与服务故障注入。
- 不引入通用 Agent 编排框架。任务图和记忆一致性规则逐项迁移，避免语义变化。

## Python 包边界

`python/agi_saber/` 中划分 `api`、`auth`、`chat`、`rag`、`memory`、`documents`、`skills`、`tools`、`sandbox`、`infrastructure` 和 `config`。API 层只做参数、身份与传输转换；应用模块编排用例；领域逻辑处理检索融合、记忆规则和任务图；基础设施封装数据库、模型和外部服务。依赖从 API 指向应用，再指向抽象接口，外部连接在启动装配时注入。

## 数据与请求流程

FastAPI lifespan 加载 YAML 和环境变量、验证 JWT 密钥、按服务独立连接并记录可用状态。认证与业务接口保持现有路径和 JSON 结构。聊天请求按现有路由进入普通聊天、RAG 或 ReAct；流式响应沿用现有 SSE 事件名与字段，断连和 `/api/chat/cancel` 取消执行。PostgreSQL 保持权威数据，记忆写入与 outbox 同事务提交，后台 worker 投影并定期对账。可选服务断连时保留当前降级语义。

## 分阶段交付

1. 记录 API/SSE/数据库契约，建立 Python 包、配置加载、健康和认证，并让现有 Vue 可连接。
2. 迁移文档库、上传解析、RAG 检索与融合，覆盖服务缺失时的降级。
3. 迁移短期/长期/偏好记忆、隔离和 superseded 规则、事务 outbox、投影及对账。
4. 迁移 LLM、路由、ReAct、任务图、子 Agent、工具/MCP/Skill、沙箱与取消。
5. 对齐全部接口及错误码，更新 Dockerfile、README 和部署命令；完成前端端到端、数据库升级与故障演练后切换入口。

## 验收标准

- Vue 前端无需修改 API 调用即可使用全部现有功能。
- 当前 Go HTTP 路径、响应与 SSE 事件在 Python 实现中保持兼容。
- 现有 PostgreSQL 数据可直接读取，用户密码和 JWT 验证行为兼容。
- 所有现有 Go 测试对应行为有 Python 测试；关键跨库一致性与故障降级有集成测试。
- Python 服务可独立启动、优雅退出、运行投影 worker；生产部署不需要 Go 二进制。
