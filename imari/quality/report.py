"""Builds an HTML data quality scorecard from the latest run: reports/dq_report.html"""
from __future__ import annotations

import html
import logging

import pandas as pd
from sqlalchemy import text
from sqlalchemy.engine import Engine

from imari import config

log = logging.getLogger("report")

CSS = """
body{font-family:Segoe UI,Helvetica,Arial,sans-serif;margin:32px auto;max-width:1100px;color:#1d2433}
h1{color:#1F3A5F;margin-bottom:4px} h2{color:#2A7F78;margin-top:32px}
.sub{color:#666;margin-top:0}
.cards{display:flex;gap:14px;flex-wrap:wrap}
.card{background:#F3F5F8;border-left:4px solid #1F3A5F;padding:12px 18px;min-width:150px}
td:first-child{white-space:nowrap}
.card b{display:block;font-size:26px;color:#1F3A5F}
table{border-collapse:collapse;width:100%;font-size:14px;margin-top:8px}
th{background:#1F3A5F;color:#fff;text-align:left;padding:7px 9px}
td{padding:6px 9px;border-bottom:1px solid #dde3ea;vertical-align:top}
tr:nth-child(even) td{background:#F8FAFC}
.critical{color:#B5473A;font-weight:600} .warning{color:#C98A1B;font-weight:600} .ok{color:#2A7F78;font-weight:600}
"""


def _q(engine: Engine, sql: str) -> pd.DataFrame:
    with engine.connect() as conn:
        return pd.read_sql(text(sql), conn)


def _table(df: pd.DataFrame, classes: dict[str, callable] | None = None) -> str:
    head = "".join(f"<th>{html.escape(str(c))}</th>" for c in df.columns)
    rows = []
    for _, r in df.iterrows():
        cells = []
        for c in df.columns:
            v = "" if pd.isna(r[c]) else r[c]
            cls = classes[c](r) if classes and c in classes else ""
            cells.append(f'<td class="{cls}">{html.escape(str(v))}</td>')
        rows.append("<tr>" + "".join(cells) + "</tr>")
    return f"<table><tr>{head}</tr>{''.join(rows)}</table>"


def build(engine: Engine) -> str:
    rules = _q(engine, """
        SELECT rule_id, name, dimension, severity, owner, rows_checked, rows_failed,
               round(100 * pass_rate, 2) AS pass_pct, error FROM meta.dq_latest_result ORDER BY rule_id""")
    dims = _q(engine, "SELECT dimension, rules, rows_checked, rows_failed, score_pct FROM meta.dq_scorecard_dimension "
                      "ORDER BY score_pct")
    inst = _q(engine, "SELECT * FROM meta.dq_scorecard_institution ORDER BY critical_failures DESC, warnings DESC")
    fails = _q(engine, """
        SELECT f.rule_id, q.severity, f.record_key::text AS record, f.details::text AS details
        FROM meta.dq_failure f JOIN meta.dq_rule q USING (rule_id)
        WHERE f.run_id = (SELECT max(run_id) FROM meta.dq_run WHERE finished_at IS NOT NULL)
        ORDER BY q.severity, f.rule_id LIMIT 60""")
    run = _q(engine, "SELECT max(run_id) AS run_id, max(finished_at) AS finished_at FROM meta.dq_run "
                     "WHERE finished_at IS NOT NULL").iloc[0]

    checked, failed = rules["rows_checked"].sum(), rules["rows_failed"].sum()
    overall = 100 * (1 - failed / checked) if checked else 0
    critical = int(rules.loc[rules["severity"] == "critical", "rows_failed"].sum())
    errored = int(rules["error"].notna().sum())
    sev = {"severity": lambda r: r["severity"],
           "rows_failed": lambda r: ("critical" if r["severity"] == "critical" else "warning") if r["rows_failed"]
           else "ok"}
    page = f"""<!DOCTYPE html><html><head><meta charset="utf-8"><title>Imari data quality scorecard</title>
<style>{CSS}</style></head><body>
<h1>Data quality scorecard</h1>
<p class="sub">Run {int(run.run_id)} · {pd.Timestamp(run.finished_at):%Y-%m-%d %H:%M} UTC
 · rules from config/dq_rules.yml</p>
<div class="cards">
  <div class="card"><b>{overall:.2f}%</b>overall pass rate</div>
  <div class="card"><b>{len(rules)}</b>rules checked</div>
  <div class="card"><b>{critical}</b>critical failures</div>
  <div class="card"><b>{int(failed - critical)}</b>warnings</div>
  <div class="card"><b>{errored}</b>rules that errored</div>
</div>
<h2>By DAMA dimension</h2>{_table(dims)}
<h2>By rule</h2>{_table(rules.drop(columns=["error"]) if not errored else rules, sev)}
<h2>By institution</h2>{_table(inst)}
<h2>Failing records (first 60)</h2>{_table(fails, {"severity": lambda r: r["severity"]})}
</body></html>"""
    out = config.ROOT / "reports" / "dq_report.html"
    out.parent.mkdir(exist_ok=True)
    out.write_text(page, encoding="utf-8")
    log.info("scorecard written to %s", out)
    return str(out)
