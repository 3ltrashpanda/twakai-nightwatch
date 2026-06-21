#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path
import sys
import time

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from event_pipeline.pipeline import EventResearchPipeline
from scripts.analyze_cross_pair_leads import (
    DEFAULT_LAGS,
    evaluate_relationship,
    load_returns,
)


CONTEXT_COLUMNS = (
    "trend_regime",
    "volatility_regime",
    "volume_regime",
    "cycle_phase",
    "cycle_context",
    "trending_identifier",
    "regression_trend",
    "harmonic_pattern",
    "harmonic_context",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build regime-aware indicator, strategy, and pair-lead fingerprints."
    )
    parser.add_argument("--data-dir", type=Path, default=Path("user_data/data/binanceus"))
    parser.add_argument(
        "--competition-config",
        type=Path,
        default=Path("user_data/signals/competition.json"),
    )
    parser.add_argument(
        "--database",
        type=Path,
        default=Path("user_data/backtest_results/live_fingerprint_research.sqlite"),
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("reports/live_fingerprint_research"),
    )
    parser.add_argument("--timeframe", action="append", dest="timeframes")
    parser.add_argument("--max-rows", type=int, default=100_000)
    parser.add_argument("--min-event-occurrences", type=int, default=50)
    parser.add_argument("--min-strategy-occurrences", type=int, default=150)
    parser.add_argument("--windows", type=int, default=6)
    parser.add_argument("--shock-quantile", type=float, default=0.90)
    return parser.parse_args()


def load_eligible_symbols(config_path: Path) -> set[str]:
    config = json.loads(config_path.read_text(encoding="utf-8"))
    return {str(value).upper() for value in config["eligible_symbols"]}


def local_symbols(data_dir: Path, timeframe: str) -> set[str]:
    return {
        path.name.split("_USDT-", 1)[0]
        for path in data_dir.glob(f"*_USDT-{timeframe}.feather")
    }


def pair_name(symbol: str) -> str:
    return f"{symbol}/USDT"


def edge_label(score: float, winrate: float, occurrences: int, min_occurrences: int) -> str:
    if occurrences < min_occurrences:
        return "thin"
    if score > 0 and winrate >= 0.515:
        return "promote"
    if score > 0:
        return "watch"
    return "suppress"


def build_event_and_strategy_rankings(
    *,
    data_dir: Path,
    eligible_symbols: set[str],
    timeframes: list[str],
    max_rows: int,
    min_event_occurrences: int,
    min_strategy_occurrences: int,
    output_dir: Path,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    event_rows: list[pd.DataFrame] = []
    strategy_rows: list[pd.DataFrame] = []
    for timeframe in timeframes:
        pipeline = EventResearchPipeline(
            data_dir=data_dir,
            database_url=None,
            output_dir=output_dir,
            market_frame_rows=max_rows,
        )
        wanted_pairs = {pair_name(symbol) for symbol in eligible_symbols}
        frames = {
            pair: frame
            for pair, frame in pipeline._load_market_frames(  # noqa: SLF001
                timeframe=timeframe,
                pair_limit=None,
            ).items()
            if pair in wanted_pairs
        }
        if not frames:
            continue
        occurrences = pd.concat(
            [
                pipeline.ingestion_worker.run(pair, timeframe, frame)
                for pair, frame in frames.items()
            ],
            ignore_index=True,
        )
        regime_events = pipeline.pair_event_worker.run_by_regime(occurrences)
        regime_events["edge_bps_12"] = regime_events["avg_forward_return_12"] * 10_000
        regime_events["edge_bps_24"] = regime_events["avg_forward_return_24"] * 10_000
        regime_events["reaction_label"] = [
            edge_label(
                float(row.score),
                float(row.winrate_12),
                int(row.occurrences),
                min_event_occurrences,
            )
            for row in regime_events.itertuples(index=False)
        ]
        regime_events["rank_score"] = (
            regime_events["score"] * 10_000
            + (regime_events["winrate_12"] - 0.5) * 20
            + regime_events["occurrences"].clip(upper=2000) / 2000
        )
        event_rows.append(regime_events)

        strategies = pipeline.strategy_fingerprint_worker.run_by_regime(regime_events)
        event_scores = regime_events.groupby(
            ["pair", "timeframe", *CONTEXT_COLUMNS],
            dropna=False,
        ).agg(
            avg_winrate_12=("winrate_12", "mean"),
            avg_event_score=("score", "mean"),
        )
        strategies = strategies.merge(
            event_scores,
            on=["pair", "timeframe", *CONTEXT_COLUMNS],
            how="left",
        )
        strategies["edge_bps_proxy"] = strategies["weighted_score"] * 10_000
        strategies["reaction_label"] = [
            edge_label(
                float(row.weighted_score),
                float(row.avg_winrate_12 or 0.0),
                int(row.total_occurrences),
                min_strategy_occurrences,
            )
            for row in strategies.itertuples(index=False)
        ]
        strategies["rank_score"] = (
            strategies["weighted_score"] * 10_000
            + (strategies["avg_winrate_12"].fillna(0.5) - 0.5) * 20
            + strategies["total_occurrences"].clip(upper=5000) / 5000
        )
        strategy_rows.append(strategies)

    events = pd.concat(event_rows, ignore_index=True) if event_rows else pd.DataFrame()
    strategies = (
        pd.concat(strategy_rows, ignore_index=True) if strategy_rows else pd.DataFrame()
    )
    if not events.empty:
        events = events.sort_values(
            ["pair", "timeframe", "reaction_label", "rank_score"],
            ascending=[True, True, True, False],
        ).reset_index(drop=True)
    if not strategies.empty:
        strategies = strategies.sort_values(
            ["pair", "timeframe", "reaction_label", "rank_score"],
            ascending=[True, True, True, False],
        ).reset_index(drop=True)
    return events, strategies


def build_pair_leads(
    *,
    data_dir: Path,
    eligible_symbols: set[str],
    timeframes: list[str],
    max_rows: int,
    windows: int,
    shock_quantile: float,
) -> pd.DataFrame:
    rows: list[dict] = []
    for timeframe in timeframes:
        returns = load_returns(data_dir, timeframe)
        if returns.empty or "BTC" not in returns:
            continue
        returns = returns.tail(max_rows)
        target_symbols = sorted(symbol for symbol in eligible_symbols if symbol in returns)
        minute_size = {"1m": 1, "3m": 3, "5m": 5, "15m": 15, "1h": 60}.get(timeframe, 1)
        for target in target_symbols:
            for leader in returns.columns:
                if leader == target:
                    continue
                for lag in DEFAULT_LAGS.get(timeframe, (1, 2, 4, 8)):
                    metrics = evaluate_relationship(
                        returns,
                        leader,
                        target,
                        lag,
                        windows,
                        shock_quantile,
                    )
                    if not metrics:
                        continue
                    rows.append(
                        {
                            "target_pair": pair_name(target),
                            "leader_pair": pair_name(leader),
                            "leader_is_trade_allowed": leader in eligible_symbols,
                            "timeframe": timeframe,
                            "lag_bars": lag,
                            "lag_minutes": lag * minute_size,
                            **metrics,
                        }
                    )
    if not rows:
        return pd.DataFrame()
    rankings = pd.DataFrame(rows)
    rankings["lead_label"] = "reject"
    promoted = (
        (rankings["stability_score"] >= 0.66)
        & (rankings["shock_hit_rate"] >= 0.51)
        & (rankings["residual_corr"].abs() >= 0.01)
    )
    watch = (
        (rankings["stability_score"] >= 0.50)
        & (rankings["shock_hit_rate"] >= 0.505)
        & (rankings["residual_corr"].abs() >= 0.006)
    )
    rankings.loc[watch, "lead_label"] = "watch"
    rankings.loc[promoted, "lead_label"] = "promote"
    return rankings.sort_values(
        ["lead_label", "predictive_score", "stability_score"],
        ascending=[True, False, False],
    ).reset_index(drop=True)


def build_live_lookup(
    strategies: pd.DataFrame,
    events: pd.DataFrame,
    leads: pd.DataFrame,
) -> pd.DataFrame:
    if strategies.empty:
        return pd.DataFrame()
    label_priority = {"promote": 0, "watch": 1, "suppress": 2, "thin": 3}
    ranked_strategies = strategies.copy()
    ranked_strategies["label_priority"] = ranked_strategies["reaction_label"].map(
        label_priority
    )
    top_strategies = (
        ranked_strategies.sort_values(
            ["pair", "timeframe", "label_priority", "rank_score"],
            ascending=[True, True, True, False],
        )
        .groupby(["pair", "timeframe"], as_index=False)
        .head(3)
        .copy()
    )
    top_events = (
        events.assign(
            label_priority=events["reaction_label"].map(label_priority)
        )
        .sort_values(
            ["pair", "timeframe", "label_priority", "rank_score"],
            ascending=[True, True, True, False],
        )
        .groupby(["pair", "timeframe"])["event_name"]
        .apply(lambda values: ",".join(list(dict.fromkeys(values))[:5]))
        .reset_index(name="top_indicator_events")
        if not events.empty
        else pd.DataFrame(columns=["pair", "timeframe", "top_indicator_events"])
    )
    top_leads = (
        leads[leads["lead_label"].isin({"promote", "watch"})]
        .sort_values(["target_pair", "timeframe", "predictive_score"], ascending=[True, True, False])
        .groupby(["target_pair", "timeframe"])["leader_pair"]
        .apply(lambda values: ",".join(values.head(5)))
        .reset_index()
        .rename(columns={"target_pair": "pair", "leader_pair": "top_leaders"})
        if not leads.empty
        else pd.DataFrame(columns=["pair", "timeframe", "top_leaders"])
    )
    lookup = top_strategies.merge(top_events, on=["pair", "timeframe"], how="left")
    lookup = lookup.merge(top_leads, on=["pair", "timeframe"], how="left")
    return lookup[
        [
            "pair",
            "timeframe",
            "strategy_name",
            "reaction_label",
            "rank_score",
            "weighted_score",
            "avg_winrate_12",
            "total_occurrences",
            *CONTEXT_COLUMNS,
            "top_indicator_events",
        "top_leaders",
        ]
    ].reset_index(drop=True)


def write_outputs(
    *,
    database: Path,
    output_dir: Path,
    events: pd.DataFrame,
    strategies: pd.DataFrame,
    leads: pd.DataFrame,
    lookup: pd.DataFrame,
    metadata: dict,
) -> None:
    database.parent.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(database) as conn:
        events.to_sql("indicator_reaction_rankings", conn, if_exists="replace", index=False)
        strategies.to_sql("strategy_reaction_rankings", conn, if_exists="replace", index=False)
        leads.to_sql("pair_lead_lag_rankings", conn, if_exists="replace", index=False)
        lookup.to_sql("live_fingerprint_lookup", conn, if_exists="replace", index=False)
        pd.DataFrame([metadata]).to_sql("research_metadata", conn, if_exists="replace", index=False)
    events.to_csv(output_dir / "indicator_reaction_rankings.csv", index=False)
    strategies.to_csv(output_dir / "strategy_reaction_rankings.csv", index=False)
    leads.to_csv(output_dir / "pair_lead_lag_rankings.csv", index=False)
    lookup.to_csv(output_dir / "live_fingerprint_lookup.csv", index=False)
    (output_dir / "metadata.json").write_text(
        json.dumps(metadata, indent=2, sort_keys=True) + "\n",
        encoding="ascii",
    )
    write_summary(output_dir / "summary.md", events, strategies, leads, lookup, metadata)


def write_summary(
    path: Path,
    events: pd.DataFrame,
    strategies: pd.DataFrame,
    leads: pd.DataFrame,
    lookup: pd.DataFrame,
    metadata: dict,
) -> None:
    lines = [
        "# Live Fingerprint Research",
        "",
        "This is a point-in-time research snapshot for live routing lookup.",
        "Indicator reactions and strategy reactions are regime-conditioned.",
        "Pair lead-lag relationships are confirmation inputs only, not trade triggers.",
        "",
        "## Metadata",
        "",
        f"- Generated at: {metadata['generated_at_utc']}",
        f"- Timeframes: {metadata['timeframes']}",
        f"- Eligible local targets: {metadata['eligible_local_pairs']}",
        f"- Max rows per timeframe: {metadata['max_rows']}",
        "",
        "## Top Strategy Reactions",
        "",
        "| Pair | TF | Strategy | Label | Score bps | Winrate | Occurrences | Context |",
        "| --- | --- | --- | --- | ---: | ---: | ---: | --- |",
    ]
    for row in strategies.head(30).itertuples(index=False):
        context = "/".join(str(getattr(row, column)) for column in CONTEXT_COLUMNS[:4])
        lines.append(
            f"| {row.pair} | {row.timeframe} | {row.strategy_name} | {row.reaction_label} | "
            f"{row.edge_bps_proxy:.2f} | {row.avg_winrate_12:.3f} | "
            f"{int(row.total_occurrences)} | {context} |"
        )
    lines.extend(
        [
            "",
            "## Top Indicator Reactions",
            "",
            "| Pair | TF | Indicator/Event | Label | Score bps | Winrate | Occurrences | Context |",
            "| --- | --- | --- | --- | ---: | ---: | ---: | --- |",
        ]
    )
    for row in events.head(30).itertuples(index=False):
        context = "/".join(str(getattr(row, column)) for column in CONTEXT_COLUMNS[:4])
        lines.append(
            f"| {row.pair} | {row.timeframe} | {row.event_name} | {row.reaction_label} | "
            f"{row.score * 10000:.2f} | {row.winrate_12:.3f} | "
            f"{int(row.occurrences)} | {context} |"
        )
    lines.extend(
        [
            "",
            "## Top Pair Leaders",
            "",
            "| Target | Leader | TF | Lag min | Label | Resid corr | Stability | Shock hit |",
            "| --- | --- | --- | ---: | --- | ---: | ---: | ---: |",
        ]
    )
    for row in leads.head(30).itertuples(index=False):
        lines.append(
            f"| {row.target_pair} | {row.leader_pair} | {row.timeframe} | "
            f"{row.lag_minutes} | {row.lead_label} | {row.residual_corr:.4f} | "
            f"{row.stability_score:.2f} | {row.shock_hit_rate:.3f} |"
        )
    lines.extend(
        [
            "",
            "## Live Lookup",
            "",
            f"`live_fingerprint_lookup` rows: {len(lookup)}",
        ]
    )
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


def main() -> int:
    args = parse_args()
    timeframes = args.timeframes or ["5m", "15m", "1h"]
    eligible_symbols = load_eligible_symbols(args.competition_config)
    eligible_local_symbols = sorted(
        set.union(*(local_symbols(args.data_dir, timeframe) for timeframe in timeframes))
        & eligible_symbols
    )
    events, strategies = build_event_and_strategy_rankings(
        data_dir=args.data_dir,
        eligible_symbols=set(eligible_local_symbols),
        timeframes=timeframes,
        max_rows=args.max_rows,
        min_event_occurrences=args.min_event_occurrences,
        min_strategy_occurrences=args.min_strategy_occurrences,
        output_dir=args.output_dir,
    )
    leads = build_pair_leads(
        data_dir=args.data_dir,
        eligible_symbols=set(eligible_local_symbols),
        timeframes=timeframes,
        max_rows=args.max_rows,
        windows=args.windows,
        shock_quantile=args.shock_quantile,
    )
    lookup = build_live_lookup(strategies, events, leads)
    metadata = {
        "generated_at": int(time.time()),
        "generated_at_utc": pd.Timestamp.now("UTC").isoformat(),
        "timeframes": ",".join(timeframes),
        "eligible_local_pairs": ",".join(pair_name(symbol) for symbol in eligible_local_symbols),
        "max_rows": args.max_rows,
        "min_event_occurrences": args.min_event_occurrences,
        "min_strategy_occurrences": args.min_strategy_occurrences,
        "indicator_rows": len(events),
        "strategy_rows": len(strategies),
        "lead_lag_rows": len(leads),
        "lookup_rows": len(lookup),
    }
    write_outputs(
        database=args.database,
        output_dir=args.output_dir,
        events=events,
        strategies=strategies,
        leads=leads,
        lookup=lookup,
        metadata=metadata,
    )
    print((args.output_dir / "summary.md").as_posix())
    print(f"database: {args.database}")
    print(f"lookup_rows: {len(lookup)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
