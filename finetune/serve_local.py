"""本地 OpenAI 兼容服务：直接加载「基座 + LoRA 适配器」对外提供 /v1/chat/completions。

用途：不想走 merge -> GGUF -> Ollama 那一套时，10 分钟内就能让 AGI-saber 接上新模型。
显存占用约 3.5~4.5 GB（4bit 基座 + 适配器）。

启动：
    python serve_local.py --model E:/models/Qwen3-4B-Instruct-2507 --adapter saves/qwen3-4b-tone
然后 AGI-saber 的 config.yaml 里 api_url 填 http://127.0.0.1:8080/v1/chat/completions
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from typing import Any

import torch
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from peft import PeftModel
from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig, TextIteratorStreamer

app = FastAPI()
STATE: dict[str, Any] = {}


def load(model_path: str, adapter_path: str, four_bit: bool) -> None:
    tokenizer = AutoTokenizer.from_pretrained(model_path, trust_remote_code=True)
    kwargs: dict[str, Any] = {"trust_remote_code": True, "device_map": {"": 0}}
    if four_bit:
        kwargs["quantization_config"] = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_use_double_quant=True,
            bnb_4bit_compute_dtype=torch.bfloat16,
        )
    else:
        kwargs["torch_dtype"] = torch.bfloat16
    model = AutoModelForCausalLM.from_pretrained(model_path, **kwargs)
    if adapter_path:
        # 4bit 基座上不要 merge_and_unload（会把量化权重反量化，显存直接爆），保留 adapter 即可
        model = PeftModel.from_pretrained(model, adapter_path)
    model.eval()
    STATE.update(tokenizer=tokenizer, model=model)


def build_prompt(messages: list[dict[str, str]]) -> str:
    tokenizer = STATE["tokenizer"]
    try:
        return tokenizer.apply_chat_template(
            messages, tokenize=False, add_generation_prompt=True, enable_thinking=False
        )
    except TypeError:
        return tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)


@app.get("/v1/models")
def models() -> Any:
    # 必须显式带 charset=utf-8：Windows PowerShell 5.1 的 Invoke-RestMethod 在
    # Content-Type 没有 charset 时会按 ISO-8859-1 解码，中文全变乱码。
    return JSONResponse(
        content={"object": "list", "data": [{"id": STATE.get("model_name", "local-tone"), "object": "model"}]},
        media_type="application/json; charset=utf-8",
    )


@app.post("/v1/chat/completions")
async def completions(request: Request) -> Any:
    body = await request.json()
    messages = body.get("messages", [])
    want_stream = bool(body.get("stream", False))
    max_new_tokens = int(body.get("max_tokens") or 512)
    temperature = float(body.get("temperature", 0.7))

    tokenizer, model = STATE["tokenizer"], STATE["model"]
    inputs = tokenizer(build_prompt(messages), return_tensors="pt").to(model.device)
    gen_kwargs = dict(
        max_new_tokens=max_new_tokens,
        do_sample=temperature > 0,
        temperature=max(temperature, 0.01),
        top_p=0.8,
        repetition_penalty=1.05,
        pad_token_id=tokenizer.eos_token_id,
    )
    created = int(time.time())
    model_name = STATE.get("model_name", "local-tone")

    if not want_stream:
        with torch.inference_mode():
            output = model.generate(**inputs, **gen_kwargs)
        text = tokenizer.decode(output[0][inputs["input_ids"].shape[1]:], skip_special_tokens=True)
        return JSONResponse(content={
            "id": f"chatcmpl-{created}",
            "object": "chat.completion",
            "created": created,
            "model": model_name,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": int(inputs["input_ids"].shape[1]), "completion_tokens": len(text), "total_tokens": 0},
        }, media_type="application/json; charset=utf-8")

    streamer = TextIteratorStreamer(tokenizer, skip_prompt=True, skip_special_tokens=True)
    thread = threading.Thread(target=model.generate, kwargs={**inputs, **gen_kwargs, "streamer": streamer})
    thread.start()

    def events():
        yield f'data: {json.dumps({"id": f"chatcmpl-{created}", "model": model_name, "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}, ensure_ascii=False)}\n\n'
        for chunk in streamer:
            if chunk:
                payload = {"id": f"chatcmpl-{created}", "model": model_name,
                           "choices": [{"index": 0, "delta": {"content": chunk}, "finish_reason": None}]}
                yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
        yield 'data: {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}\n\n'
        yield "data: [DONE]\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True, help="基座目录或 HF 名称")
    parser.add_argument("--adapter", default="", help="LoRA 输出目录，留空则只跑基座")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--fp16", action="store_true", help="显存充足时用 bf16 加载，否则默认 4bit")
    args = parser.parse_args()
    load(args.model, args.adapter, four_bit=not args.fp16)
    STATE["model_name"] = "agi-saber-tone" if args.adapter else "qwen3-base"
    print(f"serving on http://127.0.0.1:{args.port}/v1/chat/completions")
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
