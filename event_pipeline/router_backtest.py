"""Router backtest — simulate trades candle-by-candle using the AI router.

This is a standalone backtest mode separate from Freqtrade. For each completed
candle the AI router evaluates the market state and decides whether to enter or
exit a position. Results are written as a RouterBacktestResult.
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd


@dataclass
class RouterBacktestTrade:
    trade_id: str
    pair: str
    entry_candle: int   # candle index
    exit_candle: int | None
    entry_price: float
    exit_price: float | None
    notional_usd: float
    stop_price: float | None
    take_profit_price: float | None
    entry_reason: str
    exit_reason: str = ""
    realized_pnl_usd: float = 0.0
    realized_pnl_pct: float = 0.0
    bars_held: int = 0
    peak_unrealized_pct: float = 0.0  # MFE
    max_adverse_pct: float = 0.0      # MAE

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class RouterBacktestResult:
    run_id: str
    pair: str
    timeframe: str
    candle_count: int
    strategy: str = "ai_router"
    total_trades: int = 0
    winning_trades: int = 0
    win_rate: float = 0.0
    total_pnl_usd: float = 0.0
    total_return_pct: float = 0.0
    profit_factor: float = 0.0
    max_drawdown_pct: float = 0.0
    avg_bars_held: float = 0.0
    avg_r: float = 0.0
    created_at: int = field(default_factory=lambda: int(time.time()))
    trades: list[RouterBacktestTrade] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["trades"] = [t for t in d["trades"]]
        return d


def run_router_backtest(
    pair: str,
    data_dir: Path,
    key_levels_path: Path,
    *,
    timeframe: str = "5m",
    notional_usd: float = 50.0,
    fee_pct: float = 0.10,
    use_ai: bool = True,
    eval_every_n: int = 12,   # evaluate every N candles (12 × 5m = 1h)
    max_open: int = 1,
) -> RouterBacktestResult:
    """Run a candle-by-candle router backtest on historical data."""
    from event_pipeline.key_levels import detect_key_levels, discover_pair_frames, normalize_ohlcv

    run_id = str(uuid.uuid4())[:12]
    result = RouterBacktestResult(run_id=run_id, pair=pair, timeframe=timeframe, candle_count=0)

    frames = discover_pair_frames(data_dir, pair)
    if not frames or timeframe not in frames:
        return result

    df = normalize_ohlcv(frames[timeframe]).reset_index(drop=True)
    if len(df) < 200:
        return result

    result.candle_count = len(df)
    trades: list[RouterBacktestTrade] = []
    open_trade: RouterBacktestTrade | None = None

    # Simulate window: use the first 60% of data as "historical" for level detection,
    # walk forward through the remaining 40%
    lookback = max(400, int(len(df) * 0.60))
    test_start = lookback

    equity = notional_usd
    peak_equity = notional_usd

    for i in range(test_start, len(df)):
        candle = df.iloc[i]
        close = float(candle["close"])
        high = float(candle["high"])
        low = float(candle["low"])

        # --- Exit check for open trade ---
        if open_trade is not None:
            open_trade.bars_held += 1
            pnl_pct = (close - open_trade.entry_price) / open_trade.entry_price
            open_trade.peak_unrealized_pct = max(open_trade.peak_unrealized_pct, pnl_pct)
            open_trade.max_adverse_pct = min(open_trade.max_adverse_pct, pnl_pct)

            hit_stop = open_trade.stop_price is not None and low <= open_trade.stop_price
            hit_tp = open_trade.take_profit_price is not None and high >= open_trade.take_profit_price

            if hit_stop or hit_tp or open_trade.bars_held >= 288:
                exit_price = (
                    open_trade.stop_price if hit_stop
                    else (open_trade.take_profit_price if hit_tp else close)
                )
                exit_reason = "stop" if hit_stop else ("tp" if hit_tp else "timeout")
                pnl_pct = (exit_price - open_trade.entry_price) / open_trade.entry_price
                fee = notional_usd * fee_pct / 100.0 * 2
                pnl_usd = notional_usd * pnl_pct - fee

                open_trade.exit_price = exit_price
                open_trade.exit_candle = i
                open_trade.exit_reason = exit_reason
                open_trade.realized_pnl_pct = round(pnl_pct * 100, 4)
                open_trade.realized_pnl_usd = round(pnl_usd, 4)
                trades.append(open_trade)
                equity += pnl_usd
                peak_equity = max(peak_equity, equity)
                open_trade = None

        # --- Entry check (evaluate every N candles, no open trade) ---
        if open_trade is None and (i - test_start) % eval_every_n == 0:
            history = df.iloc[max(0, i - lookback):i + 1]
            try:
                book = detect_key_levels(pair, {timeframe: history}, minimum_reactions=2, max_levels=12)
            except Exception:
                continue

            confirmation = book.get("confirmation", {})
            if not confirmation.get("confirmed") or confirmation.get("direction") != "long":
                continue

            if use_ai:
                try:
                    from control_plane.ai_router import route as ai_route
                    state = {
                        "pair": pair,
                        "timeframe": timeframe,
                        "timestamp": int(pd.Timestamp(candle["date"]).timestamp()),
                        "current_price": close,
                        "zone_confirmation": confirmation,
                        "indicators": _compute_indicators(history),
                        "fingerprints": {},
                        "portfolio": {"open_positions": 0, "max_open": max_open},
                    }
                    decision = ai_route(state, model="haiku", timeout=20)
                    allowed = decision.allowed_to_trade
                    stop = decision.stop_price
                    tp = decision.take_profit_price
                    reason = ",".join(decision.reason_codes[:1]) or "ai_router"
                except Exception:
                    allowed, stop, tp, reason = False, None, None, "ai_error"
            else:
                # Rule-based fallback
                level_lower = float(confirmation.get("level_lower") or 0.0)
                conviction = float(confirmation.get("conviction") or 0.0)
                allowed = conviction >= 0.35 and level_lower > 0
                stop = level_lower * 0.997 if allowed and level_lower > 0 else None
                tp = (close + (close - stop) * 2.0) if stop else None
                reason = f"rule:{confirmation.get('state', 'none')}"

            if allowed and stop and stop < close:
                trade = RouterBacktestTrade(
                    trade_id=str(uuid.uuid4())[:8],
                    pair=pair,
                    entry_candle=i,
                    exit_candle=None,
                    entry_price=close,
                    exit_price=None,
                    notional_usd=notional_usd,
                    stop_price=stop,
                    take_profit_price=tp,
                    entry_reason=reason,
                )
                open_trade = trade

    # Close any open trade at end of data
    if open_trade is not None:
        last = df.iloc[-1]
        exit_price = float(last["close"])
        pnl_pct = (exit_price - open_trade.entry_price) / open_trade.entry_price
        fee = notional_usd * fee_pct / 100.0 * 2
        pnl_usd = notional_usd * pnl_pct - fee
        open_trade.exit_price = exit_price
        open_trade.exit_candle = len(df) - 1
        open_trade.exit_reason = "end_of_data"
        open_trade.realized_pnl_pct = round(pnl_pct * 100, 4)
        open_trade.realized_pnl_usd = round(pnl_usd, 4)
        trades.append(open_trade)

    # --- Compute summary stats ---
    result.total_trades = len(trades)
    if trades:
        wins = [t for t in trades if t.realized_pnl_usd > 0]
        losses = [t for t in trades if t.realized_pnl_usd <= 0]
        result.winning_trades = len(wins)
        result.win_rate = round(len(wins) / len(trades), 4)
        result.total_pnl_usd = round(sum(t.realized_pnl_usd for t in trades), 4)
        result.total_return_pct = round(result.total_pnl_usd / notional_usd * 100, 4)
        gross_win = sum(t.realized_pnl_usd for t in wins)
        gross_loss = abs(sum(t.realized_pnl_usd for t in losses))
        result.profit_factor = round(gross_win / gross_loss, 4) if gross_loss > 0 else float("inf")
        result.avg_bars_held = round(sum(t.bars_held for t in trades) / len(trades), 1)
        r_multiples = [
            t.realized_pnl_pct / abs(t.entry_price - t.stop_price) * t.entry_price / 100.0
            for t in trades
            if t.stop_price and abs(t.entry_price - t.stop_price) > 0
        ]
        result.avg_r = round(sum(r_multiples) / len(r_multiples), 3) if r_multiples else 0.0

        # Max drawdown
        eq_curve = notional_usd
        peak = notional_usd
        max_dd = 0.0
        for t in trades:
            eq_curve += t.realized_pnl_usd
            peak = max(peak, eq_curve)
            dd = (peak - eq_curve) / peak
            max_dd = max(max_dd, dd)
        result.max_drawdown_pct = round(max_dd * 100, 4)

    result.trades = trades
    return result


def _compute_indicators(df: pd.DataFrame) -> dict:
    """Compute basic indicators from a history slice without talib."""
    closes = df["close"].astype(float)
    if len(closes) < 20:
        return {}
    e12 = float(closes.ewm(span=12, adjust=False).mean().iloc[-1])
    e21 = float(closes.ewm(span=21, adjust=False).mean().iloc[-1])
    e50 = float(closes.ewm(span=50, adjust=False).mean().iloc[-1])
    e200 = float(closes.ewm(span=200, adjust=False).mean().iloc[-1])
    delta = closes.diff()
    gain = delta.clip(lower=0).rolling(14).mean()
    loss = (-delta.clip(upper=0)).rolling(14).mean()
    rs = gain / loss.replace(0, float("nan"))
    rsi = float((100 - 100 / (1 + rs)).iloc[-1])
    volumes = df["volume"].astype(float)
    vol_sma = float(volumes.rolling(20).mean().iloc[-1])
    rel_vol = float(volumes.iloc[-1] / vol_sma) if vol_sma > 0 else 1.0
    return {
        "ema_12": round(e12, 8), "ema_21": round(e21, 8),
        "ema_50": round(e50, 8), "ema_200": round(e200, 8),
        "rsi": round(rsi, 2), "rel_volume": round(rel_vol, 4),
        "trend_regime": "bull" if closes.iloc[-1] > e200 else "bear",
    }
