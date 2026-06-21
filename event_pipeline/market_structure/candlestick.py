"""
Candlestick pattern detection from raw OHLC values.
Returns a short string label for the dominant pattern.
"""
from __future__ import annotations


def anatomy(open_: float, high: float, low: float, close: float) -> dict:
    """Decompose a candle into body/wick geometry — the single source of truth
    for 'is this a real move or just a wick?' gating.

    Returns: bullish (close>=open), body_pct (body/range), upper_wick_pct,
    lower_wick_pct, close_location (0=closed at low, 1=closed at high).
    """
    span = high - low
    if span < 1e-12:
        return {"bullish": close >= open_, "body_pct": 0.0, "upper_wick_pct": 0.0,
                "lower_wick_pct": 0.0, "close_location": 0.5}
    body = abs(close - open_)
    return {
        "bullish": close >= open_,
        "body_pct": body / span,
        "upper_wick_pct": (high - max(open_, close)) / span,
        "lower_wick_pct": (min(open_, close) - low) / span,
        "close_location": (close - low) / span,
    }


def detect_pattern(
    open_: float,
    high: float,
    low: float,
    close: float,
    prev_open: float | None = None,
    prev_close: float | None = None,
    prev_high: float | None = None,
    prev_low: float | None = None,
) -> str:
    """Classify the most significant pattern present in this candle.

    Priority order (strongest / most reliable first):
      engulfing → tweezer → inside_bar → marubozu → pin-bar / hammer / shooting-star
      → doji → spinning_top → strong candle → none
    """
    span = high - low
    if span < 1e-10:
        return "none"

    body = abs(close - open_)
    body_ratio = body / span
    upper_wick = (high - max(open_, close)) / span
    lower_wick = (min(open_, close) - low) / span
    bullish = close >= open_

    # --- Engulfing (requires previous candle) ---
    if prev_open is not None and prev_close is not None:
        prev_bull = prev_close >= prev_open
        prev_body = abs(prev_close - prev_open)
        if prev_body > 1e-10:
            if bullish and not prev_bull and close > prev_open and open_ < prev_close:
                if body > prev_body * 1.05:
                    return "bullish_engulfing"
            if not bullish and prev_bull and close < prev_open and open_ > prev_close:
                if body > prev_body * 1.05:
                    return "bearish_engulfing"

        # --- Tweezer (equal high/low within 0.1%) requires prev_high/prev_low ---
        if prev_high is not None and prev_low is not None:
            if abs(low - prev_low) / max(prev_low, 1e-10) <= 0.001 and bullish and prev_bull is False:
                return "tweezer_bottom"
            if abs(high - prev_high) / max(prev_high, 1e-10) <= 0.001 and not bullish and prev_bull:
                return "tweezer_top"

        # --- Inside bar (current range contained within previous bar) ---
        if prev_high is not None and prev_low is not None:
            if high < prev_high and low > prev_low:
                return "inside_bar_bull" if bullish else "inside_bar_bear"

    # --- Marubozu (near-full body, minimal wicks — strong conviction) ---
    if body_ratio > 0.90:
        return "marubozu_bull" if bullish else "marubozu_bear"

    # --- Doji (very small body) ---
    if body_ratio < 0.08:
        if lower_wick > 0.30 and upper_wick > 0.30:
            return "long_legged_doji"
        if lower_wick > 0.55:
            return "dragonfly_doji"
        if upper_wick > 0.55:
            return "gravestone_doji"
        return "doji"

    # --- Hammer / Inverted Hammer / Shooting Star ---
    if lower_wick > 0.58 and body_ratio < 0.30 and upper_wick < 0.12:
        return "hammer" if bullish else "inverted_hammer"
    if upper_wick > 0.58 and body_ratio < 0.30 and lower_wick < 0.12:
        return "shooting_star" if not bullish else "inverted_shooting_star"

    # --- General pin bar (looser thresholds for context-rich wicks) ---
    if lower_wick > 0.50 and upper_wick < 0.20:
        return "pin_bar_bullish"
    if upper_wick > 0.50 and lower_wick < 0.20:
        return "pin_bar_bearish"

    # --- Spinning top (small balanced body, roughly equal significant wicks) ---
    if 0.08 <= body_ratio <= 0.28 and lower_wick > 0.25 and upper_wick > 0.25:
        if abs(upper_wick - lower_wick) < 0.18:
            return "spinning_top"

    # --- Strong momentum candle ---
    if body_ratio > 0.68:
        return "strong_bull" if bullish else "strong_bear"

    return "none"


def detect_three_candle_pattern(
    o0: float, h0: float, l0: float, c0: float,
    o1: float, h1: float, l1: float, c1: float,
    o2: float, h2: float, l2: float, c2: float,
) -> str:
    """Classify three-candle reversal and continuation patterns.

    Candles ordered oldest-to-newest: 0=oldest (n-2), 1=middle (n-1), 2=current (n).
    Returns pattern name or 'none'.
    """
    span0 = h0 - l0
    span1 = h1 - l1
    span2 = h2 - l2
    if span0 < 1e-10 or span2 < 1e-10:
        return "none"

    body0 = abs(c0 - o0)
    body1 = abs(c1 - o1)
    body2 = abs(c2 - o2)
    bull0 = c0 >= o0
    bull1 = c1 >= o1
    bull2 = c2 >= o2
    mid0 = (o0 + c0) / 2.0

    # --- Morning Star: bearish → small body → bullish closing above midpoint of first ---
    if not bull0 and body0 > span0 * 0.3:
        if body1 < min(body0, body2) * 0.4:        # middle is small
            if bull2 and c2 > mid0 and body2 > span2 * 0.3:
                return "morning_star"

    # --- Evening Star: bullish → small body → bearish closing below midpoint of first ---
    if bull0 and body0 > span0 * 0.3:
        if body1 < min(body0, body2) * 0.4:
            if not bull2 and c2 < mid0 and body2 > span2 * 0.3:
                return "evening_star"

    # --- Three White Soldiers: 3 progressive bullish bodies, each closing near high ---
    if bull0 and bull1 and bull2:
        if c0 > o0 and c1 > c0 and c2 > c1:
            upper_wick0 = (h0 - c0) / span0
            upper_wick1 = (h1 - c1) / max(span1, 1e-10)
            upper_wick2 = (h2 - c2) / span2
            if upper_wick0 < 0.25 and upper_wick1 < 0.25 and upper_wick2 < 0.25:
                if body0 > span0 * 0.4 and body1 > span1 * 0.4 and body2 > span2 * 0.4:
                    return "three_white_soldiers"

    # --- Three Black Crows: 3 progressive bearish bodies, each closing near low ---
    if not bull0 and not bull1 and not bull2:
        if c0 < o0 and c1 < c0 and c2 < c1:
            lower_wick0 = (c0 - l0) / span0
            lower_wick1 = (c1 - l1) / max(span1, 1e-10)
            lower_wick2 = (c2 - l2) / span2
            if lower_wick0 < 0.25 and lower_wick1 < 0.25 and lower_wick2 < 0.25:
                if body0 > span0 * 0.4 and body1 > span1 * 0.4 and body2 > span2 * 0.4:
                    return "three_black_crows"

    return "none"


def pattern_bullish_bias(pattern: str) -> float:
    """Return a directional bias score in [-1, 1] for the pattern.
    Positive = bullish confirmation, negative = bearish confirmation, 0 = neutral.
    """
    _BIAS: dict[str, float] = {
        # 3-candle reversal (highest conviction)
        "morning_star":          0.92,
        "evening_star":         -0.92,
        "three_white_soldiers":  0.88,
        "three_black_crows":    -0.88,
        # 2-candle reversal
        "bullish_engulfing":     0.90,
        "bearish_engulfing":    -0.90,
        "tweezer_bottom":        0.78,
        "tweezer_top":          -0.78,
        # Single-candle reversal / rejection
        "hammer":                0.80,
        "shooting_star":        -0.80,
        "dragonfly_doji":        0.70,
        "gravestone_doji":      -0.70,
        "pin_bar_bullish":       0.70,
        "pin_bar_bearish":      -0.70,
        "inverted_hammer":       0.50,
        "inverted_shooting_star": -0.50,
        # Momentum continuation
        "marubozu_bull":         0.85,
        "marubozu_bear":        -0.85,
        "strong_bull":           0.80,
        "strong_bear":          -0.80,
        # Context-dependent
        "inside_bar_bull":       0.30,
        "inside_bar_bear":      -0.30,
        # Indecision
        "long_legged_doji":      0.0,
        "spinning_top":          0.0,
        "doji":                  0.0,
        "none":                  0.0,
    }
    return _BIAS.get(pattern, 0.0)
