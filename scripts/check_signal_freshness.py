#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
import time


def load_route_status(path: Path, now: int) -> dict:
    payload = json.loads(path.read_text(encoding="utf-8"))
    generated_at = int(payload.get("generated_at", 0))
    market_data_at = int(payload.get("market_data_at", 0))
    return {
        "route_generated_age_seconds": now - generated_at if generated_at > 0 else None,
        "market_data_age_seconds": now - market_data_at if market_data_at > 0 else None,
        "generated_at": generated_at,
        "market_data_at": market_data_at,
    }


def load_confirmation_status(path: Path, now: int) -> dict:
    latest_timestamp = 0
    rows = 0
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            payload = json.loads(line)
            latest_timestamp = max(latest_timestamp, int(payload.get("timestamp", 0)))
            rows += 1
    return {
        "confirmation_age_seconds": (
            now - latest_timestamp if latest_timestamp > 0 else None
        ),
        "confirmation_latest_at": latest_timestamp,
        "confirmation_rows": rows,
    }


def check_status(
    *,
    route_file: Path | None,
    confirmation_file: Path | None,
    route_max_age: int,
    market_max_age: int,
    confirmation_max_age: int,
    now: int | None = None,
) -> tuple[dict, list[str]]:
    current_time = int(time.time()) if now is None else now
    status: dict = {"checked_at": current_time}
    failures: list[str] = []

    if route_file is not None:
        try:
            route_status = load_route_status(route_file, current_time)
            status.update(route_status)
            if route_status["route_generated_age_seconds"] is None:
                failures.append("route_generated_at_missing")
            elif route_status["route_generated_age_seconds"] > route_max_age:
                failures.append("route_snapshot_stale")
            if route_status["market_data_age_seconds"] is None:
                failures.append("market_data_at_missing")
            elif route_status["market_data_age_seconds"] > market_max_age:
                failures.append("market_data_stale")
        except (OSError, ValueError, json.JSONDecodeError) as error:
            failures.append(f"route_unreadable:{type(error).__name__}")

    if confirmation_file is not None:
        try:
            confirmation_status = load_confirmation_status(
                confirmation_file,
                current_time,
            )
            status.update(confirmation_status)
            if confirmation_status["confirmation_rows"] <= 0:
                failures.append("confirmation_empty")
            elif confirmation_status["confirmation_age_seconds"] is None:
                failures.append("confirmation_timestamp_missing")
            elif confirmation_status["confirmation_age_seconds"] > confirmation_max_age:
                failures.append("confirmation_stale")
        except (OSError, ValueError, json.JSONDecodeError) as error:
            failures.append(f"confirmation_unreadable:{type(error).__name__}")

    status["healthy"] = not failures
    status["failures"] = failures
    return status, failures


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Check router signal freshness.")
    parser.add_argument("--route-file", type=Path)
    parser.add_argument("--confirmation-file", type=Path)
    parser.add_argument("--route-max-age", type=int, default=1800)
    parser.add_argument("--market-max-age", type=int, default=1800)
    parser.add_argument("--confirmation-max-age", type=int, default=1800)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.route_file is None and args.confirmation_file is None:
        raise SystemExit("at least one signal file is required")
    status, failures = check_status(
        route_file=args.route_file,
        confirmation_file=args.confirmation_file,
        route_max_age=args.route_max_age,
        market_max_age=args.market_max_age,
        confirmation_max_age=args.confirmation_max_age,
    )
    print(json.dumps(status, sort_keys=True))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
