"""
Operational checks used by the Airflow DAGs: source readiness, the monthly quality gate (pipeline problem
vs data problem), freshness, and alerts (a broken webhook must not lose an alert).
"""
from datetime import date

import pytest
import requests
from sqlalchemy import text

from imari import config, db, ops


@pytest.fixture(scope="module")
def wh(certified_platform):
    db.run_sql_file(certified_platform, config.SQL_DIR / "warehouse" / "009_ops.sql")
    return certified_platform


def verdicts(wh, period):
    with wh.connect() as c:
        return dict(c.execute(text("""
            SELECT e.institution_code,
                   CASE WHEN NOT e.received THEN 'missing' ELSE q.quality_status END
            FROM intermediate.int_expected_returns e
            LEFT JOIN intermediate.int_returns_quality_status q USING (institution_code, period_start)
            WHERE e.period_start = :p"""), {"p": period}).all())


def last_alert(wh):
    with wh.connect() as c:
        return c.execute(text("SELECT * FROM meta.pipeline_alert ORDER BY alert_id DESC LIMIT 1")).mappings().one()


def a_period(wh, problems: bool) -> date:
    """A month in the test data with (or without) rejected/missing returns."""
    with wh.connect() as c:
        return c.execute(text(f"""
            SELECT e.period_start FROM intermediate.int_expected_returns e
            LEFT JOIN intermediate.int_returns_quality_status q USING (institution_code, period_start)
            WHERE e.period_start <= DATE '2023-05-01'
            GROUP BY 1 HAVING bool_or(NOT e.received OR q.quality_status = 'rejected') = {problems}
            ORDER BY 1 DESC LIMIT 1""")).scalar_one()


def test_the_source_is_ready_only_for_months_with_returns(wh):
    ok, why = ops.source_ready(db.oltp_engine(), date(2023, 3, 1))
    assert ok and "institutions have submitted" in why
    assert not ops.source_ready(db.oltp_engine(), date(2031, 1, 1))[0]


def test_an_unreachable_source_is_not_ready_rather_than_a_crash():
    from sqlalchemy import create_engine
    ok, why = ops.source_ready(create_engine("postgresql+psycopg://nobody:x@127.0.0.1:1/none"), date(2023, 3, 1))
    assert not ok and "not reachable" in why


def test_a_clean_month_passes_with_an_info_alert(wh):
    p = a_period(wh, problems=False)
    result = ops.quality_gate(wh, p)
    assert result["ok"] and not result.get("rejected") and not result.get("missing")
    assert last_alert(wh)["severity"] == "info"


def test_bad_or_missing_returns_are_a_data_problem_not_a_pipeline_failure(wh):
    p = a_period(wh, problems=True)
    expected = verdicts(wh, p)
    result = ops.quality_gate(wh, p)
    assert result["ok"]                                       # the run continues: the rest is published
    flagged = set(result.get("rejected", [])) | set(result.get("missing", []))
    assert flagged == {k for k, v in expected.items() if v in ("rejected", "missing")} and flagged
    a = last_alert(wh)
    assert a["severity"] == "warning" and a["period_start"] == p
    assert all(code in a["message"] for code in flagged)     # supervisors see who to follow up with


def test_unchecked_returns_fail_the_gate(wh):
    """A newer quality run that checked nothing: every return is 'unchecked' -> critical, stop the run."""
    p = a_period(wh, problems=False)
    with wh.begin() as c:
        run_id = c.execute(text("INSERT INTO meta.dq_run (finished_at, rules_run, rules_errored) "
                                "VALUES (now(), 0, 0) RETURNING run_id")).scalar_one()
    try:
        result = ops.quality_gate(wh, p)
        assert not result["ok"] and result["unchecked"]
        assert last_alert(wh)["severity"] == "critical"
    finally:
        with wh.begin() as c:
            c.execute(text("DELETE FROM meta.dq_run WHERE run_id = :r"), {"r": run_id})


def test_a_month_with_nothing_expected_fails_closed(wh):
    result = ops.quality_gate(wh, date(2031, 1, 1))
    assert not result["ok"] and last_alert(wh)["severity"] == "critical"


def test_freshness(wh):
    with wh.connect() as c:
        newest = c.execute(text("SELECT max(period_start) FROM mart.fct_prudential_monthly")).scalar_one()
        due = c.execute(text("SELECT due_date FROM intermediate.int_expected_returns WHERE period_start = :p "
                             "LIMIT 1"), {"p": newest}).scalar_one()
    assert ops.freshness(wh, today=due)["ok"]                # still within the grace period
    later = ops.freshness(wh, today=date(2031, 1, 1))         # long after: newer months were due
    assert not later["ok"] and last_alert(wh)["severity"] == "warning" and "stale" in last_alert(wh)["message"]


def test_a_broken_webhook_does_not_lose_the_alert(wh, monkeypatch):
    def broken(*a, **k):
        raise requests.ConnectionError("webhook down")
    monkeypatch.setattr(ops, "ALERT_WEBHOOK_URL", "https://example.invalid/hook")
    monkeypatch.setattr(ops.requests, "post", broken)
    alert_id = ops.alert(wh, "critical", "test.task", "it broke")
    assert last_alert(wh)["alert_id"] == alert_id
    assert ops.open_alerts(wh)[0]["alert_id"] == alert_id
