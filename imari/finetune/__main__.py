"""
LoRA fine-tuning experiment: can a small open model learn the platform's grounded-answer behaviour?

  1. python -m imari.finetune build --teacher claude      training data (~12 Claude calls; --teacher template: free)
  2. python -m imari.finetune pack                        finetune/imari_finetune_pack.zip: data + evaluation
                                                          prompts + the Colab scripts
  3. Colab (free T4 GPU): open finetune/imari_lora.ipynb, upload the pack, Run all, download the results zip
  4. python -m imari.finetune results <results.zip>       unpack predictions and training metrics
  5. python -m imari.evaluation run --suite rag --provider replay --predictions finetune/results/predictions_base.jsonl
     python -m imari.evaluation run --suite rag --provider replay --predictions finetune/results/predictions_lora.jsonl
  6. python -m imari.finetune compare                     docs/finetune/report.md
"""
from __future__ import annotations

import argparse
import json
import zipfile
from dataclasses import asdict
from pathlib import Path

from imari import config, db, llm
from imari.finetune import dataset, replay

DIR = config.ROOT / "finetune"
DATA, RESULTS, COLAB = DIR / "data", DIR / "results", DIR / "colab"
PACK = DIR / "imari_finetune_pack.zip"


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def build(wh, teacher_name: str, holdout: str, embedder=None, model=None) -> dataset.Card:
    from imari.rag import embed
    embedder = embedder or embed.get()
    teacher = (dataset.ClaudeTeacher(model or llm.ClaudeCLI()) if teacher_name == "claude"
               else dataset.TemplateTeacher())
    train, val, card = dataset.build(wh, teacher, embedder, holdout=holdout)
    _write_jsonl(DATA / "train.jsonl", train)
    _write_jsonl(DATA / "val.jsonl", val)
    card_d = {**asdict(card), "embedder": getattr(embedder, "name", type(embedder).__name__)}
    (DATA / "dataset_card.json").write_text(json.dumps(card_d, indent=2, ensure_ascii=False), encoding="utf-8")
    return card


def eval_prompts(wh, embedder=None) -> list[dict]:
    """The exact prompts the RAG evaluation sends, recorded by running it with a stand-in model."""
    from imari.evaluation import harness
    from imari.rag import embed
    embedder = embedder or embed.get()
    rec = replay.Recorder()
    for item in harness.load("rag", wh):
        rec.item_id = item.item_id
        harness.run_rag(item, wh, rec, embedder)
    return rec.rows


def pack(wh, embedder=None) -> Path:
    if not (DATA / "train.jsonl").exists():
        raise SystemExit("no training data yet: python -m imari.finetune build")
    _write_jsonl(DATA / "eval_prompts.jsonl", eval_prompts(wh, embedder))
    with zipfile.ZipFile(PACK, "w", zipfile.ZIP_DEFLATED) as z:
        for f in ("train.jsonl", "val.jsonl", "eval_prompts.jsonl", "dataset_card.json"):
            z.write(DATA / f, f"data/{f}")
        for f in sorted(COLAB.glob("*")):
            if f.is_file():
                z.write(f, f.name)
    return PACK


def results(zip_path: str) -> list[str]:
    RESULTS.mkdir(parents=True, exist_ok=True)
    wanted = ("predictions_base.jsonl", "predictions_lora.jsonl", "metrics.json")
    with zipfile.ZipFile(zip_path) as z:
        names = {Path(n).name: n for n in z.namelist()}
        for w in wanted:
            if w in names:
                (RESULTS / w).write_bytes(z.read(names[w]))
    return [w for w in wanted if (RESULTS / w).exists()]


def main() -> None:
    p = argparse.ArgumentParser(description="Imari LoRA fine-tuning experiment")
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--teacher", choices=["claude", "template"], default="claude")
    b.add_argument("--holdout", default=dataset.DEFAULT_HOLDOUT, help="document kept out of training entirely")
    sub.add_parser("pack")
    r = sub.add_parser("results")
    r.add_argument("zip")
    sub.add_parser("compare")
    args = p.parse_args()
    config.setup_logging()
    wh = db.warehouse_engine()

    if args.cmd == "build":
        card = build(wh, args.teacher, args.holdout)
        print(json.dumps({"teacher": card.teacher, "holdout": card.holdout, "generated": card.generated,
                          "dropped_invalid": len(card.dropped_invalid),
                          "dropped_contaminated": len(card.dropped_contaminated), "examples": card.examples}, indent=2))
        print(f"\nwritten to {DATA}. Next: python -m imari.finetune pack")
    elif args.cmd == "pack":
        print(f"{pack(wh)}\nNext: open finetune/imari_lora.ipynb in Colab (Runtime > Change runtime type > T4 GPU), "
              "upload this zip when asked, then Run all.")
    elif args.cmd == "results":
        got = results(args.zip)
        print("unpacked: " + ", ".join(got))
        for f in ("predictions_base.jsonl", "predictions_lora.jsonl"):
            if f in got:
                print(f"python -m imari.evaluation run --suite rag --provider replay --predictions finetune/results/{f}"
                      " --judge none")
    else:
        from imari.finetune import compare
        print(compare.write(wh))


if __name__ == "__main__":
    main()
