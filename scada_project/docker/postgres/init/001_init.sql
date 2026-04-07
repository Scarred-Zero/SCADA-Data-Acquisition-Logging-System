-- =============================================================================
-- 001_init.sql
-- SCADA Data Acquisition System — Initial Schema
-- Auto-executed by PostgreSQL on first container boot via
-- /docker-entrypoint-initdb.d/ volume mount.
-- =============================================================================

-- ── Enable useful extensions ──────────────────────────────────────────────────
-- pg_stat_statements: tracks query performance (useful for tuning later)
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;


-- =============================================================================
-- TABLE: plc_tags
-- Registry of every tag the system monitors.
-- Populated once at startup by the poller; rarely changes after that.
-- =============================================================================
CREATE TABLE IF NOT EXISTS plc_tags (
    tag_id      SERIAL          PRIMARY KEY,
    tag_name    VARCHAR(64)     NOT NULL UNIQUE,  -- App-level name e.g. "zone1_temp"
    unit        VARCHAR(16),                       -- Engineering unit e.g. "°C", "bar"
    description TEXT                               -- Human-readable label for reports
);

-- Fast lookup by name (used on every insert to resolve tag_id)
CREATE INDEX IF NOT EXISTS idx_plc_tags_name ON plc_tags(tag_name);


-- =============================================================================
-- TABLE: readings
-- Time-series core: one row per tag per poll cycle.
-- This table will grow to millions of rows — design decisions explained below.
-- =============================================================================
CREATE TABLE IF NOT EXISTS readings (
    reading_id  BIGSERIAL       PRIMARY KEY,
    tag_id      INTEGER         NOT NULL REFERENCES plc_tags(tag_id) ON DELETE CASCADE,
    value       NUMERIC(12, 4)  NOT NULL,
    -- WHY NUMERIC not FLOAT:
    --   FLOAT (IEEE 754) has representation errors: 4.1 stored as 4.09999999...
    --   NUMERIC stores exact decimal values — critical for audit trails and
    --   regulatory compliance in industrial environments.
    quality     SMALLINT        NOT NULL DEFAULT 192,
    -- WHY quality column:
    --   OPC-UA / SCADA convention: 192 = Good, 0 = Bad, 64 = Uncertain.
    --   Allows downstream queries to filter out bad-quality readings without
    --   deleting data — preserves the audit record.
    timestamp   TIMESTAMPTZ     NOT NULL DEFAULT now()
    -- WHY TIMESTAMPTZ not TIMESTAMP:
    --   TIMESTAMP stores local time with no zone info — ambiguous across DST
    --   boundaries and when servers move regions. TIMESTAMPTZ stores UTC
    --   internally and converts on display. Industrial systems often span
    --   time zones; always store UTC.
);

-- Composite index: tag_id + timestamp covers the most common query pattern:
-- "give me all readings for tag X between time A and time B"
CREATE INDEX IF NOT EXISTS idx_readings_tag_time
    ON readings(tag_id, timestamp DESC);


-- =============================================================================
-- TABLE: fault_events
-- Tracks discrete fault occurrences: when they triggered and when resolved.
-- Separate from readings because faults have lifecycle (open/closed),
-- not just a value at a point in time.
-- =============================================================================
CREATE TABLE IF NOT EXISTS fault_events (
    event_id        BIGSERIAL       PRIMARY KEY,
    tag_id          INTEGER         NOT NULL REFERENCES plc_tags(tag_id) ON DELETE CASCADE,
    fault_code      SMALLINT        NOT NULL,
    triggered_at    TIMESTAMPTZ     NOT NULL DEFAULT now(),
    resolved_at     TIMESTAMPTZ     NULL
    -- NULL resolved_at = fault is still active (open event)
    -- Non-NULL = fault cleared at that timestamp
);

-- Index for querying open (unresolved) faults efficiently
CREATE INDEX IF NOT EXISTS idx_fault_events_open
    ON fault_events(tag_id, resolved_at)
    WHERE resolved_at IS NULL;


-- =============================================================================
-- SEED DATA: plc_tags
-- Insert the known tags so tag_id lookups work from first poll cycle.
-- ON CONFLICT DO NOTHING makes this safe to re-run (idempotent).
-- =============================================================================
INSERT INTO plc_tags (tag_name, unit, description) VALUES
    ('zone1_temp',      '°C',   'Zone 1 temperature sensor'),
    ('line1_pressure',  'bar',  'Line 1 process pressure'),
    ('motor1_rpm',      'RPM',  'Motor 1 shaft speed'),
    ('conveyor1_speed', 'm/s',  'Conveyor belt 1 linear speed'),
    ('fault_code',      '',     'System fault code register (0 = no fault)')
ON CONFLICT (tag_name) DO NOTHING;