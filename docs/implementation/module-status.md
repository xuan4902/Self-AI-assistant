# A/B/C/D 完成清单

更新日期：2026-12-01。`已完成` 表示代码已落盘、对应本地测试或 HTTP 冒烟已验证；`容器联调` 表示在本机 Docker Compose 中真实连接并完成读写探针。

## A：Agent Harness 与请求级状态

**已完成**
- `Planner` 支持 `rule / llm / hybrid`；动作白名单、唯一节点 ID、依赖存在、无环、最大步数、总超时预算、副作用节点必须带幂等键。
- 报告计划固定为 `research → writer → review → answer`，可选 `save_document`；普通 RAG 为 `research → answer`；无 RAG 为单 `answer`。
- `GraphRuntime` 支持初始结果续跑、节点事件、单节点超时、错误分类、`race_group` 首个成功即取消其余、重试与重规划。
- 运行仓储三实现：内存、SQLite（跨进程持久化）、PostgreSQL；统一状态机与 `reopen`。
- 持久化计划、步骤、事件、快照；`GET /api/runs*` 查询；`resume` 只执行未完成节点，副作用节点不重复。
- 请求级 `run_id`、总超时 `harness.max_total_ms`、`timed_out` 状态；`abort_run` 不误杀 `waiting_approval`。
- `/api/plan/preview` 只生成并校验计划，不触发检索或工具。

**待开发**
- PostgreSQL 下运行仓储的并发恢复演练（已连通，未做并发压测）。
- 进程重启后的自动恢复（当前需显式 `resume`）。
- 流式响应中途取消真实模型请求；快照保留周期与清理策略。

**已验证**
- 容器 PostgreSQL 16.16：建 16 张表，API 注册用户写入 `users` 成功；`/readyz` 返回 200。

**验证**
- `test_planner.py` 4 项、`test_run_lifecycle.py` 3 项、`test_run_repository.py`、`test_agent_runs.py`、`test_api_extensions.py`。
- HTTP 冒烟：报告任务 5 节点全部 `done`，12 条事件；直接聊天返回 `completed`。

## B：可信 RAG

**已完成**
- 查询改写：规则指代消解 + 关键词变体，始终保留原查询；可选快模型，失败回退规则。
- 多查询召回候选池扩大，按 chunk 去重；本地精排 `0.7*检索分 + 0.3*词项覆盖`，LLM listwise 失败回退。
- 引用校验：只接受授权候选内的 `[chunk:idx]`，缺失/越界统一拒答。
- 页码级来源：解析记录页偏移，分块带绝对起点，响应 `source.page / start`。
- 评估脚本：Recall@K、MRR、nDCG@K、引用支撑率、无答案拒答率、P50/P95、逐题明细、JSON+CSV、数据集 SHA256、rewrite/rerank 消融。

**待开发**
- 扩大到人工标注的冻结测试集，覆盖多文档、同义改写、跨用户隔离和长文档页码。
- 真实 LLM/ES/Milvus 下的检索消融与答案忠实度（当前引用支撑率是“期望术语出现在 top1”的本地代理）。
- 摄取任务队列、失败重试与索引重建工具。

**阻塞**
- 无真实模型与 Embedding 密钥，无法产出可信业务指标；ES/Milvus 容器虽连通，但没有真实向量可测混合检索质量。

**验证**
- `test_rag_stages.py` 4 项、`test_rag_evidence.py`、`test_rag_documents.py`、`test_rag_evaluation.py`。
- `evaluation/rag_cases.json` 18 条；脚本已产出 `evaluation/results/local-baseline.json` 与 CSV。数值只代表合成基线。

## C：记忆治理

**已完成**
- 写入治理：完全重复直接复用；近似重复提升原记录置信度与确认时间；冲突写 `supersedes + conflict_group`。
- 提示注入检测命中即隔离（`confidence=0.1, reason=prompt_injection`），不进入召回。
- 召回过滤隔离、被替代、删除、过期；token 预算（中文按字、英文按词估算）与数量上限。
- `consolidate` 执行按天衰减、TTL/低重要性淘汰、近似合并、超上限淘汰，写软删除与投影事件。
- `conflicts()` / `projection_status()` / `reconcile()`；outbox 按 status/target 统计、死信查询与重新入队。
- PostgreSQL 记忆表增加治理列；`update_memory` 回写治理字段并按需写 outbox；Milvus 对失效记录执行 delete。

**待开发**
- PostgreSQL + Milvus 联合读写与投影延迟实测（缺 embedding key，当前 worker 只启用 Neo4j）。
- 冲突的人工裁决接口语义（当前只列出冲突组，自动保留高置信记录）。
- 更大规模注入样本与多用户污染回归集。

**已验证**
- 容器 PostgreSQL/Neo4j 连通；`/api/status` 显示 `neo4j=connected`，Neo4j 节点写入/读取/删除探针通过。
- Milvus 2.4.17 连通，独立探针完成集合创建、2 条向量写入、检索与删除；但应用侧记忆投影因无 embedding key 未产生真实向量。

**验证**
- `test_memory_conflicts.py` 4 项、`test_memory_governance.py`、`test_memory.py`、`test_projection.py`、`test_persistence_hooks.py`。
- HTTP 冒烟：`/api/memory/consolidate`、`/api/projection/status` 可访问。

## D：工具安全与可观测

**已完成**
- 工具元数据：owner、审批标记、并发上限、每分钟限流；按用户隔离可见工具。
- `ToolPolicy` 三清单；参数类型 + enum/min_length/max_length/pattern/minimum/maximum/max_items 校验。
- 审批：无 token 创建审批单并返回 202；token 必须 approved 且 user/tool/params_digest 匹配。
- 幂等：同 key 已成功直接重放，真实执行只一次；审计只存 16 位参数/结果摘要。
- 熔断（连续失败阈值 + 冷却）、每用户每工具分钟限流、工具信号量并发限制。
- 指标：HTTP 请求/耗时/限流、工具调用/耗时/限流/熔断、运行、RAG、Agent 步骤；`/metrics` Prometheus 文本。
- 链路：`request_id / run_id / user_id / node_id / tool_name` contextvars；JSON 访问日志；`X-Request-ID`。
- readiness 检查 Postgres、LLM 配置、投影 worker，异常 503；配置强校验覆盖端口、分块重叠、重试范围、阈值。

**待开发**
- 多实例共享限流与集中审计（当前进程内/单库）。
- DNS 重绑定强防护、远程工具真实联调与压测。
- 审批过期、撤销、批量审批；审计保留周期与脱敏导出。

**阻塞**
- 无真实远程工具、观测后端和多实例环境。

**验证**
- `test_tool_approval.py` 7 项、`test_tool_policy.py`、`test_tools_skills_agent.py`、`test_observability.py`、`test_rate_limit.py`、`test_config.py`。
- HTTP 冒烟：`/metrics` 输出 HTTP/工具/运行指标且每个指标仅一个 TYPE 声明；`/readyz` 返回 200 `ok`。

## 质量门禁

- 已完成：虚拟环境、依赖安装、全量 `105 passed`、HTTP 启动冒烟、RAG/Agent 评估脚本、配置校验、前端 `npm run build`、README/部署文档更新。
- 已完成：Docker Compose 全栈启动（7 个依赖容器 healthy、API Up），PostgreSQL / Milvus / Elasticsearch / Neo4j 真实连接与读写探针，`/api/status` 四库 `connected`。
- 待开发：真实模型复测、PostgreSQL 并发恢复演练、Milvus 记忆投影真实写入、Kafka 应用侧消费者。
- 阻塞：未提供真实模型与搜索密钥。

