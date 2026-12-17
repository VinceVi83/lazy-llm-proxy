#!/usr/bin/env bash
# Installs the systemd units of linux/ into /etc/systemd/system and enables them.
# Run from the deployment copy (e.g. /opt/lazy-llm-proxy): sudo linux/install.sh
#
# AI PC side only — the Raspberry Pi deployment (rpi-proxy) lives in linux/rpi/
# with its own install/uninstall scripts and unit; the two are never mixed (the
# linux/*.service glob below does not recurse into linux/rpi/).
#
# The #PLACEHOLDER# tokens are filled in rendered unit copies only — staged in
# a temporary directory under /tmp, then installed into /etc/systemd/system;
# the repo files keep theirs and are never modified. The rendered
# wol-detect.service passes the real values to linux/wol-detect.sh through
# Environment=. linux/wol-sleep.sh is rendered the same way (eth0 -> $IFACE)
# and installed as a system-sleep hook that re-arms Wake-on-LAN across
# suspend/resume cycles; install.sh also applies `ethtool -s $IFACE wol g`
# immediately and verifies the NIC reports `Wake-on: g`.
# linux/restart.sh is installed as /usr/local/bin/lazy-llm-proxy-restart: a
# single command that restarts every project unit present on the machine.
#
# Overrides (environment variables):
#   PYTHON_PATH  python running the services (default: python_path from the
#                shared config below, then .venv/bin/python when present in
#                the project, else python3)
#   COMMON_CONFIG  shared config file read for python_path, server_ip and the
#                firewall ports, and stamped with llm_gateway.mode: pc (AI PC
#                side — linux/rpi/install.sh stamps rpi on the Pi)
#                (default: ~/Documents/alisu_config/config.yaml — same file
#                ConfManager loads as cfg.common in common/conf_manager.py)
#   LOG_PATH     log file used by wol-detect.sh (default: ~/Documents/<project>/debug.log)
#   IFACE        NIC for Wake-on-LAN (default: the NIC carrying
#                llm_gateway.server_ip from the shared config, then the NIC
#                of the default route, else eth0)
#   FIREWALL_PORTS  TCP ports opened in an active ufw/firewalld (default:
#                   llm_gateway.port / stt_port from the shared config,
#                   plus llm_gateway.activity_port — the activity API,
#                   default 58002)
set -eu

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
UNITS_DIR="/etc/systemd/system"

if [[ "$(id -u)" -ne 0 ]]; then
    echo "usage: sudo $0" >&2
    exit 1
fi

USER_NAME="${SUDO_USER:-$(id -un)}"
USER_HOME="$(getent passwd "$USER_NAME" | cut -d: -f6)"
if [[ -z "$USER_HOME" ]]; then
    echo "cannot resolve the home directory of $USER_NAME" >&2
    exit 1
fi
PROJECT_NAME="$(basename "$PROJECT_DIR")"
LOG_DIR="$USER_HOME/Documents/$PROJECT_NAME"

# Resolution order: PYTHON_PATH override > python_path from the shared common
# config (top-level key, the one ConfManager exposes as cfg.common.python_path)
# > project .venv > python3 on PATH.
COMMON_CONFIG="${COMMON_CONFIG:-$USER_HOME/Documents/alisu_config/config.yaml}"
PYTHON_SOURCE="PYTHON_PATH override"
if [[ -z "${PYTHON_PATH:-}" ]]; then
    if [[ -r "$COMMON_CONFIG" ]]; then
        cfg_py="$(sed -n 's/^python_path:[[:space:]]*//p' "$COMMON_CONFIG" | head -n1)"
        cfg_py="${cfg_py%%#*}"
        cfg_py="$(printf '%s' "$cfg_py" | sed 's/[[:space:]]*$//')"
        cfg_py="${cfg_py%\"}"; cfg_py="${cfg_py#\"}"
        cfg_py="${cfg_py%\'}"; cfg_py="${cfg_py#\'}"
        if [[ -n "$cfg_py" && -x "$cfg_py" ]]; then
            PYTHON_PATH="$cfg_py"
            PYTHON_SOURCE="$COMMON_CONFIG"
        elif [[ -n "$cfg_py" ]]; then
            echo "warning:   python_path in $COMMON_CONFIG is not executable: $cfg_py" >&2
        fi
    fi
fi
if [[ -z "${PYTHON_PATH:-}" ]]; then
    if [[ -x "$PROJECT_DIR/.venv/bin/python" ]]; then
        PYTHON_PATH="$PROJECT_DIR/.venv/bin/python"
        PYTHON_SOURCE="$PROJECT_DIR/.venv"
    elif command -v python3 >/dev/null; then
        PYTHON_PATH="$(command -v python3)"
        PYTHON_SOURCE="PATH"
    else
        echo "python3 not found; set PYTHON_PATH=/path/to/python" >&2
        exit 1
    fi
fi
LOG_PATH="${LOG_PATH:-$LOG_DIR/debug.log}"

# NIC resolution order: IFACE override > the interface carrying
# llm_gateway.server_ip from the shared config (that IP identifies this
# machine on the LAN) > the NIC of the default route > eth0. wol.service and
# the sleep hook configure Wake-on-LAN reception on it.
IFACE_SOURCE="IFACE override"
if [[ -z "${IFACE:-}" ]]; then
    if [[ -r "$COMMON_CONFIG" ]]; then
        server_ip="$(awk '/^llm_gateway:/{f=1;next} f&&/^[^[:space:]#]/{f=0} f&&$1=="server_ip:"{print $2;exit}' "$COMMON_CONFIG")"
        server_ip="${server_ip%%#*}"
        server_ip="$(printf '%s' "$server_ip" | sed 's/[[:space:]]*$//')"
        server_ip="${server_ip%\"}"; server_ip="${server_ip#\"}"
        server_ip="${server_ip%\'}"; server_ip="${server_ip#\'}"
        if [[ -n "$server_ip" ]]; then
            IFACE="$(ip -o -4 addr show 2>/dev/null | awk -v ip="$server_ip" '{split($4, a, "/"); if (a[1] == ip) {print $2; exit}}')"
            if [[ -n "$IFACE" ]]; then
                IFACE_SOURCE="$COMMON_CONFIG (server_ip)"
            fi
        fi
    fi
fi
if [[ -z "${IFACE:-}" ]]; then
    IFACE="$(ip -4 route show default 2>/dev/null | sed -n 's/.* dev \([^ ]*\).*/\1/p' | head -n1)"
    IFACE_SOURCE="default route"
fi
if [[ -z "${IFACE:-}" ]]; then
    IFACE="eth0"
    IFACE_SOURCE="fallback"
fi

echo "project: $PROJECT_DIR"
echo "user:    $USER_NAME"
echo "python:  $PYTHON_PATH  ($PYTHON_SOURCE)"
echo "log:     $LOG_PATH"
echo "iface:   $IFACE  ($IFACE_SOURCE)"

# Sanity checks — warnings only, they never abort the install.
if ! "$PYTHON_PATH" -c 'import fastapi, uvicorn, httpx, yaml' >/dev/null 2>&1; then
    echo "warning:   $PYTHON_PATH cannot import fastapi/uvicorn/httpx/yaml;" >&2
    echo "           the proxy services will crash-loop — set PYTHON_PATH to a" >&2
    echo "           venv python with requirements.txt installed, then re-run." >&2
fi
if ! ip link show "$IFACE" >/dev/null 2>&1; then
    echo "warning:   interface '$IFACE' not found — wol.service will fail;" >&2
    echo "           set IFACE=<nic> to the LAN interface, then re-run." >&2
fi
if ! command -v ethtool >/dev/null 2>&1; then
    echo "warning:   ethtool not found — Wake-on-LAN cannot be enabled on $IFACE;" >&2
    echo "           install it (e.g. sudo apt install ethtool), then re-run." >&2
fi

# Stamp the deployment mode so the machine role is explicit in the shared
# config (llm_gateway.mode). Surgical line edit — only that key is touched,
# the file keeps its ownership, and this never aborts the install. The key is
# deliberately absent from the config templates: conf_manager merges template
# keys into every runtime config, which would force one role on every machine.
DEPLOY_MODE="pc"
if [[ -r "$COMMON_CONFIG" ]]; then
    if ! grep -q '^llm_gateway:' "$COMMON_CONFIG"; then
        echo "warning:   no llm_gateway section in $COMMON_CONFIG — llm_gateway.mode=$DEPLOY_MODE not stamped." >&2
    else
        MODE_TMP="${COMMON_CONFIG}.mode.tmp"
        STAMPED=0
        if awk '/^llm_gateway:/{f=1;next} f&&/^[^[:space:]#]/{f=0} f&&$1=="mode:"{found=1} END{exit !found}' "$COMMON_CONFIG"; then
            if awk -v mode="$DEPLOY_MODE" '
                /^llm_gateway:/ {f=1; print; next}
                f && /^[^[:space:]#]/ {f=0}
                f && $1=="mode:" && !done {sub(/^[[:space:]]*mode:.*$/, "  mode: " mode); done=1; print; next}
                {print}
            ' "$COMMON_CONFIG" > "$MODE_TMP"; then
                STAMPED=1
            fi
        elif awk -v mode="$DEPLOY_MODE" '
            /^llm_gateway:/ {print; print "  mode: " mode; next}
            {print}
        ' "$COMMON_CONFIG" > "$MODE_TMP"; then
            STAMPED=1
        fi
        # Writing back can fail on hardened setups (fs.protected_regular
        # denies writing another user's file inside a sticky dir such as
        # /tmp) — degrade to a warning, never abort the install.
        if (( STAMPED )) && [[ -s "$MODE_TMP" ]] && cat "$MODE_TMP" > "$COMMON_CONFIG" 2>/dev/null; then
            echo "mode:     llm_gateway.mode=$DEPLOY_MODE stamped in $COMMON_CONFIG"
        else
            echo "warning:   could not stamp llm_gateway.mode in $COMMON_CONFIG." >&2
        fi
        rm -f "$MODE_TMP" 2>/dev/null || true
    fi
else
    echo "warning:   $COMMON_CONFIG not readable — llm_gateway.mode=$DEPLOY_MODE not stamped." >&2
fi

mkdir -p "$LOG_DIR"
chown "$USER_NAME" "$LOG_DIR"

# Rendered unit copies are staged in a temporary directory under /tmp first —
# the real values never touch the repo, and /etc is only written once every
# copy exists.
STAGE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/lazy-llm-proxy-units.XXXXXX")"
trap 'rm -rf "$STAGE_DIR"' EXIT
RENDERED=()
for unit in "$SCRIPT_DIR"/*.service; do
    name="$(basename "$unit")"
    sed -e "s|#USER#|$USER_NAME|g" \
        -e "s|#PYTHON_PATH#|$PYTHON_PATH|g" \
        -e "s|#PROJECT_PATH#|$PROJECT_DIR|g" \
        -e "s|#LOG_PATH#|$LOG_PATH|g" \
        -e "s|eth0|$IFACE|g" \
        "$unit" > "$STAGE_DIR/$name"
    install -m 0644 "$STAGE_DIR/$name" "$UNITS_DIR/$name"
    echo "installed: $UNITS_DIR/$name"
    RENDERED+=("$name")
done

# Wake-on-LAN sleep hook: re-arm WoL around suspend/resume cycles so the
# machine stays reachable by magic packet (some NICs/drivers drop the setting
# during a suspend cycle). Rendered like the units (eth0 token -> $IFACE) and
# installed as an executable system-sleep script.
if [[ -f "$SCRIPT_DIR/wol-sleep.sh" ]]; then
    HOOK_NAME="lazy-llm-proxy-wol.sh"
    HOOK_DEST="/etc/systemd/system-sleep/$HOOK_NAME"
    mkdir -p /etc/systemd/system-sleep
    sed -e "s|eth0|$IFACE|g" "$SCRIPT_DIR/wol-sleep.sh" > "$STAGE_DIR/$HOOK_NAME"
    install -m 0755 "$STAGE_DIR/$HOOK_NAME" "$HOOK_DEST"
    echo "installed: $HOOK_DEST"
else
    echo "warning:   $SCRIPT_DIR/wol-sleep.sh not found — WoL will not be re-armed after resume." >&2
fi

if [[ ! -x "$SCRIPT_DIR/wol-detect.sh" ]]; then
    echo "warning:   $SCRIPT_DIR/wol-detect.sh is not executable (chmod +x it)" >&2
fi

# Restart helper: one command to restart every installed project unit. No
# placeholder rendering needed — the script detects the units itself via
# systemctl list-unit-files. Installed system-wide so it runs from anywhere.
if [[ -f "$SCRIPT_DIR/restart.sh" ]]; then
    install -m 0755 "$SCRIPT_DIR/restart.sh" /usr/local/bin/lazy-llm-proxy-restart
    echo "installed: /usr/local/bin/lazy-llm-proxy-restart"
else
    echo "warning:   $SCRIPT_DIR/restart.sh not found — one-shot restart helper not installed." >&2
fi

systemctl daemon-reload
for name in "${RENDERED[@]}"; do
    if ! systemctl enable --now "$name" 2>&1; then
        echo "warning:   $name failed to enable/start (journalctl -u $name)" >&2
        continue
    fi
    if [[ "$(systemctl is-failed "$name" 2>/dev/null)" == "failed" ]]; then
        echo "warning:   $name is in failed state (journalctl -u $name -e)" >&2
    else
        echo "enabled:   $name"
    fi
done

# Activate Wake-on-LAN on the OS right now and confirm it took effect: the
# machine must accept magic packets to be woken from suspend. ethtool is
# idempotent, so this is safe alongside wol.service (which re-applies it at
# each boot).
if command -v ethtool >/dev/null 2>&1 && ip link show "$IFACE" >/dev/null 2>&1; then
    if ethtool -s "$IFACE" wol g >/dev/null 2>&1; then
        wol_state="$(ethtool "$IFACE" 2>/dev/null | sed -n 's/^[[:space:]]*Wake-on:[[:space:]]*//p' | head -n1)"
        if [[ "$wol_state" == *g* ]]; then
            echo "wol:       $IFACE Wake-on: $wol_state (magic-packet reception active)"
        else
            echo "warning:   $IFACE reports Wake-on: ${wol_state:-unknown}, expected 'g'." >&2
            echo "           check BIOS/UEFI (Wake-on-LAN / Power-On by PCI-E enabled, ErP disabled)." >&2
        fi
    else
        echo "warning:   ethtool -s $IFACE wol g failed — WoL not active on $IFACE." >&2
    fi
fi

# Open the service ports in the firewall when one is active. The gateways
# listen on 0.0.0.0, so the rules accept connections from any interface.
# The default ports follow the shared config (llm_gateway.port / stt_port)
# plus the activity API port (llm_gateway.activity_port, default 58002);
# FIREWALL_PORTS wins.
if [[ -z "${FIREWALL_PORTS:-}" && -r "$COMMON_CONFIG" ]]; then
    gw_port="$(awk '/^llm_gateway:/{f=1;next} f&&/^[^[:space:]#]/{f=0} f&&$1=="port:"{print $2;exit}' "$COMMON_CONFIG")"
    stt_port="$(awk '/^llm_gateway:/{f=1;next} f&&/^[^[:space:]#]/{f=0} f&&$1=="stt_port:"{print $2;exit}' "$COMMON_CONFIG")"
    act_port="$(awk '/^llm_gateway:/{f=1;next} f&&/^[^[:space:]#]/{f=0} f&&$1=="activity_port:"{print $2;exit}' "$COMMON_CONFIG")"
    # Strip surrounding quotes (YAML scalars may be quoted with " or ').
    dq='"'; sq="'"
    for p in gw_port stt_port act_port; do
        v="${!p}"
        if (( ${#v} >= 2 )); then
            if [[ "$v" == "$dq"*"$dq" ]]; then v="${v:1:${#v}-2}"; fi
            if [[ "$v" == "$sq"*"$sq" ]]; then v="${v:1:${#v}-2}"; fi
        fi
        printf -v "$p" '%s' "$v"
    done
    PORTS=()
    if [[ -n "$gw_port" ]]; then PORTS+=("$gw_port"); fi
    if [[ -n "$stt_port" ]]; then PORTS+=("$stt_port"); fi
    PORTS+=("${act_port:-58002}")
    FIREWALL_PORTS="${PORTS[*]}"
fi
FIREWALL_PORTS="${FIREWALL_PORTS:-58000 58001 58002}"
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -qiE '\b(active|actif)\b'; then
    # no --force here: ufw 0.36.x mis-parses it before rule commands;
    # allow does not prompt, so the flag is not needed.
    for port in $FIREWALL_PORTS; do
        if fw_out=$(ufw allow "$port/tcp" 2>&1); then
            echo "firewall:  ufw allowed $port/tcp"
        else
            echo "warning:   ufw failed to allow $port/tcp: $fw_out" >&2
        fi
    done
elif command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then
    for port in $FIREWALL_PORTS; do
        if fw_out=$(firewall-cmd --permanent --add-port="$port/tcp" 2>&1); then
            echo "firewall:  firewalld allowed $port/tcp"
        else
            echo "warning:   firewalld failed to allow $port/tcp: $fw_out" >&2
        fi
    done
    if ! fw_out=$(firewall-cmd --reload 2>&1); then
        echo "warning:   firewalld reload failed: $fw_out" >&2
    fi
else
    echo "firewall:  no active ufw/firewalld detected, skipping"
fi

echo "done — check with: systemctl status <unit> or journalctl -u <unit>"
echo "      restart everything with: lazy-llm-proxy-restart [--reload]"