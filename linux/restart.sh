#!/usr/bin/env bash
# Restart every lazy-llm-proxy systemd unit installed on this machine.
# Usage: linux/restart.sh [--reload]
#   --reload : run 'systemctl daemon-reload' first (after editing .service files)
set -euo pipefail

UNITS=(llm-proxy whisper-proxy activity wol-detect wol rpi-proxy)

if [[ "${1:-}" == "--reload" ]]; then
    systemctl daemon-reload
fi

restarted=()
for unit in "${UNITS[@]}"; do
    if systemctl list-unit-files --no-legend "${unit}.service" 2>/dev/null | grep -q .; then
        systemctl restart "${unit}.service"
        restarted+=("${unit}.service")
    fi
done

if [[ ${#restarted[@]} -eq 0 ]]; then
    echo "no lazy-llm-proxy units installed - run linux/install.sh first" >&2
    exit 1
fi

echo "restarted: ${restarted[*]}"
systemctl is-active "${restarted[@]}"