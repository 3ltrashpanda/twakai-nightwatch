from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import time

import numpy as np
import pandas as pd


TIMEFRAME_RULES = {
    "5m": ("5min", 1.0, 2, 0.0020),   # loaded for volume-liquidity only; excluded from zone candidates
    "1h": ("1h", 2.5, 2, 0.0030),
    "4h": ("4h", 4.5, 2, 0.0040),
    "1d": ("1D", 7.5, 1, 0.0060),
    "1w": ("1W-MON", 11.0, 1, 0.0100),
    "1mo": ("MS", 14.0, 1, 0.0140),   # calendar-month candles; highest weight
}
SOURCE_ROW_LIMITS = {"5m": 12000, "1h": 18000}

# Timeframes used for zone candidate generation (no intraday noise).
# 5m is explicitly excluded — it produces too many low-quality pivot points.
ZONE_TIMEFRAMES = {"1h", "4h", "1d", "1w", "1mo"}

# Classification thresholds.  A zone is "major" when any member timeframe is
# at or above the daily level — these are institutional / multi-day levels.
MAJOR_TIMEFRAMES = {"1d", "1w", "1mo"}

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


def detect_magnet_levels(frame: pd.DataFrame, *, atr_mult: float = 1.8,
                         reversal_loc: float = 0.45, min_touches: int = 2,
                         tol_pct: float = 0.012) -> list[dict]:
    """Find MAGNET levels: prices where candles made a sharp EXTENSION (a wick far
    beyond the body, large vs ATR) and then REVERSED (closed back through), and where
    that happened repeatedly. These are the high-importance reaction zones price gets
    pulled toward — like ETH's ~1500 area (sharp wicks down, big rejection, revisited).

    Returns magnets sorted by strength: each is {price, lower, upper, touches,
    avg_extension, last_ts, strength, side} where side is 'floor' (rejections from
    below) or 'ceiling' (rejections from above) or 'both'.
    """
    df = normalize_ohlcv(frame)
    if len(df) < 40:
        return []
    o = df["open"].to_numpy(float); h = df["high"].to_numpy(float)
    l = df["low"].to_numpy(float); c = df["close"].to_numpy(float)
    v = df["volume"].to_numpy(float)
    ts = (df["date"].astype("int64") // 10**9).to_numpy()
    tr = np.maximum(h[1:] - l[1:], np.maximum(np.abs(h[1:] - c[:-1]), np.abs(l[1:] - c[:-1])))
    atr = pd.Series(np.concatenate([[np.nan], tr])).rolling(14, min_periods=5).mean().to_numpy()

    pts = []  # (price, extension_mag, volume, ts, side)
    for i in range(15, len(df)):
        a = atr[i]
        if not (a > 0):
            continue
        rng = max(h[i] - l[i], 1e-12)
        upper_wick = h[i] - max(o[i], c[i])
        lower_wick = min(o[i], c[i]) - l[i]
        close_loc = (c[i] - l[i]) / rng  # 0=closed at low, 1=closed at high
        # Sharp UP extension that was rejected (closed in the lower portion) → magnet at the high (a ceiling).
        if upper_wick > a * atr_mult and close_loc < reversal_loc:
            pts.append((float(h[i]), upper_wick / a, float(v[i]), int(ts[i]), "ceiling"))
        # Sharp DOWN extension that was rejected (closed in the upper portion) → magnet at the low (a floor).
        if lower_wick > a * atr_mult and close_loc > (1.0 - reversal_loc):
            pts.append((float(l[i]), lower_wick / a, float(v[i]), int(ts[i]), "floor"))

    # Swing-pivot reversals: a local extreme that price then moved sharply AWAY from
    # over the following bars. This catches MULTI-candle reversal levels (the ETH
    # ~1500 swing low that bounced to ~5000) that a single-candle wick test misses.
    k = 3
    for i in range(k, len(df) - k):
        a = atr[i]
        if not (a > 0):
            continue
        if l[i] == float(np.min(l[i - k:i + k + 1])):
            bounce = (float(np.max(c[i:i + k + 1])) - l[i]) / a
            if bounce >= 2.5:
                pts.append((float(l[i]), bounce, float(v[i]), int(ts[i]), "floor"))
        if h[i] == float(np.max(h[i - k:i + k + 1])):
            drop = (h[i] - float(np.min(c[i:i + k + 1]))) / a
            if drop >= 2.5:
                pts.append((float(h[i]), drop, float(v[i]), int(ts[i]), "ceiling"))
    if not pts:
        return []

    pts.sort(key=lambda p: p[0])
    now = int(time.time())
    vol_med = float(np.median([p[2] for p in pts])) or 1.0
    span = max(60 * 86400, (now - min(p[3] for p in pts)) or 1)  # recency horizon
    clusters: list[list] = []
    for p in pts:
        if clusters and abs(p[0] - clusters[-1][0][0]) / max(p[0], 1e-9) <= tol_pct:
            clusters[-1].append(p)
        else:
            clusters.append([p])

    magnets = []
    for cl in clusters:
        # Keep repeated reactions (>=min_touches) OR a single VIOLENT reversal — a
        # giant engulfing/wick at a level (extension >= 3x ATR) is high-importance
        # by itself, like ETH's ~1500 sharp rejection.
        if len(cl) < min_touches and not (len(cl) >= 1 and max(p[1] for p in cl) >= 3.0):
            continue
        prices = [p[0] for p in cl]
        center = sum(prices) / len(prices)
        avg_ext = sum(p[1] for p in cl) / len(cl)
        last_ts = max(p[3] for p in cl)
        sides = {p[4] for p in cl}
        recency = max(0.2, 1.0 - (now - last_ts) / span)        # newer reactions weigh more
        vol_rel = min(2.0, (sum(p[2] for p in cl) / len(cl)) / vol_med)
        # strength: how many times, how violent the rejections, how recent, how heavy.
        strength = float(round(min(1.0, (len(cl) / 5.0) * 0.4 + min(avg_ext / 4.0, 1.0) * 0.3
                                   + recency * 0.2 + (vol_rel / 2.0) * 0.1), 4))
        magnets.append({
            "price": round(center, 10),
            "lower": round(min(prices), 10), "upper": round(max(prices), 10),
            "touches": len(cl), "avg_extension": round(avg_ext, 2),
            "last_ts": last_ts, "strength": strength,
            "side": "both" if len(sides) > 1 else next(iter(sides)),
        })
    magnets.sort(key=lambda m: -m["strength"])
    return magnets


def detect_channel(frame: pd.DataFrame, *, window: int = 90, min_touches: int = 2,
                   min_containment: float = 0.80) -> "dict | None":
    """Detect a parallel price CHANNEL (trend channel) over the recent window — the
    eth-channel pattern: price riding between two parallel rails. Fits a regression
    midline, builds robust parallel upper/lower rails, validates with rail touches
    and price containment. Returns the channel dict or None.

    Keys: direction (up/down/flat), slope_pct_per_bar, upper_rail, lower_rail, mid,
    width_pct, touches_upper, touches_lower, r_squared, position (0=at lower rail,
    1=at upper rail), broke_out ('up'/'down'/None).
    """
    df = normalize_ohlcv(frame)
    n = min(window, len(df))
    if n < 30:
        return None
    seg = df.iloc[-n:]
    high = seg["high"].to_numpy(float)
    low = seg["low"].to_numpy(float)
    close = seg["close"].to_numpy(float)
    x = np.arange(n, dtype=float)
    slope, intercept = np.polyfit(x, close, 1)
    mid = slope * x + intercept
    ss_res = float(np.sum((close - mid) ** 2))
    ss_tot = float(np.sum((close - close.mean()) ** 2))
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else 0.0
    # Robust rails: 88th-percentile deviation (contains most price, ignores 1 outlier wick).
    up_dev = float(np.percentile(high - mid, 88))
    dn_dev = float(np.percentile(mid - low, 88))
    if up_dev <= 0 or dn_dev <= 0:
        return None
    upper = mid + up_dev
    lower = mid - dn_dev
    width = up_dev + dn_dev
    mean_px = float(close.mean()) or 1.0
    width_pct = width / mean_px * 100
    if not (1.0 <= width_pct <= 40.0):           # too tight = noise, too wide = not a channel
        return None
    tol = width * 0.20
    touches_upper = int(np.sum(high >= upper - tol))
    touches_lower = int(np.sum(low <= lower + tol))
    if touches_upper < min_touches or touches_lower < min_touches:
        return None
    contained = float(np.mean((close >= lower - tol) & (close <= upper + tol)))
    if contained < min_containment:
        return None
    cur = close[-1]
    cu, cl = upper[-1], lower[-1]
    pos = (cur - cl) / (cu - cl) if cu > cl else 0.5
    broke_out = "up" if cur > cu + tol else ("down" if cur < cl - tol else None)
    direction = "up" if slope > 0 and r2 > 0.15 else ("down" if slope < 0 and r2 > 0.15 else "flat")
    return {
        "direction": direction,
        "slope_pct_per_bar": round(slope / mean_px * 100, 4),
        "upper_rail": round(float(cu), 8), "lower_rail": round(float(cl), 8),
        "mid": round(float(mid[-1]), 8), "width_pct": round(width_pct, 2),
        "touches_upper": touches_upper, "touches_lower": touches_lower,
        "r_squared": round(float(r2), 3), "position": round(float(pos), 3),
        "broke_out": broke_out,
    }


def detect_trendlines(frame: pd.DataFrame, *, window: int = 150, swing_k: int = 3,
                      min_touches: int = 2, tol_atr: float = 0.6) -> "dict | None":
    """Discover precise support/resistance TRENDLINES by fitting lines through swing
    pivots that price respects — the hand-drawn channel lines. Returns the current
    support line price, resistance line price, their slopes, touch counts, and (if the
    two are roughly parallel) the channel type + where price sits in it.
    """
    df = normalize_ohlcv(frame)
    n = min(window, len(df))
    if n < 40:
        return None
    seg = df.iloc[-n:]
    high = seg["high"].to_numpy(float)
    low = seg["low"].to_numpy(float)
    close = seg["close"].to_numpy(float)
    tr = np.maximum(high[1:] - low[1:], np.abs(high[1:] - close[:-1]))
    atr = float(np.nanmean(tr)) or (close[-1] * 0.01)
    tol = atr * tol_atr
    ph = [i for i in range(swing_k, n - swing_k) if high[i] == np.max(high[i - swing_k:i + swing_k + 1])]
    pl = [i for i in range(swing_k, n - swing_k) if low[i] == np.min(low[i - swing_k:i + swing_k + 1])]

    def _best(piv: list, series: np.ndarray, side: str):
        best = None
        for a in range(len(piv)):
            for b in range(a + 1, len(piv)):
                x1, x2 = piv[a], piv[b]
                if x2 == x1:
                    continue
                slope = (series[x2] - series[x1]) / (x2 - x1)
                icpt = series[x1] - slope * x1
                touches, ok = 0, True
                for j in range(x1, n):
                    line = slope * j + icpt
                    if side == "res" and high[j] > line + tol:
                        ok = False
                        break
                    if side == "sup" and low[j] < line - tol:
                        ok = False
                        break
                    px = high[j] if side == "res" else low[j]
                    if abs(px - line) <= tol:
                        touches += 1
                if ok and touches >= min_touches:
                    score = touches + x2 / n          # prefer more touches + more recent
                    if best is None or score > best[3]:
                        best = (slope, icpt, touches, score)
        return best

    res = _best(ph, high, "res")
    sup = _best(pl, low, "sup")
    if not res and not sup:
        return None
    out: dict = {}
    cur = float(close[-1])
    if res:
        rp = float(res[0] * (n - 1) + res[1])
        out["resistance"] = {"price_now": round(rp, 8),
                             "slope_pct": float(round(res[0] / cur * 100, 4)),
                             "touches": int(res[2])}
    if sup:
        sp = float(sup[0] * (n - 1) + sup[1])
        out["support"] = {"price_now": round(sp, 8),
                          "slope_pct": float(round(sup[0] / cur * 100, 4)),
                          "touches": int(sup[2])}
    if res and sup:
        rp, sp = out["resistance"]["price_now"], out["support"]["price_now"]
        denom = abs(res[0]) + abs(sup[0]) + 1e-12
        if abs(res[0] - sup[0]) / denom < 0.6 and rp > sp:   # roughly parallel = channel
            avg = (res[0] + sup[0]) / 2
            pos = (cur - sp) / (rp - sp) if rp > sp else 0.5
            out["channel"] = {
                "type": "ascending" if avg > 0 else ("descending" if avg < 0 else "horizontal"),
                "slope_pct": float(round(avg / cur * 100, 4)), "position": float(round(pos, 3)),
                "width_pct": float(round((rp - sp) / cur * 100, 2))}
    return out or None


def detect_liquidity_sweep(frame: pd.DataFrame, *, lookback: int = 24, recent: int = 4,
                           min_penetration: float = 0.0008) -> "dict | None":
    """Detect a bullish LIQUIDITY SWEEP (spring): a recent candle's LOW pierced below
    a prior swing low (running the stops resting there) but price RECLAIMED — closed
    back above that level and held. One of the highest-probability reversals.

    Returns {swept_level, sweep_low, penetration_pct, bars_ago, reclaim_strength} or None.
    """
    df = normalize_ohlcv(frame)
    n = len(df)
    if n < lookback + recent + 2:
        return None
    low = df["low"].to_numpy(float)
    close = df["close"].to_numpy(float)
    high = df["high"].to_numpy(float)
    tr = np.maximum(high[1:] - low[1:], np.abs(high[1:] - close[:-1]))
    atr = float(np.nanmean(tr[-lookback:])) or (close[-1] * 0.01)
    # Scan the last few bars for a sweep+reclaim of the prior support.
    for i in range(n - recent, n):
        if i - lookback < 0:
            continue
        prior_low = float(np.min(low[i - lookback:i]))   # the support / stop pool
        if prior_low <= 0:
            continue
        pen = (prior_low - low[i]) / prior_low
        # bar i wicked BELOW prior support but CLOSED back above it (the reclaim)…
        if low[i] < prior_low and close[i] > prior_low and pen >= min_penetration:
            # …and every bar since has held above it (the reclaim stuck).
            if all(close[j] >= prior_low for j in range(i, n)):
                reclaim = (close[-1] - prior_low) / atr if atr > 0 else 0.0
                return {"swept_level": round(float(prior_low), 10), "sweep_low": round(float(low[i]), 10),
                        "penetration_pct": float(round(pen * 100, 3)), "bars_ago": int(n - 1 - i),
                        "reclaim_strength": float(round(reclaim, 2))}
    return None


def detect_volume_climax(frame: pd.DataFrame, *, lookback: int = 20, vol_mult: float = 2.5,
                         recent: int = 3) -> "dict | None":
    """A recent candle with a VOLUME SPIKE (>= vol_mult x its recent average) that is
    also a bullish reversal — closed in the upper portion of its range and/or a long
    lower wick (hammer) after a decline. Capitulation/climax = strong reversal tell.

    Returns {climax_low, vol_x, close_loc, bars_ago} or None.
    """
    df = normalize_ohlcv(frame)
    n = len(df)
    if n < lookback + recent:
        return None
    o = df["open"].to_numpy(float)
    h = df["high"].to_numpy(float)
    l = df["low"].to_numpy(float)
    c = df["close"].to_numpy(float)
    v = df["volume"].to_numpy(float)
    base = v[max(0, n - lookback - recent):n - recent]
    avg_vol = float(np.mean(base)) if base.size else 0.0
    if avg_vol <= 0:                       # no volume (e.g., CoinGecko-sourced pairs)
        return None
    for i in range(n - recent, n):
        if v[i] < avg_vol * vol_mult:
            continue
        rng = h[i] - l[i]
        if rng <= 0:
            continue
        close_loc = (c[i] - l[i]) / rng
        lower_wick = min(o[i], c[i]) - l[i]
        prior_down = c[i - 1] < c[max(0, i - 3)]
        if prior_down and (close_loc > 0.6 or lower_wick > rng * 0.5):
            return {"climax_low": round(float(l[i]), 10), "vol_x": float(round(v[i] / avg_vol, 1)),
                    "close_loc": float(round(close_loc, 2)), "bars_ago": int(n - 1 - i)}
    return None


def detect_vwap_reversion(frame: pd.DataFrame, *, window: int = 30, recent: int = 3,
                          max_dist: float = 2.0) -> "dict | None":
    """Mean-reversion long: price recently dipped to/below the rolling VWAP and is now
    RECLAIMING it (close back above, still near). Works in ranges and pullbacks.

    Returns {vwap, dist_pct, bars_ago} or None.
    """
    df = normalize_ohlcv(frame)
    n = len(df)
    if n < window + recent:
        return None
    h = df["high"].to_numpy(float)
    l = df["low"].to_numpy(float)
    c = df["close"].to_numpy(float)
    v = df["volume"].to_numpy(float)
    if float(np.sum(v[-window:])) <= 0:    # no volume to weight by
        return None
    tp = (h + l + c) / 3.0
    pv = tp * v
    vwap = np.array([pv[max(0, i - window):i + 1].sum() / max(v[max(0, i - window):i + 1].sum(), 1e-9)
                     for i in range(n)])
    cur, cur_vwap = c[-1], vwap[-1]
    if cur_vwap <= 0:
        return None
    dipped = any(l[i] < vwap[i] for i in range(n - recent, n))
    dist = (cur - cur_vwap) / cur_vwap * 100
    if dipped and cur >= cur_vwap and abs(dist) <= max_dist:
        return {"vwap": round(float(cur_vwap), 10), "dist_pct": float(round(dist, 2)), "bars_ago": 0}
    return None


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
        # Monthly: resample from daily for better precision (no aliasing from 1h).
        daily = frames.get("1d")
        if daily is not None and not daily.empty:
            frames["1mo"] = resample_completed(daily, TIMEFRAME_RULES["1mo"][0])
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
        (frames[name] for name in ("5m", "1h", "4h", "1d", "1w", "1mo") if name in frames),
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
            "derived": timeframe in {"4h", "1d", "1w", "1mo"},
        }
        # Only HTF timeframes are used for zone candidate generation.
        # 5m is excluded — intraday pivot noise inflates zone counts and
        # produces low-quality levels that institutions do not respect.
        if timeframe not in ZONE_TIMEFRAMES:
            continue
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
        # Reaction sharpness bonus: each additional pivot hit beyond the first
        # adds diminishing-return weight.  A zone tested 5+ times on HTF is far
        # more significant than one tested once.
        reaction_bonus = 1.0 + 0.20 * math.log1p(len(cluster) - 1)
        significance = float(weights.sum() * recency * confluence * reaction_bonus)
        support_count = sum(row.kind == "support" for row in cluster)
        resistance_count = len(cluster) - support_count
        # Classification: major when any member is from a daily-or-higher timeframe.
        is_major = bool(set(timeframes) & MAJOR_TIMEFRAMES)
        # HTF bonus: major zones get a 1.4× significance multiplier vs minor-only.
        if is_major:
            significance *= 1.4
        classification = "major" if is_major else "minor"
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
                "classification": classification,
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


def _zone_reaction_stats(conn, pair: str, zone_id: str, lower: float, upper: float) -> dict:
    """Query measured reactions at this zone from level_touches + level_reactions.

    Returns {reaction_count, avg_atr_intensity, last_reaction_at, sharpness_bonus}
    where sharpness_bonus is a significance multiplier derived from reaction quality.
    """
    try:
        row = conn.execute(
            """SELECT COUNT(lr.touch_id) AS cnt,
                      AVG(lr.atr_intensity) AS avg_intensity,
                      MAX(lt.touch_ts) AS last_at
               FROM level_touches lt
               JOIN level_reactions lr ON lr.touch_id = lt.touch_id
               WHERE lt.pair = ?
                 AND lt.level_price BETWEEN ? AND ?
                 AND lr.outcome IN ('bounce_bullish','bounce_bearish',
                                    'breakout_bullish','breakout_bearish')""",
            (pair, lower * 0.995, upper * 1.005),
        ).fetchone()
        cnt = int(row[0] or 0)
        avg_intensity = float(row[1] or 0.0)
        last_at = int(row[2] or 0)
        # Sharpness bonus: 1.0 baseline, scaling up with reaction count and ATR intensity.
        # e.g. 5 reactions at 1.5 ATR → bonus ≈ 1.25; 10 reactions at 2.0 ATR → ≈ 1.40
        import math as _m
        sharpness_bonus = 1.0 + 0.08 * _m.log1p(cnt) * min(avg_intensity, 3.0)
        return {
            "reaction_count": cnt,
            "avg_atr_intensity": round(avg_intensity, 4),
            "last_reaction_at": last_at,
            "sharpness_bonus": round(sharpness_bonus, 4),
        }
    except Exception:
        return {"reaction_count": 0, "avg_atr_intensity": 0.0,
                "last_reaction_at": 0, "sharpness_bonus": 1.0}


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
            lower = float(zone.get("lower") or 0.0)
            upper = float(zone.get("upper") or 0.0)
            base_sig = float(zone.get("significance") or 0.0)
            classification = str(zone.get("classification", "minor"))

            # Augment significance with measured reaction sharpness from the DB.
            rs = _zone_reaction_stats(conn, pair, zid, lower, upper)
            final_sig = round(base_sig * rs["sharpness_bonus"], 4)

            conn.execute(
                """
                INSERT INTO liquidity_zones
                  (pair, zone_id, center_price, lower, upper, kind, timeframes,
                   confluence_count, significance, volume_liquidity, touch_count,
                   dwell_ratio, reaction_count, reaction_rate, classification,
                   first_seen_at, last_reaction_at, updated_at, active)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)
                ON CONFLICT(pair, zone_id) DO UPDATE SET
                  center_price=excluded.center_price, lower=excluded.lower,
                  upper=excluded.upper, kind=excluded.kind, timeframes=excluded.timeframes,
                  confluence_count=excluded.confluence_count, significance=excluded.significance,
                  volume_liquidity=excluded.volume_liquidity, touch_count=excluded.touch_count,
                  dwell_ratio=excluded.dwell_ratio,
                  reaction_count=excluded.reaction_count, reaction_rate=excluded.reaction_rate,
                  classification=excluded.classification,
                  last_reaction_at=CASE WHEN excluded.last_reaction_at > 0
                      THEN excluded.last_reaction_at ELSE liquidity_zones.last_reaction_at END,
                  updated_at=excluded.updated_at, active=1
                """,
                (pair, zid, center, lower, upper, str(zone.get("kind", "pivot")),
                 timeframes, len(zone.get("timeframes", [])),
                 final_sig,
                 float(zone.get("volume_liquidity") or 0.0),
                 int(zone.get("touch_count") or 0),
                 float(zone.get("dwell_ratio") or 0.0),
                 rs["reaction_count"], rs["avg_atr_intensity"],
                 classification,
                 now, rs["last_reaction_at"], now),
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
