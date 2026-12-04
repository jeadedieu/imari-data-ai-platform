"""
Simulates supervised institutions submitting monthly returns to the returns system.

Every submission goes through imari.returns_service.submit_return(), exactly as a real
bank's upload would: one transaction per return, new versions for corrections, and the
database rejecting impossible values.

Institutions are FICTIONAL. All figures are synthetic, in RWF millions.

Built-in problems (the data quality programme in Phase 2 has to catch them):
  late submissions, missing returns, rejected uploads (negative values), corrected
  resubmissions, figures typed in thousands instead of millions, bad loans larger than
  total loans, balance sheets that don't balance, missing line items, and "stale" returns
  copied from the previous month. Some errors are corrected by a resubmission; some are not.

Deterministic: each institution-month uses its own fixed random seed, so the same
history is produced every time, and running again with a later --until only ADDS events.

Run:  python -m simulator.bank_returns                    (up to today)
      python -m simulator.bank_returns --until 2026-06-30 (up to a chosen date)
"""
from __future__ import annotations

import argparse
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone

import numpy as np
from sqlalchemy import text

from imari import config, db
from imari.returns_service import SubmissionRejected, submit_return

log = logging.getLogger("simulator")

SEED = 7
FIRST_PERIOD = date(2022, 1, 1)
KIGALI = timezone(timedelta(hours=2))

# code, name, type, licensed_on, total assets Jan 2022 (RWF m), base NPL ratio, risk_trend
INSTITUTIONS = [
    ("B001", "Akagera Commercial Bank", "commercial_bank", date(1998, 3, 1), 1_450_000, 0.035, 0.0),
    ("B002", "Virunga Bank", "commercial_bank", date(2003, 7, 15), 980_000, 0.042, 0.0),
    ("B003", "Nyungwe Trust Bank", "commercial_bank", date(2008, 1, 10), 640_000, 0.050, 0.0006),
    ("B004", "Kivu Lakeside Bank", "commercial_bank", date(2011, 5, 2), 410_000, 0.047, 0.0),
    ("B005", "Muhabura Development Bank", "commercial_bank", date(2001, 9, 20), 365_000, 0.061, 0.0),
    ("B006", "Isango Digital Bank", "commercial_bank", date(2019, 2, 1), 150_000, 0.030, 0.0012),
    ("B007", "Gishwati Merchant Bank", "commercial_bank", date(2014, 11, 3), 290_000, 0.055, 0.0),
    ("B008", "Rusizi Cooperative Bank", "commercial_bank", date(2009, 4, 18), 220_000, 0.066, 0.0),
    ("M001", "Ubumwe Microfinance", "microfinance", date(2012, 6, 1), 38_000, 0.072, 0.0),
    ("M002", "Inyange Savings & Credit", "microfinance", date(2016, 8, 8), 24_000, 0.081, 0.0),
    ("M003", "Agaciro Microfinance", "microfinance", date(2018, 3, 30), 17_500, 0.069, 0.0),
    ("M004", "Twiyubake Microfinance", "microfinance", date(2020, 10, 12), 9_800, 0.090, 0.0),
]

# item_code, name, description, category, can_be_negative
REPORT_ITEMS = [
    ("TOTAL_ASSETS", "Total assets", "Everything the institution owns.", "asset", False),
    ("TOTAL_LOANS", "Gross loans", "Loans to customers before provisions.", "asset", False),
    ("NPL", "Non-performing loans", "Loans more than 90 days past due.", "asset", False),
    ("LIQUID_ASSETS", "Liquid assets", "Cash, central bank balances and other quickly sellable assets.",
     "asset", False),
    ("TOTAL_DEPOSITS", "Customer deposits", "Money held for customers.", "liability", False),
    ("TOTAL_LIABILITIES", "Total liabilities", "Everything the institution owes, including deposits.",
     "liability", False),
    ("TOTAL_EQUITY", "Total equity", "Owners' funds: total assets minus total liabilities.", "equity", False),
    ("TIER1_CAPITAL", "Tier 1 capital", "Core capital that absorbs losses.", "capital", False),
    ("RISK_WEIGHTED_ASSETS", "Risk-weighted assets", "Assets weighted by their credit, market and "
     "operational risk.", "capital", False),
    ("NET_INCOME", "Net income (month)", "Profit or loss for the month.", "income", True),
]

ISSUE_RATES = {
    "missing": 0.015,          # never submitted
    "rejected_first": 0.02,    # first upload rejected by the database (negative value)
    "error_corrected": 0.06,   # first version wrong, corrected by a resubmission
    "error_kept": 0.025,       # wrong, and never corrected
    "late": 0.10,              # submitted after the due date
}
ERROR_TYPES = ["unit_thousands", "npl_gt_loans", "unbalanced", "missing_item", "stale_copy"]


@dataclass
class Event:
    at: datetime
    code: str
    period: date
    lines: dict[str, float] = field(default_factory=dict)
    by: str = "reporting.officer"
    issue: str | None = None        # ground truth: the problem planted in THIS version, if any


def month_add(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, 1)


def period_end(p: date) -> date:
    return month_add(p, 1) - timedelta(days=1)


def due_date(p: date) -> date:
    return period_end(p) + timedelta(days=15)


def true_figures(inst: tuple, t: int, rng: np.random.Generator) -> dict[str, float]:
    """The institution's real balance sheet in month t (all internally consistent)."""
    _, _, _, _, assets0, npl0, trend = inst
    assets = assets0 * (1.009 ** t) * rng.normal(1, 0.006)
    loans = assets * rng.uniform(0.56, 0.64)
    risk_months = max(0, t - 36)                          # trend starts in January 2025
    npl_ratio = max(0.01, npl0 + trend * risk_months + rng.normal(0, 0.003))
    liabilities = assets * rng.uniform(0.84, 0.88)
    equity = assets - liabilities
    figures = {
        "TOTAL_ASSETS": assets,
        "TOTAL_LOANS": loans,
        "NPL": loans * npl_ratio,
        "LIQUID_ASSETS": assets * rng.uniform(0.20, 0.30),
        "TOTAL_DEPOSITS": liabilities * rng.uniform(0.78, 0.86),
        "TOTAL_LIABILITIES": liabilities,
        "TOTAL_EQUITY": equity,
        "TIER1_CAPITAL": equity * rng.uniform(0.86, 0.94),
        "RISK_WEIGHTED_ASSETS": assets * rng.uniform(0.62, 0.72),
        "NET_INCOME": assets * rng.normal(0.0014, 0.0006),
    }
    return {k: round(float(v), 2) for k, v in figures.items()}


def corrupt(lines: dict[str, float], kind: str, previous: dict[str, float] | None,
            rng: np.random.Generator) -> dict[str, float]:
    bad = dict(lines)
    if kind == "unit_thousands":                          # typed in RWF thousands, not millions
        item = str(rng.choice(["TOTAL_LOANS", "TOTAL_DEPOSITS", "LIQUID_ASSETS"]))
        bad[item] = round(bad[item] * 1000, 2)
    elif kind == "npl_gt_loans":                          # digits swapped / wrong cell
        bad["NPL"] = round(bad["TOTAL_LOANS"] * rng.uniform(1.05, 1.4), 2)
    elif kind == "unbalanced":                            # assets != liabilities + equity
        bad["TOTAL_EQUITY"] = round(bad["TOTAL_EQUITY"] * rng.uniform(0.6, 0.85), 2)
    elif kind == "missing_item":
        bad.pop(str(rng.choice(["LIQUID_ASSETS", "TIER1_CAPITAL", "RISK_WEIGHTED_ASSETS"])))
    elif kind == "stale_copy" and previous:               # last month's return sent again
        bad = dict(previous)
    return bad


def build_events(until: date) -> list[Event]:
    """Every submission attempt from FIRST_PERIOD up to `until`, in time order."""
    events: list[Event] = []
    for idx, inst in enumerate(INSTITUTIONS):
        code = inst[0]
        previous: dict[str, float] | None = None
        t = 0
        period = FIRST_PERIOD
        while period_end(period) < until:
            rng = np.random.default_rng([SEED, idx, period.year, period.month])
            figures = true_figures(inst, t, rng)
            u = rng.random(6)
            # when is it submitted?
            if u[0] < ISSUE_RATES["late"]:
                day = due_date(period) + timedelta(days=int(rng.integers(1, 21)))
            else:
                day = period_end(period) + timedelta(days=int(rng.integers(3, 15)))
            at = datetime.combine(day, time(int(rng.integers(8, 18)), int(rng.integers(0, 60))), KIGALI)

            if u[1] < ISSUE_RATES["missing"]:
                events.append(Event(at, code, period, {}, issue="missing"))  # never arrives (not submitted)
            elif u[2] < ISSUE_RATES["rejected_first"]:
                bad = dict(figures)
                bad["TOTAL_LOANS"] = -bad["TOTAL_LOANS"]
                events.append(Event(at, code, period, bad, issue="rejected_negative"))
                events.append(Event(at + timedelta(days=int(rng.integers(1, 4))), code, period, figures))
            elif u[3] < ISSUE_RATES["error_corrected"]:
                kind = ERROR_TYPES[int(rng.integers(len(ERROR_TYPES)))]
                events.append(Event(at, code, period, corrupt(figures, kind, previous, rng), issue=kind))
                events.append(Event(at + timedelta(days=int(rng.integers(2, 12))), code, period, figures,
                                    by="reporting.manager"))
            elif u[4] < ISSUE_RATES["error_kept"]:
                kind = ERROR_TYPES[int(rng.integers(len(ERROR_TYPES)))]
                events.append(Event(at, code, period, corrupt(figures, kind, previous, rng), issue=kind))
            else:
                events.append(Event(at, code, period, figures))
            previous = figures
            period = month_add(period, 1)
            t += 1
    cutoff = datetime.combine(until, time(23, 59, 59), KIGALI)
    return sorted((e for e in events if e.at <= cutoff), key=lambda e: (e.at, e.code))


def planted_issues(until: date) -> dict[tuple[str, date], str]:
    """Ground truth: the problem left in each return's FINAL version (for testing the rules)."""
    final: dict[tuple[str, date], Event] = {}
    for e in build_events(until):
        if e.issue == "rejected_negative":
            continue                                        # never saved
        final[(e.code, e.period)] = e                       # later versions replace earlier ones
    return {k: e.issue for k, e in final.items() if e.issue}


def ensure_reference_data(engine, until: date) -> None:
    db.run_sql_file(engine, config.SQL_DIR / "oltp" / "001_schema.sql")
    with engine.begin() as conn:
        for code, name, kind, licensed, *_ in INSTITUTIONS:
            conn.execute(text("""
                INSERT INTO institution (code, name, institution_type, licensed_on, updated_at)
                VALUES (:c, :n, :k, :l, :u) ON CONFLICT (code) DO NOTHING"""),
                {"c": code, "n": name, "k": kind, "l": licensed, "u": datetime(2022, 1, 1, tzinfo=KIGALI)})
        for code, name, desc, cat, neg in REPORT_ITEMS:
            conn.execute(text("""
                INSERT INTO report_item (item_code, name, description, category, can_be_negative)
                VALUES (:c, :n, :d, :k, :neg) ON CONFLICT (item_code) DO NOTHING"""),
                {"c": code, "n": name, "d": desc, "k": cat, "neg": neg})
        p = FIRST_PERIOD
        while p <= until:
            conn.execute(text("""
                INSERT INTO reporting_period (period_start, period_end, due_date) VALUES (:s, :e, :d)
                ON CONFLICT (period_start) DO NOTHING"""), {"s": p, "e": period_end(p), "d": due_date(p)})
            p = month_add(p, 1)


def main() -> None:
    parser = argparse.ArgumentParser(description="Simulate monthly returns submissions.")
    parser.add_argument("--until", type=date.fromisoformat, default=date.today(),
                        help="simulate everything submitted up to this date (default: today)")
    args = parser.parse_args()
    config.setup_logging()

    engine = db.oltp_engine()
    ensure_reference_data(engine, args.until)
    with engine.connect() as conn:
        last = conn.execute(text("SELECT max(occurred_at) FROM submission_event")).scalar()

    events = [e for e in build_events(args.until)
              if e.issue != "missing" and (last is None or e.at > last)]
    accepted = rejected = 0
    for e in events:
        try:
            submit_return(engine, e.code, e.period, e.lines, e.at, e.by)
            accepted += 1
        except SubmissionRejected:
            rejected += 1
    log.info("submitted %d returns, %d rejected by the database (up to %s)", accepted, rejected, args.until)


if __name__ == "__main__":
    main()
