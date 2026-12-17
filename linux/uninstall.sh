#!/usr/bin/env bash
# Removes the systemd units installed by install.sh: stop + disable, delete from
# /etc/systemd/system, reload the daemon, and remove the firewall rules install.sh
# added (same ufw/firewalld detection). The project tree is left untouched —
# install.sh never modifies repo files either.
# Usage: sudo linux/uninstall.sh
# Set FIREWALL_PORTS to the same value used at install time when it was overridden.
# AI PC side only — the Raspberry Pi unit is removed by linux/rpi/uninstall.sh.
set -eu

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNITS_DIR="/etc/systemd/system"

# Mirror install.sh: the firewall port defaults follow the shared config.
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

# Legacy unit name from before the whisper_proxy rename.
systemctl disable --now llm-gateway.service >/dev/null 2>&1 || true
if [[ -e "$UNITS_DIR/llm-gateway.service" ]]; then
    rm -f "$UNITS_DIR/llm-gateway.service"
    REMOVED+=("llm-gateway.service")
    echo "removed: $UNITS_DIR/llm-gateway.service (legacy)"
fi
if [[ -d "$UNITS_DIR/llm-gateway.service.d" ]]; then
    rm -rf "$UNITS_DIR/llm-gateway.service.d"
    echo "removed: $UNITS_DIR/llm-gateway.service.d (legacy drop-in)"
fi

# Wake-on-LAN sleep hook installed by install.sh.
HOOK_DEST="/etc/systemd/system-sleep/lazy-llm-proxy-wol.sh"
if [[ -e "$HOOK_DEST" ]]; then
    rm -f "$HOOK_DEST"
    echo "removed: $HOOK_DEST"
fi

# Restart helper installed by install.sh.
RESTART_DEST="/usr/local/bin/lazy-llm-proxy-restart"
if [[ -e "$RESTART_DEST" ]]; then
    rm -f "$RESTART_DEST"
    echo "removed: $RESTART_DEST"
fi

systemctl daemon-reload
systemctl reset-failed "${REMOVED[@]}" >/dev/null 2>&1 || true

# Remove the firewall rules added by install.sh (same detection, same ports:
# llm_gateway.port / stt_port from the shared config plus the activity API
# port, llm_gateway.activity_port, default 58002).
if [[ -z "${FIREWALL_PORTS:-}" && -r "$COMMON_CONFIG" ]]; then
    gw_port="$(awk '/^llm_gateway:/{f=1;next} f&&/^[^[:space:]#]/{f=0} f&&$1=="port:"{print $2;exit}' "$COMMON_CONFIG")"
    stt_port="$(awk '/^llm_gateway:/{f=1;next} f&&/^[^[:space:]#]/{f=0} f&&$1=="stt_port:"{print $2;exit}' "$COMMON_CONFIG")"
    act_port="$(awk '/^llm_gateway:/{f=1;next} f&&/^[^[:space:]#]/{f=0} f&&$1=="activity_port:"{print $2;exit}' "$COMMON_CONFIG")"
    gw_port="${gw_port%\"}"; gw_port="${gw_port#\"}"
    stt_port="${stt_port%\"}"; stt_port="${stt_port#\"}"
    act_port="${act_port%\"}"; act_port="${act_port#\"}"
    PORTS=()
    if [[ -n "$gw_port" ]]; then PORTS+=("$gw_port"); fi
    if [[ -n "$stt_port" ]]; then PORTS+=("$stt_port"); fi
    PORTS+=("${act_port:-58002}")
    FIREWALL_PORTS="${PORTS[*]}"
fi
FIREWALL_PORTS="${FIREWALL_PORTS:-58000 58001 58002}"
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

echo "done — services + firewall rules removed, project tree untouched"