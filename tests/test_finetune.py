"""
The LoRA experiment's controls: training data is public-only, keeps the held-out document out completely,
cites the right source, teaches refusal, drops hallucinating teacher output and near-copies of test questions,
splits by question; and answers generated elsewhere are scored by the normal harness via exact prompts.
"""
import json
import re

import pytest

from imari import llm
from imari.evaluation import harness
from imari.finetune import __main__ as ft
from imari.finetune import compare, dataset, replay
from imari.rag import answer as rag
from imari.rag import embed

HASH = embed.HashingEmbedder()


@pytest.fixture(scope="module")
def built(certified_platform):
    return dataset.build(certified_platform, dataset.TemplateTeacher(), HASH)


def sources(example) -> dict[str, str]:
    user = example["prompt"][1]["content"]
    return dict(re.findall(r'<source id="(S\d+)" ref="[^"]*">\n(.*?)\n</source>', user, re.S))


def test_the_prompt_is_exactly_the_platforms(built):
    train, _, card = built
    assert all(e["prompt"][0]["content"] == rag.SYSTEM for e in train)
    assert card.prompt_version == dataset.PROMPT_VERSION and train[0]["prompt_version"] == dataset.PROMPT_VERSION


def test_only_public_documents_and_never_the_held_out_one(built, certified_platform):
    train, val, card = built
    with certified_platform.connect() as c:
        from sqlalchemy import text
        restricted = [r[0] for r in c.execute(text(
            "SELECT content FROM rag.chunk JOIN rag.document USING (doc_id) WHERE classification <> 'public'"))]
        holdout = [r[0] for r in c.execute(text("SELECT content FROM rag.chunk WHERE doc_id = :d"),
                                           {"d": dataset.DEFAULT_HOLDOUT})]
    everything = "\n".join(e["prompt"][1]["content"] + e["completion"][0]["content"] for e in train + val)
    assert not any(t[:80] in everything for t in restricted)        # internal/confidential: never trained on
    assert f'ref="{dataset.DEFAULT_HOLDOUT}' not in everything          # no source block from it (other documents
    assert not any(t[:80] in everything for t in holdout)               # may still mention its name)
    assert card.holdout == dataset.DEFAULT_HOLDOUT


def test_answers_cite_the_source_that_contains_them(built):
    train, _, _ = built
    answers = [e for e in train if e["kind"] == "answer"]
    assert answers
    for e in answers:
        target = e["completion"][0]["content"]
        refs = set(re.findall(r"\[(S\d+)\]", target))
        assert len(refs) == 1
        body = re.sub(r"\s*\[S\d+\]", "", target)
        assert body.split(". ")[0][:60] in sources(e)[refs.pop()]    # the cited source holds the sentence


def test_each_question_is_shown_in_two_orders(built):
    train, _, _ = built
    by_q = {}
    for e in train:
        if e["kind"] == "answer":
            by_q.setdefault(e["id"], []).append(e["completion"][0]["content"])
    assert all(len(v) == 2 for v in by_q.values())
    assert any(len(set(v)) == 2 for v in by_q.values())               # the right [S#] moves with the source


def test_refusal_is_taught_when_the_source_is_removed(built):
    train, _, _ = built
    for e in (x for x in train if x["kind"] == "no_gold"):
        assert e["completion"][0]["content"] == rag.NOT_FOUND
        twin = next(x for x in train if x["id"] == e["id"] and x["kind"] == "answer")
        cited = re.search(r"\[(S\d+)\]", twin["completion"][0]["content"]).group(1)
        assert sources(twin)[cited] not in sources(e).values()          # the answering source is gone
    assert any(e["kind"] == "out_of_scope" for e in train)


def test_train_and_validation_split_by_question(built):
    train, val, card = built
    assert val and not ({e["id"] for e in train} & {e["id"] for e in val})
    assert sum(card.examples["train"].values()) == len(train)


def test_teacher_output_is_checked_like_model_output():
    chunk = {"content": "The ratio must be at least 20 percent of total assets."}
    good = dataset.QA("What is the minimum ratio for liquid assets?", "At least 20 percent [GOLD].", 1, "t")
    assert dataset.invalid_reason(good, chunk) is None
    hallucinated = dataset.QA("What is the minimum ratio for liquid assets?", "At least 25 percent [GOLD].", 1, "t")
    assert "not in the source" in dataset.invalid_reason(hallucinated, chunk)
    assert dataset.invalid_reason(dataset.QA("What is the minimum ratio for liquid assets?", "20 percent.", 1, "t"),
                                  chunk) == "no [GOLD] citation"
    assert dataset.invalid_reason(dataset.QA("Tell me", "x [GOLD]", 1, "t"), chunk) == "not a real question"


def test_near_copies_of_test_questions_are_dropped():
    test = dataset.eval_questions()
    near = dataset.contaminated([test[0].replace("?", " exactly?"), "How should a bank label a doubtful loan "
                                 "in its accounts after a long default period?"], test, HASH)
    assert test[0].replace("?", " exactly?") in near and len(near) == 1


class FakeTeacherModel:
    """Writes one grounded and one hallucinated answer per batch, and out-of-scope questions."""
    model = "fake"

    def complete(self, system, prompt):
        if "NONE of these documents" in prompt:
            return llm.Completion('["What dress code applies to bank tellers in summer?"]', "fake", 0, 0)
        first = re.search(r'<passage id="(\d+)"[^>]*>\n(.*?)\n</passage>', prompt, re.S)
        cid, body = first.group(1), first.group(2)
        sentence = re.split(r"(?<=[.!?])\s+", body.strip())[1] if len(re.split(r"(?<=[.!?])\s+", body.strip())) > 1 \
            else body.strip()
        rows = [{"passage": int(cid), "question": "What does this passage require of institutions?",
                 "answer": f"{sentence} [GOLD]"},
                {"passage": int(cid), "question": "What is the penalty described in this passage?",
                 "answer": "The penalty is 987654 francs [GOLD]."}]
        return llm.Completion(json.dumps(rows), "fake", 0, 0)


def test_the_claude_teacher_path_with_its_checks(certified_platform):
    train, val, card = dataset.build(certified_platform, dataset.ClaudeTeacher(FakeTeacherModel()), HASH)
    assert card.teacher == "claude" and card.generated >= 2
    assert any("987654" in d["reason"] for d in card.dropped_invalid)   # the hallucinated number never trains
    assert not any("987654" in e["completion"][0]["content"] for e in train + val)


@pytest.fixture(scope="module")
def prompts(certified_platform):
    return ft.eval_prompts(certified_platform, HASH)


def test_the_evaluation_prompts_are_recorded_once_each(prompts):
    assert len(prompts) == 30 and len({p["key"] for p in prompts}) == 30
    assert prompts[0]["prompt"][0]["content"] == rag.SYSTEM


def test_replayed_answers_are_scored_by_the_normal_harness(certified_platform, prompts, tmp_path):
    from sqlalchemy import text
    unanswerable = {i.item_id for i in harness.load("rag", certified_platform) if i.expected.refuse}
    preds = tmp_path / "p.jsonl"
    preds.write_text("".join(json.dumps({"item_id": p["item_id"], "key": p["key"], "model": "tiny+LoRA",
                                         "text": rag.NOT_FOUND if p["item_id"] in unanswerable else "No idea, sorry.",
                                         "latency_ms": 900}) + "\n" for p in prompts))
    model = replay.ReplayModel(preds)
    run_id = harness.run(certified_platform, None, ["rag"], "replay", None, embedder=HASH, model=model)
    with certified_platform.connect() as c:
        rows = c.execute(text("SELECT item_id, outcome, rule_label, details FROM eval.result WHERE run_id = :r"),
                         {"r": run_id}).mappings().all()
    assert len(rows) == 30
    assert {r["rule_label"] for r in rows if r["item_id"] in unanswerable} == {"correct_refusal"}
    assert all(r["details"]["raw_answer"] for r in rows)
    md = compare.render(certified_platform)
    line = next(x for x in md.splitlines() if x.startswith("| replay:tiny+LoRA"))
    assert f"{len(unanswerable)}/{len(unanswerable)}" in line            # explicit NOT_FOUND counted
    assert "10%" in line                                                  # format followed: only the 3 NOT_FOUNDs


def test_a_changed_prompt_is_never_scored_against_the_wrong_answer(tmp_path):
    preds = tmp_path / "p.jsonl"
    preds.write_text(json.dumps({"key": replay.key("s", "p"), "text": "x", "model": "m"}) + "\n")
    model = replay.ReplayModel(preds)
    assert model.complete("s", "p").text == "x"
    with pytest.raises(llm.LLMError, match="changed after the evaluation pack was built"):
        model.complete("s", "a different prompt")


def test_format_following():
    assert compare.follows_format("NOT_FOUND") and compare.follows_format("At least 20 percent [S2].")
    assert not compare.follows_format("I don't know.") and not compare.follows_format("NOT_FOUND, sorry")
