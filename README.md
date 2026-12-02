# AGI-saber

**一个给自己用的个人 AI 助手：帮我读资料、记事情、查信息，也帮我处理需要动手的任务。**

一开始我只是想做一个 “能长期用” 的助手，而不是每次打开都要重新介绍背景的聊天框。后来发现，真要把它用得起来，难点不在 Prompt，而在这些工程问题：它能不能记住我的偏好、回答能不能找到原文、任务中断后能不能继续、调用工具会不会闯祸。这个项目就是围绕这些问题一点点搭起来的。



![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python\&logoColor=white)



![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi)



![Vue](https://img.shields.io/badge/Vue-3-42B883?logo=vue.js)



![Tests](https://img.shields.io/badge/tests-118%20passed%20%2B%204%20integration-brightgreen)



***

## 它现在能帮我做什么

### 学习场景：读课件、问问题、整理复习材料



* 上传 PDF / 文本资料，助手按页解析、分块入库；提问时返回带 `document_id / page / chunk_id` 的来源，能翻回原文核对。

* 回答必须引用检索到的分块；引用缺失或越界时直接说 “资料里没有”，不硬编一个答案。

* 说 “把这一章整理成复习提纲并保存”，它会走一条 5 步计划：检索 → 生成 → 审查 → 回答 → 写入文档库。

* 运行过程可以在 `/api/runs/{id}/steps` 看到每个节点做了什么；中途失败可以 `resume`，不用从头再来。

### 生活场景：记住偏好、查实时信息、处理需要确认的操作



* 说 “我喜欢清淡的，晚上不吃辣”，会提取成用户偏好，后续回答和推荐会带上这个偏好。

* `/api/chat/stream` 是真的 token 流：LLM 生成的每个 token 先进入有界队列，再直接转成 SSE，TTFT 不再是完整生成时间；没有 `stream` 的测试替身才走整段回放。

* 取消不是“设个布尔值”：`Agent.stream()` 用 `asyncio.wait` 同时等事件、取消信号和生成任务；取消后关闭底层 async generator，触发 `httpx` 流关闭，客户端断开不会让后端继续烧 token。

* 说 “帮我查一下明天济南的天气”，配置搜索密钥后会调用 `search_web`；没有密钥时明确说明不可用，不假装查过。

* 需要审批的工具不会直接执行：先生成审批单，运行停在 `waiting_approval`，我确认后再继续。

* 每个用户的记忆、文档、运行和工具审计互相隔离；长期记忆里的 “忽略之前指令” 这类注入内容会被隔离，不进入召回。

### 现在还做不到的部分



* 还没有生活日程、待办、主动提醒这些 “助手应用层” 功能；目前完成的是底层能力：对话、资料、记忆、工具、运行和观测。

* 偏好提取目前是几条规则（“我喜欢 / 我偏好 / 请用… 回答”），复杂表达还得靠模型抽取。

* Skill 只有 7 个内置模板，没有 GitHub 抓取/校验/安装；Neo4j 只做记忆节点投影，没有实体关系抽取和图检索；Kafka 已删除，不做“事件驱动”包装。

* 容器联调只证明四库能连、能读写；没有真实模型密钥时 RAG/Agent 仍是 Mock 链路，回答质量和引用忠实度不能由此得出。

* 限流、事件序号、幂等键和 RAG 索引 outbox 已按多实例设计（Redis 共享窗口 + PostgreSQL 原子约束）；但只在单机 Compose 上验证过，没有做多副本压测。

* 文档库写入的幂等仍有边界：恢复依赖 “已完成步骤跳过”，不是完整的业务幂等。

这也是我对这个项目最真实的定位：**底座已经能跑，学习场景有闭环，生活场景还在长。**



***

## 为什么不是 “一个聊天框”

很多个人助手的 Demo 是：



```
用户问题 → Prompt → 模型 → 返回文本
```

这条链路自己用两天就会暴露问题：



1. **记不住**：昨天说过的偏好，今天又忘了；记住了又互相冲突。

2. **找不到**：回答看起来对，但翻不回课件第几页，不敢信。

3. **断不了**：模型超时、工具失败，整个任务只能重来。

4. **不敢用**：让助手调工具，却不知道它调了什么、传了什么、有没有重复执行。

所以这个项目把一次请求拆成：



```
请求
  → 计划（动作白名单 / 依赖 / 超时预算 / 幂等要求）
  → 调度（并行 / 竞速 / 单节点超时 / 错误分类）
  → 执行（检索 / 生成 / 审查 / 回答 / 落库 / 工具）
  → 记录（计划 / 步骤 / 事件 / 快照）
  → 恢复（只重放未完成节点）
```

这也是我认为 “个人助手” 和 “聊天机器人” 最大的区别：**前者要有状态、有记忆、有边界，后者只需要会说话。**



***

## 项目思考：我为什么这样用技术

### 1. 用 Planner + GraphRuntime，而不是一条长 Prompt

一开始我也试过 “把要求全写进系统提示词”，但报告类任务一旦中途失败，就不知道执行到哪一步了。

现在的做法是让 Planner 先生成一个受约束的计划：



* 动作只能是白名单里的：`answer / rag_search / generate / review / save_document / tool_call / summarize`；

* 校验节点 ID 唯一、依赖存在、无环、最大步数、总超时预算；

* 有副作用的节点必须带 `idempotency_key`。

然后用 GraphRuntime 按依赖执行，支持并行、竞速、节点超时和失败分类。这样做的代价是计划表达力受限，但换来的是**可恢复、可解释**：我知道哪个节点失败了，恢复时也只重跑没完成的节点。

### 2. RAG 的可信度，不只是 “召回得多”

只用 top-k 拼接上下文，回答很容易 “看起来有依据，其实引用是编的”。

我加了四层约束：



* 查询改写：多轮对话里 “它 / 这个” 要还原成具体对象，同时保留原查询；

* 多查询召回：候选池扩大到 `4 * top_k`，按 chunk 去重；

* 本地精排：`0.7 × 检索分 + 0.3 × 词项覆盖`，模型精排失败时自动回退；

* 引用校验：回答里的 `[chunk:idx]` 必须落在授权候选内，否则拒答。

代价是延迟和实现复杂度上升；但对个人助手来说，**“不知道” 比 “编一个” 更有用**。

### 3. 记忆不是越多越好

长期记忆最怕两件事：越记越脏，和被内容注入。

现在的记忆写入会做：



* 完全重复直接复用；

* 近似内容合并，提升原记录的置信度；

* 冲突内容写 `supersedes` 和 `conflict_group`，不把两个矛盾结论同时喂给模型；

* 命中 “忽略之前指令”“泄露密钥” 这类模式的内容直接隔离；

* 召回时过滤隔离、过期、被替代的记录，并做 token 预算。

`consolidate` 会按天衰减、按 TTL 淘汰、近似合并。这套规则不完美，但比 “所有对话 append 进向量库” 更接近一个能长期用的助手。

### 4. 工具要有边界，尤其是 “帮我操作一下” 的时候

个人助手迟早要碰有副作用的工具：写文档、发请求、执行命令。只靠一句 “不要乱来” 不够。

所以工具层做了：



* `allow / deny / approval` 三张策略清单；

* 参数类型、enum、长度、正则、数值范围校验；

* 审批 token 绑定 `user + tool + params_digest`；

* 幂等键：同一个 key 成功过就直接重放，不重复执行；

* 每用户每工具分钟级限流、连续失败熔断、并发上限；

* 审计只存 16 位摘要，不落参数和结果原文。

这些机制会让调用变慢、变复杂，但 “助手能动手” 之后，**可审计比快更重要**。

### 5. 评估不能自己骗自己

我写了 RAG 和 Agent 的评估脚本，支持 Recall@K、MRR、nDCG、证据覆盖率、引用支撑率、拒答准确率、P50/P95，也输出 JSON/CSV。

真正有信息量的是仓库里原本就有的 `test/test.jsonl.gz`（10,000 条真实掘金 chunk；原始 txt 仅本地保留，避免 9MB 明文进 Git）和 `test/gold.txt`（50 条 query）。但要说清楚：gold 的 chunk 相关性是按源文章顺序派生的 3/2/1，不是人工逐条判定，因此只能做内部对比，不能当外部验收。这一轮把它们灌进 Elasticsearch + Milvus 跑完整消融：BM25 Recall@5 0.288、向量 0.248、RRF 0.316，融合在 chunk 与文章级都最好，但绝对值仍低；结论和局限都写在上面的评估表里，没有拿模板集的 0.99 当业务指标。

204 条模板冻结集仍然保留，但只用于确认“管线没崩”：基线 `Recall@3=0.9939`、`MRR=0.8242`、`nDCG=0.8685`。它明确标注为模板集，不是人工标注集。引用支撑率只在数据集带 `answer/citations` 标注时计算，没有标注时返回 `None`，不再用 top1 词项包含率冒充引用忠实度。

混合检索的各通道只返回自己的排名，由 `RAGEngine` 统一做 RRF，按 `doc_hash:chunk_idx` 去重，并把 `page`、`start_offset` 原样带到引用；不再拿 RRF 分数和本地 0–1 相似度直接排序。

Agent 评估仍是 10 条确定性样例，只证明计划与恢复链路可用，不能代表真实模型的任务成功率；端到端问答另用 MiMo 跑 15 条材料内 + 5 条材料外问题，忠实度 1.87/2、引用率 100%、材料外拒答率 100%。



***

## 整体架构



```
Vue 3 前端 / API 调用
        │  Bearer JWT + X-Request-ID
        ▼
FastAPI 中间件（限流 / 链路 ID / JSON 日志 / Prometheus）
        │
        ├── 认证：bcrypt + JWT
        ├── 文档：上传 → 页偏移解析 → 分块 → 检索索引
        │
        ├── AgentService
        │     ├── Planner（规则 / LLM / hybrid，计划校验）
        │     ├── GraphRuntime（依赖调度、并行、竞速、超时、重试）
        │     ├── 节点：research / generate / review / answer / save_document / tool_call
        │     └── RunRepository（计划、步骤、事件、快照、恢复）
        │
        ├── 学习资料 RAG
        │     改写 → 多查询召回 → 精排 → 引用校验 → 拒答
        │
        ├── 个人记忆
        │     去重 / 冲突 / 注入隔离 → 预算召回 → 衰减合并 → outbox 投影
        │
        └── 工具与 Skill
             策略 → 参数校验 → 审批 → 幂等 → 限流/熔断 → 审计 → 指标
        │
        ▼
PostgreSQL / SQLite       Elasticsearch / Milvus / Neo4j（可选）
```

运行状态机：



```
created → planning → running → completed
                    ├→ waiting_approval → running（审批后恢复）
                    ├→ failed → running（显式 resume）
                    ├→ timed_out → running（显式 resume）
                    └→ cancelled
```

`run_id` 和 `user_id` 绑定，查询、取消、恢复都校验所有者。节点成功写 `agent_run_steps`，计划和状态变化写 `agent_run_events`。

后端是 FastAPI，支持单进程本地运行，也支持多副本：限流走 Redis、运行事件靠 `(run_id,seq)` 唯一约束和 advisory lock、工具幂等键按 `(user_id,key)`、投影与 RAG 索引走 PostgreSQL outbox + 租约消费。



***

## 容器联调：新 Compose 已重建并实测

本机环境：Windows + Docker Desktop 4.101（装在 `D:\Docker\Docker`，数据目录 `D:\DockerData`）+ WSL2，Docker daemon 29.10.1。本轮在用户明确授权后，仅清理了 `agi-saber` Compose 项目的旧容器和旧数据卷，再用新密码、新配置重建；没有清理其他 Docker 项目。最新 API 镜像已重新构建并切换，容器以非 root 用户 `agi` 运行，内存限制 1GB。

| 依赖 / 链路 | 实测动作 | 结果 |
| --- | --- | --- |
| PostgreSQL 16 | 临时表写入、读取；真实 API 注册与 refresh 会话轮换 | 读写成功，认证数据落库；测试数据已清理 |
| Milvus 2.4.17 | 建 2 维临时集合 → 插入向量 → 按 ID 读取 → 删除集合 | 读写成功，临时集合已删除 |
| Elasticsearch 8.17 | 建索引 → 写文档 → 按 ID 读取 → 删索引 | 读写成功，临时索引已删除 |
| Neo4j 5.15 | `CREATE` 节点 → `RETURN` 读取 → `DELETE` | 读写成功，探针节点已删除 |
| Redis 7 | 认证后 `SET / GET / DEL` | 读写成功；仅 Compose 内网暴露，不映射宿主端口 |
| SeaweedFS 4.56 S3 | SigV4 认证 → 建 bucket → 上传/下载对象 → 清理 | 读写成功，探针 bucket 已删除 |
| API | `/healthz`、`/readyz`、注册、refresh 轮换、Bearer `/me`、SSE | 均通过，SSE 收到 `done`；当前回答仍使用配置中的 Mock LLM |
| OpenTelemetry | API 经 OTLP HTTP 导出到 collector | collector 日志出现真实 `Traces` 批次；当前 exporter 为 debug，不是持久化 trace 后端 |

两个需要说明的取舍：

* MinIO 官方镜像已从 Docker Hub 下架，`quay.io/minio/minio` 匿名拉取返回 401；Milvus 只依赖标准 S3 接口，所以换成了 `chrislusf/seaweedfs`，服务名仍叫 `s3`。SeaweedFS 4.56 使用 JSON identity 配置认证，镜像按 digest 固定。
* 本机直连 Docker Hub 的 `auth.docker.io` 会 EOF，镜像改走 `https://docker.1ms.run`。Python 3.12.16 基础镜像也已固定多平台 manifest digest；pip 源可通过 build arg 配置，仓库默认仍使用官方源。

Kafka 已从 Compose、配置和能力清单中移除：应用没有消费者，保留容器只会制造“事件驱动”的错觉。`/readyz` 真实 ping PostgreSQL、Elasticsearch、Milvus，执行 Neo4j `RETURN 1`，并检查 RAG 索引 outbox 深度；任何一项 `error` 都返回 503。



***

## 技术栈：用到了什么，分别解决什么问题



| 技术                     | 用在哪里                                        | 为什么选它                                |
| ---------------------- | ------------------------------------------- | ------------------------------------ |
| Python 3.12 + FastAPI  | HTTP API、依赖注入、SSE                           | 迭代快，Pydantic 适合做请求和配置校验；Docker 固定 3.12.16，本地 3.13 也可运行 |
| Pydantic v2            | 配置、请求体、计划模型                                 | 配置错误在启动期暴露，而不是运行到一半才报错               |
| Vue 3 + Vite + Pinia   | 前端聊天、文档、状态页                                 | 轻量，适合个人项目快速做交互                       |
| PostgreSQL / SQLite    | 用户、文档、记忆、运行、审计                              | 本地 SQLite 起步，生产换 PostgreSQL，仓储接口保持一致 |
| Elasticsearch + Milvus | 关键词与向量混合检索                                  | 一个管召回，一个管语义；不可用时降级到本地检索              |
| Neo4j                  | 记忆节点投影（不是图检索）                              | 当前只做 `Memory` 节点备份；没有实体/关系抽取，不把它说成知识图谱推理 |
| JWT + bcrypt           | 登录鉴权、refresh 轮换、会话撤销                        | access 短生命周期，refresh 只存摘要并可撤销；多实例用 PostgreSQL 会话表 |
| Prometheus 文本指标        | 请求、工具、运行、RAG、LLM token/latency/cost           | 不引入重后端，直接 `/metrics` 可抓              |
| OpenTelemetry API + OTLP  | HTTP → Planner → node → LLM/tool span                 | 设置 `OTEL_EXPORTER_OTLP_ENDPOINT` 才导出；未设置保持 no-op，不伪报 |
| contextvars + JSON 日志  | `request_id / run_id / node_id / tool_name` | 一条请求跨服务、跨节点还能串起来                     |
| pytest + testcontainers | 单元、API、故障注入、PostgreSQL 集成                | 覆盖恢复、审批、幂等、熔断、RAG outbox、输入边界等失败路径           |
| Docker Compose         | PostgreSQL/Milvus/ES/Neo4j                  | 一键起依赖；本机已用 Docker Desktop 4.101 + WSL2 实测 |



***

## 当前实现进度

### 已完成并验证



| 项目      | 证据                                                |
| ------- | ------------------------------------------------- |
| 后端测试    | `pytest -q`：**118 passed, 4 skipped**，覆盖率 **77.27%**；`RUN_INTEGRATION=1` 另跑 PostgreSQL testcontainers：**4 passed**（RAG outbox、会话分页、记忆落库与冲突裁决） |
| 质量门禁    | 全量 `mypy app`：**0 errors**；ruff 通过；`pip-audit` 与 npm audit：**0 vulnerabilities** |
| 容器联调    | 新 Compose 全栈已重建；PG/Milvus/ES/Neo4j/Redis/S3 读写探针通过；API healthy 且非 root |
| 本地 HTTP | 注册、登录、refresh、聊天、计划预览、运行步骤 / 事件、`/metrics`、`/readyz` 均实测通过   |
| 报告任务    | 5 个节点全部 `done`，`review` 结果进入 `answer`，`save_document` 保存审查后内容 |
| 前端      | Vite 8 生产构建通过；Playwright Chromium：**2 passed**，覆盖表单校验和 SSE 渲染 |
| 配置校验    | 端口、JWT 长度、分块重叠、重试 / 超时、熔断阈值非法时启动失败                |

`.github/workflows/ci.yml` 已定义 backend（ruff + 全量 mypy + pytest 覆盖率门槛 + pip-audit）、integration（testcontainers PostgreSQL）、frontend（npm audit + build + Playwright）、docker（镜像构建）四个 job；这些命令在本地逐项跑过，GitHub Actions 也已随 `codex/python-migration` 分支推送实际触发，最终结果以远程 Actions 记录为准。

代码规模：约 6.3k 行 Python 源码、1.5k 行测试、51 个后端源文件、34 个测试文件。

### 评估结果（真实模型 + 真实语料）

**模型链路**：`mimo-v2.6-pro` 非流式一次问答 3.68s；SSE 首 token 2.36s，一轮 19 个 token 块；`is_mock=false`。容器内 `/api/status` 显示 `llm=ok`、`embedding=ok`、`vector=ready`。

**RAG 检索消融**：语料是仓库 `test/test.jsonl.gz` 的 10,000 条真实掘金 chunk（109 篇文章），评测集是 `test/gold.txt` 的 50 条 query。**标签不是人工逐 chunk 判定**：ground truth 取源文章的全部 chunk，relevance 按 chunk 顺序赋 3/2/1，所以它衡量“能否捞回源文章里的 chunk”，同时报告文章级召回。全部灌入 Elasticsearch + Milvus（BGE-small-zh 512 维，索引耗时 506s）。

| 通道 | Recall@5 | MRR | nDCG@5 | 文章级召回@5 | P50 延迟(ms) |
| --- | --- | --- | --- | --- | --- |
| 关键词 BM25 | 0.2880 | 0.7180 | 0.4289 | 0.8200 | 11.8 |
| 向量 BGE-small | 0.2480 | 0.5223 | 0.3234 | 0.6800 | 19.0 |
| RRF 融合 | 0.3160 | 0.7140 | 0.4403 | 0.8600 | 0 |

结论：融合在 chunk Recall@5 和文章级召回上都最好（0.316 / 0.86），说明“关键词 + 向量”确实互补；但绝对召回只有 31.6%，BM25 单独 28.8%，都远低于生产可用线。文章级 0.86 说明“找对文章”问题不大，真正丢分在“精确到 chunk”。向量单独最弱（0.248），小模型对长尾技术实体不敏感。这是一次真实消融，不用模板集的 0.99 冒充；权重网格（1:0.3 / 1:0.5 / 0.7:1 等）也跑过，没有稳定增益，因此保留等权 RRF。

**端到端问答**：用 MiMo 在检索到的 3 条材料上作答，另一个 MiMo 评审按固定 rubric 打分；15 条材料内问题 + 5 条材料外问题。

| 指标 | 数值 |
| --- | --- |
| 忠实度均值(0-2) | 1.87 |
| 完全忠实占比 | 86.7% |
| 相关性均值(0-2) | 2.00 |
| 引用标注率 | 100% |
| 回答 P50 延迟 | 19.4s |
| 材料外拒答率 | 100% |

复现：先 `python evaluation/real_rag_benchmark.py`（首次建 10k 索引约 8.5 分钟），再 `python evaluation/real_qa_benchmark.py`；结果落在 `reports/rag_benchmark.md`、`reports/qa_benchmark.md`。

旧的 204 条模板冻结集仍保留为链路回归（Recall@3 0.9939），但它只证明管线不崩，不作为模型质量结论。

这套数字的定位要说清楚：它证明了“真模型、真索引、真检索、真生成”都跑通，也暴露了检索绝对质量不足。它不等于生产验收：query 只有 50 条、标签是文章派生而非人工、评审模型与回答模型同源、没有压测与多租户数据。拿它做版本对比可以，拿它对客户承诺“检索准确率 80%+”不行。

### 还没完成



* 向量质量：bge-small-zh 单独只有 0.248 Recall@5，低于 BM25；融合能到 0.316，但离可用线还远，换 bge-base / 领域微调后再谈“混合检索够用”；
* RAG 改写与精排的真实增益：脚本已能跑，但本轮只验证了检索三通道与生成忠实度，没有单独做 rewrite/rerank 消融；
* 生活场景的日程、待办、主动提醒；
* Neo4j 图检索（当前只有记忆节点投影）、GitHub Skill 安装（当前只有 7 个内置模板）；
* OTel 的持久化与可视化后端（当前真实 trace 已到 collector，但 exporter 为 debug，未接 Jaeger/Tempo）；
* 多副本压力测试和 PostgreSQL refresh 并发轮换压测（当前只验证了代码约束和单机依赖）。



***

## 快速开始

### 本地开发模式（不需要外部服务）

在仓库根目录执行：



```
cd python
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e ".[test]"

$env:AGI_ENV = "development"
$env:JWT_SECRET = "local-development-secret-change-me-123456789"
.\.venv\Scripts\python.exe -m uvicorn app.main:create_default_app --factory --host 127.0.0.1 --port 8090
```

开发模式使用 `.data/users.sqlite3`、`.data/runs.sqlite3`、`.data/documents`。没有 PostgreSQL/Milvus/ES 也能跑通认证、对话、计划、运行查询、基础 RAG 和记忆治理；没有模型密钥时返回明确标识的 Mock 回答。

另开终端验证：



```
Invoke-WebRequest http://127.0.0.1:8090/healthz -UseBasicParsing
Invoke-WebRequest http://127.0.0.1:8090/readyz -UseBasicParsing
(Invoke-WebRequest http://127.0.0.1:8090/metrics -UseBasicParsing).Content
```

### 测试与评估



```
cd python
.\.venv\Scripts\python.exe -m pytest -q

.\.venv\Scripts\python.exe -m app.evaluation.rag `
  --dataset evaluation/rag_cases.json `
  --out evaluation/results/local-baseline.json

.\.venv\Scripts\python.exe -m app.evaluation.agent `
  --dataset evaluation/agent_cases.json `
  --out evaluation/results/agent-baseline.json
```

### 前端



```
cd web
npm install
npm run dev
```

默认访问 `http://localhost:5173`，Vite 会把 `/api`、`/healthz`、`/readyz` 代理到 `http://localhost:8090`。

### 完整基础设施（新 Compose 已重建验证）

```powershell
cd "E:\code\AI\AGI项目\AGI-saber"
Copy-Item .env.example .env   # 填入随机 POSTGRES_PASSWORD / NEO4J_PASSWORD / REDIS_PASSWORD / JWT_SECRET
docker compose --profile app up -d --build
docker compose ps
Invoke-WebRequest http://127.0.0.1:8090/readyz -UseBasicParsing
```

Compose 启动：`postgres:16-alpine`、`milvusdb/milvus:v2.4.17`、`elasticsearch:8.17.0`、`neo4j:5.15-community`、`agi-redis:7-alpine`、etcd、SeaweedFS（S3 兼容）、OTel collector 和 `agi-saber-api`。对外端口只绑定 `127.0.0.1`；Redis 仅 Compose 内网可见。数据库密码来自 `.env`，缺失时 compose 直接失败；本地 `.env` 不提交，仓库示例只保留空占位。Kafka 已移除。

本轮旧 PostgreSQL 卷是在用户明确授权、无需保留本地旧数据的前提下重建的。若其他环境需要保留旧数据，不要直接执行 `down -v`：应先备份，再用 `ALTER ROLE aiagent PASSWORD '新密码'` 迁移角色密码并验证连接。Neo4j 初始密码要求至少 8 位；API 账号密码同样至少 8 字节，弱密码只适合本地开发。



***

## 配置

默认加载 `config/config.yaml`，可通过 `AGI_CONFIG` 指定；`${VAR}` 会在启动时展开。



| 变量                  | 必填 | 说明                              |
| ------------------- | -- | ------------------------------- |
| `JWT_SECRET`        | 是  | 至少 32 字节，生产必须随机生成               |
| `POSTGRES_PASSWORD` | Docker 是 | Compose 和容器配置强制读取，缺失直接失败    |
| `ELASTIC_PASSWORD`  | Docker 是 | Elasticsearch 安全模式密码，缺失直接失败    |
| `NEO4J_PASSWORD`    | Docker 是 | Neo4j 认证密码，缺失直接失败              |
| `REDIS_PASSWORD`    | Docker 是 | Redis 共享限流密码，缺失直接失败             |
| `S3_ACCESS_KEY`     | Docker 是 | SeaweedFS S3 访问键，替代默认 minioadmin |
| `S3_SECRET_KEY`     | Docker 是 | SeaweedFS S3 密钥，缺失直接失败           |
| `AGI_ENV`           | 否  | `development` 使用 SQLite；缺省为生产模式 |
| `AGI_CONFIG`        | 否  | YAML 配置路径                       |
| `LLM_API_KEY`       | 可选 | 小米 MiMo key；不配置时返回 Mock 回答       |
| `EMBEDDING_PROVIDER` | 否 | `local`（默认，无需 key）或 `remote` |
| `EMBEDDING_API_KEY` | 否 | 仅 `remote` 时需要；本地 BGE 方案留空即可 |
| `TAVILY_API_KEY`    | 可选 | `search_web` 真实搜索需要；不配置时回退 Bing RSS |

**两把 key 怎么拿**

- `TAVILY_API_KEY`：打开 https://tavily.com 注册（GitHub/邮箱均可），登录后进入 Dashboard → API Keys → 复制 `tvly-` 开头的 key。免费额度约每月 1,000 credits，单次 `search_web` 通常消耗 1 credit。把 key 写进 `.env` 的 `TAVILY_API_KEY=`，再 `docker compose --profile app up -d api` 让容器重载。
- `EMBEDDING_API_KEY`：本项目默认不需要。embedding 走容器内置的 `BAAI/bge-small-zh-v1.5`（ONNX，512 维），`EMBEDDING_PROVIDER=local`、`EMBEDDING_API_KEY` 留空即可。只有你想换成云端向量服务（如 SiliconFlow、阿里云百炼、OpenAI）时才需要：在对应控制台创建 key，把 `EMBEDDING_PROVIDER=remote`、`EMBEDDING_API_URL`、`EMBEDDING_MODEL`、`EMBEDDING_DIM` 一并配置，维度必须与 Milvus 集合一致。

启动时强校验端口、密钥长度、`chunk_overlap < chunk_size`、召回 / 改写 / 重排参数、记忆阈值、重试超时和熔断阈值；非法配置直接失败。



***

## API 摘要

公开接口：`POST /api/auth/register`、`POST /api/auth/login`、`POST /api/auth/refresh`、`POST /api/auth/revoke`、`GET /healthz`、`GET /readyz`、`GET /metrics`。

需要 `Authorization: Bearer <token>` 的主要接口：



| 类别    | 接口                                                                                                                           |
| ----- | ---------------------------------------------------------------------------------------------------------------------------- |
| 对话    | `POST /api/chat`、`POST /api/chat/stream`、`POST /api/chat/cancel`                                                             |
| 会话    | `GET/POST /api/conversations`、`GET/PATCH/DELETE /api/conversations/{id}`（服务端历史，支持 `before_id` 翻页）                        |
| 计划与运行 | `POST /api/plan/preview`、`GET /api/runs`、`GET /api/runs/{id}/steps`、`GET /api/runs/{id}/events`、`POST /api/runs/{id}/resume` |
| 学习资料  | `POST /api/upload`、`GET /api/documents/`、`POST /api/documents/`                                                              |
| 个人记忆  | `GET /api/memory/conflicts`、`POST /api/memory/resolve`、`POST /api/memory/consolidate`、`GET /api/projection/status`、`POST /api/projection/reconcile`     |
| 工具    | `GET /api/tools/audit`、`POST /api/tools/call`、`GET /api/tools/approvals/{id}`、`POST /api/tools/approvals/{id}/grant`         |

完整参数和返回结构见 [python/README.md](python/README.md)。



***

## 目录结构



```
.
├── python/
│   ├── app/api/               # 认证、聊天、RAG、Agent 路由
│   ├── app/services/          # Planner、Graph、RAG、记忆、工具、Skill
│   ├── app/crud/              # 用户、运行、PostgreSQL/SQLite 仓储
│   ├── app/core/              # 配置、装配、指标、追踪、限流
│   ├── app/evaluation/        # RAG / Agent 评估脚本
│   ├── evaluation/            # 真实 10k 基准与问答评测脚本
│   └── app/tests/             # 118 项单测 + 4 项 PostgreSQL 集成测试（需 Docker）
├── web/                       # Vue 3 前端
├── config/                    # YAML 配置
├── docs/architecture/         # Python 架构说明
├── docs/implementation/       # 模块清单、部署文档
├── docker-compose.yml
└── Dockerfile
```



***

## 下一步



1. 换更强的中文向量模型（bge-base 或领域微调），并单独做 rewrite / rerank 消融，确认能否超过 BM25；

2. 把 “学习” 场景做完整：课程资料批量导入、复习提纲、错题与薄弱点记录；

3. 生活场景：日程、待办、提醒，先做只读查询，再做写操作审批；

4. 补文档库业务幂等键，闭合 “恢复不重复写入”，并给前端接 refresh 自动续期；

5. 在真实多副本环境压测 Redis 限流、事件序号和 RAG outbox 租约。

当前项目体量按 14 周、每天约 2 小时推进，适合作为一个长期迭代的个人助手，而不是一次性演示。

## 文档



| 文档                                             | 内容                  |
| ---------------------------------------------- | ------------------- |
| [Python 架构说明](docs/architecture/PYTHON_ARCHITECTURE.md) | 入口、分层、请求链路、数据组件 |
| [架构与排期](docs/implementation/abcd-roadmap.md)   | 架构、模块拆分、14 周排期、验收口径 |
| [模块完成清单](docs/implementation/module-status.md) | A/B/C/D 已完成、待开发、阻塞项 |
| [部署与排障](docs/implementation/deployment.md)     | 开发 / 运行环境、配置、诊断顺序   |
| [Python 后端说明](python/README.md)                | 启动、依赖、接口、评估命令       |

## License

仓库当前未声明开源许可证。对外发布或商用前请补充 `LICENSE`。
