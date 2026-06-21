#!/usr/bin/env python3
from __future__ import annotations

import argparse
from pathlib import Path
import sys

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from event_pipeline.providers.feather_ohlcv import FeatherOHLCVProvider
from event_pipeline.pipeline import EventResearchPipeline


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, default=Path("user_data/data/binanceus"))
    parser.add_argument("--timeframe", default="5m")
    parser.add_argument("--pair", action="append", dest="pairs")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("reports/price_action_candidate_fingerprints.csv"),
    )
    return parser.parse_args()


def candidate_events(frame: pd.DataFrame) -> dict[str, pd.Series]:
    prior_vwap_loss = (
        frame["event_vwap_loss"].shift(1).rolling(6, min_periods=1).max().fillna(False).astype(bool)
    )
    prior_macd_bear = (
        frame["event_macd_bear_cross"].shift(1).rolling(12, min_periods=1).max().fillna(False).astype(bool)
    )
    move_open = (frame["close"] / frame["open"] - 1.0).abs()
    sigma_open = move_open.rolling(14, min_periods=13).mean().shift(1)
    open_break = frame["close"] > frame["open"] * (1.0 + 0.8 * sigma_open)
    ema21_touch = (
        (frame["low"] <= frame["ema_21"] * 1.006)
        & (frame["low"].shift(1) > frame["ema_21"].shift(1) * 1.006)
        & (frame["close"] > frame["ema_21"])
    )
    return {
        "candidate_vwap_loss_recovery": prior_vwap_loss & frame["event_vwap_reclaim"],
        "candidate_bear_cross_vwap_recovery": (
            prior_macd_bear
            & frame["event_vwap_reclaim"]
            & (frame["macdhist"] > frame["macdhist"].shift(1))
        ),
        "candidate_open_volatility_break": open_break & (frame["close"] > frame["rolling_vwap"]),
        "candidate_ema21_pullback": ema21_touch,
        "candidate_ema21_pullback_above_vwap": ema21_touch & (frame["close"] > frame["rolling_vwap"]),
        "candidate_bear_stack_exhaustion": (
            frame["event_ema_bear_stack"]
            & (frame["rsi"] < 38)
            & (frame["macdhist"] > frame["macdhist"].shift(1))
        ),
    }


def score_events(pair: str, timeframe: str, frame: pd.DataFrame) -> list[dict]:
    rows = []
    forward_3 = frame["close"].shift(-3) / frame["close"] - 1.0
    forward_12 = frame["close"].shift(-12) / frame["close"] - 1.0
    forward_24 = frame["close"].shift(-24) / frame["close"] - 1.0
    future_high_12 = frame["high"].shift(-1).rolling(12).max().shift(-11)
    future_low_12 = frame["low"].shift(-1).rolling(12).min().shift(-11)
    mfe_12 = future_high_12 / frame["close"] - 1.0
    mae_12 = future_low_12 / frame["close"] - 1.0

    for event_name, mask in candidate_events(frame).items():
        sample = pd.DataFrame(
            {
                "forward_3": forward_3[mask],
                "forward_12": forward_12[mask],
                "forward_24": forward_24[mask],
                "mfe_12": mfe_12[mask],
                "mae_12": mae_12[mask],
            }
        ).dropna()
        if sample.empty:
            continue
        score = (
            sample["forward_12"].mean() * 0.45
            + sample["forward_24"].mean() * 0.35
            + sample["mfe_12"].mean() * 0.20
            - abs(sample["mae_12"].mean()) * 0.30
        )
        rows.append(
            {
                "pair": pair,
                "timeframe": timeframe,
                "candidate": event_name,
                "occurrences": len(sample),
                "score": score,
                "avg_forward_return_3": sample["forward_3"].mean(),
                "avg_forward_return_12": sample["forward_12"].mean(),
                "avg_forward_return_24": sample["forward_24"].mean(),
                "avg_mfe_12": sample["mfe_12"].mean(),
                "avg_mae_12": sample["mae_12"].mean(),
                "winrate_12": (sample["forward_12"] > 0).mean(),
            }
        )
    return rows


def main() -> int:
    args = parse_args()
    provider = FeatherOHLCVProvider(args.data_dir)
    frames = provider.load_frames(args.timeframe)
    pairs = set(args.pairs or frames)
    pipeline = EventResearchPipeline(
        data_dir=args.data_dir,
        database_url=":memory:",
        output_dir=Path("/tmp"),
    )
    rows = []
    for pair, frame in frames.items():
        if pair not in pairs:
            continue
        enriched = pipeline._add_strategy_specific_events(frame.copy())
        rows.extend(score_events(pair, args.timeframe, enriched))
    output = pd.DataFrame(rows).sort_values(
        ["candidate", "score"],
        ascending=[True, False],
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    output.to_csv(args.output, index=False)
    print(output.to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
