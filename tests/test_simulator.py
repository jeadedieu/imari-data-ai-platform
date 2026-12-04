"""The simulator must be deterministic and produce the problems Phase 2 has to catch."""
from datetime import date

import numpy as np

from simulator import bank_returns as sim


def test_same_history_every_time():
    a, b = sim.build_events(date(2023, 6, 30)), sim.build_events(date(2023, 6, 30))
    assert [(e.at, e.code, e.lines) for e in a] == [(e.at, e.code, e.lines) for e in b]


def test_extending_the_date_only_adds_events():
    short, long = sim.build_events(date(2023, 6, 30)), sim.build_events(date(2024, 6, 30))
    assert [(e.at, e.code) for e in long][: len(short)] == [(e.at, e.code) for e in short]


def test_true_figures_balance():
    f = sim.true_figures(sim.INSTITUTIONS[0], 10, np.random.default_rng(1))
    assert abs(f["TOTAL_ASSETS"] - f["TOTAL_LIABILITIES"] - f["TOTAL_EQUITY"]) < 0.02
    assert f["NPL"] < f["TOTAL_LOANS"] < f["TOTAL_ASSETS"]


def test_corruptions_break_the_intended_rule():
    rng = np.random.default_rng(3)
    good = sim.true_figures(sim.INSTITUTIONS[0], 5, rng)
    assert sim.corrupt(good, "npl_gt_loans", None, rng)["NPL"] > good["TOTAL_LOANS"]
    bad = sim.corrupt(good, "unbalanced", None, rng)
    assert abs(bad["TOTAL_ASSETS"] - bad["TOTAL_LIABILITIES"] - bad["TOTAL_EQUITY"]) > 1
    assert len(sim.corrupt(good, "missing_item", None, rng)) == len(good) - 1
