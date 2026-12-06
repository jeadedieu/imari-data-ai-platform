"""
Answer the evaluation prompts with the base model, or the base model plus the LoRA adapter.

  python generate.py --base Qwen/Qwen2.5-1.5B-Instruct --out predictions_base.jsonl
  python generate.py --base Qwen/Qwen2.5-1.5B-Instruct --adapter adapter --out predictions_lora.jsonl

The prompts are the exact ones the platform's evaluation sends (recorded locally); each answer is written
with the prompt's hash so the platform can score it with its normal harness. Greedy decoding: the same
prompt always gives the same answer, so the comparison is between models, not between random draws.
"""
from __future__ import annotations

import argparse
import json
import time

import torch
from transformers import AutoModelForCausalLM, AutoTokenizer


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--base", default="Qwen/Qwen2.5-1.5B-Instruct")
    p.add_argument("--adapter")
    p.add_argument("--prompts", default="data/eval_prompts.jsonl")
    p.add_argument("--out", required=True)
    p.add_argument("--max-new-tokens", type=int, default=300)
    args = p.parse_args()

    gpu = torch.cuda.is_available()
    dtype = (torch.bfloat16 if torch.cuda.get_device_capability()[0] >= 8 else torch.float16) if gpu else torch.float32
    tok = AutoTokenizer.from_pretrained(args.adapter or args.base)
    model = AutoModelForCausalLM.from_pretrained(args.base, dtype=dtype)
    label = args.base.split("/")[-1]
    if args.adapter:
        from peft import PeftModel
        model = PeftModel.from_pretrained(model, args.adapter).merge_and_unload()   # fold LoRA into the weights
        label += "+LoRA"
    model.to("cuda" if gpu else "cpu").eval()

    rows = [json.loads(line) for line in open(args.prompts, encoding="utf-8") if line.strip()]
    with open(args.out, "w", encoding="utf-8") as out:
        for i, row in enumerate(rows, 1):
            ids = tok.apply_chat_template(row["prompt"], add_generation_prompt=True, return_tensors="pt",
                                          return_dict=True).to(model.device)
            started = time.perf_counter()
            with torch.no_grad():
                gen = model.generate(**ids, max_new_tokens=args.max_new_tokens, do_sample=False,
                                     pad_token_id=tok.pad_token_id or tok.eos_token_id)
            text = tok.decode(gen[0, ids["input_ids"].shape[1]:], skip_special_tokens=True).strip()
            ms = (time.perf_counter() - started) * 1000
            out.write(json.dumps({"item_id": row["item_id"], "key": row["key"], "text": text,
                                  "latency_ms": round(ms), "model": label}, ensure_ascii=False) + "\n")
            print(f"[{i}/{len(rows)}] {row['item_id']} {ms / 1000:.1f}s  {text[:90]!r}")


if __name__ == "__main__":
    main()
