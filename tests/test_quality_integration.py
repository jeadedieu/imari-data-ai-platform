"""
"Testing the tests": the simulator knows which errors it planted. After loading its data,
building the warehouse and running the rules, every planted error must be caught by the
rule designed for it, and no critical rule may flag a clean return.

Runs only against *_test databases (it empties them).
"""
from datetime import date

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
    assert transform.run_dbt(["build", "--quiet"])
    run_id = dq.run(wh)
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
