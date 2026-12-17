#!/usr/bin/env bash
# Removes the systemd unit installed by linux/rpi/install.sh: stop + disable,
# delete from /etc/systemd/system, reload the daemon, and remove the firewall
# rule install.sh added (same ufw/firewalld detection). The project tree is
# left untouched — install.sh never modifies repo files either.
# Raspberry Pi side ONLY: nothing here touches the AI PC units installed by
# linux/install.sh / linux/uninstall.sh — the two deployments stay separate.
# Usage: sudo linux/rpi/uninstall.sh
# Set FIREWALL_PORTS to the same value used at install time when it was overridden.
set -eu

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNITS_DIR="/etc/systemd/system"

# Mirror install.sh: the firewall port default follows the shared config.
USER_NAME="${SUDO_USER:-$(id -un)}"
USER_HOME="$(getent passwd "$USER_NAME" | cut -d: -f6)"
COMMON_CONFIG="${COMMON_CONFIG:-$USER_HOME/Documents/alisu_config/config.yaml}"

if [[ "$(id -u)" -ne 0 ]]; then
    echo "usage: sudo $0" >&2
    exit 1
fi

REMOVED=()
for unit in "$SCRIPT_DIR"/*.service; do
    name="$(basename "$unit")"
    systemctl disable --now "$name" >/dev/null 2>&1 || true
    if [[ -e "$UNITS_DIR/$name" ]]; then
        rm -f "$UNITS_DIR/$name"
        echo "removed: $UNITS_DIR/$name"
    else
        echo "absent:  $UNITS_DIR/$name"
    fi
    REMOVED+=("$name")
done

systemctl daemon-reload
systemctl reset-failed "${REMOVED[@]}" >/dev/null 2>&1 || true

# Remove the firewall rule added by install.sh (same detection, same port:
# llm_gateway.port from the shared config — the Pi listen port).
if [[ -z "${FIREWALL_PORTS:-}" && -r "$COMMON_CONFIG" ]]; then
    listen_port="$(awk '/^llm_gateway:/{f=1;next} f&&/^[^[:space:]#]/{f=0} f&&$1=="port:"{print $2;exit}' "$COMMON_CONFIG")"
    listen_port="${listen_port%\"}"; listen_port="${listen_port#\"}"
    if [[ -n "$listen_port" ]]; then
        FIREWALL_PORTS="$listen_port"
    fi
fi
FIREWALL_PORTS="${FIREWALL_PORTS:-58000}"
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -qiE '\b(active|actif)\b'; then
    # ufw 0.36.x mis-parses --force before rule commands and delete may
    # prompt for confirmation, so feed 'y' instead of using the flag.
    for port in $FIREWALL_PORTS; do
        if fw_out=$(printf 'y\n' | ufw delete allow "$port/tcp" 2>&1); then
            echo "firewall:  ufw deleted $port/tcp"
        else
            echo "note:      ufw did not delete $port/tcp: $fw_out"
        fi
    done
elif command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then
    CHANGED=0
    for port in $FIREWALL_PORTS; do
        if firewall-cmd --permanent --query-port="$port/tcp" >/dev/null 2>&1; then
            if fw_out=$(firewall-cmd --permanent --remove-port="$port/tcp" 2>&1); then
                echo "firewall:  firewalld removed $port/tcp"
                CHANGED=1
            else
                echo "note:      firewalld did not remove $port/tcp: $fw_out"
            fi
        fi
    done
    if [[ "$CHANGED" -eq 1 ]]; then
        if ! fw_out=$(firewall-cmd --reload 2>&1); then
            echo "warning:   firewalld reload failed: $fw_out" >&2
        fi
    fi
else
    echo "firewall:  no active ufw/firewalld detected, skipping"
fi

echo "done — service + firewall rule removed, project tree untouched"