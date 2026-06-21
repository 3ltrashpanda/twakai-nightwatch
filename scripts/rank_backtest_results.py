#!/usr/bin/env python3
import argparse
import csv
import json
import zipfile
from collections import defaultdict
from pathlib import Path


def as_number(value, default=0.0):
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def find_strategy_blocks(payload):
    strategy_map = payload.get("strategy")
    if isinstance(strategy_map, dict):
        for strategy, block in strategy_map.items():
            if isinstance(block, dict):
                yield strategy, block
        return

    for key, value in payload.items():
        if isinstance(value, dict) and "results_per_pair" in value:
            yield key, value


def metric(block, *names, default=0.0):
    for name in names:
        if name in block:
            return as_number(block.get(name), default)
    return default


def sample_group(pairlist):
    pairs = set(pairlist or [])
    if pairs == {"BTC/USDT", "ETH/USDT"}:
        return "core"
    if pairs == {"SOL/USDT", "XRP/USDT", "BNB/USDT"}:
        return "secondary"
    if pairs == {"AAVE/USDT"}:
        return "stress"
    return "custom"


def read_payloads(result_dir):
    for path in sorted(Path(result_dir).rglob("*.json")):
        if path.name.endswith(".meta.json") or path.name.endswith("_config.json"):
            continue
        try:
            yield path, json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue

    for path in sorted(Path(result_dir).rglob("*.zip")):
        try:
            with zipfile.ZipFile(path) as archive:
                for name in archive.namelist():
                    if not name.endswith(".json"):
                        continue
                    if name.endswith("_config.json") or name.endswith(".meta.json"):
                        continue
                    try:
                        yield Path(f"{path}:{name}"), json.loads(archive.read(name))
                    except (KeyError, json.JSONDecodeError, UnicodeDecodeError):
                        continue
        except (OSError, zipfile.BadZipFile):
            continue


def collect_rows(result_dir):
    rows = []
    for path, payload in read_payloads(result_dir):
        metadata = payload.get("metadata", {})
        for strategy, block in find_strategy_blocks(payload):
            pairlist = block.get("pairlist") or []
            trades = metric(block, "total_trades", "trade_count")
            profit = metric(block, "profit_total", "total_profit")
            drawdown = metric(block, "max_drawdown", "max_relative_drawdown")
            profit_factor = metric(block, "profit_factor")
            winrate = metric(block, "winrate", "win_rate")
            duration = metric(block, "holding_avg", "duration_avg", "avg_duration")
            expectancy = metric(block, "expectancy", "expectancy_ratio")

            score = profit - (2.5 * abs(drawdown)) + (0.02 * profit_factor) + (0.01 * winrate)
            if trades < 25:
                score -= 1.0

            rows.append(
                {
                    "strategy": strategy,
                    "score": round(score, 8),
                    "profit_total": profit,
                    "max_drawdown": drawdown,
                    "profit_factor": profit_factor,
                    "winrate": winrate,
                    "expectancy": expectancy,
                    "total_trades": trades,
                    "avg_duration": duration,
                    "sample_group": sample_group(pairlist),
                    "timeframe": block.get("timeframe", ""),
                    "pairs": " ".join(pairlist),
                    "timerange": block.get("timerange", metadata.get("timerange", "")),
                    "source": str(path),
                }
            )
    rows.sort(key=lambda row: row["score"], reverse=True)
    return rows


def write_csv(rows, output):
    output.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "strategy",
        "score",
        "profit_total",
        "max_drawdown",
        "profit_factor",
        "winrate",
        "expectancy",
        "total_trades",
        "avg_duration",
        "sample_group",
        "timeframe",
        "pairs",
        "timerange",
        "source",
    ]
    with output.open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def write_markdown(rows, output, limit):
    output.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Strategy Rankings",
        "",
        "Generated from exported Freqtrade backtest JSON files.",
        "",
    ]
    if not rows:
        lines.append("No backtest result JSON files were found.")
    else:
        lines.extend(
            [
                "| Rank | Strategy | Sample | Timeframe | Timerange | Score | Profit | Drawdown | Profit factor | Trades |",
                "| ---: | --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for index, row in enumerate(rows[:limit], start=1):
            lines.append(
                "| {rank} | {strategy} | {sample} | {timeframe} | {timerange} | {score:.6f} | {profit:.6f} | {drawdown:.6f} | {pf:.3f} | {trades:.0f} |".format(
                    rank=index,
                    strategy=row["strategy"],
                    sample=row["sample_group"],
                    timeframe=row["timeframe"],
                    timerange=row["timerange"],
                    score=row["score"],
                    profit=row["profit_total"],
                    drawdown=row["max_drawdown"],
                    pf=row["profit_factor"],
                    trades=row["total_trades"],
                )
            )
    output.write_text("\n".join(lines) + "\n")


def collect_aggregate_rows(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["strategy"]].append(row)

    aggregate_rows = []
    for strategy, strategy_rows in grouped.items():
        sample_count = len(strategy_rows)
        total_trades = sum(row["total_trades"] for row in strategy_rows)
        total_profit = sum(row["profit_total"] for row in strategy_rows)
        worst_drawdown = max(abs(row["max_drawdown"]) for row in strategy_rows)
        avg_score = sum(row["score"] for row in strategy_rows) / sample_count
        avg_profit_factor = sum(row["profit_factor"] for row in strategy_rows) / sample_count
        avg_winrate = sum(row["winrate"] for row in strategy_rows) / sample_count
        profitable_samples = sum(1 for row in strategy_rows if row["profit_total"] > 0)
        active_samples = sum(1 for row in strategy_rows if row["total_trades"] > 0)
        sample_profit_rate = profitable_samples / sample_count if sample_count else 0.0

        if total_trades < 25 or active_samples < max(1, sample_count // 3):
            decision = "quarantine"
        elif total_profit > 0 and sample_profit_rate >= 0.60 and worst_drawdown <= 0.02:
            decision = "promote"
        elif total_profit > 0 or sample_profit_rate >= 0.40:
            decision = "improve"
        else:
            decision = "discard"

        aggregate_rows.append(
            {
                "strategy": strategy,
                "decision": decision,
                "sample_count": sample_count,
                "active_samples": active_samples,
                "profitable_samples": profitable_samples,
                "sample_profit_rate": round(sample_profit_rate, 6),
                "total_trades": total_trades,
                "total_profit": total_profit,
                "worst_drawdown": worst_drawdown,
                "avg_score": avg_score,
                "avg_profit_factor": avg_profit_factor,
                "avg_winrate": avg_winrate,
            }
        )

    decision_rank = {"promote": 3, "improve": 2, "quarantine": 1, "discard": 0}
    aggregate_rows.sort(
        key=lambda row: (
            decision_rank[row["decision"]],
            row["total_profit"],
            row["sample_profit_rate"],
            row["total_trades"],
        ),
        reverse=True,
    )
    return aggregate_rows


def write_aggregate_csv(rows, output):
    output.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "strategy",
        "decision",
        "sample_count",
        "active_samples",
        "profitable_samples",
        "sample_profit_rate",
        "total_trades",
        "total_profit",
        "worst_drawdown",
        "avg_score",
        "avg_profit_factor",
        "avg_winrate",
    ]
    with output.open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def write_aggregate_markdown(rows, output, limit):
    output.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Aggregate Strategy Rankings",
        "",
        "Generated by aggregating slice-level exported Freqtrade backtest results.",
        "",
    ]
    if not rows:
        lines.append("No backtest result JSON files were found.")
    else:
        lines.extend(
            [
                "| Rank | Strategy | Decision | Samples | Active | Profitable | Total trades | Total profit | Worst drawdown | Avg score |",
                "| ---: | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for index, row in enumerate(rows[:limit], start=1):
            lines.append(
                "| {rank} | {strategy} | {decision} | {samples} | {active} | {profitable} | {trades:.0f} | {profit:.6f} | {drawdown:.6f} | {score:.6f} |".format(
                    rank=index,
                    strategy=row["strategy"],
                    decision=row["decision"],
                    samples=row["sample_count"],
                    active=row["active_samples"],
                    profitable=row["profitable_samples"],
                    trades=row["total_trades"],
                    profit=row["total_profit"],
                    drawdown=row["worst_drawdown"],
                    score=row["avg_score"],
                )
            )
    output.write_text("\n".join(lines) + "\n")


def main():
    parser = argparse.ArgumentParser(description="Rank exported Freqtrade backtest results.")
    parser.add_argument("--result-dir", default="user_data/backtest_results/matrix")
    parser.add_argument("--csv", default="reports/backtests/rankings.csv")
    parser.add_argument("--markdown", default="reports/strategy_rankings.md")
    parser.add_argument("--aggregate-csv")
    parser.add_argument("--aggregate-markdown")
    parser.add_argument("--limit", type=int, default=30)
    args = parser.parse_args()

    rows = collect_rows(args.result_dir)
    write_csv(rows, Path(args.csv))
    write_markdown(rows, Path(args.markdown), args.limit)
    if args.aggregate_csv or args.aggregate_markdown:
        aggregate_rows = collect_aggregate_rows(rows)
        if args.aggregate_csv:
            write_aggregate_csv(aggregate_rows, Path(args.aggregate_csv))
        if args.aggregate_markdown:
            write_aggregate_markdown(aggregate_rows, Path(args.aggregate_markdown), args.limit)
    print(f"ranked {len(rows)} strategy result blocks")


if __name__ == "__main__":
    main()
