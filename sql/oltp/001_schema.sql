-- =============================================================================
-- RETURNS SYSTEM (OLTP): where supervised institutions submit monthly returns.
--
-- Designed like a real transactional system:
--   * normalised (3NF): every fact is stored once; names live in reference tables
--   * integrity enforced by the database: primary keys, foreign keys, CHECKs, UNIQUE
--   * a submission (header + all its lines) is written in ONE transaction
--   * resubmissions create a NEW version; old versions are kept, marked 'superseded'
--
-- The database blocks STRUCTURAL errors (unknown bank, duplicate line, negative loans).
-- It cannot block BUSINESS errors (bad loans larger than total loans, a balance
-- sheet that doesn't balance, a figure typed in thousands instead of millions).
-- Catching those is the data quality programme's job (Phase 2).
-- Safe to re-run: everything is IF NOT EXISTS.
-- =============================================================================

-- Who reports ------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS institution (
    institution_id      serial PRIMARY KEY,
    code                text NOT NULL UNIQUE,                 -- business key, e.g. 'B001'
    name                text NOT NULL,
    institution_type    text NOT NULL
                        CHECK (institution_type IN ('commercial_bank', 'microfinance')),
    licensed_on         date NOT NULL,
    is_active           boolean NOT NULL DEFAULT true,
    updated_at          timestamptz NOT NULL DEFAULT now()
);

-- What they report: the "chart of accounts" for the return (reference data) ----------
CREATE TABLE IF NOT EXISTS report_item (
    item_code           text PRIMARY KEY,                      -- e.g. 'TOTAL_LOANS'
    name                text NOT NULL,
    description         text NOT NULL,
    category            text NOT NULL
                        CHECK (category IN ('asset', 'liability', 'equity', 'capital', 'income')),
    unit                text NOT NULL DEFAULT 'RWF_MILLIONS',
    can_be_negative     boolean NOT NULL DEFAULT false,
    is_required         boolean NOT NULL DEFAULT true
);

-- When they report -----------------------------------------------------------------
CREATE TABLE IF NOT EXISTS reporting_period (
    period_start        date PRIMARY KEY CHECK (extract(day FROM period_start) = 1),
    period_end          date NOT NULL,
    due_date            date NOT NULL,
    CHECK (period_end > period_start),
    CHECK (due_date > period_end)
);

-- A submission = one institution's return for one period (one version of it) ------------
CREATE TABLE IF NOT EXISTS submission (
    submission_id       bigserial PRIMARY KEY,
    institution_id      integer NOT NULL REFERENCES institution (institution_id),
    period_start        date NOT NULL REFERENCES reporting_period (period_start),
    version             integer NOT NULL CHECK (version >= 1),
    status              text NOT NULL CHECK (status IN ('current', 'superseded')),
    submitted_at        timestamptz NOT NULL,
    submitted_by        text NOT NULL,
    updated_at          timestamptz NOT NULL,                  -- drives incremental extraction
    UNIQUE (institution_id, period_start, version)
);
-- At most ONE current version per institution and period (a partial unique index)
CREATE UNIQUE INDEX IF NOT EXISTS ux_submission_one_current
    ON submission (institution_id, period_start) WHERE status = 'current';
CREATE INDEX IF NOT EXISTS ix_submission_updated_at ON submission (updated_at);

-- The figures inside a submission ----------------------------------------------------
CREATE TABLE IF NOT EXISTS submission_line (
    submission_id       bigint NOT NULL REFERENCES submission (submission_id) ON DELETE CASCADE,
    item_code           text NOT NULL REFERENCES report_item (item_code),
    value               numeric(18, 2) NOT NULL,
    PRIMARY KEY (submission_id, item_code)                     -- an item appears once per submission
);

-- An append-only history of what happened (who did what, when) -------------------------
CREATE TABLE IF NOT EXISTS submission_event (
    event_id            bigserial PRIMARY KEY,
    institution_id      integer NOT NULL REFERENCES institution (institution_id),
    period_start        date NOT NULL REFERENCES reporting_period (period_start),
    event_type          text NOT NULL CHECK (event_type IN ('submitted', 'resubmitted', 'rejected')),
    submission_id       bigint REFERENCES submission (submission_id),
    detail              text,
    occurred_at         timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_event_occurred_at ON submission_event (occurred_at);

-- A rule the database enforces itself: items that can't be negative are rejected.
-- A CHECK constraint can't look at another table, so this is a trigger.
-- If it fires, the WHOLE submission transaction is rolled back (no half-saved return).
CREATE OR REPLACE FUNCTION reject_invalid_negative() RETURNS trigger AS $$
BEGIN
    IF NEW.value < 0 AND NOT (SELECT can_be_negative FROM report_item WHERE item_code = NEW.item_code) THEN
        RAISE EXCEPTION 'Item % cannot be negative (got %)', NEW.item_code, NEW.value
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_submission_line_sign ON submission_line;
CREATE TRIGGER trg_submission_line_sign
    BEFORE INSERT OR UPDATE ON submission_line
    FOR EACH ROW EXECUTE FUNCTION reject_invalid_negative();
