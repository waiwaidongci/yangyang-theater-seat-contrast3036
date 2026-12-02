-- 巡演多场合批拟合、场馆归档清表与仪器固定偏差校准。
-- 003: merge lineage, instrument calibration records, archive retention state.

-- ---------------------------------------------------------------------------
-- Datasets gain a venue archive lifecycle.  After archiving the live per-point
-- original table (datasets.rows) is purged; archive_rows keeps the sealed
-- basis needed by the tour's consolidated refit so an archived venue still
-- participates exactly once in a pooled merge and late fixed-bias calibrations
-- can still be applied.
-- ---------------------------------------------------------------------------
ALTER TABLE datasets ADD COLUMN IF NOT EXISTS state text NOT NULL DEFAULT 'active'
    CHECK (state IN ('active', 'archived'));
ALTER TABLE datasets ADD COLUMN IF NOT EXISTS archived_at timestamptz;
ALTER TABLE datasets ADD COLUMN IF NOT EXISTS archived_by uuid REFERENCES users(id);
ALTER TABLE datasets ADD COLUMN IF NOT EXISTS archive_rows jsonb
    CHECK (archive_rows IS NULL OR jsonb_typeof(archive_rows) = 'array');
ALTER TABLE datasets ALTER COLUMN rows DROP NOT NULL;

CREATE INDEX IF NOT EXISTS datasets_state ON datasets (state, created_at DESC);

-- ---------------------------------------------------------------------------
-- Every run can merge several observation batches (多场合并).  The ledger is
-- the concurrency-safe inclusion record: one row per batch per run, unique
-- position and unique (run, batch), so each batch is counted exactly once.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS run_batches (
    run_id uuid NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    dataset_id uuid NOT NULL REFERENCES datasets(id),
    position integer NOT NULL CHECK (position >= 0),
    row_count integer NOT NULL CHECK (row_count BETWEEN 1 AND 5000),
    checksum char(64) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, dataset_id),
    UNIQUE (run_id, position)
);

CREATE INDEX IF NOT EXISTS run_batches_dataset ON run_batches (dataset_id);
CREATE INDEX IF NOT EXISTS run_batches_run_position ON run_batches (run_id, position);

-- ---------------------------------------------------------------------------
-- Late instrument calibration records.  Each record carries the fixed clarity
-- bias (dB) of one instrument (台).  The effective bias for an instrument is
-- its newest record; correction is applied to that instrument's points before
-- the pooled fit.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS calibrations (
    id uuid PRIMARY KEY,
    record_no text NOT NULL UNIQUE,
    instrument_id text NOT NULL CHECK (char_length(instrument_id) BETWEEN 1 AND 48),
    bias_db double precision NOT NULL CHECK (bias_db BETWEEN -30 AND 30),
    note text NOT NULL DEFAULT '',
    request_key text,
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (created_by, request_key)
);

CREATE INDEX IF NOT EXISTS calibrations_instrument_recent
    ON calibrations (instrument_id, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS calibrations_created ON calibrations (created_at DESC, id DESC);

-- ---------------------------------------------------------------------------
-- A calibration that changes the correction basis supersedes already completed
-- fits that used the affected instrument.  Their frozen reports stay readable
-- by run id (当时依据), but new handoffs (release views) stop until a
-- recalculated run is approved.
-- ---------------------------------------------------------------------------
ALTER TABLE runs ADD COLUMN IF NOT EXISTS superseded_at timestamptz;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS superseded_reason text;

CREATE INDEX IF NOT EXISTS runs_superseded ON runs (superseded_at)
    WHERE superseded_at IS NOT NULL;
