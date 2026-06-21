#!/usr/bin/env python3
from __future__ import annotations

import argparse
import ast
import json
import subprocess
import sys
import time
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from event_pipeline.strategy_taxonomy import strategy_category, strategy_profile


DEFAULT_CONFIG = "/freqtrade/user_data/configs/backtest/binanceus_spot_benchmark.json"


@dataclass
class HealthResult:
    strategy: str
    category: str
    family: str
    pair: str
    timeframe: str
    timerange: str
    status: str
    exit_code: int | None
    trades: int | None
    profit_total_abs: float | None
    profit_total_pct: float | None
    artifact: str | None
    error_tail: str
    command: list[str]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run bounded single-pair strategy health checks and record trade-count results."
    )
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--pair", default="BTC/USDT")
    parser.add_argument("--timeframe", default="5m")
    parser.add_argument("--timerange", default="20260401-20260601")
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    parser.add_argument("--strategies", nargs="*", default=None)
    parser.add_argument("--execute", action="store_true", help="Actually run Docker/Freqtrade backtests.")
    parser.add_argument(
        "--respect-pair-allowlists",
        action="store_true",
        help="Do not set EVENT_ALLOW_ALL_PAIRS for strategy health checks.",
    )
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--result-dir", type=Path, default=Path("user_data/backtest_results/strategy_health"))
    parser.add_argument("--report-json", type=Path, default=Path("reports/strategy_health.json"))
    parser.add_argument("--report-md", type=Path, default=Path("reports/strategy_health.md"))
    args = parser.parse_args()

    root = args.root.resolve()
    strategy_names = args.strategies or discover_strategies(root / "user_data" / "strategies")
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output_dir = resolve_path(root, args.result_dir) / run_id
    output_dir.mkdir(parents=True, exist_ok=True)

    results = []
    for strategy in strategy_names:
        result = run_health_check(strategy, args, root, output_dir)
        results.append(result)

    payload = {
        "schema_version": 1,
        "generated_at": int(time.time()),
        "execute": bool(args.execute),
        "pair": args.pair,
        "timeframe": args.timeframe,
        "timerange": args.timerange,
        "results": [asdict(row) for row in results],
    }
    json_path = resolve_path(root, args.report_json)
    md_path = resolve_path(root, args.report_md)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(payload), encoding="utf-8")
    print(f"wrote {json_path}")
    print(f"wrote {md_path}")
    return 0 if all(row.status in {"planned", "ok"} for row in results) else 1


def discover_strategies(strategy_dir: Path) -> list[str]:
    names = []
    for path in sorted(strategy_dir.glob("*.py")):
        if path.name.startswith("_") or path.name == "event_strategy_base.py":
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError):
            continue
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and class_uses_strategy(node):
                names.append(node.name)
    return names


def run_health_check(strategy: str, args, root: Path, output_dir: Path) -> HealthResult:
    command = [
        "docker",
        "compose",
        "run",
        "--rm",
        "-e",
        f"EVENT_ALLOW_ALL_PAIRS={0 if args.respect_pair_allowlists else 1}",
        "freqtrade",
        "backtesting",
        "--config",
        args.config,
        "--userdir",
        "/freqtrade/user_data",
        "--strategy",
        strategy,
        "--pairs",
        args.pair,
        "--timeframe",
        args.timeframe,
        "--timerange",
        args.timerange,
        "--export",
        "trades",
        "--backtest-directory",
        container_path(root, output_dir),
        "--cache",
        "none",
        "--notes",
        f"strategy_health strategy={strategy} pair={args.pair} timeframe={args.timeframe}",
    ]
    profile = strategy_profile(strategy)
    if not args.execute:
        return HealthResult(
            strategy=strategy,
            category=strategy_category(strategy),
            family=profile.family,
            pair=args.pair,
            timeframe=args.timeframe,
            timerange=args.timerange,
            status="planned",
            exit_code=None,
            trades=None,
            profit_total_abs=None,
            profit_total_pct=None,
            artifact=None,
            error_tail="",
            command=command,
        )

    before = time.time()
    completed = subprocess.run(
        command,
        cwd=root,
        text=True,
        capture_output=True,
        timeout=args.timeout,
        check=False,
    )
    artifact, trades, profit_abs, profit_pct = latest_result(output_dir, strategy, before)
    status = "ok"
    if completed.returncode != 0:
        status = "error"
    elif trades == 0:
        status = "no_trade"
    elif trades is None:
        status = "no_result"
    return HealthResult(
        strategy=strategy,
        category=strategy_category(strategy),
        family=profile.family,
        pair=args.pair,
        timeframe=args.timeframe,
        timerange=args.timerange,
        status=status,
        exit_code=completed.returncode,
        trades=trades,
        profit_total_abs=profit_abs,
        profit_total_pct=profit_pct,
        artifact=str(artifact.relative_to(root)) if artifact else None,
        error_tail=(completed.stderr or completed.stdout)[-4000:],
        command=command,
    )


def latest_result(output_dir: Path, strategy: str, started_at: float):
    candidates = [
        path
        for path in output_dir.rglob("*.zip")
        if path.stat().st_mtime >= started_at - 1
    ]
    for artifact in sorted(candidates, key=lambda path: path.stat().st_mtime, reverse=True):
        parsed = parse_artifact(artifact, strategy)
        if parsed is not None:
            return artifact, *parsed
    return None, None, None, None


def parse_artifact(artifact: Path, strategy: str):
    try:
        with zipfile.ZipFile(artifact) as archive:
            for name in archive.namelist():
                if not name.endswith(".json"):
                    continue
                payload = json.loads(archive.read(name).decode("utf-8"))
                strategy_payload = payload.get("strategy", {}).get(strategy)
                if not strategy_payload:
                    continue
                trades = strategy_payload.get("total_trades")
                profit_abs = strategy_payload.get("profit_total_abs")
                profit_pct = strategy_payload.get("profit_total")
                return trades, profit_abs, profit_pct
    except (OSError, KeyError, json.JSONDecodeError, zipfile.BadZipFile):
        return None
    return None


def class_uses_strategy(node: ast.ClassDef) -> bool:
    return any(
        (isinstance(base, ast.Name) and base.id == "IStrategy")
        or (isinstance(base, ast.Attribute) and base.attr == "IStrategy")
        for base in node.bases
    )


def container_path(root: Path, path: Path) -> str:
    return "/freqtrade/" + str(path.resolve().relative_to(root))


def resolve_path(root: Path, path: Path) -> Path:
    return path if path.is_absolute() else root / path


def render_markdown(payload: dict) -> str:
    lines = [
        "# Strategy Backtest Health",
        "",
        f"- Execute mode: `{payload['execute']}`",
        f"- Pair: `{payload['pair']}`",
        f"- Timeframe: `{payload['timeframe']}`",
        f"- Timerange: `{payload['timerange']}`",
        "",
        "| Strategy | Category | Status | Trades | Profit Abs | Profit Pct |",
        "| --- | --- | --- | ---: | ---: | ---: |",
    ]
    for row in payload["results"]:
        lines.append(
            f"| `{row['strategy']}` | `{row['category']}` | `{row['status']}` | "
            f"{row['trades'] if row['trades'] is not None else ''} | "
            f"{row['profit_total_abs'] if row['profit_total_abs'] is not None else ''} | "
            f"{row['profit_total_pct'] if row['profit_total_pct'] is not None else ''} |"
        )
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())
