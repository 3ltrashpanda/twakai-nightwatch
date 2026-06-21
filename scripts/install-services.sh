#!/usr/bin/env bash
# Install TwakAI systemd user units and reload the daemon.
# Usage: ./scripts/install-services.sh [--enable] [--start]
#
# --enable   call systemctl --user enable on each unit after install
# --start    call systemctl --user start twakai.target after enable
#
# The script is idempotent: running it again updates existing units in place.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_SRC="$REPO_ROOT/systemd"
UNIT_DST="$HOME/.config/systemd/user"

DO_ENABLE=false
DO_START=false

for arg in "$@"; do
  case "$arg" in
    --enable) DO_ENABLE=true ;;
    --start)  DO_ENABLE=true; DO_START=true ;;
    *) echo "unknown option: $arg" >&2; exit 1 ;;
  esac
done

mkdir -p "$UNIT_DST"

UNITS=(
  twakai.target
  twakai-market-data.service
  twakai-signals.service
  twakai-freqtrade.service
  twakai-night-watch.service
)

echo "Installing units to $UNIT_DST …"
for unit in "${UNITS[@]}"; do
  src="$UNIT_SRC/$unit"
  dst="$UNIT_DST/$unit"
  if [ ! -f "$src" ]; then
    echo "  SKIP  $unit (not found in $UNIT_SRC)"
    continue
  fi
  cp -f "$src" "$dst"
  echo "  OK    $unit"
done

systemctl --user daemon-reload
echo "daemon-reload done"

if $DO_ENABLE; then
  for unit in "${UNITS[@]}"; do
    if [ -f "$UNIT_DST/$unit" ]; then
      systemctl --user enable "$unit" && echo "  enabled $unit"
    fi
  done
fi

if $DO_START; then
  systemctl --user start twakai.target
  echo "twakai.target started"
fi

echo "Done. Use 'systemctl --user status twakai.target' to verify."
