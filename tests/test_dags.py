"""
DAG integrity tests: the DAGs load in real Airflow, have the intended shape, schedules and retry policy,
and stay isolated from Imari's dependencies. Needs Airflow (skipped otherwise); CI runs them in their own
job with Airflow installed from its official constraints:
    pytest --noconftest tests/test_dags.py
"""
import re
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("airflow")

DAGS = Path(__file__).resolve().parent.parent / "dags"
sys.path.insert(0, str(DAGS))


@pytest.fixture(scope="module")
def bag():
    from airflow.dag_processing.dagbag import DagBag
    return DagBag(dag_folder=str(DAGS))


def test_every_dag_loads_without_errors(bag):
    assert bag.import_errors == {}
    assert set(bag.dags) == {"imari_monthly_returns", "imari_platform_checks"}


def test_the_dag_files_import_only_airflow():
    """Imari runs in its own virtualenv; importing it here would drag dbt, fastembed... into the scheduler."""
    for f in DAGS.glob("*.py"):
        assert not re.search(r"^\s*(import|from)\s+(imari|simulator)\b", f.read_text(), re.M), f.name


def test_monthly_returns_runs_the_steps_in_order(bag):
    dag = bag.dags["imari_monthly_returns"]
    order = ["reporting_period", "simulate_source", "source_ready", "load_returns", "transform", "quality",
             "quality_gate", "build_marts", "publish_olap", "governance"]
    for up, down in zip(order, order[1:], strict=False):
        assert dag.get_task(down).upstream_task_ids == {up}, down
    assert dag.max_active_runs == 1 and not dag.catchup


def test_schedules(bag):
    monthly = bag.dags["imari_monthly_returns"].timetable
    assert monthly.expression == "0 6 16 * *" and str(monthly.timezone) == "Africa/Kigali"
    checks = bag.dags["imari_platform_checks"].timetable
    assert type(checks).__name__ == "AssetOrTimeSchedule"     # weekly, and when the marts are updated


def test_the_marts_asset_links_the_two_dags(bag):
    outlets = bag.dags["imari_monthly_returns"].get_task("build_marts").outlets
    assert [a.name for a in outlets] == ["imari_certified_marts"]


def test_retries_only_where_failures_are_transient(bag):
    monthly = bag.dags["imari_monthly_returns"]
    for t in ("load_returns", "publish_olap"):                 # network / database: retry with backoff
        task = monthly.get_task(t)
        assert task.retries >= 3 and task.retry_exponential_backoff
    for t in ("quality", "quality_gate", "governance"):        # deterministic: a retry gives the same answer
        assert monthly.get_task(t).retries == 0
    assert bag.dags["imari_platform_checks"].get_task("refresh_worldbank").retries >= 3


def test_every_task_raises_an_alert_on_failure(bag):
    for dag in bag.dags.values():
        for task in dag.tasks:
            callbacks = task.on_failure_callback
            callbacks = callbacks if isinstance(callbacks, list) else [callbacks]
            assert any(getattr(c, "__name__", "") == "raise_alert" for c in callbacks), task.task_id


def test_the_source_sensor_does_not_hold_a_worker_while_waiting(bag):
    sensor = bag.dags["imari_monthly_returns"].get_task("source_ready")
    assert sensor.mode == "reschedule" and sensor.trigger_rule == "none_failed"


def test_the_reporting_period(bag):
    fn = bag.dags["imari_monthly_returns"].get_task("reporting_period").python_callable
    assert fn(params={"period": "2026-03"}) == "2026-03"
    assert fn(params={"period": ""}, logical_date=datetime(2026, 12, 16, 6)) == "2026-11"
    assert fn(params={"period": ""}, logical_date=datetime(2027, 1, 16, 6)) == "2026-12"   # across a year
    manual = SimpleNamespace(run_after=datetime(2026, 3, 2))
    assert fn(params={"period": ""}, logical_date=None, dag_run=manual) == "2026-02"


def test_the_period_param_is_validated(bag):
    pattern = re.compile(bag.dags["imari_monthly_returns"].params.get_param("period").schema["pattern"])
    assert pattern.match("2026-09") and pattern.match("")
    assert not pattern.match("2026-13") and not pattern.match("2026-9") and not pattern.match("'; rm -rf /")


def test_the_failure_callback_records_a_critical_alert(monkeypatch):
    import imari_common
    seen = {}
    monkeypatch.setattr(imari_common.subprocess, "run", lambda cmd, **kw: seen.update(cmd=cmd, **kw))
    ti = SimpleNamespace(dag_id="imari_monthly_returns", task_id="load_returns", try_number=4)
    imari_common.raise_alert({"ti": ti, "exception": ConnectionError("db down")})
    cmd = seen["cmd"]
    assert cmd[1:5] == ["-m", "imari.ops", "alert", "--severity"] and "critical" in cmd
    assert "imari_monthly_returns.load_returns" in cmd and "4 attempt(s)" in cmd[-1] and seen["cwd"]
