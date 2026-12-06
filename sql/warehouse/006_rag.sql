-- =============================================================================
-- Policy assistant (RAG): governed document registry and searchable passages.
-- Each passage is searchable two ways, combined at query time:
--   * by meaning  - a 384-dimension embedding, HNSW index, cosine distance (pgvector)
--   * by keywords - a full-text tsvector, GIN index (built-in PostgreSQL)
-- =============================================================================
CREATE EXTENSION IF NOT EXISTS vector;
CREATE SCHEMA IF NOT EXISTS rag;

CREATE TABLE IF NOT EXISTS rag.document (
    doc_id          text PRIMARY KEY,
    title           text NOT NULL,
    issuer          text,
    doc_type        text NOT NULL,
    effective_date  date,
    status          text NOT NULL CHECK (status IN ('in_force', 'superseded')),
    superseded_by   text,
    domain          text NOT NULL,          -- accountable domain (owner/steward via meta.data_domain)
    classification  text NOT NULL,          -- enforced at retrieval, like datasets in the API
    source_path     text NOT NULL,
    sha256          text NOT NULL,          -- unchanged file = nothing to re-index
    pages           integer,
    embedder        text NOT NULL,          -- which model produced its vectors
    ingested_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS rag.chunk (
    chunk_id        bigserial PRIMARY KEY,
    doc_id          text NOT NULL REFERENCES rag.document (doc_id) ON DELETE CASCADE,
    ordinal         integer NOT NULL,       -- position in the document
    section         text,                   -- e.g. "Article 3 - Minimum liquid assets ratio"
    page_start      integer,
    page_end        integer,
    content         text NOT NULL,
    embedding       vector(384) NOT NULL,
    tsv             tsvector GENERATED ALWAYS AS
                        (to_tsvector('english', coalesce(section, '') || ' ' || content)) STORED,
    UNIQUE (doc_id, ordinal)
);
CREATE INDEX IF NOT EXISTS ix_chunk_embedding ON rag.chunk USING hnsw (embedding vector_cosine_ops);
CREATE INDEX IF NOT EXISTS ix_chunk_tsv ON rag.chunk USING gin (tsv);
