"""
Level touch detection.

Given a pandas DataFrame of OHLCV candles (columns: open, high, low, close,
volume; index is Unix-second timestamps as integers), compute all indicator
levels and return a list of LevelTouch namedtuples for the most-recent candle.

The caller should feed candles incrementally (append new rows) and call
`detect_touches_at(df, idx=-1)` on each new completed candle.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import time
import uuid

import numpy as np
import pandas as pd

from .indicators import (
    accelerator_oscillator,
    atr,
    bollinger,
    ema,
    linear_regression_channel,
    macd,
    obv,
    pivot_levels,
    regime,
    rsi,
    sma,
    vwap_session,
)
import math

from .candlestick import detect_pattern, detect_three_candle_pattern


# Minimum candle history required before any detection runs.
MIN_CANDLES = 210

# Proximity thresholds: a candle "touches" a level if its high or low is
# within this fraction of the current close price.
PROXIMITY: dict[str, float] = {
    "sma_20":          0.004,
    "sma_50":          0.005,
    "sma_200":         0.006,
    "ema_21":          0.004,
    "ema_55":          0.005,
    "vwap":            0.003,
    "bb_upper":        0.002,
    "bb_lower":        0.002,
    "pivot_high":      0.005,
    "pivot_low":       0.005,
    "reg_upper":       0.004,
    "reg_lower":       0.004,
    # High-priority S/R levels
    "prior_day_high":  0.003,
    "prior_day_low":   0.003,
    "prior_week_high": 0.004,
    "prior_week_low":  0.004,
    "equal_highs":     0.004,
    "equal_lows":      0.004,
    "round_number":    0.002,
    "fib_382":         0.003,
    "fib_500":         0.003,
    "fib_618":         0.003,
    # Fair Value Gaps (price fills gap — imbalance zone)
    "fvg_bullish":     0.005,
    "fvg_bearish":     0.005,
    # Order Blocks (last opposing candle before displacement)
    "ob_bullish":      0.006,
    "ob_bearish":      0.006,
}


@dataclass
class LevelTouch:
    touch_id: str
    pair: str
    timeframe: str
    level_type: str
    level_value: float
    touch_ts: int           # candle open-time (Unix seconds)
    close_at_touch: float
    candle_pattern: str
    volume_ratio: float     # current bar volume / 20-bar average
    regime: str
    zone_strength_score: float = 0.0   # 0.0–1.0 composite zone quality score
    created_at: int = field(default_factory=lambda: int(time.time()))


# ---------------------------------------------------------------------------
# Zone strength scoring
# ---------------------------------------------------------------------------

_PATTERN_QUALITY: dict[str, float] = {
    "morning_star":           1.00,
    "evening_star":           1.00,
    "three_white_soldiers":   0.90,
    "three_black_crows":      0.90,
    "bullish_engulfing":      0.85,
    "bearish_engulfing":      0.85,
    "pin_bar_bullish":        0.75,
    "pin_bar_bearish":        0.75,
    "tweezer_bottom":         0.70,
    "tweezer_top":            0.70,
    "hammer":                 0.65,
    "shooting_star":          0.65,
    "strong_bull":            0.60,
    "strong_bear":            0.60,
    "inverted_hammer":        0.55,
    "inverted_shooting_star": 0.55,
    "gravestone_doji":        0.55,
    "dragonfly_doji":         0.55,
    "marubozu_bull":          0.50,
    "marubozu_bear":          0.50,
    "long_legged_doji":       0.45,
    "doji":                   0.35,
    "inside_bar_bull":        0.30,
    "inside_bar_bear":        0.30,
    "spinning_top":           0.20,
    "none":                   0.10,
}

# Level types grouped by structural importance
_LEVEL_TIER: dict[str, float] = {}
for _lt in ("prior_week_high", "prior_week_low"):
    _LEVEL_TIER[_lt] = 0.95
for _lt in ("equal_highs", "equal_lows", "ob_bullish", "ob_bearish",
            "round_number", "sma_cross_above_200", "sma_cross_below_200"):
    _LEVEL_TIER[_lt] = 0.80
for _lt in ("prior_day_high", "prior_day_low",
            "fib_382", "fib_500", "fib_618",
            "fvg_bullish", "fvg_bearish"):
    _LEVEL_TIER[_lt] = 0.60
for _lt in ("pivot_high_approach", "pivot_low_approach",
            "sma_cross_above_50", "sma_cross_below_50",
            "regression_upper", "regression_lower",
            "bb_upper_touch", "bb_lower_touch"):
    _LEVEL_TIER[_lt] = 0.45
for _lt in ("sma_cross_above_20", "sma_cross_below_20",
            "vwap_approach_above", "vwap_approach_below",
            "rsi_oversold_cross", "rsi_overbought_cross",
            "bb_squeeze", "volume_spike"):
    _LEVEL_TIER[_lt] = 0.30


def _compute_zone_strength(
    level_type: str,
    level_value: float,
    pattern: str,
    vol_ratio: float,
    atr_val: float,
    close: float,
) -> float:
    """Return a 0.0–1.0 composite zone quality score for a single touch event.

    Components (weights):
      30% — candle pattern quality (reversal/continuation strength)
      25% — volume conviction relative to 20-bar average
      25% — structural tier of the level type
      10% — round-number proximity of the level value
      10% — ATR precision (how tightly price hit the level)
    """
    # Pattern quality
    pat_score = _PATTERN_QUALITY.get(pattern, 0.10)

    # Volume conviction — saturates at 3× average
    vol_score = min(vol_ratio / 3.0, 1.0)

    # Level tier — walk LEVEL_TIER, also handle SMA/EMA/VWAP approach variants
    tier_score = _LEVEL_TIER.get(level_type)
    if tier_score is None:
        if "sma_approach" in level_type:
            tier_score = 0.35
        elif "ema_approach" in level_type:
            tier_score = 0.35
        else:
            tier_score = 0.25

    # Round-number proximity of level value
    rn_score = 0.0
    if level_value > 0:
        lp = math.log10(level_value)
        primary_step   = 10 ** math.floor(lp)
        secondary_step = primary_step / 2
        for step in (primary_step, secondary_step):
            r = round(level_value / step) * step
            if r > 0 and abs(level_value - r) / level_value < 0.005:
                rn_score = 1.0
                break

    # ATR precision — closer touch relative to ATR = higher score
    atr_score = 0.5
    if atr_val > 1e-6 and close > 1e-10 and level_value > 1e-10:
        dist_pct  = abs(close - level_value) / close
        atr_pct   = atr_val / close
        if atr_pct > 1e-10:
            rel = dist_pct / atr_pct          # 0 = perfect hit, >1 = loose
            atr_score = max(0.0, 1.0 - rel)

    score = (
        pat_score  * 0.30
        + vol_score  * 0.25
        + tier_score * 0.25
        + rn_score   * 0.10
        + atr_score  * 0.10
    )
    return round(min(max(score, 0.0), 1.0), 4)


def _near(price: float, level: float, pct: float) -> bool:
    return abs(price - level) / level <= pct


def _crossed_above(prev: float, curr: float, level: float) -> bool:
    return prev < level <= curr


def _crossed_below(prev: float, curr: float, level: float) -> bool:
    return prev > level >= curr


def compute_indicators(df: pd.DataFrame) -> dict[str, np.ndarray]:
    c = df["close"].to_numpy(dtype=float)
    h = df["high"].to_numpy(dtype=float)
    lo = df["low"].to_numpy(dtype=float)
    v = df["volume"].to_numpy(dtype=float)

    s20 = sma(c, 20)
    s50 = sma(c, 50)
    s200 = sma(c, 200)
    e21 = ema(c, 21)
    e55 = ema(c, 55)
    e50 = ema(c, 50)
    e200 = ema(c, 200)
    atr14 = atr(h, lo, c, 14)
    rsi14 = rsi(c, 14)
    macd_line, macd_sig = macd(c)
    ac = accelerator_oscillator(h, lo)
    obv_arr = obv(c, v)
    bb_mid, bb_up, bb_lo, bb_bw = bollinger(c, 20)
    reg_mid, reg_up, reg_lo = linear_regression_channel(c, 50)
    ph, pl = pivot_levels(h, lo, lookback=10)
    reg_str = regime(c, atr14, s50, bb_bw)

    # VWAP: session reset at midnight UTC. Build session index.
    if not df.index.empty:
        ts_arr = np.array(df.index, dtype="int64")
        days = ts_arr // 86400
        session_start = days != np.concatenate(([days[0] - 1], days[:-1]))
        vwap_arr = np.full(len(c), np.nan)
        start = 0
        for i, is_start in enumerate(session_start):
            if is_start and i > 0:
                vwap_arr[start:i] = vwap_session(h[start:i], lo[start:i], c[start:i], v[start:i])
                start = i
        vwap_arr[start:] = vwap_session(h[start:], lo[start:], c[start:], v[start:])
    else:
        vwap_arr = vwap_session(h, lo, c, v)

    # 20-bar average volume for ratio calculation
    vol_ma20 = sma(v, 20)

    # --- Prior day and prior week high/low (computed from candle timestamps) ---
    ts_arr = np.array(df.index, dtype="int64")
    days_arr  = ts_arr // 86400
    today_day = int(days_arr[-1]) if len(days_arr) else 0
    prev_day  = today_day - 1

    prev_day_mask = days_arr == prev_day
    prior_day_high = float(h[prev_day_mask].max()) if prev_day_mask.any() else None
    prior_day_low  = float(lo[prev_day_mask].min()) if prev_day_mask.any() else None

    # ISO week number (Sun-Sat grouping using day // 7)
    weeks_arr  = days_arr // 7
    today_week = int(weeks_arr[-1]) if len(weeks_arr) else 0
    prev_week_mask = weeks_arr == (today_week - 1)
    prior_week_high = float(h[prev_week_mask].max()) if prev_week_mask.any() else None
    prior_week_low  = float(lo[prev_week_mask].min()) if prev_week_mask.any() else None

    # --- Fibonacci retracements from the most significant recent swing ---
    fib_levels: dict[str, float | None] = {"fib_382": None, "fib_500": None, "fib_618": None}
    ph_valid = [(int(j), float(ph[j])) for j in range(len(ph)) if not np.isnan(ph[j])]
    pl_valid = [(int(j), float(pl[j])) for j in range(len(pl)) if not np.isnan(pl[j])]
    if ph_valid and pl_valid:
        last_ph = max(ph_valid, key=lambda x: x[0])
        last_pl = max(pl_valid, key=lambda x: x[0])
        if last_ph[1] != last_pl[1]:
            swing_high = max(last_ph[1], last_pl[1])
            swing_low  = min(last_ph[1], last_pl[1])
            swing_range = swing_high - swing_low
            fib_levels["fib_382"] = round(swing_high - 0.382 * swing_range, 8)
            fib_levels["fib_500"] = round(swing_high - 0.500 * swing_range, 8)
            fib_levels["fib_618"] = round(swing_high - 0.618 * swing_range, 8)

    return {
        "sma_20": s20, "sma_50": s50, "sma_200": s200,
        "ema_21": e21, "ema_55": e55, "ema_50": e50, "ema_200": e200,
        "atr14": atr14, "rsi14": rsi14,
        "macd": macd_line, "macd_signal": macd_sig, "ac": ac, "obv": obv_arr,
        "bb_up": bb_up, "bb_lo": bb_lo, "bb_bw": bb_bw,
        "reg_up": reg_up, "reg_lo": reg_lo,
        "pivot_high": ph, "pivot_low": pl,
        "vwap": vwap_arr,
        "vol_ma20": vol_ma20,
        "regime": reg_str,
        # High-priority S/R levels
        "prior_day_high":  prior_day_high,
        "prior_day_low":   prior_day_low,
        "prior_week_high": prior_week_high,
        "prior_week_low":  prior_week_low,
        **fib_levels,
    }


def detect_touches_at(
    df: pd.DataFrame,
    indicators: dict[str, np.ndarray],
    pair: str,
    timeframe: str,
    idx: int = -1,
) -> list[LevelTouch]:
    """Detect all level touches at the candle at position `idx`.

    `indicators` should be the result of `compute_indicators(df)` — pass it in
    so the caller can cache it between calls on the same dataset.
    """
    if len(df) < MIN_CANDLES:
        return []

    i = idx if idx >= 0 else len(df) + idx
    if i < 2:
        return []

    row = df.iloc[i]
    prev_row = df.iloc[i - 1]
    prev2_row = df.iloc[i - 2]
    ts = int(df.index[i])
    close = float(row["close"])
    high = float(row["high"])
    low = float(row["low"])
    vol = float(row["volume"])
    prev_close = float(prev_row["close"])
    prev_high = float(prev_row["high"])
    prev_low = float(prev_row["low"])

    if abs(close) < 1e-10:
        return []

    # Volume ratio
    vol_ma = float(indicators["vol_ma20"][i])
    vol_ratio = vol / vol_ma if vol_ma > 1e-10 else 1.0

    # Candle pattern — single + two-candle detection
    pattern = detect_pattern(
        float(row["open"]), high, low, close,
        float(prev_row["open"]), prev_close,
        float(prev_row["high"]), float(prev_row["low"]),
    )
    # Three-candle patterns override single-candle if they fire
    if i >= 2:
        three_pat = detect_three_candle_pattern(
            float(prev2_row["open"]), float(prev2_row["high"]),
            float(prev2_row["low"]),  float(prev2_row["close"]),
            float(prev_row["open"]),  float(prev_row["high"]),
            float(prev_row["low"]),   prev_close,
            float(row["open"]),       high, low, close,
        )
        if three_pat != "none":
            pattern = three_pat

    reg = indicators["regime"]

    # Pre-read indicator values at this index
    def val(key: str) -> float | None:
        arr = indicators[key]
        v = float(arr[i]) if not np.isnan(arr[i]) else None
        return v

    atr_val = val("atr14") or 1e-6
    touches: list[LevelTouch] = []

    def _touch(level_type: str, level_value: float) -> None:
        zs = _compute_zone_strength(level_type, level_value, pattern, vol_ratio, atr_val, close)
        touches.append(LevelTouch(
            touch_id=uuid.uuid4().hex[:20],
            pair=pair,
            timeframe=timeframe,
            level_type=level_type,
            level_value=round(level_value, 8),
            touch_ts=ts,
            close_at_touch=close,
            candle_pattern=pattern,
            volume_ratio=round(vol_ratio, 4),
            regime=reg,
            zone_strength_score=zs,
        ))

    def _prev_val(key: str) -> float | None:
        arr = indicators[key]
        pv = float(arr[i - 1]) if not np.isnan(arr[i - 1]) else None
        return pv

    def _fresh_approach(cur_close: float, cur_h: float, cur_l: float,
                        prv_close: float, prv_h: float, prv_l: float,
                        level: float, prox: float) -> bool:
        """True if current candle is in proximity but previous candle was NOT."""
        cur_in = _near(cur_close, level, prox) or _near(cur_h, level, prox) or _near(cur_l, level, prox)
        prv_in = _near(prv_close, level, prox) or _near(prv_h, level, prox) or _near(prv_l, level, prox)
        return cur_in and not prv_in

    # --- SMA crossovers + fresh approaches ---
    for period, key in [(20, "sma_20"), (50, "sma_50"), (200, "sma_200")]:
        lv = val(key)
        if lv is None:
            continue
        prox = PROXIMITY[key]
        if _crossed_above(prev_close, close, lv):
            _touch(f"sma_cross_above_{period}", lv)
        elif _crossed_below(prev_close, close, lv):
            _touch(f"sma_cross_below_{period}", lv)
        elif _fresh_approach(close, high, low, prev_close, prev_high, prev_low, lv, prox):
            _touch(f"sma_approach_{period}", lv)

    # --- EMA 50/200 golden / death cross ---
    e50, e200 = val("ema_50"), val("ema_200")
    pe50, pe200 = _prev_val("ema_50"), _prev_val("ema_200")
    if None not in (e50, e200, pe50, pe200):
        if pe50 <= pe200 and e50 > e200:
            _touch("ema_golden_cross_50_200", e50)
        elif pe50 >= pe200 and e50 < e200:
            _touch("ema_death_cross_50_200", e50)

    # --- RSI extreme exits (momentum turning out of an extreme) ---
    rc, rp = val("rsi14"), _prev_val("rsi14")
    if rc is not None and rp is not None:
        if rp <= 30.0 < rc:
            _touch("rsi_exit_oversold", close)
        elif rp >= 70.0 > rc:
            _touch("rsi_exit_overbought", close)

    # --- MACD signal-line cross ---
    m, ms = val("macd"), val("macd_signal")
    pm, pms = _prev_val("macd"), _prev_val("macd_signal")
    if None not in (m, ms, pm, pms):
        if pm <= pms and m > ms:
            _touch("macd_cross_up", close)
        elif pm >= pms and m < ms:
            _touch("macd_cross_down", close)

    # --- Breakout bar: a green candle whose body is >= 3x the avg body of the prior 5 ---
    cur_open = float(row["open"])
    if close > cur_open and i >= 6:
        body = close - cur_open
        prev_bodies = [abs(float(df.iloc[i - k]["close"]) - float(df.iloc[i - k]["open"]))
                       for k in range(1, 6)]
        avg_body = sum(prev_bodies) / len(prev_bodies)
        if avg_body > 0 and body >= 3.0 * avg_body:
            _touch("breakout_bar", close)

    # --- Accelerator Oscillator flip (red→green through zero = early trend change) ---
    acc, pacc = val("ac"), _prev_val("ac")
    if acc is not None and pacc is not None:
        if pacc <= 0 < acc:
            _touch("accel_flip_up", close)
        elif pacc >= 0 > acc:
            _touch("accel_flip_down", close)

    # --- OBV divergence: flat/down price + rising OBV = accumulation; up price +
    # falling OBV = distribution (the pump is a fakeout). ---
    obv_a = indicators["obv"]
    if i >= 10:
        c0 = float(df.iloc[i - 10]["close"])
        price_chg = (close - c0) / c0 if c0 > 0 else 0.0
        obv_win = obv_a[i - 10:i + 1]
        obv_rng = max(float(np.max(np.abs(obv_win))), 1.0)
        obv_chg = (obv_a[i] - obv_a[i - 10]) / obv_rng
        if abs(price_chg) < 0.01 and obv_chg > 0.30:
            _touch("obv_accumulation", close)
        elif price_chg > 0.02 and obv_chg < -0.30:
            _touch("obv_distribution", close)

    # --- EMA fresh approaches ---
    for period, key in [(21, "ema_21"), (55, "ema_55")]:
        lv = val(key)
        if lv is None:
            continue
        prox = PROXIMITY[key]
        if _fresh_approach(close, high, low, prev_close, prev_high, prev_low, lv, prox):
            _touch(f"ema_approach_{period}", lv)

    # --- VWAP fresh approach ---
    vwap_val = val("vwap")
    if vwap_val is not None:
        prox = PROXIMITY["vwap"]
        if _fresh_approach(close, high, low, prev_close, prev_high, prev_low, vwap_val, prox):
            direction = "above" if close >= vwap_val else "below"
            _touch(f"vwap_approach_{direction}", vwap_val)

    # --- Bollinger Bands (fresh approach only) ---
    bb_u = val("bb_up")
    bb_l = val("bb_lo")
    bw = val("bb_bw")
    if bb_u is not None and _fresh_approach(close, high, low, prev_close, prev_high, prev_low, bb_u, PROXIMITY["bb_upper"]):
        _touch("bb_upper_touch", bb_u)
    if bb_l is not None and _fresh_approach(close, high, low, prev_close, prev_high, prev_low, bb_l, PROXIMITY["bb_lower"]):
        _touch("bb_lower_touch", bb_l)
    # BB squeeze: new squeeze only when this is the FIRST bar at the 60-bar low
    if bw is not None and i >= 60:
        prev_bw = _prev_val("bb_bw")
        bw_window = indicators["bb_bw"][max(0, i - 59):i + 1]
        bw_window = bw_window[~np.isnan(bw_window)]
        if (len(bw_window) >= 10 and bw <= np.min(bw_window)
                and (prev_bw is None or prev_bw > bw)):
            _touch("bb_squeeze", close)

    # --- Regression channel (fresh approach only) ---
    reg_u = val("reg_up")
    reg_l = val("reg_lo")
    if reg_u is not None and _fresh_approach(close, high, low, prev_close, prev_high, prev_low, reg_u, PROXIMITY["reg_upper"]):
        _touch("regression_upper", reg_u)
    if reg_l is not None and _fresh_approach(close, high, low, prev_close, prev_high, prev_low, reg_l, PROXIMITY["reg_lower"]):
        _touch("regression_lower", reg_l)

    # --- Pivot levels: fresh approach to most recent pivot ---
    ph = indicators["pivot_high"]
    pl = indicators["pivot_low"]
    for offset in range(1, min(31, i + 1)):
        pv_h = float(ph[i - offset]) if not np.isnan(ph[i - offset]) else None
        if pv_h is not None:
            if _fresh_approach(close, high, low, prev_close, prev_high, prev_low, pv_h, PROXIMITY["pivot_high"]):
                _touch("pivot_high_approach", pv_h)
            break
    for offset in range(1, min(31, i + 1)):
        pv_l2 = float(pl[i - offset]) if not np.isnan(pl[i - offset]) else None
        if pv_l2 is not None:
            if _fresh_approach(close, high, low, prev_close, prev_high, prev_low, pv_l2, PROXIMITY["pivot_low"]):
                _touch("pivot_low_approach", pv_l2)
            break

    # --- RSI extremes (crossover only — inherently non-repeating) ---
    rsi_val = val("rsi14")
    if rsi_val is not None:
        prev_rsi = float(indicators["rsi14"][i - 1]) if i >= 1 else None
        if prev_rsi is not None:
            if prev_rsi < 30 <= rsi_val:
                _touch("rsi_oversold_cross", rsi_val)
            elif prev_rsi > 70 >= rsi_val:
                _touch("rsi_overbought_cross", rsi_val)

    # --- Volume spike (single-bar event, naturally non-repeating when threshold is high) ---
    prev_vol_ma = float(indicators["vol_ma20"][i - 1]) if not np.isnan(indicators["vol_ma20"][i - 1]) else vol_ma
    prev_vol = float(prev_row["volume"])
    prev_ratio = prev_vol / prev_vol_ma if prev_vol_ma > 1e-10 else 1.0
    if vol_ratio >= 2.5 and prev_ratio < 2.5:
        _touch("volume_spike", close)

    # --- Prior day high/low (Tier 2 importance — intraday key levels) ---
    pdh = indicators.get("prior_day_high")
    pdl = indicators.get("prior_day_low")
    if pdh and _fresh_approach(close, high, low, prev_close, prev_high, prev_low, pdh, PROXIMITY["prior_day_high"]):
        _touch("prior_day_high", pdh)
    if pdl and _fresh_approach(close, high, low, prev_close, prev_high, prev_low, pdl, PROXIMITY["prior_day_low"]):
        _touch("prior_day_low", pdl)

    # --- Prior week high/low (Tier 1 importance — major swing levels) ---
    pwh = indicators.get("prior_week_high")
    pwl = indicators.get("prior_week_low")
    if pwh and _fresh_approach(close, high, low, prev_close, prev_high, prev_low, pwh, PROXIMITY["prior_week_high"]):
        _touch("prior_week_high", pwh)
    if pwl and _fresh_approach(close, high, low, prev_close, prev_high, prev_low, pwl, PROXIMITY["prior_week_low"]):
        _touch("prior_week_low", pwl)

    # --- Fibonacci retracements from major swing (Tier 4 confluence) ---
    for fib_key in ("fib_382", "fib_500", "fib_618"):
        fib_val = indicators.get(fib_key)
        if fib_val and fib_val > 0:
            if _fresh_approach(close, high, low, prev_close, prev_high, prev_low, fib_val, PROXIMITY[fib_key]):
                _touch(fib_key, fib_val)

    # --- Equal highs / equal lows (liquidity pool detection) ---
    ph_arr = indicators["pivot_high"]
    pl_arr = indicators["pivot_low"]
    if atr_val > 1e-6:
        # Scan for 2+ recent pivot highs within ATR/2 of each other
        recent_ph_vals = [float(ph_arr[i - off]) for off in range(1, min(60, i + 1))
                          if not np.isnan(ph_arr[i - off])]
        if len(recent_ph_vals) >= 2:
            if abs(recent_ph_vals[0] - recent_ph_vals[1]) <= atr_val * 0.4:
                eq_h = (recent_ph_vals[0] + recent_ph_vals[1]) / 2
                if _fresh_approach(close, high, low, prev_close, prev_high, prev_low, eq_h, PROXIMITY["equal_highs"]):
                    _touch("equal_highs", eq_h)

        recent_pl_vals = [float(pl_arr[i - off]) for off in range(1, min(60, i + 1))
                          if not np.isnan(pl_arr[i - off])]
        if len(recent_pl_vals) >= 2:
            if abs(recent_pl_vals[0] - recent_pl_vals[1]) <= atr_val * 0.4:
                eq_l = (recent_pl_vals[0] + recent_pl_vals[1]) / 2
                if _fresh_approach(close, high, low, prev_close, prev_high, prev_low, eq_l, PROXIMITY["equal_lows"]):
                    _touch("equal_lows", eq_l)

    # --- Psychological round numbers ---
    if close > 0:
        log_p = math.log10(close)
        # Step sizes: primary (10^floor) and secondary (10^(floor-1)*5)
        primary_step   = 10 ** math.floor(log_p)
        secondary_step = primary_step / 2
        for step in (primary_step, secondary_step):
            r_level = round(close / step) * step
            if r_level > 0 and abs(close - r_level) / close < PROXIMITY["round_number"]:
                prev_in = abs(prev_close - r_level) / r_level < PROXIMITY["round_number"]
                if not prev_in:
                    _touch("round_number", r_level)
                    break

    curr_open = float(row["open"])

    # --- Fair Value Gap (FVG) detection ---
    # Scan the past 20 candles for unmitigated FVGs that price is now returning to fill.
    # Bullish FVG: df[j-1].high < df[j+1].low  → upward gap — record when price pulls back into it.
    # Bearish FVG: df[j-1].low  > df[j+1].high → downward gap — record when price rallies into it.
    if i >= 4 and atr_val > 1e-6:
        for j in range(max(2, i - 20), i - 1):
            hi_back  = float(df["high"].iloc[j - 1])
            lo_back  = float(df["low"].iloc[j - 1])
            hi_fwd   = float(df["high"].iloc[j + 1])
            lo_fwd   = float(df["low"].iloc[j + 1])

            # Bullish FVG: gap between [j-1].high and [j+1].low
            if lo_fwd > hi_back:
                gap_width = lo_fwd - hi_back
                if gap_width >= atr_val * 0.5:
                    gap_mid = (lo_fwd + hi_back) / 2
                    # Fire when current candle is inside the gap (filling it)
                    if hi_back <= close <= lo_fwd:
                        if not (hi_back <= prev_close <= lo_fwd):   # fresh entry into gap
                            _touch("fvg_bullish", gap_mid)
                            break

            # Bearish FVG: gap between [j-1].low and [j+1].high
            if hi_fwd < lo_back:
                gap_width = lo_back - hi_fwd
                if gap_width >= atr_val * 0.5:
                    gap_mid = (hi_fwd + lo_back) / 2
                    if hi_fwd <= close <= lo_back:
                        if not (hi_fwd <= prev_close <= lo_back):
                            _touch("fvg_bearish", gap_mid)
                            break

    # --- Order Block (OB) detection ---
    # Bullish OB: last bearish candle before a strong bullish displacement (> 1.5 ATR move up).
    # Bearish OB: last bullish candle before a strong bearish displacement (> 1.5 ATR move down).
    if i >= 3 and atr_val > 1e-6:
        prev_lo = float(df["low"].iloc[i - 1])
        prev_hi = float(df["high"].iloc[i - 1])
        disp_up   = close - prev_lo   # range of current candle upward from prev low
        disp_down = prev_hi - close   # range of current candle downward from prev high

        # Bullish displacement — current candle is strongly bullish
        if disp_up >= atr_val * 1.5 and close > curr_open:
            for back in range(2, min(6, i + 1)):
                ob_open  = float(df["open"].iloc[i - back])
                ob_close = float(df["close"].iloc[i - back])
                if ob_close < ob_open:              # last bearish candle = bullish OB
                    ob_level = (ob_open + ob_close) / 2
                    if _fresh_approach(close, high, low, prev_close, prev_high, prev_low, ob_level, 0.006):
                        _touch("ob_bullish", ob_level)
                    break

        # Bearish displacement — current candle is strongly bearish
        if disp_down >= atr_val * 1.5 and close < curr_open:
            for back in range(2, min(6, i + 1)):
                ob_open  = float(df["open"].iloc[i - back])
                ob_close = float(df["close"].iloc[i - back])
                if ob_close > ob_open:              # last bullish candle = bearish OB
                    ob_level = (ob_open + ob_close) / 2
                    if _fresh_approach(close, high, low, prev_close, prev_high, prev_low, ob_level, 0.006):
                        _touch("ob_bearish", ob_level)
                    break

    # ════════════════════════════════════════════════════════════════════════════
    # Extended strategy events — broaden the router's opportunity set. The historical
    # edge review showed MEAN-REVERSION / oversold-bounce setups carry the positive
    # bullish edge here; momentum-up crosses are added too (operator request) and the
    # router's edge gate weights each by its own realised reaction history over time.
    # ════════════════════════════════════════════════════════════════════════════
    e21v, e55v = val("ema_21"), val("ema_55")
    pe21v, pe55v = _prev_val("ema_21"), _prev_val("ema_55")

    # 1/2. EMA 21×55 cross + its mean-reversion (pullback) counterpart.
    if None not in (e21v, e55v, pe21v, pe55v):
        if pe21v <= pe55v and e21v > e55v:
            _touch("ema_cross_21_55", e21v)            # momentum up
        elif pe21v >= pe55v and e21v < e55v:
            _touch("ema_cross_under_21_55", e21v)       # pullback

    # 3. Bullish trend stack freshly formed: 21 > 55 > 200.
    e200v = val("ema_200")
    if None not in (e21v, e55v, e200v) and e21v > e55v > e200v:
        if not (None not in (pe21v, pe55v) and pe21v > pe55v):   # 21>55 is the NEW leg
            _touch("ema_bull_stack", e21v)

    # 4. RSI deep-oversold cross (<20 washout) — capitulation bounce family.
    if rc is not None and rp is not None and rp >= 20.0 > rc:
        _touch("rsi_deep_oversold", close)
    # 5. RSI reclaims the 50 midline from below.
    if rc is not None and rp is not None and rp < 50.0 <= rc:
        _touch("rsi_cross_50_up", close)

    # 6. MACD line crosses ABOVE zero (trend flip up).
    if m is not None and pm is not None and pm <= 0.0 < m:
        _touch("macd_zero_cross_up", close)

    # 7. Bollinger lower-band reclaim: prior close below the band, now back inside =
    #    failed breakdown / spring (high-conviction mean-reversion long).
    if bb_l is not None:
        prev_bb_l = _prev_val("bb_lo")
        if prev_bb_l is not None and prev_close < prev_bb_l and close > bb_l:
            _touch("bb_lower_reclaim", bb_l)

    # 8. Volume-climax low: heavy-volume down candle at a fresh ~20-bar low =
    #    seller exhaustion / capitulation bottom.
    if vol_ratio >= 3.0 and close < curr_open and i >= 20:
        recent_low = float(df["low"].iloc[i - 20:i].min())
        if low <= recent_low:
            _touch("volume_climax_low", close)

    # 9/10. Bullish divergence (~14-bar): price makes a LOWER low while RSI / MACD make
    #       a HIGHER low = hidden accumulation, reversal precursor.
    if i >= 14:
        prior_low = float(df["low"].iloc[i - 14:i].min())
        if low <= prior_low:
            rsi_prior = (float(indicators["rsi14"][i - 14])
                         if not np.isnan(indicators["rsi14"][i - 14]) else None)
            if rc is not None and rsi_prior is not None and rc > rsi_prior and rc < 45:
                _touch("rsi_bullish_divergence", close)
            macd_prior = (float(indicators["macd"][i - 14])
                          if not np.isnan(indicators["macd"][i - 14]) else None)
            if m is not None and macd_prior is not None and m > macd_prior and m < 0:
                _touch("macd_bullish_divergence", close)

    # 11. Higher-low reversal: latest swing low prints ABOVE the prior swing low.
    if i >= 2 and atr_val > 1e-6:
        recent_pls = [float(pl_arr[i - off]) for off in range(1, min(60, i + 1))
                      if not np.isnan(pl_arr[i - off])]
        if len(recent_pls) >= 2 and recent_pls[0] > recent_pls[1] and close > prev_close:
            _touch("higher_low", recent_pls[0])

    # 12. VWAP reclaim from below (intraday momentum shift up).
    if vwap_val is not None and prev_close < vwap_val <= close:
        _touch("vwap_reclaim", vwap_val)

    return touches
