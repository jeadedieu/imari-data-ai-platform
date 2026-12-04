"""
"Testing the tests": the simulator knows which errors it planted. After loading its data,
building the warehouse and running the rules, every planted error must be caught by the
rule designed for it, and no critical rule may flag a clean return.
Certification must FAIL CLOSED: a return no quality run has checked is never published.

Runs only against *_test databases (it empties them).
"""
from datetime import date, datetime

import pytest
from sqlalchemy import text

from imari import config, db, transform
from imari.pipeline import setup
from imari.quality import engine as dq
from imari.sources import returns_oltp
from simulator import bank_returns as sim

pytestmark = pytest.mark.integration
UNTIL = date(2024, 6, 30)
EXPECTED_RULE = {"missing": "RET-001", "missing_item": "RET-002", "unbalanced": "RET-004",
                 "npl_gt_loans": "RET-005", "unit_thousands": "RET-006", "stale_copy": "RET-008"}
CRITICAL = {"RET-001", "RET-002", "RET-004", "RET-005", "RET-006"}


@pytest.fixture(scope="module")
def flagged():
    if not (config.OLTP_DB_NAME.endswith("_test") and config.WAREHOUSE_DB_NAME.endswith("_test")):
        pytest.skip("integration tests only run against *_test databases")
    oltp, wh = db.oltp_engine(), db.warehouse_engine()
    sim.ensure_reference_data(oltp, UNTIL)
    with oltp.begin() as c:
        c.execute(text("TRUNCATE submission_event, submission_line, submission RESTART IDENTITY CASCADE"))
    setup(wh)
    with wh.begin() as c:
        c.execute(text("TRUNCATE raw.returns_submission, raw.returns_submission_line, raw.returns_submission_event"))
    for e in sim.build_events(UNTIL):
        if e.issue != "missing":
            try:
                sim.submit_return(oltp, e.code, e.period, e.lines, e.at, e.by)
            except sim.SubmissionRejected:
                pass
    returns_oltp.extract_and_load(oltp, wh)
    # Same order as the pipeline: build, run the quality rules, THEN build the certified marts.
    assert transform.run_dbt(["build", "--quiet", "--exclude", "marts"])
    run_id = dq.run(wh)
    assert transform.run_dbt(["build", "--quiet", "--select", "marts"])
    with wh.connect() as c:
        rows = c.execute(text("""
            SELECT rule_id, record_key ->> 'institution_code', (record_key ->> 'period_start')::date
            FROM meta.dq_failure WHERE run_id = :r AND record_key ? 'period_start'"""), {"r": run_id}).all()
    found: dict = {}
    for rule, code, period in rows:
        if sim.period_end(period) < UNTIL:        # only periods the simulation covered
            found.setdefault((code, period), set()).add(rule)
    return found


def test_every_planted_error_is_caught(flagged):
    truth = sim.planted_issues(UNTIL)
    truth = {k: v for k, v in truth.items() if sim.due_date(k[1]) < UNTIL or v != "missing"}
    missed = {k: v for k, v in truth.items() if EXPECTED_RULE[v] not in flagged.get(k, set())}
    assert truth, "the simulation should plant some errors"
    assert not missed, f"rules missed planted errors: {missed}"


def test_no_critical_rule_flags_a_clean_return(flagged):
    truth = sim.planted_issues(UNTIL)
    false_alarms = {k: v for k, v in flagged.items() if v & CRITICAL and k not in truth}
    assert not false_alarms, f"critical failures on clean returns: {false_alarms}"


def statuses(wh) -> dict:
    with wh.connect() as c:
        return dict(c.execute(text("SELECT quality_status, count(*) FROM intermediate.int_returns_quality_status "
                                   "GROUP BY 1")).all())


def published(wh, code, period) -> bool:
    with wh.connect() as c:
        return c.execute(text("SELECT count(*) FROM mart.fct_prudential_monthly WHERE institution_code = :c "
                              "AND period_start = :p"), {"c": code, "p": period}).scalar() == 1


def test_rejected_returns_are_never_published(flagged):
    wh = db.warehouse_engine()
    with wh.connect() as c:
        leaked = c.execute(text("""
            SELECT count(*) FROM mart.fct_prudential_monthly m JOIN intermediate.int_returns_quality_status q
            USING (institution_code, period_start) WHERE q.quality_status NOT IN ('certified', 'needs_review')
            """)).scalar()
    assert leaked == 0 and statuses(wh).get("rejected", 0) > 0


def test_a_return_no_run_has_checked_is_not_certified(flagged):
    """Regression: 'no failures found' used to mean 'certified' even when no run had checked
    the return (CI caught it on a fresh database). A resubmission arriving after the run must
    be unchecked, and its period must disappear from the mart until the next run."""
    oltp, wh = db.oltp_engine(), db.warehouse_engine()
    final = {}
    for ev in sim.build_events(UNTIL):
        final[(ev.code, ev.period)] = ev           # the version that ended up current
    e = next(ev for ev in final.values() if ev.issue is None and published(wh, ev.code, ev.period))
    sim.submit_return(oltp, e.code, e.period, e.lines, datetime(2024, 7, 20, 9, 0), "late.resubmission")
    returns_oltp.extract_and_load(oltp, wh)
    assert transform.run_dbt(["build", "--quiet", "--exclude", "marts"])
    assert transform.run_dbt(["build", "--quiet", "--select", "marts"])
    with wh.connect() as c:
        status = c.execute(text("SELECT quality_status FROM intermediate.int_returns_quality_status "
                                "WHERE institution_code = :c AND period_start = :p"),
                           {"c": e.code, "p": e.period}).scalar()
    assert status == "unchecked" and not published(wh, e.code, e.period)
    dq.run(wh)                                    # the next run checks it: published again
    assert transform.run_dbt(["build", "--quiet", "--select", "marts"])
    assert published(wh, e.code, e.period)


def test_a_critical_rule_that_errors_certifies_nothing(flagged):
    wh = db.warehouse_engine()
    broken = dq.Rule(id="RET-005", name="broken on purpose", requirement="REQ-05", dimension="Validity",
                     severity="critical", owner="x", steward="x", table="intermediate.int_returns_wide",
                     failed_when="no_such_column > 0", key=["institution_code", "period_start"], details=[])
    try:
        dq.run(wh, [broken])
        assert statuses(wh) == {"unchecked": sum(statuses(wh).values())}
    finally:
        dq.run(wh)                                # restore a complete run for later tests
