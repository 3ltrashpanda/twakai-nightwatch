"""
Database maintenance for the market structure SQLite store.

Retention policy (defaults, all configurable):
  candles           keep 45 days  — covers SMA-200 lookback (200 × 15m ≈ 2 days) with 22× safety margin
  level_touches     keep 90 days  — raw granular signal history
  level_reactions   keep 90 days  — linked to touches; purged together
  pending_signals   keep 14 days  — short-lived dispatch queue

Before purging, older touches + reactions are rolled into monthly summary tables:
  touch_summary_monthly    — per (pair, tf, level_type, month): counts + avg quality metrics
  reaction_summary_monthly — per (pair, tf, level_type, month): outcome distribution + avg intensity

Run frequency: daily (called automatically at service start if last run was >23 h ago).
"""
from __future__ import annotations

import logging
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# ── Retention windows ──────────────────────────────────────────────────────────
CANDLE_KEEP_DAYS   = 45
TOUCH_KEEP_DAYS    = 90
SIGNAL_KEEP_DAYS   = 14
CHUNK_SIZE         = 50_000   # rows deleted per transaction to avoid write locks


# ── Helpers ────────────────────────────────────────────────────────────────────

def _month_str(ts: int) -> str:
    """Unix timestamp → 'YYYY-MM'."""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m")


def _cutoff(days: int) -> int:
    return int(time.time()) - days * 86400


def _table_size(conn: sqlite3.Connection, table: str) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _page_stats(conn: sqlite3.Connection) -> tuple[int, int]:
    page_count = conn.execute("PRAGMA page_count").fetchone()[0]
    page_size  = conn.execute("PRAGMA page_size").fetchone()[0]
    return page_count, page_size


# ── Core maintenance steps ─────────────────────────────────────────────────────

def _summarize_touches(conn: sqlite3.Connection, cutoff_ts: int) -> int:
    """
    Aggregate level_touches older than cutoff_ts into touch_summary_monthly.
    Uses INSERT OR REPLACE so repeated runs are idempotent.
    Returns count of source rows covered.

    Avoids correlated subqueries by aggregating in Python — faster on 1M+ rows.
    """
    from collections import Counter, defaultdict

    # Single pass over all old touches
    rows = conn.execute(
        """SELECT pair, timeframe, level_type,
                  strftime('%Y-%m', datetime(touch_ts, 'unixepoch')) AS ym,
                  volume_ratio, zone_strength_score, candle_pattern, regime
           FROM level_touches
           WHERE touch_ts < ?
           ORDER BY pair, timeframe, level_type, ym""",
        (cutoff_ts,),
    ).fetchall()

    if not rows:
        return 0

    # Aggregate in Python
    groups: dict[tuple, dict] = {}
    for pair, tf, lt, ym, vol, zss, pat, reg in rows:
        key = (pair, tf, lt, ym)
        if key not in groups:
            groups[key] = {
                "touch_count": 0,
                "vol_sum": 0.0, "zss_sum": 0.0, "zss_max": 0.0,
                "patterns": Counter(), "regimes": Counter(),
            }
        g = groups[key]
        g["touch_count"] += 1
        g["vol_sum"]  += vol  or 1.0
        g["zss_sum"]  += zss  or 0.0
        g["zss_max"]   = max(g["zss_max"], zss or 0.0)
        g["patterns"][pat or "none"] += 1
        g["regimes"][reg or "unknown"] += 1

    now = int(time.time())
    batch = []
    for (pair, tf, lt, ym), g in groups.items():
        n = g["touch_count"]
        batch.append((
            pair, tf, lt, ym,
            n,
            round(g["vol_sum"] / n, 4),
            round(g["zss_sum"] / n, 4),
            round(g["zss_max"], 4),
            g["patterns"].most_common(1)[0][0],
            g["regimes"].most_common(1)[0][0],
            now, now,
        ))

    conn.executemany(
        """INSERT OR REPLACE INTO touch_summary_monthly
           (pair, timeframe, level_type, year_month,
            touch_count, avg_volume_ratio, avg_zone_strength, max_zone_strength,
            top_pattern, top_regime, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        batch,
    )

    return len(rows)


def _summarize_reactions(conn: sqlite3.Connection, cutoff_ts: int) -> None:
    """
    Aggregate level_reactions (joined to touches for the month key) into
    reaction_summary_monthly. Also idempotent via INSERT OR REPLACE.
    """
    now = int(time.time())
    conn.execute("""
        INSERT OR REPLACE INTO reaction_summary_monthly
            (pair, timeframe, level_type, year_month,
             sample_count,
             bounce_bullish_count, bounce_bearish_count,
             breakout_bullish_count, breakout_bearish_count, choppy_count,
             avg_atr_intensity, avg_close_3_delta_pct, avg_zone_strength,
             created_at, updated_at)
        SELECT
            t.pair, t.timeframe, t.level_type,
            strftime('%Y-%m', datetime(t.touch_ts, 'unixepoch')) AS year_month,
            COUNT(*)                                AS sample_count,
            SUM(r.outcome = 'bounce_bullish')       AS bounce_bullish_count,
            SUM(r.outcome = 'bounce_bearish')       AS bounce_bearish_count,
            SUM(r.outcome = 'breakout_bullish')     AS breakout_bullish_count,
            SUM(r.outcome = 'breakout_bearish')     AS breakout_bearish_count,
            SUM(r.outcome = 'choppy')               AS choppy_count,
            AVG(r.atr_intensity)                    AS avg_atr_intensity,
            AVG(r.close_3_delta_pct)                AS avg_close_3_delta_pct,
            AVG(t.zone_strength_score)              AS avg_zone_strength,
            ? AS created_at, ? AS updated_at
        FROM level_touches t
        JOIN level_reactions r ON r.touch_id = t.touch_id
        WHERE t.touch_ts < ?
        GROUP BY t.pair, t.timeframe, t.level_type, year_month
    """, (now, now, cutoff_ts))


def _chunked_delete(conn: sqlite3.Connection, table: str, where: str, params: tuple) -> int:
    """Delete rows in CHUNK_SIZE batches; returns total deleted."""
    total = 0
    while True:
        conn.execute("BEGIN")
        cur = conn.execute(
            f"DELETE FROM {table} WHERE rowid IN "
            f"(SELECT rowid FROM {table} WHERE {where} LIMIT {CHUNK_SIZE})",
            params,
        )
        deleted = cur.rowcount
        conn.execute("COMMIT")
        total += deleted
        if deleted < CHUNK_SIZE:
            break
    return total


def _purge_touches(conn: sqlite3.Connection, cutoff_ts: int) -> tuple[int, int]:
    """
    Purge old level_reactions then level_touches (FK ordering).
    Returns (reactions_purged, touches_purged).
    """
    # Collect old touch_ids first (reactions FK references touches)
    old_ids = conn.execute(
        "SELECT touch_id FROM level_touches WHERE touch_ts < ?", (cutoff_ts,)
    ).fetchall()
    if not old_ids:
        return 0, 0

    # Disable FK checks temporarily so we can delete in bulk efficiently
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        r_del = _chunked_delete(conn, "level_reactions", "touch_id IN "
            "(SELECT touch_id FROM level_touches WHERE touch_ts < ?)", (cutoff_ts,))
        t_del = _chunked_delete(conn, "level_touches", "touch_ts < ?", (cutoff_ts,))
    finally:
        conn.execute("PRAGMA foreign_keys=ON")

    return r_del, t_del


def _purge_candles(conn: sqlite3.Connection, cutoff_ts: int) -> int:
    return _chunked_delete(conn, "candles", "ts < ?", (cutoff_ts,))


def _purge_signals(conn: sqlite3.Connection, cutoff_ts: int) -> int:
    return _chunked_delete(conn, "pending_signals",
                           "generated_at < ? AND dispatched = 1", (cutoff_ts,))


# ── Public API ─────────────────────────────────────────────────────────────────

def run_maintenance(
    conn: sqlite3.Connection,
    *,
    touch_keep_days: int  = TOUCH_KEEP_DAYS,
    candle_keep_days: int = CANDLE_KEEP_DAYS,
    signal_keep_days: int = SIGNAL_KEEP_DAYS,
    dry_run: bool         = False,
) -> dict[str, Any]:
    """
    Full maintenance pass:
      1. Summarize old touches → touch_summary_monthly
      2. Summarize old reactions → reaction_summary_monthly
      3. Purge old reactions + touches
      4. Purge old candles
      5. Purge old dispatched signals
      6. VACUUM to reclaim disk space

    Returns a result dict suitable for logging/API response.
    """
    run_id = uuid.uuid4().hex[:16]
    started = int(time.time())

    # Register run in audit log
    conn.execute(
        "INSERT OR IGNORE INTO db_maintenance_log "
        "(run_id, started_at, status) VALUES (?,?,?)",
        (run_id, started, "running"),
    )
    conn.commit()

    log.info("[maintenance] run=%s starting (dry_run=%s)", run_id, dry_run)

    pages_before, page_size = _page_stats(conn)

    touch_cutoff  = _cutoff(touch_keep_days)
    candle_cutoff = _cutoff(candle_keep_days)
    signal_cutoff = _cutoff(signal_keep_days)

    touches_summarized = 0
    touches_purged     = 0
    reactions_purged   = 0
    candles_purged     = 0
    signals_purged     = 0

    try:
        # Step 1 & 2: Summarize before purging
        log.info("[maintenance] summarizing touches older than %d days", touch_keep_days)
        touches_summarized = _summarize_touches(conn, touch_cutoff)
        conn.commit()
        _summarize_reactions(conn, touch_cutoff)
        conn.commit()
        log.info("[maintenance] summarized %d touch rows into monthly tables", touches_summarized)

        if not dry_run:
            # Step 3: Purge raw touches + reactions
            log.info("[maintenance] purging touches/reactions older than %d days", touch_keep_days)
            reactions_purged, touches_purged = _purge_touches(conn, touch_cutoff)
            log.info("[maintenance] purged %d reactions, %d touches", reactions_purged, touches_purged)

            # Step 4: Purge old candles
            log.info("[maintenance] purging candles older than %d days", candle_keep_days)
            candles_purged = _purge_candles(conn, candle_cutoff)
            log.info("[maintenance] purged %d candles", candles_purged)

            # Step 5: Purge old dispatched signals
            signals_purged = _purge_signals(conn, signal_cutoff)
            log.info("[maintenance] purged %d dispatched signals", signals_purged)

            # Step 6: VACUUM to reclaim disk space and defragment
            log.info("[maintenance] running VACUUM")
            conn.execute("VACUUM")

    except Exception as exc:
        log.exception("[maintenance] run=%s FAILED: %s", run_id, exc)
        conn.execute(
            "UPDATE db_maintenance_log SET finished_at=?, status=? WHERE run_id=?",
            (int(time.time()), f"error: {exc}", run_id),
        )
        conn.commit()
        raise

    pages_after, _ = _page_stats(conn)
    bytes_freed = max(0, (pages_before - pages_after)) * page_size

    finished = int(time.time())
    conn.execute(
        """UPDATE db_maintenance_log
           SET finished_at=?, touches_summarized=?, touches_purged=?,
               reactions_purged=?, candles_purged=?, signals_purged=?,
               bytes_freed=?, status=?
           WHERE run_id=?""",
        (finished, touches_summarized, touches_purged, reactions_purged,
         candles_purged, signals_purged, bytes_freed, "ok", run_id),
    )
    conn.commit()

    result = {
        "run_id":             run_id,
        "dry_run":            dry_run,
        "duration_s":         finished - started,
        "touches_summarized": touches_summarized,
        "touches_purged":     touches_purged,
        "reactions_purged":   reactions_purged,
        "candles_purged":     candles_purged,
        "signals_purged":     signals_purged,
        "bytes_freed":        bytes_freed,
        "mb_freed":           round(bytes_freed / 1024 / 1024, 2),
    }
    log.info("[maintenance] run=%s OK in %ds — freed %.1f MB", run_id, finished - started, result["mb_freed"])
    return result


def maintenance_due(conn: sqlite3.Connection, interval_hours: int = 23) -> bool:
    """True if no successful run has completed within the last interval_hours."""
    cutoff = int(time.time()) - interval_hours * 3600
    row = conn.execute(
        "SELECT MAX(finished_at) FROM db_maintenance_log WHERE status='ok'",
    ).fetchone()
    last_run = row[0] if row and row[0] else 0
    return last_run < cutoff


def maintenance_history(conn: sqlite3.Connection, limit: int = 20) -> list[dict]:
    """Return recent maintenance run log entries."""
    rows = conn.execute(
        "SELECT * FROM db_maintenance_log ORDER BY started_at DESC LIMIT ?", (limit,)
    ).fetchall()
    return [dict(r) for r in rows]
