## 新手排错 SOP

当用户遇到报错时，按此流程引导排查。

### 第一步：看现象
- 完整报错信息是什么？
- 什么操作触发的？
- 能复现吗？

### 第二步：定位置
- 报错指向哪个文件、哪一行？
- 是编译时还是运行时？
- 是本地报错还是线上报错？

### 第三步：查上下文
- 这个文件/函数是做什么的？
- 最近改过什么？
- 有没有相关的 git diff？

### 第四步：找根因
- 是语法错误？
- 是类型错误？
- 是依赖缺失？
- 是环境配置问题？
- 是业务逻辑问题？

### 第五步：验证假设
- 加日志/print 确认变量值
- 注释掉可疑代码看是否消失
- 查官方文档或搜索报错信息

### 第六步：修复并复盘
- 写出修复方案
- 评估影响范围
- 跑测试验证
- 总结"为什么错 + 怎么避免"

---

## Python/FastAPI 常见报错速查

| 报错关键词 | 可能原因 | 排查方向 |
|-----------|---------|---------|
| `ModuleNotFoundError` | 模块/包没装或路径不对 | 检查 `pip install`、检查当前工作目录、检查 `PYTHONPATH` |
| `ImportError` | 导入名写错或循环导入 | 检查导出名、把循环依赖拆到独立模块 |
| `SyntaxError` / `IndentationError` | 缩进或语法错误 | 看报错行号，统一 4 空格缩进 |
| `TypeError` | 参数类型/数量不对 | 检查函数签名、检查 `None` 与默认值 |
| `KeyError` | 字典 key 不存在 | 用 `.get()` 或先判断 key |
| `AttributeError` | 对象没有该属性 | 检查对象类型、检查是否初始化 |
| `pydantic.ValidationError` | 请求体/配置字段不合法 | 看 `loc` 和 `msg`，补默认值或校验规则 |
| `psycopg.OperationalError` | PostgreSQL 连不上 | 检查 host/port/用户/密码、容器是否 healthy |
| `Connection refused` | 目标服务未启动或端口错 | `docker compose ps`、检查端口映射 |
| `no such host` | 容器 DNS/服务名错 | 容器内用 compose 服务名，不用 localhost |
| `TimeoutError` / `httpx.ConnectError` | 下游超时或网络不通 | 检查超时配置、检查模型/搜索服务地址 |
| `RuntimeError: no running event loop` | 在同步上下文误用 async | 用 `await` 或 `asyncio.run()` 包住入口 |
| `Address already in use` | 8090 端口被占用 | 换端口或停掉旧进程 |
| `401/403` | JWT 缺失、过期或密钥不一致 | 检查 `Authorization`、`JWT_SECRET` 长度 |
| `422 Unprocessable Entity` | 请求字段不符合 schema | 对照 `/openapi.json` 检查字段名和类型 |

---

## Python 项目排错工具箱

| 工具/方法 | 用途 | 使用场景 |
|-----------|------|---------|
| `print()` / `logging` | 打印变量和调用链 | 在可疑位置加日志 |
| `pytest -q` | 跑全量测试 | 提交前回归 |
| `pytest -q -k 名称` | 只跑相关测试 | 定位单个失败用例 |
| `python -m compileall app` | 语法编译检查 | 快速发现语法错误 |
| `uvicorn ... --reload` | 本地热重载 | 开发时改代码立即生效 |
| `git diff` | 看改了什么 | 对比改动前后 |
| `git log --oneline -10` | 看最近提交 | 找到最近谁改了什么 |
| `rg "关键词"` / `git grep` | 全局搜索 | 找到函数/变量在哪里用了 |

---

## 环境问题排查

| 问题 | 排查步骤 |
|------|---------|
| 依赖拉不下来 | 1. 确认已激活 `.venv` → 2. 检查 pip 源/网络 → 3. 重装 `pip install -e ".[test,infra]"` |
| 服务启动失败 | 1. 看报错日志 → 2. 检查 `AGI_CONFIG` 路径 → 3. 检查 `JWT_SECRET` 和端口 |
| 本地跑不起来 | 1. 检查 Python 版本 → 2. 确认虚拟环境 → 3. 检查 `config/config.yaml` 地址 |
| 调用下游失败 | 1. 检查服务是否 healthy → 2. 检查 host 是否为容器服务名 → 3. 检查网络连通性 |

---
## 通用报错速查

| 报错关键词 | 可能原因 | 排查方向 |
|-----------|---------|---------|
| `undefined is not a function` | 调用了不存在的方法 | 检查拼写、检查导入 |
| `Cannot read property of null` | 访问了空对象的属性 | 检查数据是否正确加载 |
| `Module not found` | 依赖没装或路径错 | 检查 import 路径、运行 npm install |
| `CORS error` | 跨域被拦截 | 检查后端 CORS 配置 |
| `404 Not Found` | 接口地址错或服务没启动 | 检查 URL、检查服务状态 |
| `500 Internal Server Error` | 后端代码崩了 | 看后端日志 |
| `TypeError` | 类型不匹配 | 检查变量类型、检查接口返回 |
| `SyntaxError` | 语法写错了 | 检查括号、引号、逗号 |
