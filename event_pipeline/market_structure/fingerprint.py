"""
Reaction outcome measurement and fingerprint aggregation.

After a LevelTouch is recorded, the RecorderWindow schedules measurement
3 candles later.  When the window closes, it:
  1. Classifies the reaction outcome
  2. Writes a level_reactions row
  3. Incrementally updates the level_fingerprints aggregate

The FingerprintStore provides query helpers used by the signal bridge.
"""
from __future__ import annotations

import json
import math
import sqlite3
import time
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from typing import Iterable

import numpy as np

from .schema import transaction


# Number of candles to wait before measuring the reaction outcome.
REACTION_WINDOW = 3

# Minimum |delta| as fraction of ATR to count as a directional reaction.
ATR_THRESHOLD = 0.50


@dataclass
class ReactionOutcome:
    touch_id: str
    outcome: str           # bounce_bullish | bounce_bearish | breakout_bullish | breakout_bearish | choppy
    max_up_pct: float
    max_down_pct: float
    close_3_delta_pct: float
    atr_intensity: float
    follow_through_candles: int
    measured_at: int
    # Close-based excursion (how far it ran on a CLOSE basis, not wick) — the
    # realistic favorable/adverse move that should drive exit/partial targets.
    max_up_close_pct: float = 0.0
    max_down_close_pct: float = 0.0


def classify_outcome(
    touch_close: float,
    window_high: np.ndarray,
    window_low: np.ndarray,
    window_close: np.ndarray,
    atr_at_touch: float,
    level_value: float,
) -> ReactionOutcome | None:
    """Classify a reaction given the OHLC arrays of the post-touch window."""
    if len(window_close) == 0:
        return None
    if abs(touch_close) < 1e-10:
        return None

    max_up_pct = float((np.max(window_high) - touch_close) / touch_close * 100)
    max_down_pct = float((touch_close - np.min(window_low)) / touch_close * 100)
    # Close-based excursion: how far price ran/fell on a CLOSE basis (no wick).
    max_up_close_pct = float((np.max(window_close) - touch_close) / touch_close * 100)
    max_down_close_pct = float((touch_close - np.min(window_close)) / touch_close * 100)
    final_close = float(window_close[-1])
    delta_pct = (final_close - touch_close) / touch_close * 100
    atr_intensity = abs(delta_pct / 100 * touch_close) / atr_at_touch if atr_at_touch > 1e-10 else 0.0

    # Classify: did price continue past the level or reverse from it?
    # "Breakout" means price moved *through* the level in the dominant direction.
    # "Bounce"  means price touched and reversed.
    broke_above = final_close > level_value and touch_close <= level_value
    broke_below = final_close < level_value and touch_close >= level_value

    if abs(delta_pct / 100 * touch_close) < atr_at_touch * ATR_THRESHOLD:
        outcome = "choppy"
    elif delta_pct > 0:
        outcome = "breakout_bullish" if broke_above else "bounce_bullish"
    else:
        outcome = "breakout_bearish" if broke_below else "bounce_bearish"

    # Count how many consecutive candles continued in the dominant direction
    direction = 1 if delta_pct > 0 else -1
    follow = 0
    prev = touch_close
    for c in window_close:
        if (c - prev) * direction > 0:
            follow += 1
        prev = c

    return ReactionOutcome(
        touch_id="",  # filled by caller
        outcome=outcome,
        max_up_pct=round(max_up_pct, 4),
        max_down_pct=round(max_down_pct, 4),
        close_3_delta_pct=round(delta_pct, 4),
        atr_intensity=round(atr_intensity, 4),
        follow_through_candles=follow,
        measured_at=int(time.time()),
        max_up_close_pct=round(max_up_close_pct, 4),
        max_down_close_pct=round(max_down_close_pct, 4),
    )


def record_reaction(conn: sqlite3.Connection, reaction: ReactionOutcome) -> None:
    """Write a reaction row and update the fingerprint aggregate."""
    with transaction(conn):
        conn.execute(
            """
            INSERT OR REPLACE INTO level_reactions
              (touch_id, outcome, max_up_pct, max_down_pct,
               close_3_delta_pct, atr_intensity, follow_through_candles, measured_at,
               max_up_close_pct, max_down_close_pct)
            VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            (
                reaction.touch_id,
                reaction.outcome,
                reaction.max_up_pct,
                reaction.max_down_pct,
                reaction.close_3_delta_pct,
                reaction.atr_intensity,
                reaction.follow_through_candles,
                reaction.measured_at,
                reaction.max_up_close_pct,
                reaction.max_down_close_pct,
            ),
        )

    # Rebuild fingerprint aggregate for this touch's context
    row = conn.execute(
        "SELECT pair, timeframe, level_type, candle_pattern FROM level_touches WHERE touch_id=?",
        (reaction.touch_id,),
    ).fetchone()
    if row:
        _update_fingerprint(conn, row["pair"], row["timeframe"], row["level_type"])


def _aggregate_rows(rows: list) -> tuple:
    """Compute aggregate stats from a list of reaction rows.

    Returns a tuple: (total, bb, bear, bkb, bkr, choppy, avg_atr, avg_vol, top_patterns_json).
    Used by both the all-regime and per-regime aggregation paths.
    """
    counts = Counter(r["outcome"] for r in rows)
    total = len(rows)
    avg_atr = float(np.mean([r["atr_intensity"] for r in rows]))
    avg_vol = float(np.mean([r["volume_ratio"] for r in rows]))
    pattern_counts = Counter(r["candle_pattern"] for r in rows if r["candle_pattern"] != "none")
    top_patterns = json.dumps([p for p, _ in pattern_counts.most_common(5)])
    return (
        total,
        counts.get("bounce_bullish", 0),
        counts.get("bounce_bearish", 0),
        counts.get("breakout_bullish", 0),
        counts.get("breakout_bearish", 0),
        counts.get("choppy", 0),
        round(avg_atr, 4),
        round(avg_vol, 4),
        top_patterns,
    )


def _update_fingerprint(
    conn: sqlite3.Connection, pair: str, timeframe: str, level_type: str
) -> None:
    rows = conn.execute(
        """
        SELECT r.outcome, r.atr_intensity, t.volume_ratio, t.candle_pattern, t.regime
        FROM level_reactions r
        JOIN level_touches t ON t.touch_id = r.touch_id
        WHERE t.pair=? AND t.timeframe=? AND t.level_type=?
        """,
        (pair, timeframe, level_type),
    ).fetchall()

    if not rows:
        return

    (total, bb, bear, bkb, bkr, choppy, avg_atr, avg_vol, top_patterns) = _aggregate_rows(rows)
    now = int(time.time())

    with transaction(conn):
        # --- All-regime aggregate (existing table) ---
        conn.execute(
            """
            INSERT INTO level_fingerprints
              (pair, timeframe, level_type, sample_count,
               bounce_bullish_count, bounce_bearish_count,
               breakout_bullish_count, breakout_bearish_count, choppy_count,
               avg_atr_intensity, avg_volume_ratio, top_patterns, updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(pair, timeframe, level_type) DO UPDATE SET
              sample_count=excluded.sample_count,
              bounce_bullish_count=excluded.bounce_bullish_count,
              bounce_bearish_count=excluded.bounce_bearish_count,
              breakout_bullish_count=excluded.breakout_bullish_count,
              breakout_bearish_count=excluded.breakout_bearish_count,
              choppy_count=excluded.choppy_count,
              avg_atr_intensity=excluded.avg_atr_intensity,
              avg_volume_ratio=excluded.avg_volume_ratio,
              top_patterns=excluded.top_patterns,
              updated_at=excluded.updated_at
            """,
            (
                pair, timeframe, level_type, total,
                bb, bear, bkb, bkr, choppy,
                avg_atr, avg_vol, top_patterns, now,
            ),
        )

        # --- Per-regime aggregates (level_fingerprints_regime) ---
        # Group rows by the regime column recorded at touch time.
        by_regime: dict[str, list] = {}
        for r in rows:
            regime = str(r["regime"] or "unknown")
            by_regime.setdefault(regime, []).append(r)

        for regime, regime_rows in by_regime.items():
            (rt, rbb, rbear, rbkb, rbkr, rchoppy, ravg_atr, ravg_vol, rtp) = _aggregate_rows(regime_rows)
            conn.execute(
                """
                INSERT INTO level_fingerprints_regime
                  (pair, timeframe, level_type, regime, sample_count,
                   bounce_bullish_count, bounce_bearish_count,
                   breakout_bullish_count, breakout_bearish_count, choppy_count,
                   avg_atr_intensity, avg_volume_ratio, top_patterns, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(pair, timeframe, level_type, regime) DO UPDATE SET
                  sample_count=excluded.sample_count,
                  bounce_bullish_count=excluded.bounce_bullish_count,
                  bounce_bearish_count=excluded.bounce_bearish_count,
                  breakout_bullish_count=excluded.breakout_bullish_count,
                  breakout_bearish_count=excluded.breakout_bearish_count,
                  choppy_count=excluded.choppy_count,
                  avg_atr_intensity=excluded.avg_atr_intensity,
                  avg_volume_ratio=excluded.avg_volume_ratio,
                  top_patterns=excluded.top_patterns,
                  updated_at=excluded.updated_at
                """,
                (
                    pair, timeframe, level_type, regime, rt,
                    rbb, rbear, rbkb, rbkr, rchoppy,
                    ravg_atr, ravg_vol, rtp, now,
                ),
            )


# ---------------------------------------------------------------------------
# Fingerprint query helpers
# ---------------------------------------------------------------------------

@dataclass
class FingerprintSummary:
    pair: str
    timeframe: str
    level_type: str
    sample_count: int
    bounce_bullish_rate: float
    bounce_bearish_rate: float
    breakout_bullish_rate: float
    breakout_bearish_rate: float
    choppy_rate: float
    avg_atr_intensity: float
    avg_volume_ratio: float
    top_patterns: list[str]
    directional_edge: float    # max(bullish_rate, bearish_rate) - 0.5; >0 = edge exists
    dominant_direction: str    # 'bullish' | 'bearish' | 'neutral'

    MIN_SAMPLES = 15  # below this we have no statistical confidence

    @property
    def has_edge(self) -> bool:
        # directional_edge is now signed deviation from 0.5 among decisive trades.
        # ±0.08 means the dominant direction wins 58% vs 42% of decisive outcomes.
        return self.sample_count >= self.MIN_SAMPLES and abs(self.directional_edge) >= 0.08


def get_fingerprint(
    conn: sqlite3.Connection,
    pair: str,
    timeframe: str,
    level_type: str,
) -> FingerprintSummary | None:
    row = conn.execute(
        "SELECT * FROM level_fingerprints WHERE pair=? AND timeframe=? AND level_type=?",
        (pair, timeframe, level_type),
    ).fetchone()
    if not row:
        return None
    return _row_to_summary(row)


def get_fingerprints_for_pair(
    conn: sqlite3.Connection, pair: str, timeframe: str
) -> list[FingerprintSummary]:
    rows = conn.execute(
        "SELECT * FROM level_fingerprints WHERE pair=? AND timeframe=? ORDER BY sample_count DESC",
        (pair, timeframe),
    ).fetchall()
    return [_row_to_summary(r) for r in rows]


def get_all_fingerprints(conn: sqlite3.Connection) -> list[FingerprintSummary]:
    rows = conn.execute(
        "SELECT * FROM level_fingerprints ORDER BY pair, timeframe, level_type"
    ).fetchall()
    return [_row_to_summary(r) for r in rows]


# ---------------------------------------------------------------------------
# Regime vocabulary mapping
# ---------------------------------------------------------------------------

# Router / indicator side uses:  "bull" | "bear" | "neutral"
# level_touches.regime uses:     "trending" | "ranging" | "volatile" | "unknown"
#
# Mapping rationale:
#   bull   → trending  (price advancing in a trend; bull market = trending up)
#   bear   → trending  (downtrend is still a trending regime; bearish bear = trending down)
#   neutral → ranging  (no clear trend → price is channelling / mean-reverting)
#
# "volatile" has no direct router-side analogue; it surfaces only from the
# historical data (e.g. very wide ATR candles).  We do NOT map to it on the
# live signal path — if a user wanted it they would pass it explicitly.
#
# This mapping is intentionally conservative: we prefer the higher-sample
# fallback over silently missing a regime row.

_ROUTER_REGIME_TO_TOUCH_REGIME: dict[str, str] = {
    "bull":    "trending",
    "bear":    "trending",
    "neutral": "ranging",
}


def map_router_regime(trend_regime: str) -> str:
    """Map a router-side trend_regime ('bull'/'bear'/'neutral') to the
    level_touches.regime vocabulary ('trending'/'ranging'/'volatile'/'unknown').

    Used to look up regime-conditioned fingerprints at signal time.
    Returns 'unknown' for unrecognised values so the caller falls through
    to the all-regime aggregate.
    """
    return _ROUTER_REGIME_TO_TOUCH_REGIME.get(str(trend_regime).lower(), "unknown")


def get_fingerprint_regime(
    conn: sqlite3.Connection,
    pair: str,
    timeframe: str,
    level_type: str,
    regime: str,
) -> FingerprintSummary | None:
    """Return a regime-conditioned FingerprintSummary for the given context.

    If the regime-specific row has fewer than MIN_SAMPLES reactions, falls back
    to the all-regime aggregate so thin-regime contexts degrade gracefully rather
    than returning None or misleading stats.

    `regime` should be in the level_touches vocabulary ('trending'/'ranging'/
    'volatile'/'unknown'); use `map_router_regime()` to convert from the router
    side before calling this function.
    """
    row = conn.execute(
        """
        SELECT pair, timeframe, level_type,
               sample_count,
               bounce_bullish_count, bounce_bearish_count,
               breakout_bullish_count, breakout_bearish_count, choppy_count,
               avg_atr_intensity, avg_volume_ratio, top_patterns, updated_at
        FROM level_fingerprints_regime
        WHERE pair=? AND timeframe=? AND level_type=? AND regime=?
        """,
        (pair, timeframe, level_type, regime),
    ).fetchone()

    if row and row["sample_count"] >= FingerprintSummary.MIN_SAMPLES:
        # Synthesise a sqlite3.Row-compatible object so _row_to_summary works.
        # We reuse the same _row_to_summary helper; the regime table has all
        # the same columns (pair/timeframe/level_type are in the SELECT above).
        return _row_to_summary(row)

    # Fallback: all-regime aggregate.
    return get_fingerprint(conn, pair, timeframe, level_type)


@dataclass
class FingerprintScore:
    """The named per-coin reaction scoring contract over a FingerprintSummary.

    All measures are normalized to ~0..1 so they compose. `composite` is the single
    number routing should trust; it is scaled by `sufficiency` so a thin sample can
    never masquerade as a strong edge.
    """
    pair: str
    timeframe: str
    event_type: str
    direction: str            # bullish | bearish | neutral
    intensity: float          # reaction magnitude vs ATR (avg_atr_intensity, normalized)
    consistency: float        # directional reliability (|edge| scaled to 0..1)
    sensitivity: float        # 1 - choppy_rate: how often a touch is decisive
    recency: float            # recency-weighted edge freshness (0..1; 1 = no decay info)
    sufficiency: float        # sample_count / MIN_SAMPLES, capped at 1
    composite: float          # blended, sufficiency-scaled headline score (0..1)
    sample_count: int
    confidence_kind: str = "composite"


def score_fingerprint(
    summary: "FingerprintSummary",
    *,
    recency: float = 1.0,
) -> FingerprintScore:
    """Derive the named scoring contract from a FingerprintSummary.

    `recency` defaults to 1.0 (neutral); callers with reaction timestamps can pass a
    recency-weighted freshness via `compute_recency()`.
    """
    intensity = min(max(summary.avg_atr_intensity, 0.0) / 2.0, 1.0)   # ~2×ATR move ⇒ full
    consistency = min(abs(summary.directional_edge) * 2.0, 1.0)        # edge 0.5 ⇒ full
    sensitivity = max(0.0, min(1.0 - summary.choppy_rate, 1.0))
    sufficiency = min(summary.sample_count / FingerprintSummary.MIN_SAMPLES, 1.0)
    recency = max(0.0, min(recency, 1.0))
    # Quality blend: consistency leads (does it pick a direction reliably), then
    # sensitivity (does it react at all), then intensity (how hard). Recency multiplies.
    quality = 0.5 * consistency + 0.3 * sensitivity + 0.2 * intensity
    composite = round(sufficiency * recency * quality, 4)
    return FingerprintScore(
        pair=summary.pair,
        timeframe=summary.timeframe,
        event_type=summary.level_type,
        direction=summary.dominant_direction,
        intensity=round(intensity, 4),
        consistency=round(consistency, 4),
        sensitivity=round(sensitivity, 4),
        recency=round(recency, 4),
        sufficiency=round(sufficiency, 4),
        composite=composite,
        sample_count=summary.sample_count,
    )


def compute_recency(
    conn: sqlite3.Connection,
    pair: str,
    timeframe: str,
    level_type: str,
    *,
    half_life_days: float = 30.0,
    limit: int = 200,
) -> float:
    """Recency-weighted directional freshness for an event context (0..1).

    Recent decisive reactions count more (exp half-life). Returns the share of
    recency-weight that agrees with the dominant direction — high = the edge is
    still showing up lately, low = it's gone stale.
    """
    rows = conn.execute(
        """
        SELECT r.outcome, r.measured_at
        FROM level_reactions r
        JOIN level_touches t ON t.touch_id = r.touch_id
        WHERE t.pair=? AND t.timeframe=? AND t.level_type=?
        ORDER BY r.measured_at DESC
        LIMIT ?
        """,
        (pair, timeframe, level_type, int(limit)),
    ).fetchall()
    if not rows:
        return 1.0
    now = time.time()
    decay = math.log(2) / (half_life_days * 86400.0)
    bull = bear = 0.0
    for row in rows:
        outcome = row["outcome"]
        if outcome == "choppy":
            continue
        w = math.exp(-decay * max(0.0, now - float(row["measured_at"])))
        if "bullish" in outcome:
            bull += w
        elif "bearish" in outcome:
            bear += w
    decisive = bull + bear
    if decisive <= 1e-9:
        return 1.0
    return round(max(bull, bear) / decisive, 4)


def _row_to_summary(row: sqlite3.Row) -> FingerprintSummary:
    total = max(row["sample_count"], 1)
    bb = row["bounce_bullish_count"] / total
    bear = row["bounce_bearish_count"] / total
    bkb = row["breakout_bullish_count"] / total
    bkr = row["breakout_bearish_count"] / total
    bullish_total = bb + bkb
    bearish_total = bear + bkr
    # Directional edge = how strongly one direction dominates decisive (non-choppy) trades.
    # Ignoring choppy removes noise and measures the quality of the directional skew.
    decisive = bullish_total + bearish_total
    if decisive > 0.10:
        decisive_bias = bullish_total / decisive   # 0=all bearish, 1=all bullish, 0.5=neutral
        edge = decisive_bias - 0.5                 # signed: positive=bullish, negative=bearish
        dom = "bullish" if decisive_bias > 0.55 else (
            "bearish" if decisive_bias < 0.45 else "neutral"
        )
    else:
        edge = 0.0
        dom = "neutral"
    return FingerprintSummary(
        pair=row["pair"],
        timeframe=row["timeframe"],
        level_type=row["level_type"],
        sample_count=row["sample_count"],
        bounce_bullish_rate=round(bb, 4),
        bounce_bearish_rate=round(bear, 4),
        breakout_bullish_rate=round(bkb, 4),
        breakout_bearish_rate=round(bkr, 4),
        choppy_rate=round(row["choppy_count"] / total, 4),
        avg_atr_intensity=row["avg_atr_intensity"],
        avg_volume_ratio=row["avg_volume_ratio"],
        top_patterns=json.loads(row["top_patterns"]),
        directional_edge=round(edge, 4),
        dominant_direction=dom,
    )
