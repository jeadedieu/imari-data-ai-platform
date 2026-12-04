"""
Data quality engine: runs every rule in config/dq_rules.yml against the warehouse.

For each rule it records how many rows were checked, how many failed, and the key of
every failing record, all tied to a run id, so quality can be compared over time.

Design notes:
  * Failures are written with INSERT ... SELECT inside the database: no data is pulled
    into Python, so it scales to large tables.
  * A rule whose SQL errors is recorded as an ERROR, not as a data failure. A broken
    check must never look like clean data.
  * A condition that evaluates to NULL (unknown) does not count as a failure; missing
    values are caught by the Completeness rules instead.
  * Rule SQL comes from a reviewed file in the repository, never from user input.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

import yaml
from sqlalchemy import text
from sqlalchemy.engine import Engine

from imari import config

log = logging.getLogger("quality")

DIMENSIONS = {"Completeness", "Validity", "Accuracy", "Consistency", "Timeliness", "Uniqueness"}
SEVERITIES = {"critical", "warning"}
REQUIRED_FIELDS = ["id", "name", "requirement", "dimension", "severity", "owner", "steward",
                   "table", "failed_when", "key"]


@dataclass
class Rule:
    id: str
    name: str
    requirement: str
    dimension: str
    severity: str
    owner: str
    steward: str
    table: str
    failed_when: str
    key: list[str]
    details: list[str]
    scope: str | None = None

    @property
    def where_scope(self) -> str:
        return f"({self.scope})" if self.scope else "true"


def load_rules(path=None) -> list[Rule]:
    """Read and VALIDATE the registry: a typo in a rule should fail loudly, not silently pass."""
    body = yaml.safe_load((path or config.CONFIG_DIR / "dq_rules.yml").read_text(encoding="utf-8"))
    rules, seen = [], set()
    for r in body["rules"]:
        missing = [f for f in REQUIRED_FIELDS if not r.get(f)]
        if missing:
            raise ValueError(f"Rule {r.get('id', '?')} is missing {missing}")
        if r["id"] in seen:
            raise ValueError(f"Duplicate rule id {r['id']}")
        if r["dimension"] not in DIMENSIONS:
            raise ValueError(f"Rule {r['id']}: unknown dimension {r['dimension']!r}")
        if r["severity"] not in SEVERITIES:
            raise ValueError(f"Rule {r['id']}: unknown severity {r['severity']!r}")
        seen.add(r["id"])
        rules.append(Rule(id=r["id"], name=r["name"], requirement=r["requirement"], dimension=r["dimension"],
                          severity=r["severity"], owner=r["owner"], steward=r["steward"], table=r["table"],
                          failed_when=" ".join(str(r["failed_when"]).split()), key=list(r["key"]),
                          details=list(r.get("details") or []), scope=r.get("scope")))
    return rules


def sync_registry(engine: Engine, rules: list[Rule]) -> None:
    """Keep meta.dq_rule in step with the YAML file (the catalogue reads it in Phase 4)."""
    with engine.begin() as conn:
        for r in rules:
            conn.execute(text("""
                INSERT INTO meta.dq_rule (rule_id, name, requirement, dimension, severity, owner, steward,
                                          table_name, scope, failed_when, updated_at)
                VALUES (:id, :name, :req, :dim, :sev, :owner, :steward, :tbl, :scope, :fw, now())
                ON CONFLICT (rule_id) DO UPDATE SET name = EXCLUDED.name, requirement = EXCLUDED.requirement,
                    dimension = EXCLUDED.dimension, severity = EXCLUDED.severity, owner = EXCLUDED.owner,
                    steward = EXCLUDED.steward, table_name = EXCLUDED.table_name, scope = EXCLUDED.scope,
                    failed_when = EXCLUDED.failed_when, updated_at = now()"""),
                {"id": r.id, "name": r.name, "req": r.requirement, "dim": r.dimension, "sev": r.severity,
                 "owner": r.owner, "steward": r.steward, "tbl": r.table, "scope": r.scope, "fw": r.failed_when})


def _json(cols: list[str]) -> str:
    return "jsonb_build_object(" + ", ".join(f"'{c}', {c}" for c in cols) + ")" if cols else "NULL::jsonb"


def run(engine: Engine, rules: list[Rule] | None = None) -> int:
    rules = rules or load_rules()
    sync_registry(engine, rules)
    with engine.begin() as conn:
        run_id = conn.execute(text("INSERT INTO meta.dq_run DEFAULT VALUES RETURNING run_id")).scalar_one()
    try:
        # Record WHICH returns this run checks: certification is based on this evidence.
        with engine.begin() as conn:
            n = conn.execute(text("INSERT INTO meta.dq_run_scope (run_id, submission_id) "
                                  "SELECT :run, submission_id FROM intermediate.int_returns_wide"),
                             {"run": run_id}).rowcount
        log.info("data quality run %d checks %d current returns", run_id, n)
    except Exception as exc:  # noqa: BLE001 - no scope = every return stays unchecked (fail closed)
        log.error("could not record the run's scope (%s): no return can be certified by this run",
                  str(getattr(exc, "orig", exc)).splitlines()[0][:200])

    errored = 0
    for r in rules:
        try:
            with engine.begin() as conn:     # one transaction per rule: a broken rule can't undo others
                checked = conn.execute(text(f"SELECT count(*) FROM {r.table} WHERE {r.where_scope}")).scalar_one()
                failed = conn.execute(text(f"""
                    INSERT INTO meta.dq_failure (run_id, rule_id, record_key, details)
                    SELECT :run, :rule, {_json(r.key)}, {_json(r.details)}
                    FROM {r.table}
                    WHERE {r.where_scope} AND ({r.failed_when}) IS TRUE"""), {"run": run_id, "rule": r.id}).rowcount
                rate = 1 - failed / checked if checked else None
                conn.execute(text("""
                    INSERT INTO meta.dq_result (run_id, rule_id, rows_checked, rows_failed, pass_rate)
                    VALUES (:run, :rule, :c, :f, :p)"""), {"run": run_id, "rule": r.id, "c": checked, "f": failed,
                                                          "p": rate})
            level = logging.WARNING if failed and r.severity == "critical" else logging.INFO
            log.log(level, "%-8s %-9s %-13s %5d / %-5d failed  %s", r.id, r.severity, r.dimension, failed,
                    checked, r.name)
        except Exception as exc:  # noqa: BLE001 - record any rule error, keep going
            errored += 1
            msg = str(getattr(exc, "orig", exc)).splitlines()[0][:500]
            with engine.begin() as conn:
                conn.execute(text("INSERT INTO meta.dq_result (run_id, rule_id, error) VALUES (:run, :rule, :e)"),
                             {"run": run_id, "rule": r.id, "e": msg})
            log.error("%-8s RULE ERROR: %s", r.id, msg)

    with engine.begin() as conn:
        conn.execute(text("UPDATE meta.dq_run SET finished_at = now(), rules_run = :n, rules_errored = :e "
                          "WHERE run_id = :run"), {"n": len(rules), "e": errored, "run": run_id})
    log.info("data quality run %d finished: %d rules, %d errored", run_id, len(rules), errored)
    return run_id
