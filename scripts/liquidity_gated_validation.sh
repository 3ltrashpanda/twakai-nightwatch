#!/usr/bin/env bash
set -euo pipefail

CONFIG="${CONFIG:-/freqtrade/user_data/configs/backtest/binanceus_spot_benchmark.json}"
RESULT_DIR="${RESULT_DIR:-/freqtrade/user_data/backtest_results/liquidity_gated_validation_expanded}"
STATUS_FILE="${STATUS_FILE:-reports/backtests/liquidity_gated_validation_expanded_status.csv}"
LOG_DIR="${LOG_DIR:-reports/backtests/liquidity_gated_validation_expanded_logs}"
STRATEGIES="${STRATEGIES:-EventMomentumBreakout EventMeanReversion EventTrendPullback EventVolatilitySqueeze EventLevelReclaim EventLiquidityImpulse}"
PAIR_GROUPS="${PAIR_GROUPS:-core secondary}"
CORE_PAIRS="${CORE_PAIRS:-BTC/USDT ETH/USDT}"
SECONDARY_PAIRS="${SECONDARY_PAIRS:-SOL/USDT XRP/USDT BNB/USDT}"
STRESS_PAIRS="${STRESS_PAIRS:-AAVE/USDT}"
TIMEFRAMES="${TIMEFRAMES:-15m 1h}"
TIMERANGES="${TIMERANGES:-20250101-20250401 20250401-20250701 20250701-20251001 20251001-20260101 20260101-20260401 20260401-20260601}"
FEE="${FEE:-0.001}"
CACHE="${CACHE:-none}"

python3 scripts/validate_liquidity_thresholds.py --fail-on-core

if [[ "$RESULT_DIR" == /freqtrade/user_data/* ]]; then
  HOST_RESULT_DIR="user_data/${RESULT_DIR#/freqtrade/user_data/}"
else
  HOST_RESULT_DIR="$RESULT_DIR"
fi

mkdir -p "$(dirname "$STATUS_FILE")" "$LOG_DIR" "$HOST_RESULT_DIR"
printf 'started_at,sample_group,timeframe,timerange,pairs,strategies,fee,status,exit_code,log_file\n' > "$STATUS_FILE"

for sample_group in $PAIR_GROUPS; do
  case "$sample_group" in
    core)
      pairs="$CORE_PAIRS"
      ;;
    secondary)
      pairs="$SECONDARY_PAIRS"
      ;;
    stress)
      pairs="$STRESS_PAIRS"
      ;;
    *)
      echo "Unknown PAIR_GROUPS entry: $sample_group" >&2
      exit 2
      ;;
  esac

  for timeframe in $TIMEFRAMES; do
    for timerange in $TIMERANGES; do
      slug="${sample_group}__${timeframe}__${timerange}"
      log_file="${LOG_DIR}/${slug}.log"
      notes="liquidity_gated_validation sample_group=${sample_group} timeframe=${timeframe} timerange=${timerange} pairs=${pairs} fee=${FEE}"
      started_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
      echo "==> ${slug}: ${pairs}"
      if docker compose run --rm freqtrade backtesting \
        --config "$CONFIG" \
        --userdir /freqtrade/user_data \
        --strategy-list $STRATEGIES \
        --pairs $pairs \
        --timeframe "$timeframe" \
        --timerange "$timerange" \
        --fee "$FEE" \
        --export trades \
        --backtest-directory "$RESULT_DIR" \
        --breakdown month \
        --cache "$CACHE" \
        --notes "$notes" > "$log_file" 2>&1; then
        printf '%s,%s,%s,%s,"%s","%s",%s,ok,0,%s\n' \
          "$started_at" "$sample_group" "$timeframe" "$timerange" "$pairs" "$STRATEGIES" "$FEE" "$log_file" \
          >> "$STATUS_FILE"
      else
        exit_code="$?"
        printf '%s,%s,%s,%s,"%s","%s",%s,failed,%s,%s\n' \
          "$started_at" "$sample_group" "$timeframe" "$timerange" "$pairs" "$STRATEGIES" "$FEE" "$exit_code" "$log_file" \
          >> "$STATUS_FILE"
      fi
    done
  done
done

python3 scripts/rank_backtest_results.py \
  --result-dir "$HOST_RESULT_DIR" \
  --csv reports/backtests/liquidity_gated_validation_expanded_rankings.csv \
  --markdown reports/liquidity_gated_validation_expanded_rankings.md \
  --aggregate-csv reports/backtests/liquidity_gated_validation_expanded_aggregate.csv \
  --aggregate-markdown reports/liquidity_gated_validation_expanded_aggregate.md \
  --limit 50
