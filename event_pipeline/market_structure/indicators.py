"""
Pure numpy indicator computations — no talib, no external dependencies.
All functions accept numpy arrays and return numpy arrays of the same length.
NaN fills the warmup period where the indicator isn't yet valid.
"""
from __future__ import annotations

import numpy as np


def sma(prices: np.ndarray, period: int) -> np.ndarray:
    result = np.full(len(prices), np.nan)
    if period > len(prices):
        return result
    cs = np.cumsum(prices.astype(float))
    result[period - 1:] = (
        cs[period - 1:] - np.concatenate(([0.0], cs[: -period]))
    ) / period
    return result


def ema(prices: np.ndarray, period: int) -> np.ndarray:
    """Exponential MA (alpha = 2/(period+1)), seeded with SMA of first `period` values."""
    result = np.full(len(prices), np.nan)
    if period > len(prices):
        return result
    alpha = 2.0 / (period + 1)
    result[period - 1] = np.mean(prices[:period])
    for i in range(period, len(prices)):
        result[i] = alpha * prices[i] + (1 - alpha) * result[i - 1]
    return result


def atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int = 14) -> np.ndarray:
    """Average True Range using Wilder smoothing (alpha = 1/period)."""
    n = len(close)
    tr = np.full(n, np.nan)
    prev = np.concatenate(([np.nan], close[:-1]))
    tr[1:] = np.maximum(
        high[1:] - low[1:],
        np.maximum(np.abs(high[1:] - prev[1:]), np.abs(low[1:] - prev[1:])),
    )
    result = np.full(n, np.nan)
    if n < period + 1:
        return result
    result[period] = np.nanmean(tr[1 : period + 1])
    alpha = 1.0 / period
    for i in range(period + 1, n):
        result[i] = alpha * tr[i] + (1 - alpha) * result[i - 1]
    return result


def rsi(close: np.ndarray, period: int = 14) -> np.ndarray:
    """Wilder RSI (0-100). NaN for first `period` values."""
    n = len(close)
    result = np.full(n, np.nan)
    if n <= period:
        return result
    delta = np.diff(close.astype(float))
    gains = np.where(delta > 0, delta, 0.0)
    losses = np.where(delta < 0, -delta, 0.0)
    avg_gain = np.mean(gains[:period])
    avg_loss = np.mean(losses[:period])
    for i in range(period, len(delta)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        rs = avg_gain / avg_loss if avg_loss > 1e-10 else 1e9
        result[i + 1] = 100.0 - 100.0 / (1.0 + rs)
    return result


def bollinger(
    prices: np.ndarray, period: int = 20, num_std: float = 2.0
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Returns (middle, upper, lower, bandwidth). Bandwidth = (upper-lower)/middle."""
    middle = sma(prices, period)
    std = np.full(len(prices), np.nan)
    for i in range(period - 1, len(prices)):
        std[i] = np.std(prices[i - period + 1 : i + 1], ddof=0)
    upper = middle + num_std * std
    lower = middle - num_std * std
    bandwidth = np.where(middle > 1e-10, (upper - lower) / middle, np.nan)
    return middle, upper, lower, bandwidth


def macd(close: np.ndarray, fast: int = 12, slow: int = 26, signal: int = 9):
    """MACD line (EMA fast - EMA slow) + signal line (EMA of MACD). Returns
    (macd_line, signal_line). NaN over the warmup."""
    macd_line = ema(close, fast) - ema(close, slow)
    filled = np.nan_to_num(macd_line, nan=0.0)
    signal_line = ema(filled, signal)
    signal_line[: slow + signal] = np.nan
    return macd_line, signal_line


def awesome_oscillator(high: np.ndarray, low: np.ndarray) -> np.ndarray:
    """AO = SMA5(median) - SMA34(median), median = (high+low)/2."""
    median = (high + low) / 2.0
    return sma(median, 5) - sma(median, 34)


def accelerator_oscillator(high: np.ndarray, low: np.ndarray) -> np.ndarray:
    """AC = AO - SMA5(AO). A red→green flip near zero (crossing up through 0) is an
    early trend-change tell."""
    ao = awesome_oscillator(high, low)
    return ao - sma(np.nan_to_num(ao, nan=0.0), 5)


def obv(close: np.ndarray, volume: np.ndarray) -> np.ndarray:
    """On-Balance Volume: cumulative volume, added on up closes, subtracted on down."""
    result = np.zeros(len(close), dtype=float)
    for i in range(1, len(close)):
        if close[i] > close[i - 1]:
            result[i] = result[i - 1] + volume[i]
        elif close[i] < close[i - 1]:
            result[i] = result[i - 1] - volume[i]
        else:
            result[i] = result[i - 1]
    return result


def vwap_session(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    volume: np.ndarray,
) -> np.ndarray:
    """Session VWAP accumulated from the start of the array.
    Caller is responsible for passing a single-session slice.
    """
    typical = (high + low + close) / 3.0
    cum_vol = np.cumsum(volume)
    cum_pv = np.cumsum(typical * volume)
    with np.errstate(invalid="ignore", divide="ignore"):
        result = np.where(cum_vol > 1e-10, cum_pv / cum_vol, np.nan)
    return result


def linear_regression_channel(
    close: np.ndarray, period: int = 50, num_std: float = 2.0
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Linear regression channel — fully vectorized rolling OLS.

    For a window [y_0 … y_{p-1}] with x = [0 … p-1]:
      m = (p·Σxy - Σx·Σy) / (p·Σx² - (Σx)²)
      b = (Σy - m·Σx) / p
      fitted_last = m·(p-1) + b
    All sums are computed with a sliding prefix-sum trick (O(n), no Python loop).
    """
    n = len(close)
    p = period
    mid = np.full(n, np.nan)
    upper = np.full(n, np.nan)
    lower = np.full(n, np.nan)
    if n < p:
        return mid, upper, lower

    y = close.astype(float)
    # x positions inside each window: [0, 1, ..., p-1]
    x_arr = np.arange(p, dtype=float)
    sx = x_arr.sum()                           # p*(p-1)/2
    sx2 = (x_arr ** 2).sum()                   # p*(p-1)*(2p-1)/6
    denom = p * sx2 - sx * sx                  # constant

    # Rolling sum of y  (window = p)
    cs_y = np.concatenate(([0.0], np.cumsum(y)))
    sum_y = cs_y[p:] - cs_y[:-p]              # length n-p+1, index 0 → bar p-1

    # sum_xy[i] = Σ_j (j * y[i-p+1+j])  for j in [0, p-1]
    # = Σ_k ((k-(i-p+1)) * y[k])  for k in [i-p+1, i]
    # = Σ_k (k*y[k]) - (i-p+1)*Σ_k y[k]
    ky = np.arange(n, dtype=float) * y
    cs_ky = np.concatenate(([0.0], np.cumsum(ky)))
    sum_ky = cs_ky[p:] - cs_ky[:-p]           # rolling Σ(k*y[k])
    # start index of each window
    start_idx = np.arange(n - p + 1, dtype=float)
    sum_xy = sum_ky - start_idx * sum_y        # rolling Σ(x_j * y_j)

    m_arr = (p * sum_xy - sx * sum_y) / denom
    b_arr = (sum_y - m_arr * sx) / p
    fitted_last = m_arr * (p - 1) + b_arr

    # Residual std: Var(y) - m²·Var(x) (using population variance)
    cs_y2 = np.concatenate(([0.0], np.cumsum(y ** 2)))
    sum_y2 = cs_y2[p:] - cs_y2[:-p]
    var_y = sum_y2 / p - (sum_y / p) ** 2
    var_x = sx2 / p - (sx / p) ** 2
    residual_var = np.maximum(var_y - m_arr ** 2 * var_x, 0.0)
    std_arr = np.sqrt(residual_var)

    mid[p - 1:]   = fitted_last
    upper[p - 1:] = fitted_last + num_std * std_arr
    lower[p - 1:] = fitted_last - num_std * std_arr
    return mid, upper, lower


def pivot_levels(
    high: np.ndarray, low: np.ndarray, lookback: int = 10
) -> tuple[np.ndarray, np.ndarray]:
    """Detect swing pivot highs and lows.

    Returns arrays of the same length where a pivot high/low value appears at
    its bar index; all other positions are NaN.
    """
    n = len(high)
    pivot_highs = np.full(n, np.nan)
    pivot_lows = np.full(n, np.nan)
    for i in range(lookback, n - lookback):
        if high[i] == np.max(high[i - lookback : i + lookback + 1]):
            pivot_highs[i] = high[i]
        if low[i] == np.min(low[i - lookback : i + lookback + 1]):
            pivot_lows[i] = low[i]
    return pivot_highs, pivot_lows


def regime(
    close: np.ndarray,
    atr_arr: np.ndarray,
    sma50_arr: np.ndarray,
    bb_bandwidth: np.ndarray,
) -> str:
    """Classify the current market regime from the last bar.

    Returns: 'trending' | 'ranging' | 'volatile' | 'unknown'
    """
    if len(close) < 50:
        return "unknown"
    idx = -1
    if np.isnan(atr_arr[idx]) or np.isnan(sma50_arr[idx]) or np.isnan(bb_bandwidth[idx]) or atr_arr[idx] == 0:
        return "unknown"
    # Trend strength: how far is close from SMA50, relative to ATR?
    trend_distance = abs(close[idx] - sma50_arr[idx]) / atr_arr[idx]
    bw = bb_bandwidth[idx]
    # Heuristics calibrated to crypto markets
    if bw > 0.08:
        return "volatile"
    if trend_distance > 1.5:
        return "trending"
    return "ranging"
