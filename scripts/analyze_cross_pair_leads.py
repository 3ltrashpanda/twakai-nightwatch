#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd


DEFAULT_LAGS = {
    "1m": (1, 2, 5, 10, 30),
    "5m": (1, 2, 3, 6, 12),
    "15m": (1, 2, 4, 8),
    "1h": (1, 2, 4, 8),
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Find stable cross-pair leaders of competition-eligible targets."
    )
    parser.add_argument("--data-dir", type=Path, default=Path("user_data/data/binanceus"))
    parser.add_argument(
        "--competition-config",
        type=Path,
        default=Path("user_data/signals/competition.json"),
    )
    parser.add_argument(
        "--timeframe",
        action="append",
        dest="timeframes",
        choices=sorted(DEFAULT_LAGS),
    )
    parser.add_argument("--target", action="append", dest="targets")
    parser.add_argument("--windows", type=int, default=6)
    parser.add_argument("--shock-quantile", type=float, default=0.90)
    parser.add_argument(
        "--start",
        help="Optional inclusive UTC start timestamp, for example 2025-12-01.",
    )
    parser.add_argument(
        "--max-rows",
        type=int,
        help="Keep only the most recent rows after synchronization.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("reports/cross_pair_leads"),
    )
    return parser.parse_args()


def load_returns(data_dir: Path, timeframe: str) -> pd.DataFrame:
    series = {}
    for path in sorted(data_dir.glob(f"*_USDT-{timeframe}.feather")):
        symbol = path.name.split("_USDT-", 1)[0]
        frame = pd.read_feather(path, columns=["date", "close"])
        frame = frame.drop_duplicates("date").sort_values("date")
        close = pd.Series(
            pd.to_numeric(frame["close"], errors="coerce").to_numpy(),
            index=pd.DatetimeIndex(frame["date"]),
            name=symbol,
        )
        series[symbol] = np.log(close).diff()
    if not series:
        return pd.DataFrame()
    return pd.concat(series.values(), axis=1, join="outer").sort_index()


def residualize(values: pd.Series, market: pd.Series) -> pd.Series:
    aligned = pd.concat([values, market], axis=1).dropna()
    if aligned.empty:
        return pd.Series(dtype=float)
    x = aligned.iloc[:, 1].to_numpy(dtype=float)
    y = aligned.iloc[:, 0].to_numpy(dtype=float)
    variance = float(np.dot(x, x))
    beta = float(np.dot(x, y) / variance) if variance > 0 else 0.0
    return pd.Series(y - beta * x, index=aligned.index)


def safe_corr(left: pd.Series, right: pd.Series) -> float:
    aligned = pd.concat([left, right], axis=1).dropna()
    if len(aligned) < 10:
        return 0.0
    left_values = aligned.iloc[:, 0].to_numpy(dtype=float, copy=True)
    right_values = aligned.iloc[:, 1].to_numpy(dtype=float, copy=True)
    left_values -= left_values.mean()
    right_values -= right_values.mean()
    denominator = float(
        np.sqrt(np.dot(left_values, left_values) * np.dot(right_values, right_values))
    )
    if not np.isfinite(denominator) or denominator <= np.finfo(float).eps:
        return 0.0
    result = float(np.dot(left_values, right_values) / denominator)
    return result if np.isfinite(result) else 0.0


def evaluate_slice(
    returns: pd.DataFrame,
    leader: str,
    target: str,
    lag: int,
    shock_quantile: float,
) -> dict:
    leader_now = returns[leader]
    target_now = returns[target]
    market_now = returns["BTC"]
    target_future = returns[target].shift(-lag)
    market_future = returns["BTC"].shift(-lag)
    frame = pd.concat(
        [leader_now, target_now, market_now, target_future, market_future],
        axis=1,
        keys=["leader", "target_now", "market_now", "target_future", "market_future"],
    ).dropna()
    if len(frame) < 200:
        return {}

    raw_corr = safe_corr(frame["leader"], frame["target_future"])
    if leader == "BTC":
        residual_corr = raw_corr
    else:
        leader_residual = residualize(frame["leader"], frame["market_now"])
        target_residual = residualize(frame["target_future"], frame["market_future"])
        residual_corr = safe_corr(leader_residual, target_residual)

    threshold = float(frame["leader"].abs().quantile(shock_quantile))
    shocks = (
        frame[frame["leader"].abs() >= threshold]
        if threshold > 0
        else frame[frame["leader"] != 0]
    )
    if shocks.empty:
        shock_hit_rate = 0.0
        shock_spread_bps = 0.0
    else:
        shock_hit_rate = float(
            (np.sign(shocks["leader"]) == np.sign(shocks["target_future"])).mean()
        )
        positive = shocks.loc[shocks["leader"] > 0, "target_future"].mean()
        negative = shocks.loc[shocks["leader"] < 0, "target_future"].mean()
        shock_spread_bps = float((positive - negative) * 10_000)
    return {
        "observations": len(frame),
        "raw_corr": raw_corr,
        "residual_corr": residual_corr,
        "residual_r2": residual_corr**2,
        "shock_observations": len(shocks),
        "shock_hit_rate": shock_hit_rate,
        "shock_spread_bps": shock_spread_bps,
    }


def evaluate_relationship(
    returns: pd.DataFrame,
    leader: str,
    target: str,
    lag: int,
    windows: int,
    shock_quantile: float,
) -> dict:
    relationship_columns = list(dict.fromkeys([leader, target, "BTC"]))
    relationship_returns = returns[relationship_columns].dropna()
    full = evaluate_slice(
        relationship_returns,
        leader,
        target,
        lag,
        shock_quantile,
    )
    if not full:
        return {}
    window_rows = []
    for indexes in np.array_split(
        np.arange(len(relationship_returns) - lag),
        windows,
    ):
        if len(indexes) < 200:
            continue
        row = evaluate_slice(
            relationship_returns.iloc[indexes],
            leader,
            target,
            lag,
            shock_quantile,
        )
        if row:
            window_rows.append(row)
    residuals = [row["residual_corr"] for row in window_rows]
    spreads = [row["shock_spread_bps"] for row in window_rows]
    expected_sign = np.sign(full["residual_corr"])
    sign_consistency = (
        sum(np.sign(value) == expected_sign for value in residuals) / len(residuals)
        if residuals and expected_sign
        else 0.0
    )
    spread_consistency = (
        sum(np.sign(value) == np.sign(full["shock_spread_bps"]) for value in spreads)
        / len(spreads)
        if spreads and full["shock_spread_bps"]
        else 0.0
    )
    stability_score = min(sign_consistency, spread_consistency)
    predictive_score = (
        abs(full["residual_corr"]) * 40.0
        + min(full["residual_r2"] * 10_000.0, 1.0) * 0.25
        + max(full["shock_hit_rate"] - 0.5, 0.0) * 2.0
        + min(abs(full["shock_spread_bps"]) / 10.0, 1.0) * 0.25
    ) * stability_score
    return {
        **full,
        "window_count": len(window_rows),
        "residual_corr_median_window": float(np.median(residuals)) if residuals else 0.0,
        "residual_corr_min_window": float(np.min(residuals)) if residuals else 0.0,
        "residual_corr_max_window": float(np.max(residuals)) if residuals else 0.0,
        "sign_consistency": sign_consistency,
        "shock_spread_consistency": spread_consistency,
        "stability_score": stability_score,
        "predictive_score": predictive_score,
    }


def write_markdown(rankings: pd.DataFrame, path: Path) -> None:
    promoted = rankings[
        (rankings["stability_score"] >= 0.66)
        & (rankings["shock_hit_rate"] >= 0.51)
        & (rankings["residual_r2"] > 0)
        & (rankings["residual_corr"].abs() >= 0.01)
    ].copy()
    lines = [
        "# Cross-Pair Lead-Lag Research",
        "",
        "A leader return is measured at time t and the target return at t + lag.",
        "Residual correlation removes contemporaneous BTC beta from both series.",
        "Residual R2 is squared residual correlation, not a causal estimate.",
        "Relationships are research inputs only; they do not create trades.",
        "",
        "## Promoted Candidates",
        "",
        "| Target | Leader | Timeframe | Lag | Residual corr | Window consistency | Shock hit | Shock spread bps | Residual R2 |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in promoted.head(40).itertuples(index=False):
        lines.append(
            f"| {row.target} | {row.leader} | {row.timeframe} | {row.lag_bars} "
            f"({row.lag_minutes}m) | {row.residual_corr:.4f} | "
            f"{row.stability_score:.2f} | {row.shock_hit_rate:.3f} | "
            f"{row.shock_spread_bps:.3f} | {row.residual_r2:.6f} |"
        )
    if promoted.empty:
        lines.append("| - | - | - | - | - | - | - | - | - |")
    lines.extend(
        [
            "",
            "## Interpretation Rules",
            "",
            "- Same-bar correlation is not treated as a lead.",
            "- Candidates must retain sign across chronological windows.",
            "- Tiny correlations can be statistically real but economically unusable.",
            "- Promotion into routing requires a separate point-in-time replay with costs.",
        ]
    )
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


def main() -> int:
    args = parse_args()
    competition = json.loads(args.competition_config.read_text(encoding="utf-8"))
    eligible = {str(value).upper() for value in competition["eligible_symbols"]}
    timeframes = args.timeframes or list(DEFAULT_LAGS)
    rows = []
    for timeframe in timeframes:
        returns = load_returns(args.data_dir, timeframe)
        if returns.empty or "BTC" not in returns:
            continue
        if args.start:
            returns = returns.loc[pd.Timestamp(args.start, tz="UTC") :]
        if args.max_rows:
            returns = returns.tail(args.max_rows)
        targets = args.targets or [
            symbol for symbol in returns.columns if symbol in eligible
        ]
        minute_size = {"1m": 1, "5m": 5, "15m": 15, "1h": 60}[timeframe]
        for target in targets:
            if target not in returns:
                continue
            for leader in returns.columns:
                if leader == target:
                    continue
                for lag in DEFAULT_LAGS[timeframe]:
                    metrics = evaluate_relationship(
                        returns,
                        leader,
                        target,
                        lag,
                        args.windows,
                        args.shock_quantile,
                    )
                    if metrics:
                        rows.append(
                            {
                                "target": target,
                                "leader": leader,
                                "leader_eligible": leader in eligible,
                                "timeframe": timeframe,
                                "lag_bars": lag,
                                "lag_minutes": lag * minute_size,
                                **metrics,
                            }
                        )
    rankings = pd.DataFrame(rows)
    if rankings.empty:
        raise SystemExit("no relationships were evaluated")
    rankings = rankings.sort_values(
        ["predictive_score", "stability_score", "residual_r2"],
        ascending=False,
    ).reset_index(drop=True)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    rankings.to_csv(args.output_dir / "rankings.csv", index=False)
    write_markdown(rankings, args.output_dir / "summary.md")
    metadata = {
        "timeframes": timeframes,
        "targets": sorted(rankings["target"].unique()),
        "leaders": sorted(rankings["leader"].unique()),
        "relationships": len(rankings),
        "windows": args.windows,
        "shock_quantile": args.shock_quantile,
        "start": args.start,
        "max_rows": args.max_rows,
    }
    (args.output_dir / "metadata.json").write_text(
        json.dumps(metadata, indent=2, sort_keys=True) + "\n",
        encoding="ascii",
    )
    print(rankings.head(30).to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
