#!/usr/bin/env python3
"""Walk-forward validation of LONG entry edge.

Question answered: does ANY current entry signal (pair, event, timeframe) clear a
break-even win rate (~31%) on time-held-out data, or is the live -EV book just an
artifact of the confounded exit logic?

Method (isolates entry quality, independent of the live panic-exit/tight-stop logic):
  1. Pull long-eligible touches (entry candidates) from market_structure.sqlite:
     pair, event(level_type), timeframe, touch_ts, regime.
  2. For each pair/timeframe, load OHLCV feather, compute ATR(14).
  3. Simulate a FIXED bracket from each entry: stop = entry - K*ATR, tp = entry + R*K*ATR,
     hold up to H candles; first touch of stop/tp decides; else exit at horizon close.
     PnL recorded in R-multiples (loss bounded at -1R by construction).
  4. Time-split: train = earliest 60% of entries by ts, test = latest 40%.
  5. Selection on TRAIN only: keep (pair,event,timeframe) combos with n>=MIN_N,
     win_rate>=WR_TARGET and expectancy_R>0.
  6. Report those same combos' OUT-OF-SAMPLE performance on TEST vs the unfiltered baseline.
  7. Horizon sweep: WR/expectancy of ALL long entries by hold horizon (tests "let it breathe").

Usage:
  python3 scripts/walk_forward_entry_validation.py [--tf 15m] [--horizon 16] [--k 2.0] [--rr 1.5]
"""
from __future__ import annotations
import argparse, sqlite3, sys
from pathlib import Path
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
MS_DB = ROOT / "user_data/agent/market_structure.sqlite"
DATA_DIR = ROOT / "user_data/data/binanceus"

# Long-eligible events: the bullish / mean-reversion / capitulation setups the live
# system would open a LONG on. Deliberately EXCLUDES pure bearish/resistance events.
LONG_EVENTS = {
    "zone_support_bounce", "bb_lower_touch", "bb_lower_reclaim", "regression_lower",
    "pivot_low_approach", "higher_low", "rsi_oversold_cross", "rsi_exit_oversold",
    "rsi_deep_oversold", "rsi_bullish_divergence", "macd_bullish_divergence",
    "macd_cross_up", "macd_zero_cross_up", "rsi_cross_50_up", "sma_cross_above_20",
    "sma_cross_above_50", "sma_cross_above_200", "vwap_approach_below",
    "accel_flip_up", "volume_climax_low", "ema_cross_21_55", "zone_breakout",
    "breakout_bar",
}
WR_TARGET = 0.31
MIN_N_TRAIN = 25
SANE_TS = 1735689600  # 2026-01-01; drop corrupt 1970 epochs


def load_touches(tf: str) -> pd.DataFrame:
    con = sqlite3.connect(MS_DB)
    q = """
        SELECT t.touch_id, t.pair, t.timeframe, t.level_type AS event,
               t.touch_ts, t.regime
        FROM level_touches t
        WHERE t.timeframe = ? AND t.touch_ts > ?
    """
    df = pd.read_sql_query(q, con, params=(tf, SANE_TS))
    con.close()
    df = df[df["event"].isin(LONG_EVENTS)].copy()
    return df


def load_ohlcv(pair: str, tf: str) -> pd.DataFrame | None:
    sym = pair.replace("/", "_")
    fp = DATA_DIR / f"{sym}-{tf}.feather"
    if not fp.exists():
        return None
    df = pd.read_feather(fp)
    # date is tz-aware; dtype is second-resolution so astype(int64) yields epoch seconds.
    # Normalize via ns then floor-divide to be safe across [s]/[ns] resolutions.
    epoch_ns = df["date"].astype("datetime64[ns, UTC]").astype("int64")
    df["ts"] = epoch_ns // 10**9
    df = df[df["ts"] > SANE_TS].sort_values("ts").reset_index(drop=True)
    if len(df) < 50:
        return None
    # ATR(14)
    h, l, c = df["high"].values, df["low"].values, df["close"].values
    pc = np.roll(c, 1); pc[0] = c[0]
    tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    atr = pd.Series(tr).rolling(14, min_periods=1).mean().values
    df["atr"] = atr
    return df


def simulate_pair(touches: pd.DataFrame, ohlcv: pd.DataFrame, H: int, K: float, R: float) -> pd.DataFrame:
    ts = ohlcv["ts"].values
    o, h, l, c, atr = (ohlcv["open"].values, ohlcv["high"].values, ohlcv["low"].values,
                       ohlcv["close"].values, ohlcv["atr"].values)
    n = len(ohlcv)
    out = []
    # map each touch to the bar index at/after the touch timestamp
    idx = np.searchsorted(ts, touches["touch_ts"].values, side="left")
    for row_i, bar in enumerate(idx):
        if bar >= n - 2:
            continue
        entry_i = bar + 1                # enter on next bar open (no lookahead)
        entry = o[entry_i]
        a = atr[entry_i]
        if not np.isfinite(entry) or not np.isfinite(a) or a <= 0 or entry <= 0:
            continue
        stop = entry - K * a
        tp = entry + R * K * a
        end = min(entry_i + H, n - 1)
        r_mult = None
        for j in range(entry_i, end + 1):
            if l[j] <= stop:            # stop first (pessimistic if same bar)
                r_mult = -1.0
                break
            if h[j] >= tp:
                r_mult = R
                break
        if r_mult is None:              # horizon timeout -> exit at close
            r_mult = (c[end] - entry) / (K * a)
        rec = touches.iloc[row_i]
        out.append((rec["pair"], rec["event"], rec["timeframe"], rec["touch_ts"],
                    rec["regime"], 1 if r_mult > 0 else 0, float(r_mult)))
    return pd.DataFrame(out, columns=["pair", "event", "timeframe", "touch_ts",
                                      "regime", "win", "r_mult"])


def run(tf: str, H: int, K: float, R: float) -> pd.DataFrame:
    touches = load_touches(tf)
    frames = []
    for pair in sorted(touches["pair"].unique()):
        ohlcv = load_ohlcv(pair, tf)
        if ohlcv is None:
            continue
        sub = touches[touches["pair"] == pair]
        sim = simulate_pair(sub, ohlcv, H, K, R)
        if len(sim):
            frames.append(sim)
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


def report(res: pd.DataFrame, tf: str, H: int, K: float, R: float):
    if res.empty:
        print("No simulated trades."); return
    res = res.sort_values("touch_ts").reset_index(drop=True)
    split = res["touch_ts"].quantile(0.60)
    train = res[res["touch_ts"] <= split]
    test = res[res["touch_ts"] > split]

    def stats(d):
        return len(d), d["win"].mean() if len(d) else 0, d["r_mult"].mean() if len(d) else 0

    print(f"\n{'='*72}\nWALK-FORWARD  tf={tf}  hold={H} candles  stop={K}xATR  R:R={R}\n{'='*72}")
    n, wr, er = stats(res)
    print(f"ALL long entries:           n={n:6d}  WR={wr:5.1%}  expectancy={er:+.3f}R")
    n, wr, er = stats(train); print(f"  train (early 60%):        n={n:6d}  WR={wr:5.1%}  expectancy={er:+.3f}R")
    n, wr, er = stats(test);  print(f"  test  (late 40%):         n={n:6d}  WR={wr:5.1%}  expectancy={er:+.3f}R")

    # selection on train, evaluate on test
    g = train.groupby(["pair", "event"])
    tr_stats = g.agg(n_tr=("win", "size"), wr_tr=("win", "mean"), er_tr=("r_mult", "mean")).reset_index()
    sel = tr_stats[(tr_stats["n_tr"] >= MIN_N_TRAIN) & (tr_stats["wr_tr"] >= WR_TARGET) & (tr_stats["er_tr"] > 0)]
    print(f"\nCombos passing TRAIN filter (n>={MIN_N_TRAIN}, WR>={WR_TARGET:.0%}, exp>0): {len(sel)} of {len(tr_stats)}")
    if sel.empty:
        print("  -> NO entry combo clears the bar even in-sample. Entry signal has no edge.")
        return None

    keys = set(zip(sel["pair"], sel["event"]))
    test_sel = test[[ (p, e) in keys for p, e in zip(test["pair"], test["event"]) ]]
    base_n, base_wr, base_er = stats(test)
    sel_n, sel_wr, sel_er = stats(test_sel)
    print(f"\nOUT-OF-SAMPLE (test) performance of train-selected combos:")
    print(f"  selected combos:  n={sel_n:6d}  WR={sel_wr:5.1%}  expectancy={sel_er:+.3f}R")
    print(f"  baseline (all):   n={base_n:6d}  WR={base_wr:5.1%}  expectancy={base_er:+.3f}R")
    verdict = "HOLDS — real edge" if sel_er > 0 and sel_wr >= WR_TARGET else "FAILS — overfit (train edge does not generalize)"
    print(f"  VERDICT: {verdict}")

    # show the surviving combos' test detail
    te = test_sel.groupby(["pair", "event"]).agg(n=("win", "size"), wr=("win", "mean"), er=("r_mult", "mean")).reset_index()
    te = te[te["n"] >= 8].sort_values("er", ascending=False)
    if len(te):
        print("\n  Top surviving combos OUT-OF-SAMPLE (test n>=8):")
        for _, r in te.head(15).iterrows():
            print(f"    {r['pair']:>10} {r['event']:<24} n={int(r['n']):4d}  WR={r['wr']:5.1%}  exp={r['er']:+.3f}R")
    return sel


def horizon_sweep(tf: str, K: float, R: float, horizons: list[int]):
    print(f"\n{'='*72}\nHORIZON SWEEP  tf={tf}  stop={K}xATR  R:R={R}  (ALL long entries)\n{'='*72}")
    print(f"{'hold(candles)':>14} {'n':>7} {'WR':>7} {'expectancy':>12}")
    for H in horizons:
        res = run(tf, H, K, R)
        if res.empty:
            continue
        print(f"{H:>14} {len(res):>7} {res['win'].mean():>6.1%} {res['r_mult'].mean():>+11.3f}R")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--tf", default="15m")
    ap.add_argument("--horizon", type=int, default=16)
    ap.add_argument("--k", type=float, default=2.0)
    ap.add_argument("--rr", type=float, default=1.5)
    ap.add_argument("--sweep", action="store_true", help="run horizon sweep instead of single config")
    a = ap.parse_args()
    if a.sweep:
        hs = [2, 4, 8, 16, 32, 48] if a.tf in ("15m", "5m") else [2, 4, 8, 16, 24]
        horizon_sweep(a.tf, a.k, a.rr, hs)
    else:
        res = run(a.tf, a.horizon, a.k, a.rr)
        report(res, a.tf, a.horizon, a.k, a.rr)
