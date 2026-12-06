"""
Evaluate the AI assistants.

  python -m imari.evaluation run --provider claude --judge claude            everything (~130 model calls)
  python -m imari.evaluation run --suite rag --provider extractive           free baseline, no model at all
  python -m imari.evaluation run --suite agent --limit 5 --provider claude   a small, cheap sample
  python -m imari.evaluation run --resume <run_id>                           continue an interrupted run
  python -m imari.evaluation report [--run <run_id>]                         docs/evaluation/report.md

Each answer is saved as soon as it is scored: if your plan's usage limit stops a run, resume it later.
"""
from __future__ import annotations

import argparse

from sqlalchemy import text

from imari import config, db, llm
from imari.evaluation import harness, report


def main() -> None:
    p = argparse.ArgumentParser(description="Imari AI evaluation")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--suite", choices=["rag", "agent", "all"], default="all")
    r.add_argument("--provider", choices=["claude", "ollama", "extractive", "replay"], default="claude")
    r.add_argument("--predictions", metavar="JSONL", help="replay: answers generated elsewhere (see imari.finetune)")
    r.add_argument("--judge", choices=["claude", "ollama", "none"], default="claude")
    r.add_argument("--limit", type=int, help="at most N questions per suite")
    r.add_argument("--resume", metavar="RUN_ID", help="continue an interrupted run with its original settings")
    rp = sub.add_parser("report")
    rp.add_argument("--run", metavar="RUN_ID")
    args = p.parse_args()
    config.setup_logging()
    wh = db.warehouse_engine()
    db.run_sql_file(wh, config.SQL_DIR / "warehouse" / "008_eval.sql")

    if args.cmd == "run":
        suites, provider, judge = (["rag", "agent"] if args.suite == "all" else [args.suite]), args.provider, args.judge
        if args.resume:                                    # same settings as the original run
            with wh.connect() as conn:
                row = conn.execute(text("SELECT suites, judge, settings FROM eval.run WHERE run_id = :r"),
                                   {"r": args.resume}).mappings().first()
            if row is None:
                raise SystemExit("no such run")
            suites, judge = list(row["suites"]), (row["judge"] or "none").split(":")[0]
        if "claude" in (provider, judge) and llm.find_claude() is None:
            raise SystemExit("the 'claude' command was not found: set CLAUDE_BIN in .env to the full path of "
                             "claude.exe (see .env.example), then run again. Nothing was recorded.")
        model = None
        if provider == "replay":
            if not args.predictions:
                raise SystemExit("--provider replay needs --predictions <file.jsonl>")
            from imari.finetune.replay import ReplayModel
            model, suites = ReplayModel(args.predictions), [s for s in suites if s == "rag"]
        run_id = harness.run(wh, db.api_engine(), suites, provider, None if judge == "none" else judge,
                             limit=args.limit, resume=args.resume, model=model)
        print(f"\nrun {run_id}\nreport: {report.write(wh, run_id)}")
    else:
        print(report.write(wh, args.run))


if __name__ == "__main__":
    main()
