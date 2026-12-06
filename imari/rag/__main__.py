"""
Policy assistant (RAG) commands:

  python -m imari.rag ingest [--force]                    index the documents in corpus/manifest.yml
  python -m imari.rag search "question" [--mode hybrid|vector|keyword] [--clearance public]
  python -m imari.rag ask "question" [--provider claude|ollama|extractive] [--clearance internal]
  python -m imari.rag eval                                retrieval quality -> docs/rag/retrieval_eval.md
"""
from __future__ import annotations

import argparse
import textwrap

from imari import config, db
from imari.rag import answer, embed, evaluate, ingest, search


def _levels(clearance: str) -> list[str]:
    return evaluate._levels(clearance)


def main() -> None:
    p = argparse.ArgumentParser(description="Imari policy assistant")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("ingest")
    s.add_argument("--force", action="store_true", help="re-index every document")
    for name in ("search", "ask"):
        s = sub.add_parser(name)
        s.add_argument("question")
        s.add_argument("--clearance", default="internal", choices=["public", "internal", "confidential"])
        s.add_argument("-k", type=int, default=5)
        if name == "search":
            s.add_argument("--mode", default="hybrid", choices=["hybrid", "vector", "keyword"])
        else:
            s.add_argument("--provider", choices=["claude", "ollama", "extractive"])
    sub.add_parser("eval")
    args = p.parse_args()
    config.setup_logging()
    wh = db.warehouse_engine()
    db.run_sql_file(wh, config.SQL_DIR / "warehouse" / "006_rag.sql")

    if args.cmd == "ingest":
        ingest.ingest(wh, force=args.force)
    elif args.cmd == "search":
        for h in search.search(wh, args.question, _levels(args.clearance), k=args.k, mode=args.mode):
            print(f"\n{h.score:.4f}  (vector rank {h.vector_rank}, keyword rank {h.keyword_rank})  {h.citation}")
            print(textwrap.indent(textwrap.fill(h.content[:400], 100), "    "))
    elif args.cmd == "ask":
        a = answer.ask(wh, args.question, _levels(args.clearance), k=args.k, provider=args.provider)
        print(f"\n{textwrap.fill(a.text, 100)}\n")
        print(f"grounded: {a.grounded} · model: {a.model} · {a.latency_ms:.0f} ms"
              + (f" · est. cost ${a.cost_usd:.4f}" if a.cost_usd else ""))
        for c in a.citations:
            print(f"  [{c['ref']}] {c['title']} - {c['pages']}")
        if not a.grounded:
            print("\nPassages retrieved:")
            for i, h in enumerate(a.sources, 1):
                print(f"  [S{i}] {h.citation}")
    elif args.cmd == "eval":
        evaluate.main(wh, embed.get())


if __name__ == "__main__":
    main()
