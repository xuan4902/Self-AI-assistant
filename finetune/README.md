# 在你的 4060 Laptop（8GB）上把模型调成「你的语气」，并接进 AGI-saber

这份文档对应你这台机器的真实参数：RTX 4060 Laptop **8188 MiB** 显存、16GB 内存、Python 3.13（项目环境）+ miniconda、Git/Docker/WSL 已装、E 盘剩 132GB。所有命令都是 PowerShell，可直接复制。



***

## 0. 先认清三条硬约束，避免白干三天



1. **8GB 显存只能走 4bit QLoRA，模型最大 4B 级。** 7B 4bit 权重就 4.3GB，加上激活和 Windows 桌面占用（约 0.8\~1GB）必然 OOM。想上 7B 只有两条路：换 16GB 卡，或租云 GPU（A10/4090 按小时计费）。

2. **语气微调学的是「怎么说」，不是「知道什么」。** 它不会让模型学会你的业务知识，知识还得靠项目里的 RAG。你要的效果是：同样的内容，输出的句式、节奏、口头禅、先结论后解释的习惯像你。

3. **数据质量 >> 超参数。** 1000 条你亲手写的、带情绪和判断的话，比 10000 条网上抓的语料强得多。rank 从 8 调到 32 的收益，远小于把语料从 300 条补到 800 条。

推荐组合（本文档所有配置都按这个写）：



| 项        | 选择                              | 理由                                               |
| -------- | ------------------------------- | ------------------------------------------------ |
| 基座       | **Qwen3-4B-Instruct-2507**      | 中文口语强、4B 在 8GB 上 4bit 训练约 5GB，留余量；同系列有 8B 但会 OOM |
| 方法       | **QLoRA（4bit + LoRA）**          | 8GB 唯一可行解                                        |
| 秩 rank   | **16**（alpha 32）                | 文风是低秩特征，r=8 已够，r=16 是稳妥值；r=32+ 只会更快过拟合、适配器变大     |
| 目标模块     | **all**（q/k/v/o + gate/up/down） | 风格分布在所有线性层，只挂 q/v 效果明显变差                         |
| 序列长度     | **1024**                        | 你的语料多是 20\~400 字，1024 足够且显存友好                    |
| 等效 batch | **8**（1 × 梯度累积 8）               | 8GB 只能单样本前向，靠累积凑 batch                           |
| 学习率      | **1e-4**（cosine，warmup 10%）     | LoRA 标准区间 5e-5 \~ 2e-4                           |
| 轮数       | **3 epoch**                     | 500\~1500 条时 2\~4 轮；再多就是背答案                      |

显存与耗时预估（1000 条 × 3 epoch = 375 步）：



| 阶段      | 显存           | 时间                           |
| ------- | ------------ | ---------------------------- |
| 训练      | 4.5\~5.5 GB  | 1.5\~3 小时（笔记本 120W 会降频，后段变慢） |
| 合并导出    | CPU（内存～10GB） | 10\~20 分钟                    |
| 4bit 推理 | 3.5\~4.5 GB  | 25\~45 tok/s                 |



***

## 1. 环境（一次性，20 分钟，下载约 5GB）

**别用项目那个 Python 3.13 环境**，torch /transformers 生态在 3.11 上最稳，也不会污染 AGI-saber 的依赖。



```
# 1.1 独立环境。用 -p 指定到 E 盘，避免默认塞进 C:\Users\...\miniconda3\envs
conda create -p E:\envs\toneft python=3.11 -y
conda activate E:\envs\toneft
python -m pip install -U pip

# 1.2 换国内源（可选但强烈建议）
pip config set global.index-url https://pypi.tuna.tsinghua.edu.cn/simple

# 1.3 PyTorch。4060 是 Ada（sm89），cu126 足够；必须用官方源，挂清华源会下成 CPU 版
pip install torch torchvision torchaudio --index-url https://download.pytorch.org/whl/cu126
python -c "import torch; print(torch.__version__, torch.cuda.is_available(), torch.cuda.get_device_capability(0))"
# 期望：2.x.x+cu126  True  (8, 9)
```



```
# 1.4 训练框架 LLaMA-Factory（放 E 盘，别放 C 盘）
cd E:\code\AI
git clone --depth 1 https://github.com/hiyouga/LLaMA-Factory.git
cd LLaMA-Factory
pip install -e .
pip install -r requirements/metrics.txt

# 1.5 bitsandbytes：0.46+ 已有官方 Windows wheel（覆盖 sm89），直接装即可
pip install -U bitsandbytes
python -c "import bitsandbytes as bnb; print('bnb ok', bnb.__version__)"
llamafactory-cli version
```

环境变量（`setx` 只对新开的 PowerShell 生效，设完重开窗口）：



```
setx HF_ENDPOINT https://hf-mirror.com      # HuggingFace 国内镜像
setx HF_HOME E:\models\hf                    # 权重缓存别堆 C 盘
```

下载基座（ModelScope 比 HF 稳，约 8GB）：



```
conda activate toneft
pip install modelscope
modelscope download --model Qwen/Qwen3-4B-Instruct-2507 --local_dir E:/models/Qwen3-4B-Instruct-2507
```

> 训练前把浏览器、微信、游戏、PyCharm 的 GPU 预览都关掉。你现在可用内存只有 0.8GB，训练要 6GB 以上，
>
> **务必先清内存**
>
> ，并把虚拟内存保持在 16GB 以上（系统现在是 16384MB，够用）。



***

## 2. 造数据（决定成败的一步，1\~3 天）

### 2.1 收集什么

把这些**你亲手写的**文本丢进 `finetune/raw/`（支持 .txt/.md/.jsonl/.docx，按空行切段）：



* 微信 / QQ / 飞书聊天导出，**只留你自己发的消息**（这是语气最真实的来源）

* 你写过的周报、实习心得、项目汇报、复盘、技术笔记

* GitHub issue / PR 描述 /commit message

* 朋友圈、知乎回答、小红书文案里你自己写的段落

* 你给同事、学弟解释问题时的长消息

语料四条红线：**必须是你写的**、**20\~400 字**、**不带姓名 / 手机号 / 地址 / 公司机密**、**不复制新闻和代码**。

### 2.2 怎么变成训练对

语气微调不能做成「一问一答背诵」，否则模型只会复读那几百个问句。正确的做法是**风格迁移对**：



```
instruction = 同一段内容的中性书面版（LLM 改写）
output      = 你的原话
```

模型学到的是「中性表达 → 我的说法」，用户真提问时（中性表达）才会输出你的语气。



```
cd E:\code\AI\AGI项目\AGI-saber\finetune

# 方式 A（推荐）：用智谱快模型把原话改写成中性版当指令，800 条成本几分钱
# 先在项目 .env 里填 LLM_API_KEY，然后：
python prepare_data.py --neutralize `
    --api-url https://open.bigmodel.cn/api/paas/v4/chat/completions `
    --model glm-4.7-flash --api-key-env LLM_API_KEY --env-file ..\.env

# 方式 B（零成本兜底）：用模板指令，能跑通，但学到的语气会偏弱
python prepare_data.py
```

产出：`data/tone_train.jsonl`、`data/tone_eval.jsonl`（留 5% 做验证）、`data/dataset_info.json`。

脚本会自动去链接 / 代码 / 表格、去重（相似度 > 0.9）、过滤长度，并在样本 <200 条时提醒你。

### 2.3 数量与配比



| 语料量           | 效果             | 建议       |
| ------------- | -------------- | -------- |
| < 200         | 学不稳，容易串味       | 先别训，继续攒  |
| 300\~500      | 能听出你的影子，偶尔翻车   | 首轮验证用    |
| **800\~1500** | **稳定，日常对话基本像** | **目标区间** |
| > 3000        | 收益递减，开始过拟合     | 8GB 上不建议 |

另外混入 **10\~20% 真实问答对**（别人问你、你回答的完整对话），能显著降低「只会改写、不会回答」的副作用。



***

## 3. 训练（1.5\~3 小时）



```
conda activate toneft
cd E:\code\AI\AGI项目\AGI-saber\finetune
llamafactory-cli train train_qwen3_4b_qlora.yaml
```

先花 10 分钟跑个冒烟测试（60 条、30 步），确认不 OOM 再放全量：



```
# 临时改 yaml：max_samples 改 60、num_train_epochs 改 1、save_steps 改 30，然后
llamafactory-cli train train_qwen3_4b_qlora.yaml
```

关键参数为什么这么设（`train_qwen3_4b_qlora.yaml` 里已写好）：



* `quantization_bit: 4` + `double_quantization: true`：权重压到 2.3GB，这是能塞进 8GB 的根本。

* `gradient_checkpointing: true`：用 30% 速度换一半激活显存，必开。

* `dataloader_num_workers: 0`：Windows 上非 0 会报 `Can't pickle local object`。

* `flash_attn: disabled`：Windows 没装 FA2，开了直接崩。

* `bf16: true`：40 系原生支持；报 `not implemented for BFloat16` 就换 `fp16: true`。

* `template: qwen3_nothink`：25xx 系列如果不指定，会在回答里吐一大段思考过程。

### 报错对照表



| 现象                          | 原因                       | 处理                                                              |
| --------------------------- | ------------------------ | --------------------------------------------------------------- |
| `CUDA out of memory`        | 序列太长 / 别的程序占显存           | 把 `cutoff_len` 降到 768、关掉所有占 GPU 的程序                             |
| `DLL load failed` 导入 bnb    | 旧版 bnb / 与 torch 版本错配    | `pip uninstall bitsandbytes -y` 后 `pip install -U bitsandbytes` |
| `Can't pickle local object` | Windows dataloader       | `dataloader_num_workers: 0`                                     |
| 路径含中文报编码错                   | tokenizers 对非 ASCII 路径敏感 | 把 `finetune` 整个目录拷到 `E:\toneft` 再跑，训完拷回来                        |
| loss 一直 2.5+ 不降             | 学习率太低 / 数据太少             | lr 调到 2e-4，或补数据                                                 |
| loss < 0.4 但生成很僵硬           | 过拟合，在背语料                 | 降到 1\~2 epoch，或把语料补到 1000+                                      |



***

## 4. 判断到底学没学会



1. **看 loss 曲线**：`saves/qwen3-4b-tone/training_loss.png`。健康区间是 2.0 → 0.6\~1.0。掉到 0.4 以下基本在背答案。

2. **看 eval\_loss**：每 50 步算一次，**连续两次上升就停**，用较早的 checkpoint。

3. **A/B 盲评（最重要）**：拿 30 条没进训练集的问题，让基座和微调版各答一遍，你自己按 1\~5 打分：像不像我 / 有没有 AI 味 / 答对没有。



```
# 两个服务各起一个（基座 8080、微调 8081，见第 5 节）
python eval_ab.py --prompts data/eval_prompts.jsonl `
    --url-a http://127.0.0.1:8080/v1/chat/completions --model-a qwen3-base `
    --url-b http://127.0.0.1:8081/v1/chat/completions --model-b agi-saber-tone `
    --reference data/tone_eval.jsonl --out eval_report.md
```

报告会算：与你自己原文的字符二元组相似度、句均长、口语密度、复读题干率 —— 比肉眼看更客观。



***

## 5. 部署：两条路，按需要选

### 路线 A（最快，10 分钟）：直接挂适配器，不合并



```
conda activate toneft
cd E:\code\AI\AGI项目\AGI-saber\finetune

# 终端 1：基座 + LoRA，起在 8080
python serve_local.py --model E:/models/Qwen3-4B-Instruct-2507 --adapter saves/qwen3-4b-tone --port 8080
```

优点：不合并、不转 GGUF，显存 3.5\~4.5GB，改完 adapter 重启即可。

注意：4bit 基座**不要**做 `merge_and_unload`（会把量化权重反量化，直接爆显存），脚本里已经绕开了。

### 路线 B（长期跑，更省显存、更快）：合并 → GGUF → Ollama



```
# 5.1 合并（CPU 上跑，内存要 10GB 空闲）
llamafactory-cli export merge_qwen3_4b.yaml

# 5.2 转 GGUF（llama.cpp）
cd E:\code\AI
git clone --depth 1 https://github.com/ggml-org/llama.cpp
cd llama.cpp
pip install -r requirements.txt
python convert_hf_to_gguf.py "E:\code\AI\AGI项目\AGI-saber\finetune\saves\qwen3-4b-tone-merged" `
    --outfile E:\models\qwen3-4b-tone-f16.gguf --outtype f16

# 5.3 量化到 Q4_K_M（用 release 里的 llama-quantize.exe，约 2.5GB）
.\llama-quantize.exe E:\models\qwen3-4b-tone-f16.gguf E:\models\qwen3-4b-tone-Q4_K_M.gguf Q4_K_M

# 5.4 装 Ollama（winget 一条命令），把 Modelfile 和 gguf 放同目录后
cd E:\code\AI\AGI项目\AGI-saber\finetune
ollama create agi-saber-tone -f Modelfile
ollama run agi-saber-tone "在吗，说两句"
```

Ollama 原生暴露 OpenAI 兼容端点：`http://127.0.0.1:11434/v1/chat/completions`，显存只占～2.6GB，可以和项目其他服务共存。



***

## 6. 接进 AGI-saber（关键：别让 4B 模型去干规划的活）

项目当前走智谱 `glm-5.1`（`config/config.yaml` 的 `llm` 段），`LLMClient` 是标准 OpenAI 兼容实现，所以只要把 `api_url` 指到本地就能用。**但同一个 URL 同时服务&#x20;**`model`**（最终回答）和&#x20;**`fast_model`**（规划 / RAG 改写 / 精排）**—— 把 URL 全换成本地，规划也会落到 4B 上，JSON 计划成功率会掉。

所以分两步：最终回答走本地语气模型，内部步骤继续走智谱。

### 6.1 改 `.env`



```
# 本地服务不校验 key，但项目里 available 判断要求非空，随便填一个
LLM_API_KEY=local

# 给 fast 模型单独用的智谱 key（改造后生效）
LLM_FAST_API_URL=https://open.bigmodel.cn/api/paas/v4/chat/completions
LLM_FAST_API_KEY=你的智谱key

# embedding 仍然走智谱，必须保留
EMBEDDING_API_KEY=你的智谱key
```

### 6.2 改 `config/config.yaml` 的 llm 段



```
llm:
  api_url: http://127.0.0.1:11434/v1/chat/completions   # 路线 A 则填 http://127.0.0.1:8080/v1/chat/completions
  api_key: "${LLM_API_KEY}"
  model: agi-saber-tone
  fast_model: glm-4.7-flash
  temperature: 0.7
```

> 不要在 `config.yaml` 里新增 `fast_api_url` 字段。当前 Python 配置由 Pydantic 模型解析，新增字段要同步改 `settings`、容器配置和测试，容易让 API 起不来。所以 fast 端点用环境变量注入，不动 YAML schema。

### 6.3 改 `python/app/services/llm_service.py`（约 10 行，可选但推荐）

让 fast 调用走另一个端点，主回答走本地：



```
def __init__(self, api_url="", api_key="", model="", fast_model="", temperature=1.0,
             fast_api_url="", fast_api_key=""):
    self.api_url = api_url
    self.api_key = api_key
    self.model = model
    self.fast_model = fast_model or model
    self.temperature = temperature
    # 未配置时回落到主端点，行为与改造前完全一致
    self.fast_api_url = fast_api_url or os.environ.get("LLM_FAST_API_URL", "") or api_url
    self.fast_api_key = fast_api_key or os.environ.get("LLM_FAST_API_KEY", "") or api_key

async def chat(self, user_message, system_prompt="", fast=False):
    url = self.fast_api_url if fast else self.api_url
    key = self.fast_api_key if fast else self.api_key
    ...
    async with httpx.AsyncClient(timeout=120) as client:
        response = await client.post(url, headers=self._headers(key), json=payload)
```

`_headers` 加一个 `key: str | None = None` 参数即可。`stream()` 仍用主端点，无需改。

再在 `python/app/core/container.py` 的 `LLMClient(...)` 里补两个空参数或直接留空 —— 因为默认读环境变量，**container.py 可以一行都不改**。

改完验证：



```
cd E:\code\AI\AGI项目\AGI-saber\python
python -m pytest app/tests/test_planner.py app/tests/test_config.py -q
```

### 6.4 回滚

保留改前的 `.env` 和 `config.yaml` 副本即可（`Copy-Item config\config.yaml config\config.glm.bak`）。回滚就是把两处还原，`llm_service.py` 的改动向后兼容，留着不影响。



***

## 7. 迭代：让它越来越像你



1. **数据飞轮**：每天从线上对话里挑 3\~5 条「不像我」的回答，你手改一遍，追加进 `raw/`，每周重跑一次 `prepare_data.py` + 增量训练（`--resume_from_checkpoint` 或从 adapter 继续）。

2. **rank 调整**：先 16；如果生成明显缺细节、句子变短变干，试 8；如果反复出现「学得太浅、只学到短句」，试 24（别超 32）。

3. **加 DPO 太重**，8GB 别碰。想修剪「AI 味套话」，直接用「负例不进训练集 + 在 system prompt 里禁用语」更划算。

4. **别指望它替代 RAG**：问到 62 张表、本体建模这类具体知识，仍然靠检索注入；语气模型只负责把这些内容的「说法」变成你的。



***

## 附录：文件清单



| 文件                          | 作用                                |
| --------------------------- | --------------------------------- |
| `prepare_data.py`           | 语料 → SFT 数据（清洗 / 去重 / 风格迁移对 / 切分） |
| `train_qwen3_4b_qlora.yaml` | LLaMA-Factory 训练配置（8GB 专用参数）      |
| `merge_qwen3_4b.yaml`       | LoRA 合并为完整模型                      |
| `serve_local.py`            | 本地 OpenAI 兼容服务（基座 + adapter，不合并）  |
| `eval_ab.py`                | 基座 / 微调 A/B 盲评 + 文风客观指标           |
| `Modelfile`                 | Ollama 部署文件                       |
| `raw/`                      | 放你的语料                             |