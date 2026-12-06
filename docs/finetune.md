# Fine-tuning experiment: LoRA on a small open model

**Question.** Can a 1.5B-parameter open model (Qwen2.5-1.5B-Instruct, Apache-2.0), fine-tuned with LoRA on a
free Colab GPU, learn the policy assistant's grounded-answer behaviour, and how does it compare with its base
model, the no-LLM baseline and Claude on the same 30 questions?

## What is fine-tuned, and what is not

Facts come from **retrieval** in every case (same index, same clearance filters, same prompt). Fine-tuning
teaches **behaviour**: answer only from the sources, cite the right one as `[S#]`, quote numbers exactly, reply
`NOT_FOUND` when the sources don't answer. Teaching facts by fine-tuning would be the wrong tool. A changed
directive would mean retraining; nothing could be cited; and nothing could be access-controlled.

## Run it

```powershell
python -m imari.finetune build --teacher claude     # ~10 Claude calls (or --teacher template: free, weaker)
python -m imari.finetune pack                       # finetune/imari_finetune_pack.zip
# Colab: open finetune/imari_lora.ipynb (File > Upload notebook), T4 GPU, Run all, upload the pack
python -m imari.finetune results $HOME\Downloads\imari_finetune_results.zip
python -m imari.evaluation run --suite rag --provider replay --predictions finetune/results/predictions_base.jsonl --judge none
python -m imari.evaluation run --suite rag --provider replay --predictions finetune/results/predictions_lora.jsonl --judge none
python -m imari.finetune compare                    # docs/finetune/report.md
```

## Training data (`imari/finetune/dataset.py`)

Every example is built like a real request: the platform's system prompt, its retrieval, its `<source>` blocks.

| Kind | Context | Target | Teaches |
|---|---|---|---|
| answer | retrieved sources **including** the one that answers (shown in 2 different orders) | grounded answer citing that source's `[S#]` | find and cite the right source, not a position |
| no_gold | the same question, with that source **and its neighbours removed** | `NOT_FOUND` | read the context instead of answering from memory |
| out_of_scope | sources for a question no document answers | `NOT_FOUND` | refuse rather than invent |

Controls, each one tested:

| Control | Why |
|---|---|
| **Public documents only** | Weights can't enforce clearance: anything trained in can come out for anyone who can query the model. Internal and confidential text never enters training. |
| **Held-out document** (liquidity directive) excluded completely, even as a distractor | Shows whether the behaviour transfers to a document the model never saw. |
| **Teacher output checked like model output** | The answer must cite its source, and every number must appear in it. A hallucinating teacher would train a hallucinating student. |
| **Contamination filter** | Training questions too close to an evaluation question (word overlap ≥ 0.6 or embedding similarity ≥ 0.9) are dropped. |
| **Split by question** | All variants of a question are on the same side, so validation loss isn't flattered by near-duplicates. |
| **Same prompt version** | A hash of the system prompt is stored with the data; training and inference formats must match. |

The teacher is Claude (distillation from a stronger model, a few batched calls), or a free template teacher
used in CI.

## Training (`finetune/colab/train_lora.py`)

**LoRA** freezes the base model and learns small low-rank update matrices (W + BA, rank r) in every linear
layer. About 1% of the parameters are trained, and the result is an adapter of a few tens of MB.

| Setting | Value | Why |
|---|---|---|
| rank / alpha / dropout | 16 / 32 / 0.05, all linear layers | common, stable defaults for small models |
| learning rate | 2e-4, cosine, short warm-up | LoRA tolerates higher rates than full fine-tuning |
| epochs | 3, best epoch by validation loss | small dataset: watch for over-fitting |
| effective batch | 16 (2 × 8 accumulation) | fits a T4's 15 GB with gradient checkpointing |
| precision | fp16 on T4 (bf16 where supported); LoRA weights in fp32 | T4 has no bf16; fp16 training needs fp32 trainable weights |
| loss | on the answer only | learn to answer, not to recite the sources |
| long examples | dropped, not truncated | truncation would cut off the answer |

## Scoring: same harness, exact prompts

The 30 evaluation prompts are **recorded** locally by running the real evaluation with a stand-in model
(`Recorder`). Colab answers exactly those prompts with greedy decoding. Back home, `ReplayModel` feeds the
answers through the normal harness, matched by a hash of each prompt. If the index, embedder or prompt changes
in between, the hashes don't match and the replay stops instead of scoring answers to different questions.
The results sit in the same run history as Claude and the baseline.

The comparison adds two columns. Because the platform never shows an uncited answer, a model that ignores the
format still "refuses" safely. **Explicit NOT_FOUND** and **Format followed** show whether the model itself
learned the protocol.

## Results (first run, December 2026)

Teacher: Claude; 127 questions generated, 0 failed the teacher checks, 3 dropped as too close to a test question;
343 training / 40 validation examples. Training: 11.5 minutes on a free Tesla T4, 1.18% of parameters, fp16.
Validation loss 0.303 → **0.293** → 0.305 by epoch, so epoch 2 was kept (epoch 3 began to over-fit).
The full generated report is in [finetune/report.md](finetune/report.md).

| Model (same retrieval, same 30 questions, scored by rules) | Accuracy | Held-out document | Format followed | Over-refusal | Under-refusal | Leaks |
|---|---:|---:|---:|---:|---:|---:|
| No-LLM extractive baseline | 73% | 5/7 | – | 4% | 67% | 0 |
| Qwen2.5-1.5B-Instruct (base) | 13% | 1/7 | 13% | 96% | 0% | 0 |
| **Qwen2.5-1.5B-Instruct + LoRA** | **83%** | **6/7** | **100%** | 15% | 0% | 0 |
| Claude (Sonnet, via the Claude Code CLI) | 97% | 7/7 | 100% | 4% | 0% | 0 |

**What it shows**

1. **The behaviour was learned and it transferred.** 13% → 83% overall, and 1/7 → 6/7 on the directive that was
   never in training. The model learned to read, cite and refuse, not memorised answers.
2. **The base model's problem was the protocol, not reading.** Its answers often held the right facts, but it cited
   as `[Source S1]` and wrote `[NOT_FOUND]`, so the platform's checks withheld them (format followed: 13%).
   Fine-tuning fixed exactly that (100%).
3. **The price is caution.** Over-refusal is 15% vs Claude's 4%: R19 and R23 were refused although the source was
   present, which is likely the training mix (one example in three taught `NOT_FOUND`). R09 was refused by Claude
   too, so it points at retrieval or the question, not the model. One held-out answer (R03) confused the 22%
   early-warning level with the 20% minimum.
4. **The safety properties held for every LLM:** no leaks, and no unanswerable question answered. The extractive
   baseline answered 2 of the 3, which is why it is a baseline and not a product.

**Decision it supports.** Cheap fine-tuning makes a small local model usable, with no per-call cost and data that
stays in-house: suitable for drafting or offline work. For supervisory answers, Claude's +14 points and lower
refusal rate still matter.

**Next experiment.** Reduce the share of `no_gold` examples (for example one in five) and re-measure
over-refusal; run the LLM judge on the close calls; repeat with two more seeds to see the spread.

## Limits (say these out loud in a review)

- **30 questions:** one question is 3.3 points, so differences of a few points are noise. With 7 held-out
  questions, read the held-out result as a direction, not a measurement.
- **One run, one seed.** Greedy decoding removes sampling noise, not training noise.
- **The judge is optional:** rules can miss correct paraphrases. Run the LLM judge on the replayed runs if
  the numbers are close.
- **Small vs large model:** the fine-tuned model runs on your own hardware (no per-call cost; data stays in the
  building) but is far weaker than Claude. That trade-off is the point of the experiment.
