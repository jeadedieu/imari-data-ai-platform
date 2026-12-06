"""
Governed ingestion: documents -> clean text -> passages (chunks) -> embeddings -> PostgreSQL.

  * Only documents listed in corpus/manifest.yml, each with an owner domain and a classification.
  * Incremental: a document whose file (SHA-256) and embedder haven't changed is skipped; a changed
    one is re-indexed in one transaction (old passages out, new ones in), so search never sees a
    half-indexed document.
  * Structure-aware chunking: passages never cross an article/section boundary, so each passage
    can be cited precisely ("ISA-DIR-2024-03, Article 3, page 1"). Long sections are split into
    ~180-word windows that overlap by one sentence, so no sentence loses its context.
  * Each passage is embedded with its document title and section heading in front: "Directive on
    Liquidity Risk Management. Article 3 - Minimum liquid assets ratio. Every institution shall...".
    The heading carries meaning the passage text alone may not.
"""
from __future__ import annotations

import hashlib
import logging
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import yaml
from sqlalchemy import text
from sqlalchemy.engine import Engine

from imari import config
from imari.rag import embed

log = logging.getLogger("rag.ingest")
MAX_WORDS = 180
REQUIRED = ("id", "file", "title", "doc_type", "status", "domain", "classification")
_HEADING = re.compile(r"^(Article \d+|Section \d+)\b")
_NUMBERED_HEADING = re.compile(r"^\d+\.\s+[A-Z][^:]{0,55}$")
_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9(])")


@dataclass
class Passage:
    section: str | None
    page_start: int | None
    page_end: int | None
    content: str


# --- manifest -----------------------------------------------------------------------------------
def load_manifest(path: Path | None = None) -> list[dict]:
    path = path or config.CORPUS_DIR / "manifest.yml"
    docs = yaml.safe_load(path.read_text(encoding="utf-8"))["documents"]
    gov = config.CONFIG_DIR / "governance"
    domains = set(yaml.safe_load((gov / "domains.yml").read_text(encoding="utf-8"))["domains"])
    levels = set(yaml.safe_load((gov / "classification.yml").read_text(encoding="utf-8"))["levels"])
    seen = set()
    for d in docs:
        missing = [k for k in REQUIRED if not d.get(k)]
        if missing:
            raise ValueError(f"manifest entry {d.get('id', '?')}: missing {', '.join(missing)}")
        if d["id"] in seen:
            raise ValueError(f"manifest: duplicate id {d['id']}")
        seen.add(d["id"])
        if d["domain"] not in domains:
            raise ValueError(f"{d['id']}: unknown domain {d['domain']!r} (no owner)")
        if d["classification"] not in levels:
            raise ValueError(f"{d['id']}: unknown classification {d['classification']!r}")
        if d["status"] not in ("in_force", "superseded"):
            raise ValueError(f"{d['id']}: status must be in_force or superseded")
        d["path"] = (path.parent / d["file"]).resolve()
    return docs


# --- text extraction ------------------------------------------------------------------------------
def _pdf_pages(path: Path) -> list[str]:
    from pypdf import PdfReader
    pages = [p.extract_text() or "" for p in PdfReader(path).pages]

    # Lines repeated on most pages are headers/footers, not content. Numbers are wildcards when
    # comparing, because a footer carries the page number: pypdf 7 extracts "...project Page 1"
    # and "...project Page 2" as single lines (pypdf 6 split them in two).
    def key(line: str) -> str:
        return re.sub(r"\d+", "#", line.strip())

    counts = Counter(key(line) for p in pages for line in {key(x) for x in p.splitlines() if x.strip()})
    boiler = {k for k, n in counts.items() if len(pages) > 1 and n >= max(2, len(pages) // 2 + 1)}
    cleaned = []
    for p in pages:
        lines = [ln.strip() for ln in p.splitlines()]
        cleaned.append("\n".join(ln for ln in lines
                                 if ln and key(ln) not in boiler and not re.fullmatch(r"Page \d+", ln)))
    return cleaned


def _markdown_pages(path: Path) -> list[str]:
    md = path.read_text(encoding="utf-8")
    md = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", md)                  # [text](link) -> text
    md = re.sub(r"[*`]", "", md)
    lines = []
    for ln in md.splitlines():
        ln = ln.strip()
        if re.fullmatch(r"\|?[-:| ]+\|?", ln):                          # table separator rows
            continue
        if ln.startswith("|"):
            ln = " ; ".join(c.strip() for c in ln.strip("|").split("|"))
        lines.append(ln)
    return ["\n".join(lines)]


def extract_pages(path: Path) -> list[str]:
    if path.suffix.lower() == ".pdf":
        return _pdf_pages(path)
    if path.suffix.lower() in (".md", ".txt"):
        return _markdown_pages(path)
    raise ValueError(f"unsupported file type: {path.name}")


# --- chunking ------------------------------------------------------------------------------------
def _is_heading(line: str) -> str | None:
    if line.startswith("#"):
        return line.lstrip("#").strip() or None
    if _HEADING.match(line) or _NUMBERED_HEADING.match(line):
        return line
    return None


def sections(pages: list[str]) -> list[tuple[str | None, int, int, str]]:
    """Rebuild paragraphs across line breaks and pages; group them under their headings.
    Returns (section heading, first page, last page, text)."""
    out: list[list] = []
    current = [None, 1, 1, []]
    for page_no, page in enumerate(pages, start=1):
        for line in page.splitlines():
            line = line.strip()
            if not line:
                continue
            heading = _is_heading(line)
            if heading:
                if current[3]:
                    out.append(current)
                current = [heading, page_no, page_no, []]
                continue
            current[2] = page_no
            if re.match(r"^\d+\.\s", line) and current[3]:               # list item: new paragraph
                current[3].append("\n" + line)
            else:
                current[3].append(line)
    if current[3]:
        out.append(current)
    result = []
    for heading, p1, p2, parts in out:
        body = " ".join(parts).replace(" \n", "\n")
        body = re.sub(r"(\w)- (\w)", r"\1\2", body)                        # re-join hyphenated words
        result.append((heading, p1, p2, re.sub(r"[ \t]+", " ", body).strip()))
    return result


def chunk(pages: list[str], max_words: int = MAX_WORDS) -> list[Passage]:
    passages = []
    for heading, p1, p2, body in sections(pages):
        sentences = [s for s in _SENTENCE.split(body.replace("\n", " ")) if s.strip()]
        window: list[str] = []
        for s in sentences:
            if window and sum(len(x.split()) for x in window) + len(s.split()) > max_words:
                passages.append(Passage(heading, p1, p2, " ".join(window)))
                window = window[-1:]                                       # one sentence of overlap
            window.append(s)
        if window:
            passages.append(Passage(heading, p1, p2, " ".join(window)))
    return passages


def embedding_text(title: str, p: Passage) -> str:
    return f"{title}. {p.section or ''}. {p.content}"


# --- loading --------------------------------------------------------------------------------------
def ingest(engine: Engine, embedder=None, manifest: Path | None = None, force: bool = False) -> dict[str, int]:
    embedder = embedder or embed.get()
    docs = load_manifest(manifest)
    stats = {"indexed": 0, "unchanged": 0, "removed": 0, "passages": 0}
    with engine.connect() as conn:
        known = {r.doc_id: (r.sha256, r.embedder) for r in conn.execute(
            text("SELECT doc_id, sha256, embedder FROM rag.document"))}
    for d in docs:
        digest = hashlib.sha256(d["path"].read_bytes()).hexdigest()
        if not force and known.get(d["id"]) == (digest, embedder.name):
            stats["unchanged"] += 1
            continue
        pages = extract_pages(d["path"])
        passages = chunk(pages)
        if not passages:
            raise ValueError(f"{d['id']}: no text extracted from {d['path'].name} (scanned image? needs OCR)")
        vectors = embedder.embed_passages([embedding_text(d["title"], p) for p in passages])
        with engine.begin() as conn:                                       # all or nothing per document
            conn.execute(text("DELETE FROM rag.document WHERE doc_id = :d"), {"d": d["id"]})
            conn.execute(text("""
                INSERT INTO rag.document (doc_id, title, issuer, doc_type, effective_date, status, superseded_by,
                                          domain, classification, source_path, sha256, pages, embedder)
                VALUES (:id, :title, :issuer, :doc_type, :effective_date, :status, :superseded_by, :domain,
                        :classification, :file, :sha, :pages, :embedder)"""),
                {**{k: d.get(k) for k in ("id", "title", "issuer", "doc_type", "effective_date", "status",
                                          "superseded_by", "domain", "classification", "file")},
                 "sha": digest, "pages": len(pages), "embedder": embedder.name})
            conn.execute(text("""
                INSERT INTO rag.chunk (doc_id, ordinal, section, page_start, page_end, content, embedding)
                VALUES (:d, :o, :s, :p1, :p2, :c, CAST(:e AS vector))"""),
                [{"d": d["id"], "o": i, "s": p.section, "p1": p.page_start, "p2": p.page_end, "c": p.content,
                  "e": embed.to_pgvector(v)} for i, (p, v) in enumerate(zip(passages, vectors, strict=True))])
        stats["indexed"] += 1
        stats["passages"] += len(passages)
        log.info("%-18s %2d page(s) -> %2d passages  (%s, %s)", d["id"], len(pages), len(passages),
                 d["classification"], d["status"])
    listed = {d["id"] for d in docs}
    with engine.begin() as conn:                                           # removed from the manifest
        for doc_id in set(known) - listed:
            conn.execute(text("DELETE FROM rag.document WHERE doc_id = :d"), {"d": doc_id})
            stats["removed"] += 1
            log.info("%s removed (no longer in the manifest)", doc_id)
    log.info("corpus: %d indexed, %d unchanged, %d removed (embedder %s)", stats["indexed"],
             stats["unchanged"], stats["removed"], embedder.name)
    return stats
