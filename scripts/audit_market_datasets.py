#!/usr/bin/env python3
"""Audit downloaded Freqtrade feather candle datasets."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from pathlib import Path

import pandas as pd


TIMEFRAME_MINUTES = {
    "1m": 1,
    "3m": 3,
    "5m": 5,
    "15m": 15,
    "1h": 60,
    "4h": 240,
    "1d": 1440,
}


@dataclass
class DatasetAudit:
    pair: str
    timeframe: str
    path: str
    rows: int
    first: str | None
    last: str | None
    target_start: str | None
    meets_target_start: bool | None
    duplicate_dates: int
    missing_intervals: int
    max_gap_minutes: float
    zero_volume_pct: float | None
    flat_close_pct: float | None
    unique_close_count: int | None
    ohlc_violation_count: int | None
    read_error: str | None = None


def parse_targets(values: list[str]) -> dict[str, pd.Timestamp]:
    targets: dict[str, pd.Timestamp] = {}
    for value in values:
        timeframe, raw_date = value.split("=", 1)
        targets[timeframe] = pd.Timestamp(raw_date, tz="UTC")
    return targets


def pair_from_path(path: Path, timeframe: str) -> str:
    stem = path.name.removesuffix(f"-{timeframe}.feather")
    return stem.replace("_", "/")


def pct(series: pd.Series) -> float:
    if len(series) == 0:
        return 0.0
    return round(float(series.mean() * 100), 4)


def audit_file(path: Path, data_root: Path, targets: dict[str, pd.Timestamp]) -> DatasetAudit:
    timeframe = path.stem.rsplit("-", 1)[-1]
    pair = pair_from_path(path, timeframe)
    target_start = targets.get(timeframe)
    try:
        df = pd.read_feather(path)
        if "date" not in df.columns:
            raise ValueError("missing date column")

        df["date"] = pd.to_datetime(df["date"], utc=True)
        df = df.sort_values("date")
        rows = len(df)
        first = df["date"].iloc[0] if rows else None
        last = df["date"].iloc[-1] if rows else None
        interval_minutes = TIMEFRAME_MINUTES.get(timeframe)
        duplicate_dates = int(df["date"].duplicated().sum())

        missing_intervals = 0
        max_gap_minutes = 0.0
        if rows > 1 and interval_minutes:
            diffs = df["date"].diff().dropna()
            gap_diffs = diffs[diffs > pd.Timedelta(minutes=interval_minutes)]
            if not gap_diffs.empty:
                missing_intervals = int(
                    ((gap_diffs / pd.Timedelta(minutes=interval_minutes)) - 1).sum()
                )
                max_gap_minutes = round(
                    float(gap_diffs.max() / pd.Timedelta(minutes=1)),
                    4,
                )

        zero_volume_pct = pct(df["volume"].eq(0)) if "volume" in df else None
        flat_close_pct = None
        unique_close_count = None
        if "close" in df:
            unique_close_count = int(df["close"].nunique(dropna=True))
            flat_close_pct = pct(df["close"].diff().eq(0).iloc[1:])

        ohlc_violation_count = None
        if {"open", "high", "low", "close"}.issubset(df.columns):
            high_floor = df[["open", "close", "low"]].max(axis=1)
            low_ceiling = df[["open", "close", "high"]].min(axis=1)
            violations = df["high"].lt(high_floor) | df["low"].gt(low_ceiling)
            ohlc_violation_count = int(violations.sum())

        meets_target_start = None
        if target_start is not None:
            meets_target_start = bool(first is not None and first <= target_start)

        return DatasetAudit(
            pair=pair,
            timeframe=timeframe,
            path=str(path.relative_to(data_root.parent.parent)),
            rows=rows,
            first=first.isoformat() if first is not None else None,
            last=last.isoformat() if last is not None else None,
            target_start=target_start.isoformat() if target_start is not None else None,
            meets_target_start=meets_target_start,
            duplicate_dates=duplicate_dates,
            missing_intervals=missing_intervals,
            max_gap_minutes=max_gap_minutes,
            zero_volume_pct=zero_volume_pct,
            flat_close_pct=flat_close_pct,
            unique_close_count=unique_close_count,
            ohlc_violation_count=ohlc_violation_count,
        )
    except Exception as exc:  # noqa: BLE001 - report all unreadable files.
        return DatasetAudit(
            pair=pair,
            timeframe=timeframe,
            path=str(path.relative_to(data_root.parent.parent)),
            rows=0,
            first=None,
            last=None,
            target_start=target_start.isoformat() if target_start is not None else None,
            meets_target_start=None,
            duplicate_dates=0,
            missing_intervals=0,
            max_gap_minutes=0.0,
            zero_volume_pct=None,
            flat_close_pct=None,
            unique_close_count=None,
            ohlc_violation_count=None,
            read_error=str(exc),
        )


def write_markdown(rows: list[DatasetAudit], output: Path) -> None:
    by_timeframe: dict[str, list[DatasetAudit]] = {}
    for row in rows:
        by_timeframe.setdefault(row.timeframe, []).append(row)

    lines = [
        "# Dataset Validation Audit",
        "",
        "This report audits local Binance.US Freqtrade feather candles.",
        "",
        "| Timeframe | Files | Target-covered | Earliest | Latest | Rows | Missing intervals | Max gap minutes | Max flat close % | Max zero volume % |",
        "| --- | ---: | ---: | --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for timeframe in sorted(by_timeframe, key=lambda tf: TIMEFRAME_MINUTES.get(tf, 10**9)):
        group = by_timeframe[timeframe]
        covered = sum(1 for row in group if row.meets_target_start is True)
        first_values = [row.first for row in group if row.first]
        last_values = [row.last for row in group if row.last]
        flat_values = [row.flat_close_pct for row in group if row.flat_close_pct is not None]
        zero_values = [row.zero_volume_pct for row in group if row.zero_volume_pct is not None]
        lines.append(
            "| {tf} | {files} | {covered} | {earliest} | {latest} | {rows} | {missing} | {gap} | {flat} | {zero} |".format(
                tf=timeframe,
                files=len(group),
                covered=covered,
                earliest=min(first_values) if first_values else "",
                latest=max(last_values) if last_values else "",
                rows=sum(row.rows for row in group),
                missing=sum(row.missing_intervals for row in group),
                gap=max((row.max_gap_minutes for row in group), default=0.0),
                flat=max(flat_values) if flat_values else "",
                zero=max(zero_values) if zero_values else "",
            )
        )

    short = [
        row
        for row in rows
        if row.meets_target_start is False
        or row.duplicate_dates
        or row.missing_intervals
        or row.ohlc_violation_count
        or row.read_error
    ]
    lines.extend(["", "## Files Needing Attention", ""])
    if not short:
        lines.append("No coverage, gap, duplicate, OHLC, or read issues found.")
    else:
        lines.extend(
            [
                "| Pair | Timeframe | First | Target | Rows | Missing intervals | Duplicates | OHLC violations | Error |",
                "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | --- |",
            ]
        )
        for row in sorted(short, key=lambda item: (item.timeframe, item.pair)):
            lines.append(
                f"| {row.pair} | {row.timeframe} | {row.first or ''} | {row.target_start or ''} | "
                f"{row.rows} | {row.missing_intervals} | {row.duplicate_dates} | "
                f"{row.ohlc_violation_count or 0} | {row.read_error or ''} |"
            )

    output.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, default=Path("user_data/data/binanceus"))
    parser.add_argument("--output-dir", type=Path, default=Path("reports/dataset_validation"))
    parser.add_argument("--timeframe", action="append", default=[])
    parser.add_argument("--target", action="append", default=[])
    args = parser.parse_args()

    targets = parse_targets(args.target)
    timeframes = set(args.timeframe)
    paths = sorted(args.data_dir.glob("*.feather"))
    if timeframes:
        paths = [path for path in paths if path.stem.rsplit("-", 1)[-1] in timeframes]

    args.output_dir.mkdir(parents=True, exist_ok=True)
    rows = [audit_file(path, args.data_dir, targets) for path in paths]
    frame = pd.DataFrame([asdict(row) for row in rows])
    frame.to_csv(args.output_dir / "dataset_audit.csv", index=False)
    (args.output_dir / "dataset_audit.json").write_text(
        json.dumps([asdict(row) for row in rows], indent=2) + "\n",
        encoding="utf-8",
    )
    write_markdown(rows, args.output_dir / "dataset_audit.md")
    print(f"Wrote {len(rows)} rows to {args.output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
