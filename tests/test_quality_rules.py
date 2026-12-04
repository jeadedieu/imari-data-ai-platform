"""Unit tests for the rules registry and engine (no database needed)."""
import re

import pytest
import yaml

from imari import config
from imari.quality import engine


def test_registry_is_valid():
    rules = engine.load_rules()
    assert len(rules) >= 10
    assert {r.dimension for r in rules} <= engine.DIMENSIONS


def test_every_rule_traces_to_a_documented_requirement():
    doc = (config.ROOT / "docs" / "data-quality" / "requirements.md").read_text(encoding="utf-8")
    documented = set(re.findall(r"\| (REQ-\d+) \|", doc))
    missing = {r.id: r.requirement for r in engine.load_rules() if r.requirement not in documented}
    assert not missing, f"rules pointing to undocumented requirements: {missing}"


def _write(tmp_path, rule):
    p = tmp_path / "rules.yml"
    p.write_text(yaml.safe_dump({"rules": [rule]}))
    return p


GOOD = {"id": "X-1", "name": "n", "requirement": "REQ-01", "dimension": "Validity", "severity": "critical",
        "owner": "o", "steward": "s", "table": "t", "failed_when": "x < 0", "key": ["id"]}


@pytest.mark.parametrize("bad, message", [
    ({"dimension": "Prettiness"}, "unknown dimension"),
    ({"severity": "meh"}, "unknown severity"),
    ({"owner": None}, "missing"),
])
def test_invalid_rules_are_rejected(tmp_path, bad, message):
    with pytest.raises(ValueError, match=message):
        engine.load_rules(_write(tmp_path, {**GOOD, **bad}))


def test_failure_keys_become_json():
    assert engine._json(["a", "b"]) == "jsonb_build_object('a', a, 'b', b)"
    assert engine._json([]) == "NULL::jsonb"
