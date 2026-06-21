#!/usr/bin/env bash
set -euo pipefail

CONFIG="${CONFIG:-/freqtrade/user_data/configs/backtest/binanceus_spot_benchmark.json}"

docker compose run --rm freqtrade list-strategies \
  --config "$CONFIG" \
  --userdir /freqtrade/user_data
