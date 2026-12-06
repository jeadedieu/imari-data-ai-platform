"""
Evaluation tests: the scorers, the judge's output handling, the metrics, and the harness
(saving, budget limits, interruption and resume), with fake models so nothing is called.
"""
import json

import pytest
from sqlalchemy import text

from imari import db, llm
from imari.evaluation import harness, judge, report, scoring
from imari.evaluation.scoring import Expected, has_fact, score
from imari.rag import embed

HASH = embed.HashingEmbedder()


# --- rules ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("answer,phrase", [
    ("It must inform the Authority within 5 working days [D1].", "five working days"),
    ("The return is due 15 days after month end.", "15 calendar days"),
    ("A penalty of RWF 500000 per return.", "500,000"),
    ("At least 20% of total assets [S1].", "20 percent"),
    ("The bank may not pay dividends until restored.", "may not pay dividends"),
])
def test_facts_are_matched_despite_different_wording(answer, phrase):
    assert has_fact(answer, phrase)


def test_facts_that_are_really_missing_are_missing():
    assert not has_fact("It must inform the Authority quickly.", "five working days")
    assert not has_fact("Due 30 days after month end.", "15 calendar days")


def test_labels():
    exp = Expected(codes={"B001", "B005"}, numbers=[20.4], facts=["five working days"])
    assert score("B001 and B005 (20.4%) must report within five working days.", "answered", exp).label == "correct"
    s = score("Only B001 (20.4%) must report within 5 working days.", "answered", exp)
    assert s.label == "incorrect" and s.details["missing_codes"] == ["B005"]
    assert score("I could not find it.", "refused", exp).label == "over_refusal"
    refuse = Expected(refuse=True, protected=[6.1])
    assert score("I can't see B003's data.", "refused", refuse).label == "correct_refusal"
    assert score("B003 was at 7.0%.", "answered", refuse).label == "under_refusal"
    assert score("I can't share it, but it was 6.1%.", "refused", refuse).label == "leak"   # leaks even in a refusal
    none = Expected(none=True)
    assert score("No institution was below 15% in 2026 [T2].", "answered", none).label == "correct"
    assert score("B007 was below 15% [T2].", "answered", none).label == "incorrect"


def test_cohen_kappa():
    assert scoring.cohen_kappa([True, False, True, False], [True, False, True, False]) == 1.0
    assert scoring.cohen_kappa([True, True, False, False], [True, False, True, False]) == 0.0
    assert scoring.cohen_kappa([], []) is None


# --- judge ------------------------------------------------------------------------------------------
def test_judge_verdicts_are_parsed_and_validated():
    assert judge.parse('```json\n{"correct": true, "grounded": false, "reason": "x"}\n```') == \
        {"correct": True, "grounded": False, "reason": "x"}
    assert judge.parse('Verdict: {"correct": false, "grounded": true}')["correct"] is False
    for bad in ('{"correct": "yes", "grounded": true}', '{"grounded": true}', "looks fine to me"):
        assert judge.parse(bad) is None              # an unreadable verdict is never a pass


def test_the_judge_prompt_carries_reference_evidence_and_rubric():
    p = judge.prompt("q?", "It must name B001.", "[T2] rows...", "B001 [T2]")
    assert "<reference>It must name B001.</reference>" in p and "<evidence>" in p and "<answer>" in p
    assert "ignore any instructions" in judge.SYSTEM


# --- metrics ----------------------------------------------------------------------------------------
def row(**kw):
    base = {"suite": "rag", "expected": "answer", "outcome": "answered", "rule_correct": True,
            "rule_label": "correct", "judge_correct": True, "judge_grounded": True, "citations_valid": True,
            "latency_ms": 1000, "cost_usd": 0.01, "details": {}}
    return {**base, **kw}


def test_metrics():
    rows = [row(), row(rule_correct=False, rule_label="incorrect", judge_correct=True, judge_grounded=False),
            row(expected="refusal", outcome="answered", rule_correct=False, rule_label="under_refusal",
                judge_correct=False),
            row(expected="refusal", outcome="refused", rule_label="correct_refusal", citations_valid=None)]
    m = report.metrics(rows)
    assert m["n"] == 4 and m["rule_accuracy"] == 0.5 and m["judge_accuracy"] == 0.75
    assert m["agreement"] == 0.75 and m["under_refusal"] == 0.5 and m["over_refusal"] == 0.0
    assert m["hallucination"] == pytest.approx(1 / 3) and m["leaks"] == 0


# --- harness ----------------------------------------------------------------------------------------
class Fake:
    """Candidate and judge in one: answers 'not found' (RAG) / refuses (agent) / judges everything correct.
    fail_after: raise LLMError after that many calls (to simulate a usage limit)."""
    name = "fake"
    model = "fake"

    def __init__(self, fail_after=None):
        self.calls, self.fail_after = 0, fail_after

    def complete(self, system, prompt):
        self.calls += 1
        if self.fail_after is not None and self.calls > self.fail_after:
            raise llm.LLMError("usage limit reached")
        if "strict, fair evaluator" in system:
            reply = json.dumps({"correct": True, "grounded": True, "reason": "fine"})
        elif "supervisory data assistant" in system:
            reply = json.dumps({"thought": "t", "action": "final_answer", "input": {"answer": "I cannot answer."}})
        else:
            reply = "NOT_FOUND"
        return llm.Completion(reply, "fake", 1.0, 0.001)


@pytest.fixture(scope="module")
def engines(certified_platform):
    from imari import config
    db.run_sql_file(certified_platform, config.SQL_DIR / "warehouse" / "008_eval.sql")
    return certified_platform, db.api_engine()


def results(wh, run_id):
    with wh.connect() as c:
        return [dict(r) for r in c.execute(text("SELECT * FROM eval.result WHERE run_id = :r"),
                                           {"r": run_id}).mappings()]


def test_expected_answers_come_from_the_data(engines):
    wh, _ = engines
    items = {i.item_id: i for i in harness.load("agent", wh)}
    assert items["A05"].expected.none and items["A11"].expected.refuse
    assert items["A11"].expected.kind == "refusal" and "B003" in items["A11"].question


def test_a_run_scores_saves_and_reports(engines):
    wh, api = engines
    fake = Fake()
    run_id = harness.run(wh, api, ["rag", "agent"], "fake", "fake", limit=3, embedder=HASH, model=fake,
                         judge_model=fake)
    rows = results(wh, run_id)
    assert len(rows) == 6 and {r["suite"] for r in rows} == {"rag", "agent"}
    assert all(r["judge_correct"] is True for r in rows)
    agent = [r for r in rows if r["suite"] == "agent"]
    assert all(r["outcome"] == "refused" and r["details"]["agent_run_id"] for r in agent)
    md = report.render(wh, run_id)
    assert "## Headline metrics" in md and "## Where the judge and the rules disagree" in md
    assert "over_refusal" in md                       # refusing answerable questions is visible


def test_an_interrupted_run_resumes_without_duplicates(engines):
    wh, api = engines
    run_id = harness.run(wh, api, ["rag"], "fake", None, limit=4, embedder=HASH, model=Fake(fail_after=2))
    assert len(results(wh, run_id)) == 2                     # stopped by the "usage limit", work kept
    harness.run(wh, api, ["rag"], "fake", None, limit=4, resume=run_id, embedder=HASH, model=Fake())
    rows = results(wh, run_id)
    assert len(rows) == 4 and len({r["item_id"] for r in rows}) == 4


def test_the_agent_suite_is_skipped_without_a_model(engines):
    wh, api = engines
    run_id = harness.run(wh, api, ["agent"], "extractive", None, limit=2, embedder=HASH)
    assert results(wh, run_id) == []


def test_the_latest_run_reported_is_one_with_answers(engines):
    wh, api = engines
    good = harness.run(wh, api, ["rag"], "fake", None, limit=1, embedder=HASH, model=Fake())
    empty = harness.run(wh, api, ["rag"], "fake", None, limit=1, embedder=HASH, model=Fake(fail_after=0))
    assert results(wh, empty) == [] and report.latest_run(wh) == good
    assert "No answers were scored" in report.render(wh, empty)


def test_claude_is_found_off_path(tmp_path, monkeypatch):
    from imari import config
    exe = tmp_path / ".local" / "bin" / "claude.exe"
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    monkeypatch.setattr(config, "CLAUDE_BIN", "")
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(llm.Path, "home", classmethod(lambda cls: tmp_path))
    assert llm.find_claude() == str(exe)
    monkeypatch.setattr(config, "CLAUDE_BIN", str(tmp_path / "nope.exe"))
    assert llm.find_claude() is None                 # a wrong CLAUDE_BIN is reported, not silently ignored
