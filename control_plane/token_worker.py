"""
TokenWorker — per-token live OHLCV ingestion, level detection, fingerprinting, and routing.

One daemon thread per approved token. Each worker:
  1. Seeds 300 candles from Binance public REST (no API key required)
  2. On each new 5-minute candle close:
       a. Appends candle to rolling DataFrame + writes to DB candles table
       b. Recomputes all indicators (SMA/EMA/ATR/RSI/VWAP/BB/LRC/Pivots/Regime)
       c. Detects level touches (SMA/EMA crossovers, VWAP, BB, regression channel, pivots, RSI extremes, vol spikes)
       d. Schedules 3-candle reaction windows for each touch
       e. Closes matured windows → classify_outcome → record_reaction → updates fingerprint aggregate
       f. For touches with statistically significant bullish fingerprint edge:
            routes through AI router (Claude CLI) → if approved, writes pending_signal to DB
  3. Continuously updates a MomentumScore (EMA stack + RSI + volume + fingerprint) for AllocationManager

Freqtrade is not in this signal path. Workers read Binance public REST; Freqtrade may
continue running for data archiving and backtesting but does not gate live signals.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from event_pipeline.market_structure.candlestick import pattern_bullish_bias
from event_pipeline.market_structure.fingerprint import (
    FingerprintSummary,
    classify_outcome,
    get_fingerprint,
    get_fingerprints_for_pair,
    record_reaction,
)
from event_pipeline.market_structure.indicators import ema as _ema_fn
from event_pipeline.market_structure.level_detector import (
    LevelTouch,
    compute_indicators,
    detect_touches_at,
)
from event_pipeline.market_structure.schema import ensure_schema, open_db, transaction

log = logging.getLogger(__name__)

# ── Competition-approved token registry (BSC BEP-20 contract addresses) ──────
BSC_REGISTRY: dict[str, str] = {
    "BNB":  "0xEeeeeEeeeEeEeeEeEeEeeEEEeeeeEeeeeeeeEEeE",
    "AAVE": "0xfb6115445Bff7b52FeB98650C87f44907E58f802",
    "ADA":  "0x3EE2200Efb3400fAbB9AacF31297cBdD1d435D47",
    "ATOM": "0x0Eb3a705fc54725037CC9e008bDede697f62F335",
    "AVAX": "0x1CE0c2827e2eF14D5C4f29a091d735A204794041",
    "AXS":  "0x715D400F88C167884bbCc41C5FeA407ed4D2f8A0",
    "BCH":  "0x8fF795a6F4D97E7887C79beA79aba5cc76444aDf",
    "CAKE": "0x0E09FaBB73Bd3Ade0a17ECC321fD13a19e81cE82",
    "COMP": "0x52CE071Bd9b1C4B00A0b92D298c512478CaD67e8",
    "DOGE": "0xbA2aE424d960c26247Dd6c32edC70B295c744C43",
    "DOT":  "0x7083609fCE4d1d8Dc0C979AAb8c869Ea2C873402",
    "ETC":  "0x3d6545b08693daE087E957cb1180ee38B9e3c25E",
    "ETH":  "0x2170Ed0880ac9A755fd29B2688956BD959F933F8",
    "FET":  "0x031b41e504677879370e9DBcF937283A8691Fa7f",
    "LINK": "0xF8A0BF9cF54Bb92F17374d9e9A321E6a111a51bD",
    "LTC":  "0x4338665CBB7B2485A8855A139b75D5e34AB0DB94",
    "TRX":  "0xCE7de646e7208a4Ef112cb6ed5038FA6cC6b12e3",
    "UNI":  "0xBf5140A22578168FD562DCcF235E5D43A02ce9B1",
    "XRP":  "0x1D2F0da169ceB9fC7B3144628dB156f3F6c60dBe",
    "YFI":  "0x88f1A5ae2A3BF98AEAF342D26B30a79438c9142e",
    "ZEC":  "0x1Ba42e5193dfA8B03D15dd1B86a3113bbBEF8Eeb",
}

APPROVED_PAIRS: list[str] = [f"{sym}/USDT" for sym in BSC_REGISTRY]
NATIVE_COMPETITION_SYMBOLS = {"BNB"}

TIMEFRAME         = "5m"
CANDLE_SECONDS    = 300      # 5 minutes
SEED_CANDLES      = 300      # need ≥ 210 for SMA-200; extra buffer for pivots
REACTION_WINDOW   = 3        # candles to wait before measuring outcome
MIN_EDGE          = 0.08     # FingerprintSummary.MIN_SAMPLES threshold
MIN_SAMPLES       = 15
MIN_CONF          = 0.40     # minimum router confidence to write pending_signal
CAKE_STAKING_PCT  = 0.30     # AllocationManager: max CAKE staking fraction


# ── Data structures ───────────────────────────────────────────────────────────

@dataclass
class MomentumScore:
    """Snapshot of a token's current momentum — updated every candle."""
    pair:            str
    symbol:          str
    score:           float   # 0.0 – 1.0 (composite)
    direction:       str     # 'bullish' | 'bearish' | 'neutral'
    rsi:             float
    regime:          str     # 'trending' | 'ranging' | 'volatile' | 'unknown'
    top_level_type:  str     # level with best fingerprint edge
    top_edge:        float   # signed edge (positive=bullish)
    candle_pattern:  str
    volume_ratio:    float
    close_price:     float
    updated_at:      int = field(default_factory=lambda: int(time.time()))


@dataclass
class WorkerSignal:
    """High-confidence setup emitted to the execution path."""
    pair:               str
    symbol:             str
    contract:           str
    level_type:         str
    level_value:        float
    direction:          str     # 'bullish'
    fingerprint_edge:   float
    fingerprint_samples:int
    candle_pattern:     str
    pattern_bias:       float
    volume_ratio:       float
    regime:             str
    rsi:                float
    close_price:        float
    atr:                float
    router_confidence:  float
    router_stop:        float | None
    router_tp:          float | None
    router_strategy:    str
    router_reasoning:   str
    touch_ts:           int
    signal_id:          str = field(default_factory=lambda: uuid.uuid4().hex[:20])
    emitted_at:         int = field(default_factory=lambda: int(time.time()))


# ── Binance public REST helpers ───────────────────────────────────────────────

# Binance.US is the ONLY public REST host we use: from a US host api.binance.com
# returns HTTP 451 (geo-block), and api.binance.us serves the same klines with 200.
# A .com fallback only ever 451s and then poisons the symbol cache, so it is gone.
KLINE_ENDPOINTS = (
    "https://api.binance.us/api/v3/klines",
)
EXCHANGE_INFO_URL = "https://api.binance.us/api/v3/exchangeInfo"

# Symbols that returned a genuine HTTP 451 from Binance.US (should never happen in
# practice) — skipped for this session. Transient failures (timeout/429/network) do
# NOT block: they are retried on the next cycle so coverage self-heals.
_KLINE_BLOCKED: set[str] = set()


class _BinanceRateLimiter:
    """Weight-aware throttle for Binance.US public REST.

    Binance enforces an IP-wide REQUEST_WEIGHT budget per minute (exposed via
    exchangeInfo's rateLimits and the X-MBX-USED-WEIGHT-1M response header). Violating
    it returns HTTP 429, and continuing earns an IP ban (HTTP 418) — which would take
    the whole data feed down. This limiter reads the real cap from exchangeInfo, paces
    requests against the server's own used-weight header, stays under a safety fraction
    of the cap, and honors Retry-After on 429/418. Shared across all worker threads.
    """
    _SAFETY = 0.75   # never spend past 75% of the cap, leaving headroom for bursts

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._weight_cap = 1200          # Binance.US default /min; refined from exchangeInfo
        self._used_weight = 0
        self._window_start = time.time()
        self._banned_until = 0.0
        self._info_loaded = False

    def _load_limits(self) -> None:
        if self._info_loaded:
            return
        self._info_loaded = True         # try once; keep the safe default if it fails
        try:
            req = urllib.request.Request(EXCHANGE_INFO_URL, headers={"User-Agent": "TwakAI/1.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                info = json.loads(resp.read())
            for rl in info.get("rateLimits", []):
                if (rl.get("rateLimitType") == "REQUEST_WEIGHT"
                        and rl.get("interval") == "MINUTE"):
                    self._weight_cap = int(rl["limit"]) * int(rl.get("intervalNum", 1))
                    log.info("binance.us REQUEST_WEIGHT cap = %d/min", self._weight_cap)
                    break
        except Exception as exc:
            log.warning("exchangeInfo rate probe failed (default %d/min): %s",
                        self._weight_cap, exc)

    def acquire(self, weight: int = 2) -> None:
        """Block until it is safe to spend `weight` request-weight units."""
        self._load_limits()
        while True:
            with self._lock:
                now = time.time()
                if now >= self._banned_until:
                    if now - self._window_start >= 60:
                        self._window_start = now
                        self._used_weight = 0
                    if self._used_weight + weight <= self._weight_cap * self._SAFETY:
                        self._used_weight += weight
                        return
                    sleep_for = max(0.05, 60.0 - (now - self._window_start))
                else:
                    sleep_for = self._banned_until - now
            time.sleep(min(sleep_for, 5.0))

    def observe(self, used_header: "str | None", *, status: "int | None" = None,
                retry_after: "str | None" = None) -> None:
        """Sync with the server's accounting and back off on a rate-limit response."""
        with self._lock:
            if used_header is not None:
                try:
                    self._used_weight = max(self._used_weight, int(used_header))
                except (TypeError, ValueError):
                    pass
            if status in (418, 429):
                try:
                    wait = float(retry_after) if retry_after else 30.0
                except (TypeError, ValueError):
                    wait = 30.0
                self._banned_until = max(self._banned_until, time.time() + wait)
                log.warning("binance rate limit hit (HTTP %s) — backing off %.0fs",
                            status, wait)


_RATE = _BinanceRateLimiter()


def _fetch_klines(symbol: str, interval: str = "5m", limit: int = 300) -> list:
    """Fetch OHLCV klines from Binance.US public REST (rate-limit compliant)."""
    if symbol in _KLINE_BLOCKED:
        return []
    import urllib.error
    # klines weight: 1 for limit<=100, 2 for 101-500, 5 for 501-1000, 10 above.
    weight = 1 if limit <= 100 else 2 if limit <= 500 else 5 if limit <= 1000 else 10
    last_error: Exception | None = None
    for endpoint in KLINE_ENDPOINTS:
        url = f"{endpoint}?symbol={symbol}&interval={interval}&limit={limit}"
        try:
            _RATE.acquire(weight)
            req = urllib.request.Request(url, headers={"User-Agent": "TwakAI/1.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                _RATE.observe(resp.headers.get("X-MBX-USED-WEIGHT-1M"))
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            if exc.code in (418, 429):
                _RATE.observe(exc.headers.get("X-MBX-USED-WEIGHT-1M"), status=exc.code,
                              retry_after=exc.headers.get("Retry-After"))
                last_error = exc
                continue
            if exc.code == 451:
                _KLINE_BLOCKED.add(symbol)
                log.warning("klines blocked (HTTP 451) %s — skipping for this session", symbol)
                return []
            last_error = exc
        except Exception as exc:
            last_error = exc
            continue
    # Transient failure (timeout/429/network) — do NOT block; retried next cycle.
    log.warning("klines fetch failed %s (retryable): %s", symbol, last_error)
    return []


def _klines_to_df(raw: list) -> pd.DataFrame:
    """Convert Binance klines list to OHLCV DataFrame indexed by Unix seconds."""
    if not raw:
        return pd.DataFrame()
    rows = [
        {
            "date":   int(k[0]) // 1000,
            "open":   float(k[1]),
            "high":   float(k[2]),
            "low":    float(k[3]),
            "close":  float(k[4]),
            "volume": float(k[5]),
        }
        for k in raw
    ]
    return pd.DataFrame(rows).set_index("date")


def _build_router_state(
    pair: str,
    close: float,
    indicators: dict,
    idx: int,
    fingerprint_data: dict,
    open_positions: int,
    max_open: int,
    zone_strength_score: float = 0.0,
) -> dict:
    """Construct a state dict for ai_router.route() from live worker indicators."""

    def _f(key: str) -> float | None:
        arr = indicators.get(key)
        if arr is None:
            return None
        v = arr[idx] if idx < len(arr) else np.nan
        return float(v) if not np.isnan(v) else None

    rsi_val   = _f("rsi14")
    ema21_val = _f("ema_21")
    ema55_val = _f("ema_55")
    sma50_val = _f("sma_50")
    sma200_val = _f("sma_200")
    vwap_val  = _f("vwap")
    atr_val   = _f("atr14")
    vol_ma    = _f("vol_ma20")

    # Estimate relative volume from last bar
    rel_vol: float | None = None
    if vol_ma and vol_ma > 1e-10:
        pass  # caller passes volume_ratio in fingerprint_data

    regime_str = str(indicators.get("regime", "unknown"))

    # Approximate ema_12 as ema_21 (not computed — router will note it's approximate)
    return {
        "pair":          pair,
        "current_price": close,
        "timestamp":     int(time.time()),
        "timeframe":     TIMEFRAME,
        "zone_confirmation": {
            "confirmed":  zone_strength_score >= 0.40,
            "state":      "strong" if zone_strength_score >= 0.60 else "moderate" if zone_strength_score >= 0.40 else "weak",
            "direction":  "bullish",
            "conviction": round(zone_strength_score, 4),
        },
        "indicators": {
            "rsi":                      rsi_val,
            "ema_12":                   ema21_val,   # closest available
            "ema_21":                   ema21_val,
            "ema_50":                   sma50_val,
            "ema_200":                  sma200_val,
            "rolling_vwap":             vwap_val,
            "rel_volume":               fingerprint_data.get("avg_volume_ratio"),
            "adx":                      None,
            "atr":                      atr_val,
            "trend_regime":             regime_str,
            "cycle_phase":              "unknown",
            "market_structure_context": fingerprint_data.get("reason_codes", ""),
        },
        "fingerprints": fingerprint_data,
        "portfolio": {
            "open_positions": open_positions,
            "max_open":       max_open,
            "daily_pnl_usd":  None,
        },
    }


# ── Per-token worker thread ───────────────────────────────────────────────────

class TokenWorker(threading.Thread):
    """
    Daemon thread for one token. Lifecycle:
      _seed_historical() → loop every CANDLE_SECONDS:
        _tick() → fetch candle → detect touches → age windows → maybe emit signal
    """

    def __init__(
        self,
        pair:        str,
        contract:    str,
        ms_db_path:  Path,
        signal_queue: "queue.Queue[WorkerSignal]",
        stop_event:  threading.Event,
        max_open:    int = 3,
    ) -> None:
        sym = pair.split("/")[0]
        super().__init__(name=f"tok-{sym.lower()}", daemon=True)
        self.pair        = pair
        self.symbol      = pair.replace("/", "")   # LINKUSDT → Binance symbol
        self.sym         = sym                     # LINK
        self.contract    = contract
        self._db_path    = ms_db_path
        self._queue      = signal_queue
        self._stop       = stop_event
        self._max_open   = max_open

        self._df: pd.DataFrame         = pd.DataFrame()
        self._indicators: dict         = {}
        self._pending: list[dict]      = []   # pending reaction windows
        self._score_lock               = threading.Lock()
        self._score = MomentumScore(
            pair=pair, symbol=sym, score=0.0,
            direction="neutral", rsi=50.0, regime="unknown",
            top_level_type="", top_edge=0.0,
            candle_pattern="none", volume_ratio=1.0, close_price=0.0,
        )

    # ── Public ─────────────────────────────────────────────────────────────────

    @property
    def momentum_score(self) -> MomentumScore:
        with self._score_lock:
            return self._score

    # ── Thread entrypoint ──────────────────────────────────────────────────────

    def run(self) -> None:
        log.info("[%s] starting", self.pair)
        self._ensure_db_schema()
        self._seed_historical()

        if len(self._df) < 50:
            log.warning("[%s] seed returned too few candles — exiting", self.pair)
            return

        # Align to next 5m candle close + 5 s buffer
        now = int(time.time())
        sleep_to_align = (CANDLE_SECONDS - now % CANDLE_SECONDS) + 5
        self._stop.wait(min(sleep_to_align, CANDLE_SECONDS))

        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:
                log.exception("[%s] tick error", self.pair)
            self._stop.wait(CANDLE_SECONDS)

        log.info("[%s] stopped", self.pair)

    # ── Private ────────────────────────────────────────────────────────────────

    def _ensure_db_schema(self) -> None:
        try:
            conn = open_db(self._db_path)
            ensure_schema(conn)
            conn.close()
        except Exception:
            log.exception("[%s] schema init failed", self.pair)

    def _seed_historical(self) -> None:
        raw = _fetch_klines(self.symbol, TIMEFRAME, SEED_CANDLES)
        df = _klines_to_df(raw)
        api_ok = not df.empty
        if df.empty:
            # API unavailable (e.g. geo-block) — boot from existing SQLite candles
            df = self._load_candles_from_db(SEED_CANDLES + 100)
            if not df.empty:
                log.info("[%s] API unavailable; seeded %d candles from SQLite", self.pair, len(df))
        if df.empty:
            return
        self._df = df
        self._recompute_indicators()
        if api_ok:
            self._persist_candles(df)
        # Compute initial scores even without a new candle (uses DB data)
        try:
            self._detect_and_route()
        except Exception:
            log.debug("[%s] initial detect_and_route failed", self.pair)
        log.info("[%s] seeded %d candles", self.pair, len(df))

    def _load_candles_from_db(self, limit: int = 400) -> "pd.DataFrame":
        """Load the most recent candles for this pair/timeframe from SQLite."""
        try:
            conn = open_db(self._db_path)
            rows = conn.execute(
                "SELECT ts, open, high, low, close, volume FROM candles "
                "WHERE pair=? AND timeframe=? ORDER BY ts DESC LIMIT ?",
                (self.pair, TIMEFRAME, limit),
            ).fetchall()
            conn.close()
            if not rows:
                return pd.DataFrame()
            rows_dict = [
                {"date": r[0], "open": r[1], "high": r[2], "low": r[3],
                 "close": r[4], "volume": r[5]}
                for r in reversed(rows)
            ]
            return pd.DataFrame(rows_dict).set_index("date")
        except Exception:
            return pd.DataFrame()

    def _load_candles_newer_than(self, after_ts: int) -> "pd.DataFrame":
        """Load candles from DB newer than after_ts — for BSC-only pairs where Binance API is unavailable."""
        try:
            conn = open_db(self._db_path)
            rows = conn.execute(
                "SELECT ts, open, high, low, close, volume FROM candles "
                "WHERE pair=? AND timeframe=? AND ts > ? ORDER BY ts ASC",
                (self.pair, TIMEFRAME, after_ts),
            ).fetchall()
            conn.close()
            if not rows:
                return pd.DataFrame()
            return pd.DataFrame(
                [{"date": r[0], "open": r[1], "high": r[2], "low": r[3], "close": r[4], "volume": r[5]}
                 for r in rows]
            ).set_index("date")
        except Exception:
            return pd.DataFrame()

    def _tick(self) -> None:
        # Fetch last 3 candles; the last may be incomplete
        raw = _fetch_klines(self.symbol, TIMEFRAME, 3)
        new_df = _klines_to_df(raw)
        if new_df.empty:
            # API unavailable (BSC-only pair) — check DB for candles newer than our latest
            if not self._df.empty:
                latest_ts = int(self._df.index.max())
                db_new = self._load_candles_newer_than(latest_ts)
                if not db_new.empty:
                    self._df = pd.concat([self._df, db_new])
                    if len(self._df) > SEED_CANDLES + 100:
                        self._df = self._df.iloc[-(SEED_CANDLES + 100):]
                    self._persist_candles(db_new)
                self._recompute_indicators()
                self._age_pending_windows()
                self._detect_and_route()
            return

        # Only process candles not yet in our DataFrame; drop the last (open) candle
        if not self._df.empty:
            new_df = new_df[~new_df.index.isin(self._df.index)]
        completed = new_df.iloc[:-1] if len(new_df) > 1 else new_df
        if completed.empty:
            return

        self._df = pd.concat([self._df, completed])
        # Rolling window — keep enough for all indicators + buffer
        if len(self._df) > SEED_CANDLES + 100:
            self._df = self._df.iloc[-(SEED_CANDLES + 100):]

        self._persist_candles(completed)
        self._recompute_indicators()
        self._age_pending_windows()
        self._detect_and_route()

    def _persist_candles(self, df: pd.DataFrame) -> None:
        """Write candles to the DB candles table."""
        try:
            conn = open_db(self._db_path)
            with transaction(conn):
                for ts, row in df.iterrows():
                    conn.execute(
                        """INSERT OR IGNORE INTO candles
                           (pair, timeframe, ts, open, high, low, close, volume, source)
                           VALUES (?,?,?,?,?,?,?,?,?)""",
                        (self.pair, TIMEFRAME, int(ts),
                         float(row["open"]), float(row["high"]),
                         float(row["low"]),  float(row["close"]),
                         float(row["volume"]), "rest"),
                    )
            conn.close()
        except Exception:
            log.debug("[%s] candle persist failed", self.pair)

    def _recompute_indicators(self) -> None:
        if len(self._df) >= 10:
            try:
                self._indicators = compute_indicators(self._df)
            except Exception:
                log.debug("[%s] indicator compute failed", self.pair)

    # ── Reaction window management ─────────────────────────────────────────────

    def _age_pending_windows(self) -> None:
        still = []
        for entry in self._pending:
            entry["remaining"] -= 1
            if entry["remaining"] <= 0:
                self._close_reaction_window(entry)
            else:
                still.append(entry)
        self._pending = still

    def _close_reaction_window(self, entry: dict) -> None:
        touch: LevelTouch = entry["touch"]
        touch_idx: int    = entry["touch_idx"]
        atr_val: float    = entry["atr_at_touch"]

        needed = touch_idx + REACTION_WINDOW + 1
        if len(self._df) < needed:
            return

        window = self._df.iloc[touch_idx + 1 : touch_idx + 1 + REACTION_WINDOW]
        outcome = classify_outcome(
            touch_close=touch.close_at_touch,
            window_high=window["high"].to_numpy(dtype=float),
            window_low=window["low"].to_numpy(dtype=float),
            window_close=window["close"].to_numpy(dtype=float),
            atr_at_touch=atr_val,
            level_value=touch.level_value,
        )
        if outcome is None:
            return
        outcome.touch_id = touch.touch_id
        try:
            conn = open_db(self._db_path)
            record_reaction(conn, outcome)
            conn.close()
            log.debug("[%s] reaction %s → %s", self.pair, touch.level_type, outcome.outcome)
        except Exception:
            log.debug("[%s] reaction record failed", self.pair)

    # ── Level detection and signal routing ────────────────────────────────────

    def _detect_and_route(self) -> None:
        if not self._indicators or len(self._df) < 10:
            return

        touches = detect_touches_at(self._df, self._indicators, self.pair, TIMEFRAME)
        self._update_momentum_score(touches)

        idx = len(self._df) - 1
        atr_val = self._safe_float("atr14", idx) or 0.0

        for touch in touches:
            # Write touch to DB
            self._persist_touch(touch)

            # Schedule reaction measurement
            self._pending.append({
                "touch":      touch,
                "touch_idx":  idx,
                "atr_at_touch": atr_val,
                "remaining":  REACTION_WINDOW,
            })

            # Look up fingerprint for this context
            fp = self._lookup_fingerprint(touch)
            if fp is None or not fp.has_edge:
                continue

            # Only route bullish setups — competition is spot long only
            if fp.dominant_direction != "bullish":
                continue

            self._maybe_emit_signal(touch, fp, atr_val, idx)

    def _persist_touch(self, touch: LevelTouch) -> None:
        try:
            conn = open_db(self._db_path)
            with transaction(conn):
                conn.execute(
                    """INSERT OR IGNORE INTO level_touches
                       (touch_id, pair, timeframe, level_type, level_value,
                        touch_ts, close_at_touch, candle_pattern, volume_ratio,
                        regime, zone_strength_score, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (touch.touch_id, touch.pair, touch.timeframe,
                     touch.level_type, touch.level_value,
                     touch.touch_ts, touch.close_at_touch,
                     touch.candle_pattern, touch.volume_ratio,
                     touch.regime, touch.zone_strength_score, touch.created_at),
                )
            conn.close()
        except Exception:
            log.debug("[%s] touch persist failed", self.pair)

    def _lookup_fingerprint(self, touch: LevelTouch) -> FingerprintSummary | None:
        try:
            conn = open_db(self._db_path)
            fp = get_fingerprint(conn, self.pair, TIMEFRAME, touch.level_type)
            conn.close()
            return fp
        except Exception:
            return None

    def _maybe_emit_signal(
        self,
        touch: LevelTouch,
        fp: FingerprintSummary,
        atr: float,
        idx: int,
    ) -> None:
        pattern_bias = pattern_bullish_bias(touch.candle_pattern)
        edge = fp.directional_edge

        # Candle pattern must not contradict the bullish fingerprint
        if pattern_bias < -0.35:
            log.debug("[%s] %s: pattern %s contradicts bullish edge — skip",
                      self.pair, touch.level_type, touch.candle_pattern)
            return

        close = float(self._df["close"].iloc[idx])
        rsi_val = self._safe_float("rsi14", idx) or 50.0

        zss = touch.zone_strength_score

        # Minimum zone quality gate — skip very weak structural touches
        if zss < 0.20:
            log.debug("[%s] %s: zone_strength=%.3f below minimum — skip",
                      self.pair, touch.level_type, zss)
            return

        fp_data = {
            "level_type":          touch.level_type,
            "direction":           "bullish",
            "edge":                round(edge, 4),
            "signal_confidence":   round(abs(edge), 4),
            "samples":             fp.sample_count,
            "bullish_rate":        round(fp.bounce_bullish_rate + fp.breakout_bullish_rate, 4),
            "bearish_rate":        round(fp.bounce_bearish_rate + fp.breakout_bearish_rate, 4),
            "avg_atr_intensity":   fp.avg_atr_intensity,
            "avg_volume_ratio":    fp.avg_volume_ratio,
            "zone_strength_score": round(zss, 4),
            "reason_codes":        (
                f"live_worker|vol={touch.volume_ratio:.2f}|{touch.regime}"
                f"|{touch.candle_pattern}|zss={zss:.3f}"
            ),
        }

        try:
            from control_plane.ai_router import route as ai_route
            state = _build_router_state(
                pair=self.pair,
                close=close,
                indicators=self._indicators,
                idx=idx,
                fingerprint_data=fp_data,
                open_positions=0,
                max_open=self._max_open,
                zone_strength_score=zss,
            )
            decision = ai_route(state)
        except Exception:
            log.exception("[%s] AI router error", self.pair)
            return

        if not decision.allowed_to_trade or decision.final_score < MIN_CONF:
            log.debug("[%s] router abstained: conf=%.3f", self.pair, decision.final_score)
            return

        sig = WorkerSignal(
            pair=self.pair,
            symbol=self.sym,
            contract=self.contract,
            level_type=touch.level_type,
            level_value=touch.level_value,
            direction="bullish",
            fingerprint_edge=round(edge, 4),
            fingerprint_samples=fp.sample_count,
            candle_pattern=touch.candle_pattern,
            pattern_bias=round(pattern_bias, 3),
            volume_ratio=round(touch.volume_ratio, 3),
            regime=touch.regime,
            rsi=round(rsi_val, 2),
            close_price=close,
            atr=round(atr, 6),
            router_confidence=round(decision.final_score, 4),
            router_stop=decision.stop_price,
            router_tp=decision.take_profit_price,
            router_strategy=str(getattr(decision, "selected_strategy", "ai_router")),
            router_reasoning=str(getattr(decision, "reasoning", "") or
                                 (decision.reason_codes[0] if decision.reason_codes else "")),
            touch_ts=touch.touch_ts,
        )

        # Write to pending_signals table so dashboard / signal dispatcher can see it
        self._persist_signal(sig, decision)
        # Also push to in-process queue for AllocationManager / ExecutionWorker
        self._queue.put(sig)
        log.info(
            "[%s] SIGNAL ▶ %s edge=%.3f conf=%.3f stop=%s tp=%s",
            self.pair, touch.level_type, edge, decision.final_score,
            sig.router_stop, sig.router_tp,
        )

    def _persist_signal(self, sig: WorkerSignal, decision) -> None:
        try:
            conn = open_db(self._db_path)
            with transaction(conn):
                conn.execute(
                    """INSERT OR IGNORE INTO pending_signals
                       (signal_id, pair, timeframe, level_type, direction,
                        confidence, entry_type, reason_codes, generated_at,
                        dispatched, dispatch_mode)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (sig.signal_id, sig.pair, TIMEFRAME, sig.level_type,
                     sig.direction, sig.router_confidence,
                     sig.router_strategy,
                     json.dumps([sig.router_reasoning]),
                     sig.emitted_at, 0, None),
                )
            conn.close()
        except Exception:
            log.debug("[%s] signal persist failed", self.pair)

    # ── Momentum scoring ───────────────────────────────────────────────────────

    def _update_momentum_score(self, touches: list[LevelTouch]) -> None:
        if not self._indicators or len(self._df) < 10:
            return

        idx   = len(self._df) - 1
        close = float(self._df["close"].iloc[idx])

        ema21  = self._safe_float("ema_21",  idx) or 0.0
        ema55  = self._safe_float("ema_55",  idx) or 0.0
        sma50  = self._safe_float("sma_50",  idx) or 0.0
        rsi_v  = self._safe_float("rsi14",   idx) or 50.0
        vol_ma = self._safe_float("vol_ma20", idx) or 1.0
        vol    = float(self._df["volume"].iloc[idx])
        vol_ratio = vol / vol_ma if vol_ma > 1e-10 else 1.0
        regime_str = str(self._indicators.get("regime", "unknown"))

        # EMA bull stack: ema21 > ema55 > sma50 and price above sma50
        ema_bull  = (ema21 > ema55 > sma50) and close > sma50
        ema_score = 0.40 if ema_bull else (-0.20 if ema21 < ema55 else 0.05)

        # RSI momentum band
        if 50 <= rsi_v <= 70:
            rsi_score = (rsi_v - 50) / 20 * 0.30    # 0.0 – 0.30
        elif rsi_v < 35:
            rsi_score = 0.12   # oversold bounce potential
        elif rsi_v > 78:
            rsi_score = -0.10  # overbought warning
        else:
            rsi_score = 0.0

        # Volume conviction
        vol_score = min(vol_ratio / 2.5, 1.0) * 0.20 if vol_ratio >= 1.0 else 0.0

        # Best fingerprint edge across all level types for this pair
        top_level = ""
        top_edge  = 0.0
        try:
            conn = open_db(self._db_path)
            fps = [
                f for f in get_fingerprints_for_pair(conn, self.pair, TIMEFRAME)
                if f.has_edge
            ]
            conn.close()
            if fps:
                best = max(fps, key=lambda f: abs(f.directional_edge))
                top_level = best.level_type
                top_edge  = best.directional_edge
        except Exception:
            pass

        fp_score = min(max(top_edge, -0.10), 0.30)

        raw        = ema_score + rsi_score + vol_score + fp_score
        # Map raw range (≈ -0.30 to +0.80) to 0–1
        normalized = min(max((raw + 0.30) / 1.10, 0.0), 1.0)

        candle_pat = touches[-1].candle_pattern if touches else "none"
        direction  = (
            "bullish" if normalized > 0.55
            else "bearish" if normalized < 0.35
            else "neutral"
        )

        with self._score_lock:
            self._score = MomentumScore(
                pair=self.pair, symbol=self.sym,
                score=round(normalized, 4),
                direction=direction,
                rsi=round(rsi_v, 2),
                regime=regime_str,
                top_level_type=top_level,
                top_edge=round(top_edge, 4),
                candle_pattern=candle_pat,
                volume_ratio=round(vol_ratio, 3),
                close_price=close,
            )

    def _safe_float(self, key: str, idx: int) -> float | None:
        arr = self._indicators.get(key)
        if arr is None or idx >= len(arr):
            return None
        v = float(arr[idx])
        return v if not np.isnan(v) else None


# ── Pool ──────────────────────────────────────────────────────────────────────

class TokenWorkerPool:
    """
    Manages one TokenWorker thread per approved token.

    Usage:
        pool = TokenWorkerPool(ms_db_path)
        pool.start()
        # ... pool.signal_queue receives WorkerSignal objects ...
        # ... pool.all_scores() returns list[MomentumScore] ...
        pool.stop()
    """

    def __init__(self, ms_db_path: Path, max_open: int = 3, root: Path | None = None) -> None:
        self._ms_db_path = ms_db_path
        self._max_open   = max_open
        self._root       = root
        self._registry   = self._load_runtime_registry(root)
        self.signal_queue: queue.Queue[WorkerSignal] = queue.Queue()
        self._stop_event  = threading.Event()
        self._workers: list[TokenWorker] = []

    @staticmethod
    def _load_runtime_registry(root: Path | None) -> dict[str, str]:
        if root is None:
            return dict(BSC_REGISTRY)

        symbols: set[str] = set()
        competition_path = root / "user_data/signals/competition.json"
        try:
            competition = json.loads(competition_path.read_text(encoding="utf-8"))
            symbols = {
                str(value).upper()
                for value in competition.get("eligible_symbols", [])
                if str(value).strip()
            }
        except (OSError, json.JSONDecodeError):
            symbols = set(BSC_REGISTRY)
        symbols |= NATIVE_COMPETITION_SYMBOLS

        registry: dict[str, str] = {}
        asset_registry_path = root / "user_data/signals/asset_registry.json"
        try:
            asset_registry = json.loads(asset_registry_path.read_text(encoding="utf-8"))
            for asset in asset_registry.get("assets", []):
                symbol = str(asset.get("symbol", "")).upper()
                contract = str(asset.get("bsc_contract", ""))
                if symbol in symbols and symbol != "USDT" and contract:
                    registry[symbol] = contract
        except (OSError, json.JSONDecodeError):
            pass

        for symbol, contract in BSC_REGISTRY.items():
            if symbol in symbols and symbol != "USDT":
                registry.setdefault(symbol, contract)
        return dict(sorted(registry.items()))

    def start(self) -> None:
        if self._workers:
            return
        self._stop_event.clear()
        for sym, contract in self._registry.items():
            w = TokenWorker(
                pair=f"{sym}/USDT",
                contract=contract,
                ms_db_path=self._ms_db_path,
                signal_queue=self.signal_queue,
                stop_event=self._stop_event,
                max_open=self._max_open,
            )
            self._workers.append(w)
            w.start()
        log.info("TokenWorkerPool: started %d workers", len(self._workers))

    def stop(self, timeout: float = 15.0) -> None:
        self._stop_event.set()
        for w in self._workers:
            w.join(timeout=timeout)
        self._workers.clear()
        log.info("TokenWorkerPool: all workers stopped")

    def all_scores(self) -> list[MomentumScore]:
        return [w.momentum_score for w in self._workers]

    def running(self) -> bool:
        return bool(self._workers) and any(w.is_alive() for w in self._workers)

    def status(self) -> dict:
        return {
            "running":      self.running(),
            "worker_count": len(self._workers),
            "alive_count":  sum(1 for w in self._workers if w.is_alive()),
            "queued_signals": self.signal_queue.qsize(),
            "scores":       [
                {
                    "pair":        s.pair,
                    "score":       s.score,
                    "direction":   s.direction,
                    "rsi":         s.rsi,
                    "regime":      s.regime,
                    "top_edge":    s.top_edge,
                    "close_price": s.close_price,
                    "updated_at":  s.updated_at,
                }
                for s in self.all_scores()
            ],
        }
