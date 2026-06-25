"""
SQLite schema for market structure fingerprinting.

Single DB file: user_data/agent/market_structure.sqlite
All timestamps are Unix seconds (INTEGER), prices are REAL.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path


_SCHEMA = """
-- Live + historical OHLCV candles (primary source of truth for fingerprinting).
CREATE TABLE IF NOT EXISTS candles (
    pair        TEXT    NOT NULL,
    timeframe   TEXT    NOT NULL,
    ts          INTEGER NOT NULL,   -- candle open-time, Unix seconds
    open        REAL    NOT NULL,
    high        REAL    NOT NULL,
    low         REAL    NOT NULL,
    close       REAL    NOT NULL,
    volume      REAL    NOT NULL,
    source      TEXT    NOT NULL DEFAULT 'rest', -- rest | ws | feather
    PRIMARY KEY (pair, timeframe, ts)
);
CREATE INDEX IF NOT EXISTS idx_candles_pair_tf_ts
    ON candles (pair, timeframe, ts DESC);

-- Every time price "touches" a structural level on a completed candle.
-- A touch may or may not lead to a strong reaction — we record both.
CREATE TABLE IF NOT EXISTS level_touches (
    touch_id        TEXT    PRIMARY KEY,
    pair            TEXT    NOT NULL,
    timeframe       TEXT    NOT NULL,
    level_type      TEXT    NOT NULL,   -- e.g. sma_approach_50, vwap_approach_below
    level_value     REAL    NOT NULL,   -- indicator price at the candle
    touch_ts        INTEGER NOT NULL,   -- candle open-time of the touching candle
    close_at_touch  REAL    NOT NULL,
    candle_pattern      TEXT    NOT NULL DEFAULT 'none',
    volume_ratio        REAL    NOT NULL DEFAULT 1.0,  -- vs 20-bar average
    regime              TEXT    NOT NULL DEFAULT 'unknown', -- trending | ranging | volatile
    zone_strength_score REAL    NOT NULL DEFAULT 0.0,  -- 0.0–1.0 composite zone quality
    zone_id             TEXT,                          -- FK to liquidity_zones.zone_id (zone-event fingerprints)
    created_at          INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_touches_pair_tf
    ON level_touches (pair, timeframe, touch_ts DESC);
CREATE INDEX IF NOT EXISTS idx_touches_type
    ON level_touches (level_type, touch_ts DESC);

-- Measured outcome for each touch (filled ~3 candles after the touch).
CREATE TABLE IF NOT EXISTS level_reactions (
    touch_id                TEXT    PRIMARY KEY,
    outcome                 TEXT    NOT NULL,   -- bounce_bullish | bounce_bearish |
                                                -- breakout_bullish | breakout_bearish | choppy
    max_up_pct              REAL    NOT NULL DEFAULT 0.0,
    max_down_pct            REAL    NOT NULL DEFAULT 0.0,
    close_3_delta_pct       REAL    NOT NULL DEFAULT 0.0,  -- (close+3 - touch_close) / touch_close
    atr_intensity           REAL    NOT NULL DEFAULT 0.0,  -- |delta| / ATR at touch
    follow_through_candles  INTEGER NOT NULL DEFAULT 0,
    measured_at             INTEGER NOT NULL,
    max_up_close_pct        REAL    NOT NULL DEFAULT 0.0,  -- close-based favorable run
    max_down_close_pct      REAL    NOT NULL DEFAULT 0.0,  -- close-based adverse run
    FOREIGN KEY (touch_id) REFERENCES level_touches (touch_id)
);
CREATE INDEX IF NOT EXISTS idx_reactions_outcome
    ON level_reactions (outcome);

-- Aggregated per-context fingerprints.
-- Context key: (pair, timeframe, level_type).
-- Updated incrementally after each new reaction is recorded.
CREATE TABLE IF NOT EXISTS level_fingerprints (
    pair                    TEXT    NOT NULL,
    timeframe               TEXT    NOT NULL,
    level_type              TEXT    NOT NULL,
    sample_count            INTEGER NOT NULL DEFAULT 0,
    bounce_bullish_count    INTEGER NOT NULL DEFAULT 0,
    bounce_bearish_count    INTEGER NOT NULL DEFAULT 0,
    breakout_bullish_count  INTEGER NOT NULL DEFAULT 0,
    breakout_bearish_count  INTEGER NOT NULL DEFAULT 0,
    choppy_count            INTEGER NOT NULL DEFAULT 0,
    avg_atr_intensity       REAL    NOT NULL DEFAULT 0.0,
    avg_volume_ratio        REAL    NOT NULL DEFAULT 1.0,
    top_patterns            TEXT    NOT NULL DEFAULT '[]',   -- JSON list of strings
    updated_at              INTEGER NOT NULL,
    PRIMARY KEY (pair, timeframe, level_type)
);

-- Per-regime fingerprint aggregates — same stats as level_fingerprints but
-- keyed by (pair, timeframe, level_type, regime).  Populated by
-- _update_fingerprint alongside the all-regime table.  When the per-regime
-- sample_count is below MIN_SAMPLES the system falls back to the all-regime row.
CREATE TABLE IF NOT EXISTS level_fingerprints_regime (
    pair                    TEXT    NOT NULL,
    timeframe               TEXT    NOT NULL,
    level_type              TEXT    NOT NULL,
    regime                  TEXT    NOT NULL,   -- trending | ranging | volatile | unknown
    sample_count            INTEGER NOT NULL DEFAULT 0,
    bounce_bullish_count    INTEGER NOT NULL DEFAULT 0,
    bounce_bearish_count    INTEGER NOT NULL DEFAULT 0,
    breakout_bullish_count  INTEGER NOT NULL DEFAULT 0,
    breakout_bearish_count  INTEGER NOT NULL DEFAULT 0,
    choppy_count            INTEGER NOT NULL DEFAULT 0,
    avg_atr_intensity       REAL    NOT NULL DEFAULT 0.0,
    avg_volume_ratio        REAL    NOT NULL DEFAULT 1.0,
    top_patterns            TEXT    NOT NULL DEFAULT '[]',
    updated_at              INTEGER NOT NULL,
    PRIMARY KEY (pair, timeframe, level_type, regime)
);
CREATE INDEX IF NOT EXISTS idx_fp_regime_pair_tf
    ON level_fingerprints_regime (pair, timeframe, level_type, regime);

-- ── Summary / archive tables ────────────────────────────────────────────────
-- Monthly aggregate of raw level_touches (populated by maintenance, replaces purged rows).
-- Keyed by (pair, timeframe, level_type, year_month).
CREATE TABLE IF NOT EXISTS touch_summary_monthly (
    pair                TEXT    NOT NULL,
    timeframe           TEXT    NOT NULL,
    level_type          TEXT    NOT NULL,
    year_month          TEXT    NOT NULL,   -- 'YYYY-MM'
    touch_count         INTEGER NOT NULL DEFAULT 0,
    avg_volume_ratio    REAL    NOT NULL DEFAULT 1.0,
    avg_zone_strength   REAL    NOT NULL DEFAULT 0.0,
    max_zone_strength   REAL    NOT NULL DEFAULT 0.0,
    top_pattern         TEXT    NOT NULL DEFAULT 'none',
    top_regime          TEXT    NOT NULL DEFAULT 'unknown',
    created_at          INTEGER NOT NULL,
    updated_at          INTEGER NOT NULL,
    PRIMARY KEY (pair, timeframe, level_type, year_month)
);

-- Monthly aggregate of level_reactions (outcome stats per month, replaces purged rows).
CREATE TABLE IF NOT EXISTS reaction_summary_monthly (
    pair                        TEXT    NOT NULL,
    timeframe                   TEXT    NOT NULL,
    level_type                  TEXT    NOT NULL,
    year_month                  TEXT    NOT NULL,
    sample_count                INTEGER NOT NULL DEFAULT 0,
    bounce_bullish_count        INTEGER NOT NULL DEFAULT 0,
    bounce_bearish_count        INTEGER NOT NULL DEFAULT 0,
    breakout_bullish_count      INTEGER NOT NULL DEFAULT 0,
    breakout_bearish_count      INTEGER NOT NULL DEFAULT 0,
    choppy_count                INTEGER NOT NULL DEFAULT 0,
    avg_atr_intensity           REAL    NOT NULL DEFAULT 0.0,
    avg_close_3_delta_pct       REAL    NOT NULL DEFAULT 0.0,
    avg_zone_strength           REAL    NOT NULL DEFAULT 0.0,
    created_at                  INTEGER NOT NULL,
    updated_at                  INTEGER NOT NULL,
    PRIMARY KEY (pair, timeframe, level_type, year_month)
);

-- Audit log for each maintenance run.
CREATE TABLE IF NOT EXISTS db_maintenance_log (
    run_id              TEXT    PRIMARY KEY,
    started_at          INTEGER NOT NULL,
    finished_at         INTEGER,
    touches_summarized  INTEGER NOT NULL DEFAULT 0,
    touches_purged      INTEGER NOT NULL DEFAULT 0,
    reactions_purged    INTEGER NOT NULL DEFAULT 0,
    candles_purged      INTEGER NOT NULL DEFAULT 0,
    signals_purged      INTEGER NOT NULL DEFAULT 0,
    bytes_freed         INTEGER NOT NULL DEFAULT 0,
    status              TEXT    NOT NULL DEFAULT 'running'  -- running | ok | error
);

-- Market watch configuration (which pairs + timeframes are actively monitored).
CREATE TABLE IF NOT EXISTS market_watch_config (
    pair        TEXT    NOT NULL,
    timeframe   TEXT    NOT NULL,
    enabled     INTEGER NOT NULL DEFAULT 1,
    added_at    INTEGER NOT NULL,
    PRIMARY KEY (pair, timeframe)
);

-- Signals emitted by the fingerprint engine, pending dispatch to paper/live.
-- The signal dispatcher thread in TradingLab consumes these.
CREATE TABLE IF NOT EXISTS pending_signals (
    signal_id       TEXT    PRIMARY KEY,
    pair            TEXT    NOT NULL,
    timeframe       TEXT    NOT NULL,
    level_type      TEXT    NOT NULL,
    direction       TEXT    NOT NULL,   -- bullish | bearish
    confidence      REAL    NOT NULL,
    entry_type      TEXT    NOT NULL,   -- mean-reversion | breakout
    reason_codes    TEXT    NOT NULL DEFAULT '[]',  -- JSON list
    generated_at    INTEGER NOT NULL,
    dispatched      INTEGER NOT NULL DEFAULT 0,     -- 0=pending, 1=done
    dispatch_mode   TEXT,               -- paper | live | both | skipped
    dispatch_result TEXT,               -- primary result summary
    paper_result    TEXT,               -- "opened:<pos_id>" | "skip:<reason>"
    live_result     TEXT,               -- "opened:<pos_id>" | "skip:<reason>"
    dispatched_at   INTEGER,
    -- Record envelope: make every signal self-describing & future-legible.
    source          TEXT,               -- fingerprint | cointopography | token_worker
    event_type      TEXT,               -- fingerprint registry name (canonical vocabulary)
    confidence_kind TEXT,               -- statistical_edge | zone_conviction | composite
    zone_id         TEXT,               -- FK to liquidity_zones.zone_id (zone-event signals)
    health_state    TEXT                -- healthy | degraded | quarantined (observe-only)
);
CREATE INDEX IF NOT EXISTS idx_pending_signals_undispatched
    ON pending_signals (dispatched, generated_at DESC);

-- Cointopography: the continuously-recalculated liquidity-zone map per coin.
-- These are the structural levels price is drawn to; a zone-event fingerprint
-- (zone_breakout / zone_support_bounce / …) links back here via level_touches.zone_id.
CREATE TABLE IF NOT EXISTS liquidity_zones (
    pair                TEXT    NOT NULL,
    zone_id             TEXT    NOT NULL,   -- stable id: <PAIR>-<rounded center>-<kind>
    center_price        REAL    NOT NULL,
    lower               REAL    NOT NULL,
    upper               REAL    NOT NULL,
    kind                TEXT    NOT NULL DEFAULT 'pivot',   -- support | resistance | pivot
    timeframes          TEXT    NOT NULL DEFAULT '[]',      -- JSON list of contributing TFs
    confluence_count    INTEGER NOT NULL DEFAULT 1,         -- distinct TFs in the cluster
    significance        REAL    NOT NULL DEFAULT 0.0,       -- weight × recency × confluence
    volume_liquidity    REAL    NOT NULL DEFAULT 0.0,       -- volume traded within the band
    touch_count         INTEGER NOT NULL DEFAULT 0,         -- pivots/candles that formed it
    reaction_count      INTEGER NOT NULL DEFAULT 0,         -- measured reactions at the zone
    dwell_ratio         REAL    NOT NULL DEFAULT 0.0,       -- fraction of candles inside band
    reaction_rate       REAL    NOT NULL DEFAULT 0.0,       -- avg ATR-intensity of reactions
    first_seen_at       INTEGER NOT NULL,
    last_reaction_at    INTEGER NOT NULL DEFAULT 0,
    updated_at          INTEGER NOT NULL,
    active              INTEGER NOT NULL DEFAULT 1,         -- 1=live, 0=aged out
    PRIMARY KEY (pair, zone_id)
);
CREATE INDEX IF NOT EXISTS idx_liquidity_zones_pair_active
    ON liquidity_zones (pair, active, significance DESC);
"""


def open_db(db_path: Path, *, timeout: float = 30.0):
    """Open the market_structure store.

    When MARKET_DB_URL is set, returns a sqlite3-compatible Postgres connection
    (full cutover — see docs/architecture-tiered-sharded.md). Default is sqlite,
    so unsetting MARKET_DB_URL is an instant revert.
    """
    import os
    market_url = os.environ.get("MARKET_DB_URL")
    if market_url:
        from event_pipeline.market_structure.pg_compat import connect as _pg_connect
        return _pg_connect(market_url)
    conn = sqlite3.connect(str(db_path), check_same_thread=False, timeout=timeout)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")   # 30 s before SQLITE_BUSY
    conn.row_factory = sqlite3.Row
    return conn


# Non-destructive column additions for live DBs created before schema updates.
_MIGRATION_COLUMNS = {
    "level_touches": {
        "zone_strength_score": "REAL NOT NULL DEFAULT 0.0",
        "zone_id": "TEXT",
    },
    "level_reactions": {
        "max_up_close_pct": "REAL NOT NULL DEFAULT 0.0",
        "max_down_close_pct": "REAL NOT NULL DEFAULT 0.0",
    },
    "pending_signals": {
        "paper_result": "TEXT", "live_result": "TEXT",
        # Record envelope (Phase 0): make every signal self-describing.
        "source": "TEXT", "event_type": "TEXT", "confidence_kind": "TEXT",
        "zone_id": "TEXT", "health_state": "TEXT",
    },
    "liquidity_zones": {
        # Zone classification: "major" (1d/1w/1mo) or "minor" (1h/4h).
        # Quantifies the structural importance of the level.
        "classification": "TEXT NOT NULL DEFAULT 'minor'",
    },
}

# Run the schema DDL once per process. Critically: re-running ALTER TABLE on
# every _ms_conn() call deadlocks on Postgres (each ADD COLUMN takes an
# AccessExclusiveLock that races concurrent reads). The guard + the
# check-before-alter below mean no lock is ever taken once the columns exist.
_SCHEMA_ENSURED = False


def ensure_schema(conn) -> None:
    global _SCHEMA_ENSURED
    if _SCHEMA_ENSURED:
        return
    conn.executescript(_SCHEMA)
    for table, cols in _MIGRATION_COLUMNS.items():
        for name, decl in cols.items():
            # Only ALTER when the column is genuinely missing — probing it first
            # avoids taking any table lock on the common (already-present) path.
            try:
                conn.execute(f"SELECT {name} FROM {table} LIMIT 0").fetchone()
                continue  # column exists
            except Exception:
                try:
                    conn.rollback()  # clear aborted-tx state (postgres path)
                except Exception:
                    pass
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
            except Exception:
                pass  # raced / already exists
    conn.commit()
    _SCHEMA_ENSURED = True


@contextmanager
def transaction(conn: sqlite3.Connection):
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
