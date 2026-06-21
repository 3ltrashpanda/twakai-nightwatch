"""
Converts live level touches + fingerprint data into StrategySignals.

A signal is emitted when:
  1. A level touch is detected on a live candle
  2. The fingerprint for that context has enough samples (>= MIN_SAMPLES)
  3. The directional edge exceeds MIN_EDGE
  4. The current volume and candle pattern are consistent with historical winners

The signal confidence is computed as a weighted combination of:
  - Historical edge  (50%)
  - Volume confirmation  (25%)
  - Candle pattern alignment  (25%)
"""
from __future__ import annotations

import time
import uuid

from event_pipeline.models import StrategySignal

from .candlestick import pattern_bullish_bias
from .fingerprint import FingerprintSummary
from .level_detector import LevelTouch


MIN_EDGE = 0.08           # decisive-direction edge must exceed this (≈58% of decisive trades)
MIN_SAMPLES = 15          # fingerprint.sample_count must reach this
MIN_ATR_INTENSITY = 0.30  # historical avg_atr_intensity must show some punch
MIN_CONFIDENCE = 0.40     # emitted signal minimum confidence


def touch_to_signal(
    touch: LevelTouch,
    fp: FingerprintSummary,
) -> StrategySignal | None:
    """Return a StrategySignal if the context passes the edge + confirmation gate."""
    if fp.sample_count < MIN_SAMPLES:
        return None
    if fp.directional_edge < MIN_EDGE:
        return None
    if fp.avg_atr_intensity < MIN_ATR_INTENSITY:
        return None

    direction = fp.dominant_direction  # 'bullish' | 'bearish' | 'neutral'
    if direction == "neutral":
        return None

    # --- Confidence components ---

    # 1. Historical edge (max possible: 0.5, normalized to 0-1)
    edge_score = min(fp.directional_edge / 0.5, 1.0)

    # 2. Volume confirmation
    # High-volume touches that match historical avg get a boost;
    # very low volume is penalizing.
    vol_ratio = touch.volume_ratio
    hist_vol = fp.avg_volume_ratio if fp.avg_volume_ratio > 0.1 else 1.0
    if vol_ratio >= hist_vol * 0.8:
        vol_score = min(vol_ratio / hist_vol, 1.5) / 1.5
    else:
        vol_score = 0.4  # below-average volume reduces confidence

    # 3. Candle pattern alignment
    pattern_bias = pattern_bullish_bias(touch.candle_pattern)
    if direction == "bullish":
        pattern_score = (pattern_bias + 1.0) / 2.0  # map [-1,1] → [0,1]
    else:
        pattern_score = (1.0 - pattern_bias + 1.0) / 2.0 - 0.5  # bearish bias maps high
        pattern_score = max(0.0, min(1.0, (-pattern_bias + 1.0) / 2.0))

    confidence = round(
        edge_score * 0.50 + vol_score * 0.25 + pattern_score * 0.25,
        4,
    )
    if confidence < MIN_CONFIDENCE:
        return None

    # Entry type: was the historical dominant outcome a bounce or breakout?
    bullish_rate = fp.bounce_bullish_rate + fp.breakout_bullish_rate
    bearish_rate = fp.bounce_bearish_rate + fp.breakout_bearish_rate
    dominant_rates = {
        "bullish": {
            "bounce": fp.bounce_bullish_rate,
            "breakout": fp.breakout_bullish_rate,
        },
        "bearish": {
            "bounce": fp.bounce_bearish_rate,
            "breakout": fp.breakout_bearish_rate,
        },
    }
    side = dominant_rates[direction]
    entry_type = "breakout" if side["breakout"] > side["bounce"] else "mean-reversion"

    reason_codes = [
        f"edge={fp.directional_edge:.2f}",
        f"samples={fp.sample_count}",
        f"vol_ratio={touch.volume_ratio:.2f}",
        f"regime={touch.regime}",
    ]
    if touch.candle_pattern != "none":
        reason_codes.append(f"pattern={touch.candle_pattern}")

    return StrategySignal(
        strategy_name=f"fingerprint:{touch.level_type}",
        pair=touch.pair,
        timeframe=touch.timeframe,
        direction=direction,
        confidence=confidence,
        entry_type=entry_type,
        generated_at=int(time.time()),
        reason_codes=reason_codes,
        matched_events=[touch.level_type],
    )
