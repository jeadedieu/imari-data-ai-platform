"""
Retrieval: find the passages most likely to answer a question.

Two searches, each good at what the other misses, merged with Reciprocal Rank Fusion (RRF):
  * vector  - cosine distance between embeddings (pgvector, HNSW index): finds paraphrases
              ("how long can a bank wait?" ~ "due 15 days after the end of the month")
  * keyword - PostgreSQL full-text search with stemming (GIN index): exact terms, codes and
              numbers ("ISA-INS-2025-01", "Tier 1", "Article 6") that embeddings blur
  * RRF     - score = sum over the two lists of weight / (60 + rank). Uses only ranks, so the two very
              different scores (distance vs text rank) never need to be made comparable. The keyword
              list's weight (RAG_KEYWORD_WEIGHT) is chosen by evaluation: with a strong embedding model,
              equal weights let the weaker keyword list drag good vector results down.

Governance BEFORE generation: only passages from documents the caller is cleared to read, and
by default only documents in force, are ever retrieved. A model can't leak what it never saw.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.engine import Engine

from imari import config
from imari.rag import embed

RRF_K = 60
_TERM = re.compile(r"[A-Za-z0-9]+")


@dataclass
class Hit:
    chunk_id: int
    doc_id: str
    title: str
    section: str | None
    page_start: int | None
    page_end: int | None
    content: str
    classification: str
    status: str
    score: float
    vector_rank: int | None = None
    keyword_rank: int | None = None

    @property
    def citation(self) -> str:
        pages = (f"p. {self.page_start}" if self.page_start == self.page_end else
                 f"pp. {self.page_start}-{self.page_end}") if self.page_start else ""
        return ", ".join(x for x in (self.doc_id, self.section, pages) if x)


def _or_query(question: str) -> str:
    """Words joined with OR for to_tsquery: any matching term counts, more matches rank higher.
    (plain/websearch_to_tsquery require ALL words, which fails on natural-language questions.)"""
    return " | ".join(dict.fromkeys(t.lower() for t in _TERM.findall(question))) or "nothing"


_FILTER = """d.classification = ANY(:levels) AND (:include_superseded OR d.status = 'in_force')
             AND (CAST(:doc AS text) IS NULL OR d.doc_id = :doc)"""

_SQL = {
    "vector": f"""
        SELECT c.chunk_id, row_number() OVER (ORDER BY c.embedding <=> CAST(:qv AS vector)) AS rank
        FROM rag.chunk c JOIN rag.document d USING (doc_id)
        WHERE {_FILTER} AND d.embedder = :embedder
        ORDER BY c.embedding <=> CAST(:qv AS vector) LIMIT :depth""",
    "keyword": f"""
        SELECT c.chunk_id, row_number() OVER (ORDER BY ts_rank_cd(c.tsv, q) DESC, c.chunk_id) AS rank
        FROM rag.chunk c JOIN rag.document d USING (doc_id), to_tsquery('english', :qt) q
        WHERE {_FILTER} AND c.tsv @@ q
        ORDER BY ts_rank_cd(c.tsv, q) DESC, c.chunk_id LIMIT :depth""",
}


def search(engine: Engine, question: str, levels: list[str], k: int = 5, mode: str = "hybrid",
           embedder=None, include_superseded: bool = False, doc_id: str | None = None,
           depth: int = 30, keyword_weight: float | None = None) -> list[Hit]:
    if mode not in ("hybrid", "vector", "keyword"):
        raise ValueError("mode must be hybrid, vector or keyword")
    embedder = embedder or embed.get()
    params = {"levels": levels, "include_superseded": include_superseded, "doc": doc_id, "depth": depth,
              "qt": _or_query(question), "embedder": embedder.name}
    ranks: dict[str, dict[int, int]] = {}
    with engine.connect() as conn:
        for name in (["vector", "keyword"] if mode == "hybrid" else [mode]):
            if name == "vector":
                params["qv"] = embed.to_pgvector(embedder.embed_query(question))
            ranks[name] = {r.chunk_id: r.rank for r in conn.execute(text(_SQL[name]), params)}
        weights = {"vector": 1.0,
                   "keyword": config.RAG_KEYWORD_WEIGHT if keyword_weight is None else keyword_weight}
        scores: dict[int, float] = {}
        for name, found in ranks.items():
            for chunk_id, rank in found.items():
                scores[chunk_id] = scores.get(chunk_id, 0.0) + weights[name] / (RRF_K + rank)
        top = sorted(scores, key=lambda c: (-scores[c], c))[:k]
        if not top:
            return []
        rows = {r.chunk_id: r for r in conn.execute(text("""
            SELECT c.chunk_id, c.doc_id, d.title, c.section, c.page_start, c.page_end, c.content,
                   d.classification, d.status
            FROM rag.chunk c JOIN rag.document d USING (doc_id) WHERE c.chunk_id = ANY(:ids)"""),
            {"ids": top})}
    return [Hit(**rows[c]._asdict(), score=round(scores[c], 5),
                vector_rank=ranks.get("vector", {}).get(c), keyword_rank=ranks.get("keyword", {}).get(c))
            for c in top]
