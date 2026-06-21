#!/usr/bin/env bash
set -euo pipefail

CONFIG="${CONFIG:-/freqtrade/user_data/configs/backtest/binanceus_spot_benchmark.json}"
TIMEFRAMES="${TIMEFRAMES:-1m 3m 5m 15m 1h}"
TIMERANGE="${TIMERANGE:-20250101-20260601}"

cmd=(
  docker compose run --rm freqtrade download-data
  --config "$CONFIG"
  --userdir /freqtrade/user_data
  --timeframes
)

for timeframe in $TIMEFRAMES; do
  cmd+=("$timeframe")
done

if [[ -n "$TIMERANGE" ]]; then
  cmd+=(--timerange "$TIMERANGE")
fi

"${cmd[@]}"
