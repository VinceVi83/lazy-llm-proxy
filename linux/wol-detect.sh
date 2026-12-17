#!/usr/bin/env bash
set -u

# Self-contained: paths come from the environment — the rendered
# wol-detect.service passes the real values through Environment= — or are
# derived from this file's location, so the repo copy never needs filling
# in place and the git tree stays clean.
WOL_FLAG="${WOL_FLAG:-/tmp/wol}"
SELF_DIR="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
PROJECT_PATH="${PROJECT_PATH:-$(dirname "$SELF_DIR")}"
LOG_PATH="${LOG_PATH:-$HOME/Documents/$(basename "$PROJECT_PATH")/debug.log}"
PYTHON_BIN="${PYTHON_PATH:-python3}"

log() {
    printf '%s wol-detect: %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" >> "$LOG_PATH"
}

if [[ -e "$WOL_FLAG" ]]; then
    log "WOL found, launching activity.py monitor"
    rm -f "$WOL_FLAG"
    nohup "$PYTHON_BIN" "$PROJECT_PATH/activity.py" >> "$LOG_PATH" 2>&1 &
    exit 0
fi

log "No WOL detected, no action"
exit 0

