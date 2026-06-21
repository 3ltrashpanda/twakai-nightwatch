from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import time

import numpy as np
import pandas as pd


TIMEFRAME_RULES = {
    "5m": ("5min", 1.0, 2, 0.0020),
    "1h": ("1h", 2.5, 2, 0.0030),
    "4h": ("4h", 4.5, 2, 0.0040),
    "1d": ("1D", 7.5, 1, 0.0060),
    "1w": ("1W-MON", 11.0, 1, 0.0100),
}
SOURCE_ROW_LIMITS = {"5m": 12000, "1h": 18000}

# ── Alert-quality gates (Phase 1: candle body + volume + divergence) ──────────
MIN_BODY_PCT = 0.25         # reaction candle must have a real body (not a doji/wick)
MAX_OPPOSING_WICK = 0.55    # reject when the wick against the trade dominates
BOUNCE_MIN_RELVOL = 1.0     # bounce needs ≥ average volume
BREAKOUT_MIN_RELVOL = 1.2   # breakout needs clearly elevated volume
# Phase 2: require the NEXT candle to confirm the reaction (close above the
# reaction candle's body-high) before alerting. Costs 1 bar of latency, kills
# most wick traps. ON for live; the scanner may pass require_confirmation=False
# for research/backtest. A strong bullish divergence bypasses it (already a
# multi-bar confirmation).
REQUIRE_CONFIRMATION_CANDLE = True


def _rsi(close: np.ndarray, period: int = 14) -> np.ndarray:
    """Wilder RSI (pure numpy, no talib)."""
    n = len(close)
    if n < period + 1:
        return np.full(n, 50.0)
    delta = np.diff(close)
    gain = np.where(delta > 0, delta, 0.0)
    loss = np.where(delta < 0, -delta, 0.0)
    avg_gain = np.zeros(n)
    avg_loss = np.zeros(n)
    avg_gain[period] = gain[:period].mean()
    avg_loss[period] = loss[:period].mean()
    for i in range(period + 1, n):
        avg_gain[i] = (avg_gain[i - 1] * (period - 1) + gain[i - 1]) / period
        avg_loss[i] = (avg_loss[i - 1] * (period - 1) + loss[i - 1]) / period
    rs = np.divide(avg_gain, avg_loss, out=np.full(n, 100.0), where=avg_loss > 1e-12)
    rsi = 100.0 - 100.0 / (1.0 + rs)
    rsi[:period] = 50.0
    return rsi


def _bullish_divergence(close: np.ndarray, lookback: int = 16) -> bool:
    """Price makes a lower low while RSI makes a higher low over the lookback —
    a classic high-probability reversal tell into support."""
    if len(close) < lookback + 2:
        return False
    rsi = _rsi(close)
    w = close[-lookback:]
    rw = rsi[-lookback:]
    mid = lookback // 2
    earlier_i = int(np.argmin(w[:mid]))
    recent_i = mid + int(np.argmin(w[mid:]))
    return bool(w[recent_i] < w[earlier_i] and rw[recent_i] > rw[earlier_i] + 1.0)


@dataclass
class LevelCandidate:
    price: float
    kind: str
    timestamp: int
    timeframe: str
    timeframe_weight: float
    tolerance_pct: float


def normalize_ohlcv(frame: pd.DataFrame) -> pd.DataFrame:
    required = {"date", "open", "high", "low", "close", "volume"}
    if not required.issubset(frame.columns):
        raise ValueError(f"OHLCV frame missing columns: {sorted(required - set(frame.columns))}")
    normalized = frame[list(required)].copy()
    normalized["date"] = pd.to_datetime(normalized["date"], utc=True)
    normalized = normalized.sort_values("date").drop_duplicates("date")
    for column in ("open", "high", "low", "close", "volume"):
        normalized[column] = pd.to_numeric(normalized[column], errors="coerce")
    return normalized.dropna().reset_index(drop=True)


def resample_completed(frame: pd.DataFrame, rule: str, now: pd.Timestamp | None = None) -> pd.DataFrame:
    normalized = normalize_ohlcv(frame).set_index("date")
    resampled = normalized.resample(rule, label="left", closed="left").agg(
        {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    ).dropna()
    current = now or pd.Timestamp.now(tz="UTC")
    offset = pd.tseries.frequencies.to_offset(rule)
    completed = resampled.index + offset <= current
    return resampled.loc[completed].reset_index()


def discover_pair_frames(data_dir: Path, pair: str) -> dict[str, pd.DataFrame]:
    symbol = pair.replace("/", "_")
    frames = {}
    for timeframe in ("5m", "1h"):
        path = data_dir / f"{symbol}-{timeframe}.feather"
        if path.exists():
            frame = pd.read_feather(path)
            frames[timeframe] = normalize_ohlcv(
                frame.tail(SOURCE_ROW_LIMITS[timeframe]).reset_index(drop=True)
            )
    hourly = frames.get("1h")
    if hourly is not None:
        for timeframe in ("4h", "1d", "1w"):
            frames[timeframe] = resample_completed(hourly, TIMEFRAME_RULES[timeframe][0])
    return frames


def detect_key_levels(
    pair: str,
    frames: dict[str, pd.DataFrame],
    *,
    minimum_reactions: int = 2,
    max_levels: int = 24,
    now: int | None = None,
) -> dict:
    generated_at = now or int(time.time())
    candidates: list[LevelCandidate] = []
    coverage = {}
    latest_frame = next(
        (frames[name] for name in ("5m", "1h", "4h", "1d", "1w") if name in frames),
        None,
    )
    if latest_frame is None or latest_frame.empty:
        return _empty_book(pair, generated_at, coverage)
    current_price = float(latest_frame["close"].iloc[-1])
    market_at = int(pd.Timestamp(latest_frame["date"].iloc[-1]).timestamp())

    for timeframe, frame in frames.items():
        if timeframe not in TIMEFRAME_RULES or len(frame) < 5:
            continue
        normalized = normalize_ohlcv(frame)
        _, weight, pivot_radius, minimum_tolerance = TIMEFRAME_RULES[timeframe]
        coverage[timeframe] = {
            "candles": len(normalized),
            "first_at": int(normalized["date"].iloc[0].timestamp()),
            "last_at": int(normalized["date"].iloc[-1].timestamp()),
            "derived": timeframe in {"4h", "1d", "1w"},
        }
        candidates.extend(
            _pivot_candidates(normalized, timeframe, weight, pivot_radius, minimum_tolerance)
        )

    zones = _cluster_candidates(candidates, generated_at)
    zones = [zone for zone in zones if zone["reactions"] >= minimum_reactions]
    zones.sort(key=lambda row: (-row["significance"], abs(row["price"] - current_price)))
    zones = zones[:max_levels]
    # Cointopography dimensions: liquidity (volume traded in band), dwell (stickiness).
    _augment_zone_liquidity(zones, frames)
    reaction = classify_latest_reaction(latest_frame, zones)
    return {
        "pair": pair,
        "generated_at": generated_at,
        "market_data_at": market_at,
        "current_price": current_price,
        "coverage": coverage,
        "level_count": len(zones),
        "levels": zones,
        "confirmation": reaction,
    }


def classify_latest_reaction(frame: pd.DataFrame, zones: list[dict],
                             require_confirmation: bool = REQUIRE_CONFIRMATION_CANDLE) -> dict:
    """Classify the most recent candle's interaction with the nearest key level zone.

    Confirmation patterns (long only for competition):
    - support_bounce:    candle low touched zone lower boundary, closed bullishly above zone midpoint
    - breakout_retest:   price recently broke above zone, pulled back into zone, closed above midpoint
    - breakout:          candle closed clearly above zone upper after consolidating inside
    - resistance_rejection: candle high touched zone upper, closed bearishly (informational, not traded)
    - failed_breakdown:  candle low pierced zone lower but closed back inside zone
    """
    normalized = normalize_ohlcv(frame)
    if len(normalized) < 4 or not zones:
        return {"state": "none", "confirmed": False, "conviction": 0.0}
    current = normalized.iloc[-1]
    previous = normalized.iloc[-2]
    recent = normalized.iloc[-8:-1]
    close = float(current["close"])
    high = float(current["high"])
    low = float(current["low"])
    candle_range = max(high - low, close * 1e-8)
    close_location = (close - low) / candle_range
    # Best close_location across last 3 candles — catches reversals that already happened
    last3 = normalized.iloc[-3:]
    best_cl_3 = max(
        float((row["close"] - row["low"]) / max(float(row["high"] - row["low"]), float(row["close"]) * 1e-8))
        for _, row in last3.iterrows()
    )
    # Reaction-candle anatomy + volume + divergence (alert-quality gates). Gate on
    # the candle that actually made the bullish reaction (best close-location of
    # the last 3), not just the latest, since best_cl_3 may reference a prior bar.
    from event_pipeline.market_structure.candlestick import anatomy as _anatomy
    closes_arr = normalized["close"].to_numpy(dtype=float)
    vols = normalized["volume"].to_numpy(dtype=float)
    vol_avg = float(np.mean(vols[-21:-1])) if len(vols) >= 6 else (float(np.mean(vols)) if len(vols) else 0.0)
    _cl = lambda r: float((r["close"] - r["low"]) / max(float(r["high"] - r["low"]), float(r["close"]) * 1e-8))
    react_row = max((row for _, row in last3.iterrows()), key=_cl)
    react = _anatomy(float(react_row["open"]), float(react_row["high"]),
                     float(react_row["low"]), float(react_row["close"]))
    react_relvol = (float(react_row["volume"]) / vol_avg) if vol_avg > 1e-9 else 1.0
    bull_div = _bullish_divergence(closes_arr)

    best = None
    priority = {"breakout_retest": 4, "breakout": 3, "support_bounce": 3,
                "failed_breakdown": 2, "resistance_rejection": 1}

    for zone in zones:
        lower = float(zone["lower"])
        upper = float(zone["upper"])
        zone_width = upper - lower
        midpoint = (lower + upper) / 2.0
        # Proximity over the last 3 bars (not just the current candle) so a bounce
        # that touched the level a bar or two ago still registers after a
        # confirmation candle moves price up off the level.
        approach_band = zone_width * 0.30  # 30% of zone width counts as "near boundary"
        near_lower = float(last3["low"].min()) <= lower + approach_band
        near_upper = float(last3["high"].max()) >= upper - approach_band
        inside_zone = lower <= close <= upper
        above_zone = close > upper
        recent_above = (recent["close"] > upper).any()

        # Skip doji / indecision candles — no directional signal
        if close_location < 0.15 or close_location > 0.85:
            if candle_range < close * 0.001:  # tiny range, genuine doji — skip
                continue

        state = None
        direction = None

        # ── Long setups ──────────────────────────────────────────────────────
        # Use best_cl_3 (best close_location across last 3 candles) so a
        # bullish reversal candle from 1-2 periods ago still registers.
        if near_lower and best_cl_3 >= 0.35 and (inside_zone or above_zone):
            if recent_above and inside_zone:
                state = "breakout_retest"
            else:
                state = "support_bounce"
            direction = "long"

        elif above_zone and best_cl_3 >= 0.45 and recent_above:
            state = "breakout"
            direction = "long"

        elif near_lower and low < lower and inside_zone and best_cl_3 >= 0.40:
            # Candle pierced below lower but recovered back inside — failed breakdown / spring
            state = "failed_breakdown"
            direction = "long"

        # ── Short setup (informational, not traded in competition) ────────────
        elif near_upper and close_location <= 0.45 and (inside_zone or close < lower):
            state = "resistance_rejection"
            direction = "short"

        if state is None:
            continue

        # ── Alert-quality gate for LONG setups ────────────────────────────────
        # Require a real bullish BODY (not a faded wick) + VOLUME confirmation
        # (or bullish divergence). This is what stops an alert firing just because
        # a candle wicked into the zone and closed weak.
        if direction == "long":
            body_ok = react["body_pct"] >= MIN_BODY_PCT and (react["bullish"] or react["lower_wick_pct"] >= 0.40)
            wick_trap = react["upper_wick_pct"] >= MAX_OPPOSING_WICK and react["body_pct"] < 0.45
            min_vol = BREAKOUT_MIN_RELVOL if state == "breakout" else BOUNCE_MIN_RELVOL
            vol_ok = react_relvol >= min_vol or bull_div   # divergence can substitute for volume
            if not body_ok or wick_trap or not vol_ok:
                continue   # wick spike / weak body / unconfirmed by volume → no alert

            # Phase 2: confirmation candle — require the CURRENT candle to close
            # above the reaction candle's body-high, and the reaction to have
            # happened on a PRIOR bar (so we're confirming, not front-running a
            # bar that just printed). Divergence bypasses (already multi-bar).
            if require_confirmation and not bull_div:
                react_body_high = max(float(react_row["open"]), float(react_row["close"]))
                reaction_is_prior = bool(react_row["date"] != current["date"])
                confirmed_next = close >= react_body_high or float(current["open"]) >= react_body_high
                if not (reaction_is_prior and confirmed_next):
                    continue   # wait for the confirmation candle

        # Conviction: zone significance + bonus for high-priority states
        significance_score = min(float(zone["significance"]) / 15.0, 0.50)
        state_bonus = {"breakout_retest": 0.25, "breakout": 0.15,
                       "support_bounce": 0.15, "failed_breakdown": 0.10}.get(state, 0.0)
        cl_bonus = max(0.0, (best_cl_3 - 0.50) * 0.20) if direction == "long" else 0.0
        div_bonus = 0.10 if (bull_div and direction == "long") else 0.0
        vol_bonus = min(0.10, max(0.0, (react_relvol - 1.0) * 0.10)) if direction == "long" else 0.0
        conviction = min(1.0, 0.20 + significance_score + state_bonus + cl_bonus + div_bonus + vol_bonus)

        candidate = {
            "state": state,
            "confirmed": True,
            "direction": direction,
            "conviction": round(conviction, 4),
            "level_price": zone["price"],
            "level_lower": zone["lower"],
            "level_upper": zone["upper"],
            "reactions": zone["reactions"],
            "timeframes": zone["timeframes"],
            "significance": zone["significance"],
            # alert-quality context (surfaced for the router prompt + trace)
            "bullish_divergence": bool(bull_div),
            "rel_volume": round(react_relvol, 2),
            "reaction_body_pct": round(react["body_pct"], 2),
        }
        rank = (priority[state], conviction)
        if best is None or rank > best[0]:
            best = (rank, candidate)
    return best[1] if best else {"state": "none", "confirmed": False, "conviction": 0.0}


def _pivot_candidates(
    frame: pd.DataFrame,
    timeframe: str,
    weight: float,
    radius: int,
    minimum_tolerance: float,
) -> list[LevelCandidate]:
    high = frame["high"].astype(float)
    low = frame["low"].astype(float)
    atr = (high - low).rolling(14, min_periods=3).mean()
    window = radius * 2 + 1
    pivot_high = high.eq(high.rolling(window, center=True, min_periods=window).max())
    pivot_low = low.eq(low.rolling(window, center=True, min_periods=window).min())
    # A centered pivot is only usable after the right-side confirmation candles close.
    confirmed_limit = len(frame) - radius
    candidates = []
    for index in range(radius, max(radius, confirmed_limit)):
        kind = "resistance" if bool(pivot_high.iloc[index]) else (
            "support" if bool(pivot_low.iloc[index]) else None
        )
        if kind is None:
            continue
        price = float(high.iloc[index] if kind == "resistance" else low.iloc[index])
        atr_pct = float(atr.iloc[index] / price) if price > 0 and math.isfinite(atr.iloc[index]) else 0.0
        candidates.append(
            LevelCandidate(
                price=price,
                kind=kind,
                timestamp=int(frame["date"].iloc[index].timestamp()),
                timeframe=timeframe,
                timeframe_weight=weight,
                tolerance_pct=max(minimum_tolerance, min(atr_pct * 0.35, 0.025)),
            )
        )
    return candidates


def _cluster_candidates(candidates: list[LevelCandidate], now: int) -> list[dict]:
    cluster_states: list[dict] = []
    for candidate in sorted(candidates, key=lambda row: row.price):
        if not cluster_states:
            cluster_states.append(_new_cluster(candidate))
            continue
        cluster = cluster_states[-1]
        center = cluster["weighted_price"] / cluster["weight"]
        tolerance = max(candidate.tolerance_pct, cluster["max_tolerance"])
        if abs(candidate.price - center) / candidate.price <= tolerance:
            cluster["members"].append(candidate)
            cluster["weighted_price"] += candidate.price * candidate.timeframe_weight
            cluster["weight"] += candidate.timeframe_weight
            cluster["max_tolerance"] = tolerance
        else:
            cluster_states.append(_new_cluster(candidate))
    zones = []
    for state in cluster_states:
        cluster = state["members"]
        weights = np.array([row.timeframe_weight for row in cluster], dtype=float)
        prices = np.array([row.price for row in cluster], dtype=float)
        price = float(state["weighted_price"] / state["weight"])
        tolerance = state["max_tolerance"]
        timeframes = sorted({row.timeframe for row in cluster}, key=list(TIMEFRAME_RULES).index)
        latest_at = max(row.timestamp for row in cluster)
        age_days = max(0.0, (now - latest_at) / 86400)
        recency = math.exp(-age_days / 120)
        confluence = 1.0 + 0.35 * (len(timeframes) - 1)
        significance = float(weights.sum() * recency * confluence)
        support_count = sum(row.kind == "support" for row in cluster)
        resistance_count = len(cluster) - support_count
        zones.append(
            {
                "price": round(price, 12),
                "lower": round(price * (1 - tolerance), 12),
                "upper": round(price * (1 + tolerance), 12),
                "tolerance_pct": round(tolerance * 100, 4),
                "kind": (
                    "support" if support_count > resistance_count
                    else "resistance" if resistance_count > support_count
                    else "pivot"
                ),
                "reactions": len(cluster),
                "support_reactions": support_count,
                "resistance_reactions": resistance_count,
                "timeframes": timeframes,
                "latest_reaction_at": latest_at,
                "significance": round(significance, 4),
            }
        )
    return zones


def zone_id_for(pair: str, center_price: float) -> str:
    """Stable id for a liquidity zone — survives recomputation so reactions accrue."""
    sym = pair.replace("/", "")
    return f"{sym}-{center_price:.6g}" if center_price else f"{sym}-0"


def _augment_zone_liquidity(zones: list[dict], frames: dict[str, pd.DataFrame]) -> None:
    """Add cointopography dimensions to each zone in place.

    - volume_liquidity: total volume of candles whose range overlaps the zone band
      (how much was actually traded at this level = liquidity magnitude).
    - dwell_ratio: fraction of candles whose close sits inside the band (stickiness).
    - touch_count: candles that overlapped the band at all.
    Computed on the finest available frame (prefer 5m, else 1h).
    """
    frame = frames.get("5m")
    if frame is None or frame.empty:
        frame = frames.get("1h")
    if frame is None or frame.empty:
        for zone in zones:
            zone.setdefault("volume_liquidity", 0.0)
            zone.setdefault("dwell_ratio", 0.0)
            zone.setdefault("touch_count", zone.get("reactions", 0))
        return
    normalized = normalize_ohlcv(frame)
    high = normalized["high"].to_numpy(dtype=float)
    low = normalized["low"].to_numpy(dtype=float)
    close = normalized["close"].to_numpy(dtype=float)
    volume = normalized["volume"].to_numpy(dtype=float)
    n = max(len(normalized), 1)
    total_volume = float(volume.sum()) or 1.0
    for zone in zones:
        lower = float(zone["lower"])
        upper = float(zone["upper"])
        overlaps = (high >= lower) & (low <= upper)        # candle range touches band
        inside = (close >= lower) & (close <= upper)       # close sits inside band
        touched = int(overlaps.sum())
        zone["volume_liquidity"] = round(float(volume[overlaps].sum()) / total_volume, 6)
        zone["dwell_ratio"] = round(float(inside.sum()) / n, 6)
        zone["touch_count"] = touched


def persist_zones(conn, pair: str, book: dict) -> int:
    """Upsert a pair's zones into liquidity_zones; age out zones no longer present."""
    from event_pipeline.market_structure.schema import transaction
    zones = book.get("levels", []) or []
    now = int(book.get("generated_at") or time.time())
    seen_ids: list[str] = []
    with transaction(conn):
        for zone in zones:
            center = float(zone.get("price") or 0.0)
            zid = zone_id_for(pair, center)
            seen_ids.append(zid)
            timeframes = json.dumps(zone.get("timeframes", []), separators=(",", ":"))
            conn.execute(
                """
                INSERT INTO liquidity_zones
                  (pair, zone_id, center_price, lower, upper, kind, timeframes,
                   confluence_count, significance, volume_liquidity, touch_count,
                   dwell_ratio, first_seen_at, updated_at, active)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)
                ON CONFLICT(pair, zone_id) DO UPDATE SET
                  center_price=excluded.center_price, lower=excluded.lower,
                  upper=excluded.upper, kind=excluded.kind, timeframes=excluded.timeframes,
                  confluence_count=excluded.confluence_count, significance=excluded.significance,
                  volume_liquidity=excluded.volume_liquidity, touch_count=excluded.touch_count,
                  dwell_ratio=excluded.dwell_ratio, updated_at=excluded.updated_at, active=1
                """,
                (pair, zid, center, float(zone.get("lower") or 0.0),
                 float(zone.get("upper") or 0.0), str(zone.get("kind", "pivot")),
                 timeframes, len(zone.get("timeframes", [])),
                 float(zone.get("significance") or 0.0),
                 float(zone.get("volume_liquidity") or 0.0),
                 int(zone.get("touch_count") or 0),
                 float(zone.get("dwell_ratio") or 0.0),
                 now, now),
            )
        # Age out zones for this pair that were not in the latest map.
        if seen_ids:
            placeholders = ",".join("?" * len(seen_ids))
            conn.execute(
                f"UPDATE liquidity_zones SET active=0, updated_at=? "
                f"WHERE pair=? AND active=1 AND zone_id NOT IN ({placeholders})",
                (now, pair, *seen_ids),
            )
    return len(seen_ids)


def _new_cluster(candidate: LevelCandidate) -> dict:
    return {
        "members": [candidate],
        "weighted_price": candidate.price * candidate.timeframe_weight,
        "weight": candidate.timeframe_weight,
        "max_tolerance": candidate.tolerance_pct,
    }


def _empty_book(pair: str, generated_at: int, coverage: dict) -> dict:
    return {
        "pair": pair,
        "generated_at": generated_at,
        "market_data_at": 0,
        "current_price": None,
        "coverage": coverage,
        "level_count": 0,
        "levels": [],
        "confirmation": {"state": "none", "confirmed": False, "conviction": 0.0},
    }
