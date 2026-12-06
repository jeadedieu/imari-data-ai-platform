"""
LoRA fine-tuning of a small open model on the Imari training data (runs on a free Colab T4 GPU).

  python train_lora.py --base Qwen/Qwen2.5-1.5B-Instruct --out adapter

LoRA (low-rank adaptation) freezes the base model and trains small low-rank matrices added to its linear
layers: here about 1% of the parameters. The result is an "adapter" of a few tens of MB that sits on top of
the unchanged base model.

  * Loss on the ANSWER only (prompt/completion data): the model learns to answer, not to recite sources.
  * Examples longer than --max-length are dropped, not truncated: truncation would cut the answer off.
  * Validation loss each epoch; the best epoch is kept (guards against over-fitting a small dataset).
"""
from __future__ import annotations

import argparse
import json
import time

import torch
from datasets import load_dataset
from peft import LoraConfig
from transformers import AutoModelForCausalLM, AutoTokenizer
from trl import SFTConfig, SFTTrainer


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--base", default="Qwen/Qwen2.5-1.5B-Instruct")
    p.add_argument("--train", default="data/train.jsonl")
    p.add_argument("--val", default="data/val.jsonl")
    p.add_argument("--out", default="adapter")
    p.add_argument("--epochs", type=float, default=3)
    p.add_argument("--lr", type=float, default=2e-4)
    p.add_argument("--rank", type=int, default=16)
    p.add_argument("--alpha", type=int, default=32)
    p.add_argument("--batch", type=int, default=2)
    p.add_argument("--accum", type=int, default=8, help="gradient accumulation: effective batch = batch x accum")
    p.add_argument("--max-length", type=int, default=2048)
    p.add_argument("--max-steps", type=int, default=-1, help="for a quick smoke test")
    args = p.parse_args()

    gpu = torch.cuda.is_available()
    # bf16 needs compute capability 8.0+ (Ampere or newer). torch.cuda.is_bf16_supported() also counts emulation and
    # says True on a T4 (7.5), where fused kernels then fail: decide by the hardware instead.
    bf16 = gpu and torch.cuda.get_device_capability()[0] >= 8
    if gpu and not bf16:
        # TRL's chunked log-prob kernel multiplies half-precision inputs straight into fp32 (addmm out_dtype), which
        # CUDA supports only from compute capability 8.0. Use its plain fp32 path on older GPUs such as the T4.
        import trl.kernels.chunked_logprob as chunked
        chunked._MM_OUT_DTYPE = False
    dtype = torch.bfloat16 if bf16 else torch.float16 if gpu else torch.float32
    tok = AutoTokenizer.from_pretrained(args.base)
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token

    cols = ["prompt", "completion"]
    ds = load_dataset("json", data_files={"train": args.train, "val": args.val})
    ds = ds.remove_columns([c for c in ds["train"].column_names if c not in cols])

    def n_tokens(ex: dict) -> int:
        enc = tok.apply_chat_template(ex["prompt"] + ex["completion"], tokenize=True)
        return len(enc["input_ids"] if hasattr(enc, "keys") else enc)   # transformers 5 returns a dict
    before = {s: len(ds[s]) for s in ds}
    ds = ds.filter(lambda ex: n_tokens(ex) <= args.max_length)
    dropped = {s: before[s] - len(ds[s]) for s in ds}

    model = AutoModelForCausalLM.from_pretrained(args.base, dtype=dtype)
    lora = LoraConfig(r=args.rank, lora_alpha=args.alpha, lora_dropout=0.05, target_modules="all-linear",
                      task_type="CAUSAL_LM")
    steps_per_epoch = max(1, len(ds["train"]) // (args.batch * args.accum))
    smoke = args.max_steps > 0                       # a smoke test evaluates/saves at its last step instead
    when, every = ("steps", args.max_steps) if smoke else ("epoch", None)
    cfg = SFTConfig(
        output_dir=f"{args.out}/checkpoints", num_train_epochs=args.epochs, max_steps=args.max_steps,
        learning_rate=args.lr, lr_scheduler_type="cosine", warmup_steps=max(1, steps_per_epoch // 3),
        per_device_train_batch_size=args.batch, per_device_eval_batch_size=args.batch,
        gradient_accumulation_steps=args.accum, gradient_checkpointing=gpu,
        max_length=args.max_length, completion_only_loss=True,
        eval_strategy=when, save_strategy=when, eval_steps=every, save_steps=every,
        load_best_model_at_end=True, metric_for_best_model="eval_loss", save_total_limit=1,
        bf16=bf16, fp16=gpu and not bf16, use_cpu=not gpu, logging_steps=5, report_to="none", seed=7)
    trainer = SFTTrainer(model=model, args=cfg, train_dataset=ds["train"], eval_dataset=ds["val"],
                         processing_class=tok, peft_config=lora)
    if cfg.fp16:      # fp16 mixed precision needs fp32 trainable weights ("Attempting to unscale FP16 gradients")
        for prm in trainer.model.parameters():
            if prm.requires_grad:
                prm.data = prm.data.float()
    trainable, total = trainer.model.get_nb_trainable_parameters()

    started = time.time()
    result = trainer.train()
    final = trainer.evaluate()
    trainer.save_model(args.out)                     # the adapter only (tens of MB), plus its config
    tok.save_pretrained(args.out)

    import peft
    import transformers
    import trl
    metrics = {
        "base model": args.base, "method": f"LoRA r={args.rank}, alpha={args.alpha}, dropout=0.05, all linear layers",
        "trainable parameters": f"{trainable:,} of {total:,} ({trainable / total:.2%})",
        "examples (train / val)": f"{len(ds['train'])} / {len(ds['val'])}",
        "dropped as too long": dropped, "epochs": args.epochs, "learning rate": args.lr,
        "effective batch": args.batch * args.accum, "precision": str(dtype).replace("torch.", ""),
        "train loss (final)": round(result.training_loss, 4),
        "validation loss (best epoch)": round(final["eval_loss"], 4),
        "training time (min)": round((time.time() - started) / 60, 1),
        "GPU": torch.cuda.get_device_name(0) if gpu else "none (CPU)",
        "versions": f"torch {torch.__version__}, transformers {transformers.__version__}, peft {peft.__version__}, "
                    f"trl {trl.__version__}",
        "loss history": [{k: round(v, 4) for k, v in h.items() if k in ("epoch", "loss", "eval_loss")}
                         for h in trainer.state.log_history if "loss" in h or "eval_loss" in h],
    }
    with open("metrics.json", "w") as f:
        json.dump(metrics, f, indent=2)
    print(json.dumps({k: v for k, v in metrics.items() if k != "loss history"}, indent=2))


if __name__ == "__main__":
    main()
