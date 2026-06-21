#!/usr/bin/env bash
set -euo pipefail

CONFIG="${CONFIG:-/freqtrade/user_data/configs/backtest/binanceus_spot_benchmark.json}"
STRATEGIES="${STRATEGIES:-E0V1E_20231004_085308}"
TIMERANGE="${TIMERANGE:-20250101-20260601}"
EPOCHS="${EPOCHS:-100}"
SPACES="${SPACES:-buy sell roi stoploss}"
LOSS="${LOSS:-RiskAdjustedHyperOptLoss}"
MIN_TRADES="${MIN_TRADES:-40}"
RANDOM_STATES="${RANDOM_STATES:-11 29 47}"
JOBS="${JOBS:--2}"
STATUS_FILE="${STATUS_FILE:-reports/backtests/hyperopt_matrix_status.csv}"

mkdir -p "$(dirname "$STATUS_FILE")"
printf 'started_at,strategy,timerange,random_state,epochs,spaces,status,exit_code\n' > "$STATUS_FILE"

for strategy in $STRATEGIES; do
  for random_state in $RANDOM_STATES; do
    echo "==> Hyperopt ${strategy} timerange=${TIMERANGE} random_state=${random_state}"
    started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    if docker compose run --rm freqtrade hyperopt \
      --config "$CONFIG" \
      --userdir /freqtrade/user_data \
      --strategy "$strategy" \
      --hyperopt-path /freqtrade/user_data/hyperopts \
      --hyperopt-loss "$LOSS" \
      --timerange "$TIMERANGE" \
      --epochs "$EPOCHS" \
      --spaces $SPACES \
      --min-trades "$MIN_TRADES" \
      --random-state "$random_state" \
      --job-workers "$JOBS" \
      --disable-param-export \
      --ignore-missing-spaces; then
      printf '%s,%s,%s,%s,%s,"%s",ok,0\n' "$started_at" "$strategy" "$TIMERANGE" "$random_state" "$EPOCHS" "$SPACES" >> "$STATUS_FILE"
    else
      exit_code="$?"
      printf '%s,%s,%s,%s,%s,"%s",failed,%s\n' "$started_at" "$strategy" "$TIMERANGE" "$random_state" "$EPOCHS" "$SPACES" "$exit_code" >> "$STATUS_FILE"
    fi
  done
done
