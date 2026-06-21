#!/usr/bin/env bash
set -euo pipefail

CONFIG="${CONFIG:-/freqtrade/user_data/configs/backtest/binanceus_spot_benchmark.json}"
RESULT_DIR="${RESULT_DIR:-/freqtrade/user_data/backtest_results/regime_matrix}"
STATUS_FILE="${STATUS_FILE:-reports/backtests/regime_matrix_status.csv}"
STRATEGIES="${STRATEGIES:-EventMomentumBreakout EventMeanReversion EventTrendPullback EventVolatilitySqueeze EventLevelReclaim EventLiquidityImpulse}"
TIMERANGES="${TIMERANGES:-20250101-20250401 20250401-20250701 20250701-20251001 20251001-20260101 20260101-20260401 20260401-20260601}"
CYCLE_GATES="${CYCLE_GATES:-ungated compression expansion discount markup balance}"
TRENDING_GATES="${TRENDING_GATES:-ungated}"
REGRESSION_GATES="${REGRESSION_GATES:-ungated}"
HARMONIC_GATES="${HARMONIC_GATES:-ungated}"
FEES="${FEES:-0.001}"
CACHE="${CACHE:-none}"

mkdir -p "$(dirname "$STATUS_FILE")"
printf 'started_at,strategy,timerange,fee,cycle_gate,trending_gate,regression_gate,harmonic_gate,status,exit_code\n' > "$STATUS_FILE"

gate_value() {
  if [[ "$1" == "ungated" ]]; then
    printf ''
  else
    printf '%s' "$1"
  fi
}

for strategy in $STRATEGIES; do
  for timerange in $TIMERANGES; do
    for cycle_gate in $CYCLE_GATES; do
      for trending_gate in $TRENDING_GATES; do
        for regression_gate in $REGRESSION_GATES; do
          for harmonic_gate in $HARMONIC_GATES; do
            for fee in $FEES; do
              cycle_value="$(gate_value "$cycle_gate")"
              trending_value="$(gate_value "$trending_gate")"
              regression_value="$(gate_value "$regression_gate")"
              harmonic_value="$(gate_value "$harmonic_gate")"
              notes="regime_matrix strategy=${strategy} timerange=${timerange} fee=${fee} cycle=${cycle_gate} trending=${trending_gate} regression=${regression_gate} harmonic=${harmonic_gate}"
              echo "==> Backtesting ${strategy} ${timerange} fee=${fee} cycle=${cycle_gate} trending=${trending_gate} regression=${regression_gate} harmonic=${harmonic_gate}"
              started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
              if docker compose run --rm \
                -e EVENT_CYCLE_GATE="$cycle_value" \
                -e EVENT_TRENDING_GATE="$trending_value" \
                -e EVENT_REGRESSION_GATE="$regression_value" \
                -e EVENT_HARMONIC_GATE="$harmonic_value" \
                freqtrade backtesting \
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
                printf '%s,%s,%s,%s,%s,%s,%s,%s,ok,0\n' "$started_at" "$strategy" "$timerange" "$fee" "$cycle_gate" "$trending_gate" "$regression_gate" "$harmonic_gate" >> "$STATUS_FILE"
              else
                exit_code="$?"
                printf '%s,%s,%s,%s,%s,%s,%s,%s,failed,%s\n' "$started_at" "$strategy" "$timerange" "$fee" "$cycle_gate" "$trending_gate" "$regression_gate" "$harmonic_gate" "$exit_code" >> "$STATUS_FILE"
              fi
            done
          done
        done
      done
    done
  done
done
