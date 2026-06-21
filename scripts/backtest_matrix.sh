#!/usr/bin/env bash
set -euo pipefail

CONFIG="${CONFIG:-/freqtrade/user_data/configs/backtest/binanceus_spot_benchmark.json}"
RESULT_DIR="${RESULT_DIR:-/freqtrade/user_data/backtest_results/matrix}"
STATUS_FILE="${STATUS_FILE:-reports/backtests/backtest_matrix_status.csv}"
STRATEGIES="${STRATEGIES:-E0V1E_20231004_085308}"
TIMERANGES="${TIMERANGES:-20250101-20250401 20250401-20250701 20250701-20251001 20251001-20260101 20260101-20260401 20260401-20260601}"
FEES="${FEES:-0.001}"
CACHE="${CACHE:-none}"
RUN_RANKING="${RUN_RANKING:-1}"

mkdir -p "$(dirname "$STATUS_FILE")"
printf 'started_at,strategy,timerange,fee,status,exit_code\n' > "$STATUS_FILE"

for strategy in $STRATEGIES; do
  for timerange in $TIMERANGES; do
    for fee in $FEES; do
      notes="matrix strategy=${strategy} timerange=${timerange} fee=${fee} config=binanceus_spot_benchmark"
      echo "==> Backtesting ${strategy} ${timerange} fee=${fee}"
      started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
      if docker compose run --rm freqtrade backtesting \
        --config "$CONFIG" \
        --userdir /freqtrade/user_data \
        --strategy "$strategy" \
        --timerange "$timerange" \
        --fee "$fee" \
        --export trades \
        --backtest-directory "$RESULT_DIR" \
        --breakdown month \
        --cache "$CACHE" \
        --notes "$notes"; then
        printf '%s,%s,%s,%s,ok,0\n' "$started_at" "$strategy" "$timerange" "$fee" >> "$STATUS_FILE"
      else
        exit_code="$?"
        printf '%s,%s,%s,%s,failed,%s\n' "$started_at" "$strategy" "$timerange" "$fee" "$exit_code" >> "$STATUS_FILE"
      fi
    done
  done
done

if [[ "$RUN_RANKING" == "1" ]]; then
  python3 scripts/rank_backtest_results.py
fi
