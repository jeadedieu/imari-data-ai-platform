"""
Scoring answers generated elsewhere (on a Colab GPU) with the normal evaluation harness.

  Recorder     stands in for the model while the evaluation runs locally, and writes down the EXACT
               (system, prompt) each question produces: same retrieval, same clearance, same prompt.
  ReplayModel  later answers each prompt with the text the fine-tuned model generated for it.

Prompts are matched by a hash of their full text. If anything that shapes a prompt changes in between (the
document index, the embedder, the prompt wording), the hash no longer matches and the replay stops with an
error instead of scoring an answer to a different question.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from imari import llm


def key(system: str, prompt: str) -> str:
    return hashlib.sha256(f"{system}\x00{prompt}".encode()).hexdigest()


class Recorder:
    name = "recorder"
    model = "recorder"

    def __init__(self):
        self.rows: list[dict] = []
        self.item_id: str | None = None

    def complete(self, system: str, prompt: str) -> llm.Completion:
        self.rows.append({"item_id": self.item_id, "key": key(system, prompt),
                          "prompt": [{"role": "system", "content": system}, {"role": "user", "content": prompt}]})
        return llm.Completion(answer_placeholder(), "recorder", 0.0, 0.0)


def answer_placeholder() -> str:
    from imari.rag.answer import NOT_FOUND
    return NOT_FOUND


class ReplayModel:
    def __init__(self, path: str | Path):
        rows = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
        if not rows:
            raise llm.LLMError(f"no predictions in {path}")
        self.by_key = {r["key"]: r for r in rows}
        self.model = rows[0].get("model", Path(path).stem)
        self.name = f"replay:{self.model}"

    def complete(self, system: str, prompt: str) -> llm.Completion:
        row = self.by_key.get(key(system, prompt))
        if row is None:
            raise llm.LLMError("this prompt is not in the predictions file: the document index, the embedder or the "
                               "prompt changed after the evaluation pack was built. Rebuild the pack and regenerate.")
        return llm.Completion(row["text"], self.model, float(row.get("latency_ms", 0.0)), 0.0)
