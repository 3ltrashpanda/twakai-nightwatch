#!/usr/bin/env bash
set -euo pipefail

CONFIG="${CONFIG:-/freqtrade/user_data/configs/backtest/binanceus_spot_benchmark.json}"
RESULT_DIR="${RESULT_DIR:-/freqtrade/user_data/backtest_results/regime_strategy_batch}"
STATUS_FILE="${STATUS_FILE:-reports/backtests/regime_strategy_batch_status.csv}"
LOG_DIR="${LOG_DIR:-reports/backtests/regime_strategy_batch_logs}"
STRATEGIES="${STRATEGIES:-EventMomentumBreakout EventMeanReversion EventTrendPullback EventVolatilitySqueeze EventLevelReclaim EventLiquidityImpulse PrimitiveRsiReclaim PrimitiveVwapBounce PrimitiveEmaBounce PrimitiveSmaBounce}"
TIMERANGES="${TIMERANGES:-20250101-20250401 20250401-20250701 20250701-20251001 20251001-20260101 20260101-20260401 20260401-20260601}"
CYCLE_GATES="${CYCLE_GATES:-ungated compression expansion discount markup balance}"
CYCLE_CONTEXT_GATES="${CYCLE_CONTEXT_GATES:-ungated}"
TRENDING_GATES="${TRENDING_GATES:-ungated}"
REGRESSION_GATES="${REGRESSION_GATES:-ungated}"
HARMONIC_GATES="${HARMONIC_GATES:-ungated}"
HARMONIC_CONTEXT_GATES="${HARMONIC_CONTEXT_GATES:-ungated}"
FEE="${FEE:-0.001}"
CACHE="${CACHE:-none}"

mkdir -p "$(dirname "$STATUS_FILE")" "$LOG_DIR"
printf 'started_at,timerange,fee,cycle_gate,cycle_context_gate,trending_gate,regression_gate,harmonic_gate,harmonic_context_gate,status,exit_code,log_file\n' > "$STATUS_FILE"

gate_value() {
  if [[ "$1" == "ungated" ]]; then
    printf ''
  else
    printf '%s' "$1"
  fi
}

for timerange in $TIMERANGES; do
  for cycle_gate in $CYCLE_GATES; do
    for cycle_context_gate in $CYCLE_CONTEXT_GATES; do
      for trending_gate in $TRENDING_GATES; do
        for regression_gate in $REGRESSION_GATES; do
          for harmonic_gate in $HARMONIC_GATES; do
            for harmonic_context_gate in $HARMONIC_CONTEXT_GATES; do
          cycle_value="$(gate_value "$cycle_gate")"
          cycle_context_value="$(gate_value "$cycle_context_gate")"
          trending_value="$(gate_value "$trending_gate")"
          regression_value="$(gate_value "$regression_gate")"
          harmonic_value="$(gate_value "$harmonic_gate")"
          harmonic_context_value="$(gate_value "$harmonic_context_gate")"
          slug="${timerange}__cycle-${cycle_gate}__ctx-${cycle_context_gate}__trend-${trending_gate}__reg-${regression_gate}__harm-${harmonic_gate}__hctx-${harmonic_context_gate}"
          log_file="${LOG_DIR}/${slug}.log"
          notes="regime_batch timerange=${timerange} fee=${FEE} cycle=${cycle_gate} cycle_context=${cycle_context_gate} trending=${trending_gate} regression=${regression_gate} harmonic=${harmonic_gate} harmonic_context=${harmonic_context_gate}"
          echo "==> ${slug}"
          started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
          if docker compose run --rm \
            -e EVENT_CYCLE_GATE="$cycle_value" \
            -e EVENT_CYCLE_CONTEXT_GATE="$cycle_context_value" \
            -e EVENT_TRENDING_GATE="$trending_value" \
            -e EVENT_REGRESSION_GATE="$regression_value" \
            -e EVENT_HARMONIC_GATE="$harmonic_value" \
            -e EVENT_HARMONIC_CONTEXT_GATE="$harmonic_context_value" \
            freqtrade backtesting \
              --config "$CONFIG" \
              --userdir /freqtrade/user_data \
              --strategy-list $STRATEGIES \
              --timerange "$timerange" \
              --fee "$FEE" \
              --export trades \
              --backtest-directory "$RESULT_DIR" \
              --breakdown month \
              --cache "$CACHE" \
              --notes "$notes" > "$log_file" 2>&1; then
            printf '%s,%s,%s,%s,%s,%s,%s,%s,%s,ok,0,%s\n' "$started_at" "$timerange" "$FEE" "$cycle_gate" "$cycle_context_gate" "$trending_gate" "$regression_gate" "$harmonic_gate" "$harmonic_context_gate" "$log_file" >> "$STATUS_FILE"
          else
            exit_code="$?"
            printf '%s,%s,%s,%s,%s,%s,%s,%s,%s,failed,%s,%s\n' "$started_at" "$timerange" "$FEE" "$cycle_gate" "$cycle_context_gate" "$trending_gate" "$regression_gate" "$harmonic_gate" "$harmonic_context_gate" "$exit_code" "$log_file" >> "$STATUS_FILE"
          fi
            done
          done
        done
      done
    done
  done
done
