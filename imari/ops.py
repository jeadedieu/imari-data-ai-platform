"""
Operational checks and alerts for the orchestrated pipeline. Airflow calls these as commands, so the
DAG files stay thin and the logic is tested with the rest of the platform.

  python -m imari.ops source-ready  --period 2026-10   exit 0 when the returns system is reachable and has
                                                       returns for that month (an Airflow sensor polls this)
  python -m imari.ops quality-gate  --period 2026-10   per-institution verdict for the month; raises alerts;
                                                       fails (exit 1) only if returns were left unchecked
  python -m imari.ops freshness                        alerts if the certified marts lag the closed periods
  python -m imari.ops simulate      --period 2026-10   DEMO ONLY: banks submit that month's returns
  python -m imari.ops alert --severity critical --source x.y --message "..."   (used by task-failure callbacks)
  python -m imari.ops alerts                           list open alerts

Two kinds of problem, handled differently:
  * a PIPELINE problem (a task fails, returns were not checked) stops the run and pages the data team;
  * a DATA problem (a bank's return breaks a rule or is missing) does NOT stop the run: that return is kept
    out of the marts (fail closed, per return), everyone else's data is published, and supervisors are
    alerted to follow up with the bank.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import date, timedelta

import requests
from sqlalchemy import text
from sqlalchemy.engine import Engine

from imari import config, db

log = logging.getLogger("ops")
ALERT_WEBHOOK_URL = os.environ.get("ALERT_WEBHOOK_URL", "")   # Slack/Teams-style incoming webhook (optional)
FRESHNESS_GRACE_DAYS = 5                                       # after the due date, before data counts as late


def month(s: str) -> date:
    y, m = s.split("-")[:2]
    return date(int(y), int(m), 1)


# --- alerts ---------------------------------------------------------------------------------------------
def alert(wh: Engine, severity: str, source: str, message: str, period: date | None = None,
          details: dict | None = None) -> int:
    with wh.begin() as conn:
        alert_id = conn.execute(text(
            "INSERT INTO meta.pipeline_alert (severity, source, period_start, message, details) "
            "VALUES (:s, :src, :p, :m, CAST(:d AS jsonb)) RETURNING alert_id"),
            {"s": severity, "src": source, "p": period, "m": message, "d": json.dumps(details or {}, default=str)}
        ).scalar_one()
    (log.error if severity == "critical" else log.warning if severity == "warning" else log.info)(
        "ALERT %s [%s] %s", severity.upper(), source, message)
    if ALERT_WEBHOOK_URL and severity != "info":
        try:                                     # best effort: a broken webhook must not hide the alert row
            requests.post(ALERT_WEBHOOK_URL, json={"text": f"[Imari {severity.upper()}] {source}: {message}"},
                          timeout=10).raise_for_status()
        except requests.RequestException as exc:
            log.warning("alert saved, but the webhook failed: %s", exc)
    return alert_id


def open_alerts(wh: Engine, limit: int = 20) -> list[dict]:
    with wh.connect() as conn:
        return [dict(r) for r in conn.execute(text(
            "SELECT alert_id, raised_at, severity, source, period_start, message FROM meta.pipeline_alert "
            "WHERE acknowledged_at IS NULL ORDER BY raised_at DESC, alert_id DESC LIMIT :n"), {"n": limit}).mappings()]


# --- checks ---------------------------------------------------------------------------------------------
def source_ready(oltp: Engine, period: date) -> tuple[bool, str]:
    """The source system is up and the month exists and has returns (from at least one institution)."""
    try:
        with oltp.connect() as conn:
            known = conn.execute(text("SELECT 1 FROM reporting_period WHERE period_start = :p"),
                                 {"p": period}).scalar()
            submitted = conn.execute(text(
                "SELECT count(DISTINCT institution_id) FROM submission WHERE period_start = :p "
                "AND status = 'current'"), {"p": period}).scalar_one()
            active = conn.execute(text("SELECT count(*) FROM institution WHERE is_active")).scalar_one()
    except Exception as exc:                     # noqa: BLE001 - "not reachable" is an answer, not a crash
        return False, f"returns system not reachable: {type(exc).__name__}"
    if not known:
        return False, f"{period:%Y-%m} is not a reporting period yet"
    if not submitted:
        return False, f"no returns for {period:%Y-%m} yet (0 of {active} institutions)"
    return True, f"{submitted} of {active} active institutions have submitted for {period:%Y-%m}"


def quality_gate(wh: Engine, period: date, source: str = "imari_monthly_returns.quality_gate") -> dict:
    """Each institution's verdict for the month, from the latest quality run (fail closed)."""
    with wh.connect() as conn:
        rows = conn.execute(text("""
            SELECT e.institution_code,
                   CASE WHEN NOT e.received THEN 'missing' ELSE coalesce(q.quality_status, 'unchecked') END
                       AS status,
                   q.rules_failed
            FROM intermediate.int_expected_returns e
            LEFT JOIN intermediate.int_returns_quality_status q
                   ON q.institution_code = e.institution_code AND q.period_start = e.period_start
            WHERE e.period_start = :p
            ORDER BY e.institution_code"""), {"p": period}).mappings().all()
    by: dict[str, list[str]] = {}
    for r in rows:
        by.setdefault(r["status"], []).append(r["institution_code"])
    rules = {r["institution_code"]: r["rules_failed"] for r in rows if r["status"] == "rejected"}
    summary = {"period": f"{period:%Y-%m}", "expected": len(rows), **{k: sorted(v) for k, v in by.items()}}
    if not rows:
        summary["error"] = "no expected returns for this month (is it closed, and has transform run?)"
        alert(wh, "critical", source, f"{period:%Y-%m}: {summary['error']}", period)
        return {**summary, "ok": False}
    if by.get("unchecked"):                       # the pipeline did not do its job: stop, page the data team
        alert(wh, "critical", source, f"{period:%Y-%m}: {len(by['unchecked'])} return(s) were not checked by the "
              f"latest quality run: {', '.join(by['unchecked'])}", period, summary)
        return {**summary, "ok": False}
    problems = by.get("rejected", []) + by.get("missing", [])
    if problems:                                  # a data problem: publish the rest, supervisors follow up
        parts = [f"rejected: {', '.join(f'{c} ({rules[c]})' for c in by['rejected'])}"] if by.get("rejected") else []
        parts += [f"missing: {', '.join(by['missing'])}"] if by.get("missing") else []
        alert(wh, "warning", source, f"{period:%Y-%m}: {len(problems)} of {len(rows)} return(s) withheld from the "
              f"marts; {'; '.join(parts)}", period, summary)
    else:
        alert(wh, "info", source, f"{period:%Y-%m}: all {len(rows)} returns passed the critical rules", period,
              summary)
    return {**summary, "ok": True}


def freshness(wh: Engine, today: date | None = None, source: str = "imari_platform_checks.freshness") -> dict:
    """The newest month in the certified marts vs the newest month that should be there by now."""
    today = today or date.today()
    with wh.connect() as conn:
        due = conn.execute(text("SELECT max(period_start) FROM intermediate.int_expected_returns "
                                "WHERE due_date <= :d"), {"d": today - timedelta(days=FRESHNESS_GRACE_DAYS)}).scalar()
        have = conn.execute(text("SELECT max(period_start) FROM mart.fct_prudential_monthly")).scalar()
    result = {"latest_expected": due, "latest_published": have, "ok": due is None or (have is not None and have >= due)}
    if not result["ok"]:
        alert(wh, "warning", source, f"certified data is stale: newest published month is "
              f"{have:%Y-%m} but {due:%Y-%m} was due" if have else f"no certified data, but {due:%Y-%m} was due",
              due, result)
    return result


def simulate(period: date) -> None:
    """DEMO ONLY: the simulated banks submit up to the month's due date (late returns come later)."""
    from simulator import bank_returns
    with db.oltp_engine().connect() as conn:
        due = conn.execute(text("SELECT due_date FROM reporting_period WHERE period_start = :p"),
                           {"p": period}).scalar()
    until = due or (period.replace(day=28) + timedelta(days=4)).replace(day=1) + timedelta(days=15)
    sys.argv = ["bank_returns", "--until", until.isoformat()]
    bank_returns.main()


def main() -> None:
    p = argparse.ArgumentParser(description="Imari operational checks")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("source-ready", "quality-gate", "simulate"):
        sub.add_parser(name).add_argument("--period", required=True, type=month, help="YYYY-MM")
    sub.add_parser("freshness")
    a = sub.add_parser("alert")
    a.add_argument("--severity", choices=["info", "warning", "critical"], required=True)
    a.add_argument("--source", required=True)
    a.add_argument("--message", required=True)
    a.add_argument("--period", type=month)
    sub.add_parser("alerts")
    args = p.parse_args()
    config.setup_logging()

    if args.cmd == "source-ready":           # no warehouse needed: the sensor only asks the source
        ok, why = source_ready(db.oltp_engine(), args.period)
        print(why)
        sys.exit(0 if ok else 1)
    if args.cmd == "simulate":
        simulate(args.period)
        return
    wh = db.warehouse_engine()
    db.run_sql_file(wh, config.SQL_DIR / "warehouse" / "009_ops.sql")
    if args.cmd == "quality-gate":
        result = quality_gate(wh, args.period)
        print(json.dumps(result, indent=2, default=str))
        sys.exit(0 if result["ok"] else 1)
    if args.cmd == "freshness":
        result = freshness(wh)
        print(json.dumps(result, default=str))
        sys.exit(0)                          # stale data is a warning for people, not a broken pipeline
    if args.cmd == "alert":
        alert(wh, args.severity, args.source, args.message, args.period)
    elif args.cmd == "alerts":
        for r in open_alerts(wh):
            print(f"{r['raised_at']:%Y-%m-%d %H:%M}  {r['severity']:<8} {r['source']:<45} {r['message']}")


if __name__ == "__main__":
    main()
