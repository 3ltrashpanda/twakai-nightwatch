#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import zipfile

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from user_data.strategies.event_strategy_base import EventStrategyMixin


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Join range-breakout backtest trades to entry-candle features."
    )
    parser.add_argument("backtest_zip", type=Path)
    parser.add_argument("--data-dir", type=Path, default=Path("user_data/data/binanceus"))
    parser.add_argument("--strategy", default="EventRangeBreakout")
    parser.add_argument("--timeframe", default="5m")
    parser.add_argument("--min-trades", type=int, default=20)
    return parser.parse_args()


def load_trades(path: Path, strategy: str) -> pd.DataFrame:
    with zipfile.ZipFile(path) as archive:
        result_name = next(
            name
            for name in archive.namelist()
            if name.endswith(".json") and not name.endswith("_config.json")
        )
        payload = json.loads(archive.read(result_name))
    trades = pd.DataFrame(payload["strategy"][strategy]["trades"])
    trades["date"] = pd.to_datetime(trades["open_date"], utc=True)
    return trades


def load_features(
    trades: pd.DataFrame,
    data_dir: Path,
    timeframe: str,
) -> pd.DataFrame:
    frames = []
    builder = EventStrategyMixin()
    for pair in sorted(trades["pair"].unique()):
        path = data_dir / f"{pair.replace('/', '_')}-{timeframe}.feather"
        frame = pd.read_feather(path).sort_values("date").reset_index(drop=True)
        frame = builder.add_event_indicators(frame)
        frame["date"] = pd.to_datetime(frame["date"], utc=True)
        frame["pair"] = pair
        frames.append(frame)
    features = pd.concat(frames, ignore_index=True)
    columns = [
        "pair",
        "date",
        "trend_regime",
        "volatility_regime",
        "volume_regime",
        "cycle_phase",
        "cycle_context",
        "trending_identifier",
        "regression_trend",
        "rel_volume",
        "rsi",
        "adx",
        "rolling_range_width",
        "rolling_range_atr",
        "close",
        "ema_200",
    ]
    joined = trades.merge(features[columns], on=["pair", "date"], how="left")
    joined["hour_block"] = (joined["date"].dt.hour // 4) * 4
    joined["above_ema_200"] = joined["close"] > joined["ema_200"]
    joined["rel_volume_bin"] = pd.cut(
        joined["rel_volume"],
        [0, 1.25, 1.75, 2.5, float("inf")],
        labels=["low", "medium", "high", "extreme"],
    )
    joined["adx_bin"] = pd.cut(
        joined["adx"],
        [0, 18, 25, 35, float("inf")],
        labels=["weak", "developing", "trend", "strong"],
    )
    joined["range_width_bin"] = pd.cut(
        joined["rolling_range_width"],
        [0, 0.01, 0.02, 0.035, float("inf")],
        labels=["tight", "normal", "wide", "very_wide"],
    )
    return joined


def summarize(frame: pd.DataFrame, dimensions: list[str], min_trades: int) -> pd.DataFrame:
    grouped = (
        frame.groupby(dimensions, observed=True)
        .agg(
            trades=("profit_ratio", "size"),
            profit=("profit_ratio", "sum"),
            average_profit=("profit_ratio", "mean"),
            winrate=("profit_ratio", lambda values: float((values > 0).mean())),
        )
        .reset_index()
    )
    return grouped[grouped["trades"] >= min_trades].sort_values(
        ["profit", "average_profit"],
        ascending=False,
    )


def main() -> int:
    args = parse_args()
    trades = load_trades(args.backtest_zip, args.strategy)
    joined = load_features(trades, args.data_dir, args.timeframe)
    dimensions = [
        ["pair", "enter_tag"],
        ["enter_tag", "trend_regime"],
        ["enter_tag", "cycle_phase"],
        ["enter_tag", "regression_trend"],
        ["enter_tag", "above_ema_200"],
        ["enter_tag", "hour_block"],
        ["enter_tag", "rel_volume_bin"],
        ["enter_tag", "adx_bin"],
        ["enter_tag", "range_width_bin"],
        ["pair", "enter_tag", "trend_regime"],
    ]
    for group in dimensions:
        print(f"\n## {', '.join(group)}")
        report = summarize(joined, group, args.min_trades)
        print(report.head(20).to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
