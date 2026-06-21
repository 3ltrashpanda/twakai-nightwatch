#!/usr/bin/env python3
"""Apply liquidity and coverage gates to audited market datasets."""

from __future__ import annotations

import argparse
import csv
import json
from dataclasses import asdict, dataclass
from pathlib import Path


DEFAULT_THRESHOLDS = {
    "core": {
        "pairs": ["BTC/USDT", "ETH/USDT"],
        "timeframes": ["15m", "1h"],
        "max_zero_volume_pct": 5.0,
        "max_flat_close_pct": 5.0,
        "require_target_start": True,
    },
    "secondary": {
        "pairs": ["SOL/USDT", "XRP/USDT", "BNB/USDT"],
        "timeframes": ["15m", "1h"],
        "max_zero_volume_pct": 15.0,
        "max_flat_close_pct": 15.0,
        "require_target_start": True,
    },
    "stress": {
        "pairs": ["AAVE/USDT"],
        "timeframes": ["15m", "1h"],
        "max_zero_volume_pct": 70.0,
        "max_flat_close_pct": 70.0,
        "require_target_start": True,
    },
}


@dataclass
class GateResult:
    tier: str
    pair: str
    timeframe: str
    status: str
    rows: int
    first: str
    last: str
    zero_volume_pct: float
    flat_close_pct: float
    missing_intervals: int
    duplicate_dates: int
    ohlc_violation_count: int
    reasons: str


def as_float(value: str | None) -> float:
    if value in (None, ""):
        return 0.0
    return float(value)


def as_int(value: str | None) -> int:
    if value in (None, ""):
        return 0
    return int(float(value))


def load_rows(path: Path) -> dict[tuple[str, str], dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as file:
        return {
            (row["pair"], row["timeframe"]): row
            for row in csv.DictReader(file)
        }


def evaluate(
    rows: dict[tuple[str, str], dict[str, str]],
    thresholds: dict,
) -> list[GateResult]:
    results: list[GateResult] = []
    for tier, config in thresholds.items():
        for pair in config["pairs"]:
            for timeframe in config["timeframes"]:
                row = rows.get((pair, timeframe))
                if row is None:
                    results.append(
                        GateResult(
                            tier=tier,
                            pair=pair,
                            timeframe=timeframe,
                            status="fail",
                            rows=0,
                            first="",
                            last="",
                            zero_volume_pct=0.0,
                            flat_close_pct=0.0,
                            missing_intervals=0,
                            duplicate_dates=0,
                            ohlc_violation_count=0,
                            reasons="missing audited dataset",
                        )
                    )
                    continue

                reasons: list[str] = []
                zero_volume_pct = as_float(row.get("zero_volume_pct"))
                flat_close_pct = as_float(row.get("flat_close_pct"))
                missing_intervals = as_int(row.get("missing_intervals"))
                duplicate_dates = as_int(row.get("duplicate_dates"))
                ohlc_violation_count = as_int(row.get("ohlc_violation_count"))

                if config.get("require_target_start") and row.get("meets_target_start") != "True":
                    reasons.append("target coverage not met")
                if zero_volume_pct > config["max_zero_volume_pct"]:
                    reasons.append(
                        f"zero volume {zero_volume_pct:.3f}% > {config['max_zero_volume_pct']:.3f}%"
                    )
                if flat_close_pct > config["max_flat_close_pct"]:
                    reasons.append(
                        f"flat close {flat_close_pct:.3f}% > {config['max_flat_close_pct']:.3f}%"
                    )
                if missing_intervals:
                    reasons.append(f"{missing_intervals} missing intervals")
                if duplicate_dates:
                    reasons.append(f"{duplicate_dates} duplicate dates")
                if ohlc_violation_count:
                    reasons.append(f"{ohlc_violation_count} OHLC violations")

                results.append(
                    GateResult(
                        tier=tier,
                        pair=pair,
                        timeframe=timeframe,
                        status="pass" if not reasons else "fail",
                        rows=as_int(row.get("rows")),
                        first=row.get("first", ""),
                        last=row.get("last", ""),
                        zero_volume_pct=zero_volume_pct,
                        flat_close_pct=flat_close_pct,
                        missing_intervals=missing_intervals,
                        duplicate_dates=duplicate_dates,
                        ohlc_violation_count=ohlc_violation_count,
                        reasons="; ".join(reasons),
                    )
                )
    return results


def write_csv(results: list[GateResult], output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    fields = list(asdict(results[0]).keys()) if results else []
    with output.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(asdict(row) for row in results)


def write_markdown(results: list[GateResult], thresholds: dict, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Liquidity Threshold Validation",
        "",
        "Thresholds are applied to `reports/dataset_validation/dataset_audit.csv`.",
        "",
        "## Thresholds",
        "",
        "| Tier | Pairs | Timeframes | Max zero volume % | Max flat close % | Require target coverage |",
        "| --- | --- | --- | ---: | ---: | --- |",
    ]
    for tier, config in thresholds.items():
        lines.append(
            "| {tier} | {pairs} | {timeframes} | {zero:.3f} | {flat:.3f} | {coverage} |".format(
                tier=tier,
                pairs=", ".join(config["pairs"]),
                timeframes=", ".join(config["timeframes"]),
                zero=config["max_zero_volume_pct"],
                flat=config["max_flat_close_pct"],
                coverage=str(config.get("require_target_start", False)),
            )
        )

    lines.extend(
        [
            "",
            "## Gate Results",
            "",
            "| Tier | Pair | Timeframe | Status | Zero volume % | Flat close % | Rows | First | Reasons |",
            "| --- | --- | --- | --- | ---: | ---: | ---: | --- | --- |",
        ]
    )
    for row in results:
        lines.append(
            f"| {row.tier} | {row.pair} | {row.timeframe} | {row.status} | "
            f"{row.zero_volume_pct:.3f} | {row.flat_close_pct:.3f} | {row.rows} | "
            f"{row.first} | {row.reasons} |"
        )

    failed = [row for row in results if row.status != "pass"]
    lines.extend(["", "## Decision", ""])
    if failed:
        lines.append(
            f"{len(failed)} of {len(results)} gates failed. Failed rows are excluded from acceptance baselines."
        )
    else:
        lines.append("All configured liquidity gates passed.")
    output.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--audit-csv", type=Path, default=Path("reports/dataset_validation/dataset_audit.csv"))
    parser.add_argument("--thresholds-json", type=Path)
    parser.add_argument("--output-dir", type=Path, default=Path("reports/dataset_validation"))
    parser.add_argument("--fail-on-core", action="store_true")
    args = parser.parse_args()

    thresholds = DEFAULT_THRESHOLDS
    if args.thresholds_json:
        thresholds = json.loads(args.thresholds_json.read_text(encoding="utf-8"))

    results = evaluate(load_rows(args.audit_csv), thresholds)
    write_csv(results, args.output_dir / "liquidity_thresholds.csv")
    write_markdown(results, thresholds, args.output_dir / "liquidity_thresholds.md")
    (args.output_dir / "liquidity_thresholds.json").write_text(
        json.dumps([asdict(row) for row in results], indent=2) + "\n",
        encoding="utf-8",
    )

    failed_core = [row for row in results if row.tier == "core" and row.status != "pass"]
    failed_all = [row for row in results if row.status != "pass"]
    print(
        f"liquidity gates: {len(results) - len(failed_all)} passed, "
        f"{len(failed_all)} failed ({len(failed_core)} core failures)"
    )
    return 1 if args.fail_on_core and failed_core else 0


if __name__ == "__main__":
    raise SystemExit(main())
