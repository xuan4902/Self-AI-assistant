# 语气微调：从数据到验收，一条线走完\n\n> 本机只有 Windows PowerShell 5.1，没有 pwsh 7。下面所有 `.bat` 都能直接在 5.1 里跑；\n> 想用 ps1 就写 `powershell -ExecutionPolicy Bypass -File xxx.ps1`，不要用 `pwsh`。

合成数据已经生成好了（`data/tone_train.jsonl` 320 条 / `tone_eval.jsonl` 40 条 / `eval_prompts_synth.jsonl` 30 条 / `dataset_info.json` 已注册 `tone_style`）。
下面每一步都给了「命令 / 成功标志 / 卡住怎么办」，按顺序敲即可。

---

## 第 0 步：先把内存腾出来（必做，否则训练必崩）

现在 `vmmemWSL` 占了 4.4GB（Docker Desktop 的后台），可用内存只剩 2.3GB，训练要 6GB 以上。

```powershell
# 关掉 Docker Desktop（托盘右键 Quit），然后确认
Get-CimInstance Win32_OperatingSystem | ForEach-Object { "可用 {0:N1} GB" -f ($_.FreePhysicalMemory/1MB) }
```

**成功标志**：可用 ≥ 6GB。不够就去关浏览器、微信、IDE。

---

## 第 1 步：核对数据（10 秒）

```powershell
cd E:\code\AI\AGI项目\AGI-saber\finetune
& 'E:\envs\toneft\python.exe' -c "import json;print(len(open('data/tone_train.jsonl',encoding='utf-8').readlines()),'条')"
```

**成功标志**：输出 `320 条`。
**卡住**：文件不存在就重跑 `& 'E:\envs\toneft\python.exe' make_synth_data.py`。

---

## 第 2 步：冒烟（2~3 分钟）

只验证显存够不够、链路通不通，效果无意义。

```powershell
.\run_train.bat train_smoke.yaml
```

**成功标志**：日志出现 `train_loss`（3.0 左右都正常）、最后 `***** train metrics *****`，且 `saves\smoke\adapter_model.safetensors` 生成。
**卡住**：
- `CUDA out of memory` → 回第 0 步继续腾内存，或把 `cutoff_len` 从 1024 降到 768
- 报 `Unknown dataset` → `data\dataset_info.json` 丢了，重跑 `make_synth_data.py`
- 卡在 `Loading checkpoint shards` 然后窗口闪退 → 内存不足（不是显存），关程序重来

---

## 第 3 步：正式训练（5~10 分钟）

```powershell
.\run_train.bat train_qwen3_4b_qlora.yaml
```

320 条 × 3 epoch / 等效 batch 8 ≈ 114 步，每步约 2.6 秒。

**成功标志**：
```
train_loss 从 2.4 左右降到 1.2 以下
Trainable params: 33,030,144 (0.81%)
saves\qwen3-4b-tone\adapter_model.safetensors
```
**卡住**：
- `eval_loss` 连续两次上升 → 过拟合，把 yaml 里 `num_train_epochs` 改成 2 重跑
- 中途 OOM → 同上，降 `cutoff_len` 或把 `gradient_accumulation_steps` 提到 16 再试

---

## 第 4 步：看 loss 曲线（30 秒）

```powershell
& 'E:\envs\toneft\python.exe' -c "import json;d=json.load(open('saves/qwen3-4b-tone/all_results.json'));print({k:round(v,3) for k,v in d.items() if isinstance(v,float)})"
```

**怎么读**：`train_loss` 下降是学会了；`eval_loss` 先降后升就是背语料了（减 epoch）。
曲线图在 `saves\qwen3-4b-tone\training_loss.png`，双击能看。

---

## 第 5 步：手动对答（最直观，2 分钟）

```powershell
.\serve.bat              # 微调版，等价于 serve.ps1\n# 验证（另开一个窗口）：& 'E:\envs\toneft\python.exe' test_local.py
```

浏览器打开 `http://127.0.0.1:8080/v1/models` 能看到模型名就算起来了；再用任意 OpenAI 兼容客户端（或下面的 PowerShell）发一句：

```powershell
Invoke-RestMethod -Uri 'http://127.0.0.1:8080/v1/chat/completions' -Method Post -ContentType 'application/json' -Body (@{model='agi-saber-tone';messages=@(@{role='user';content='项目延期了，怎么跟领导说'});temperature=0.7} | ConvertTo-Json -Depth 5)
```

**成功标志**：回答短、直给结论、没有「首先/其次/总之」。
**注意**：8GB 显存同时只能跑一个模型，测基座要先 Ctrl+C。

---

## 第 6 步：A/B 对比（正式验收，10 分钟）

```powershell
# ① 基座（不带 --adapter）
& 'E:\envs\toneft\python.exe' serve_local.py --model E:/models/Qwen3-4B-Instruct-2507 --port 8080
& 'E:\envs\toneft\python.exe' eval_ab.py gen --url http://127.0.0.1:8080/v1/chat/completions --model qwen3-base --prompts data/eval_prompts_synth.jsonl --out answers_base.json

# ② 停掉 ①，换微调版
.\serve.bat              # 微调版，等价于 serve.ps1\n# 验证（另开一个窗口）：& 'E:\envs\toneft\python.exe' test_local.py
& 'E:\envs\toneft\python.exe' eval_ab.py gen --url http://127.0.0.1:8080/v1/chat/completions --model agi-saber-tone --prompts data/eval_prompts_synth.jsonl --out answers_tuned.json

# ③ 停掉服务，离线打分（不占显存）
& 'E:\envs\toneft\python.exe' eval_ab.py compare --a answers_base.json --b answers_tuned.json --reference data/tone_eval.jsonl --out eval_report.md
```

**成功标志**：`eval_report.md` 里 B（微调版）的「与你原文的用词重合」高于 A；句均长更短；你自己读着更像。
**判定标准**：每条给 1~5 分（像不像 / 有没有 AI 味 / 答对没），B 平均 ≥3.5 且比 A 高 1 分以上，这版才算可用。

---

## 第 7 步：换成你自己的真语料（效果质变的一步）

合成数据只能证明「机器会转」，不能证明「像你」。

1. 把周报、实习心得、长消息、技术笔记丢进 `raw\`（一个空行 = 一条，20~400 字）
2. `& 'E:\envs\toneft\python.exe' prepare_data.py --neutralize --api-url https://open.bigmodel.cn/api/paas/v4/chat/completions --model glm-4.7-flash --api-key-env LLM_API_KEY --env-file ..\.env`
   （没配智谱 key 就去掉 `--neutralize`，走模板指令，效果差一档但能跑）
3. 重跑第 3~6 步。`prepare_data.py` 会覆盖同名的 tone_train / tone_eval / dataset_info，**配置一行都不用改**。

**目标**：500~1500 条。低于 200 条，微调几乎看不出来。

---

## 一句话备忘

| 东西 | 位置 | 训完能删吗 |
| --- | --- | --- |
| 基座模型 7.5GB | `E:\models\Qwen3-4B-Instruct-2507` | 不能，每次训练/推理都要 |
| 训练产物 ~130MB | `finetune\saves\qwen3-4b-tone` | 不能，这是你的 adapter |
| 冒烟产物 | `finetune\saves\smoke` | 能 |
| torch 安装包 2.6GB | `E:\models\wheels` | 能 |
| 数据缓存 | `finetune\data\.cache`、`data\.neutral_cache.json` | 能，重跑会重建 |

