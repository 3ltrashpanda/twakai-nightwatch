"""
Market structure fingerprinting engine.

Ingests live + historical OHLCV data, detects interactions with key indicator
levels, records reaction outcomes, and aggregates per-context fingerprints that
the signal bridge converts to StrategySignals.

Architecture:
  schema.py         -- SQLite schema and low-level DB helpers
  indicators.py     -- numpy-only SMA/EMA/ATR/RSI/VWAP/BB/regression
  candlestick.py    -- pattern detection (hammer, engulfing, pin-bar, etc.)
  level_detector.py -- detect touches of indicator levels from a candle array
  fingerprint.py    -- reaction outcome measurement + fingerprint aggregation
  signal_bridge.py  -- fingerprint lookup → StrategySignal
"""

from .schema import open_db, ensure_schema  # noqa: F401
