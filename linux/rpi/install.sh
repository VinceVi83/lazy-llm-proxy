#!/usr/bin/env bash
# Installs the systemd unit of linux/rpi/ (rpi-proxy.service) into
# /etc/systemd/system and enables it. Run on the Raspberry Pi from the
# deployment copy (e.g. /home/pi/lazy-llm-proxy): sudo linux/rpi/install.sh
#
# Raspberry Pi side ONLY — deliberately separate from linux/install.sh (AI PC
# side); never mix the two: rpi-proxy.py SENDS the WOL magic packets (outbound
# UDP broadcast to 255.255.255.255:9) and forwards requests to the AI PC, it
# never receives them. So there is no WoL reception here: no ethtool, no
# wol.service, no system-sleep hook, no wol-detect. The AI PC script globs
# linux/*.service only and never picks up linux/rpi/*.service (no recursion).
#
# The #PLACEHOLDER# tokens are filled in rendered unit copies only — staged in
# a temporary directory under /tmp, then installed into /etc/systemd/system;
# the repo files keep theirs and are never modified.
#
# Overrides (environment variables):
#   PYTHON_PATH  python running rpi-proxy.py (default: python_path from the
#                shared config below, then .venv/bin/python when present in
#                the project, else python3)
#   COMMON_CONFIG  shared config file read for python_path and llm_gateway.*,
#                and stamped with llm_gateway.mode: rpi (Pi side —
#                linux/install.sh stamps pc on the AI PC)
#                (default: ~/Documents/alisu_config/config.yaml — same file
#                ConfManager loads as cfg.common in common/conf_manager.py)
#   FIREWALL_PORTS  TCP port opened in an active ufw/firewalld (default:
#                   llm_gateway.port from the shared config — the port
#                   rpi-proxy.py listens on — else 58000). The WOL broadcast
#                   is outbound UDP/9: ufw/firewalld allow outbound by
#                   default, no rule needed.
set -eu

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Repo root: this script lives in linux/rpi/, one level below linux/.
PROJECT_DIR="$(dirname "$(dirname "$SCRIPT_DIR")")"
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

echo "project: $PROJECT_DIR"
echo "user:    $USER_NAME"
echo "python:  $PYTHON_PATH  ($PYTHON_SOURCE)"

# Sanity checks — warnings only, they never abort the install.
if ! "$PYTHON_PATH" -c 'import fastapi, uvicorn, httpx, websockets, yaml, requests, fastmcp' >/dev/null 2>&1; then
    echo "warning:   $PYTHON_PATH cannot import the rpi-proxy dependencies;" >&2
    echo "           the service will crash-loop — set PYTHON_PATH to a venv" >&2
    echo "           python with requirements.txt installed, then re-run." >&2
fi

# rpi-proxy.py forwards to and wakes the AI PC using the shared llm_gateway
# identity (server_ip / server_port / server_mac, see INSTALL.md §8); warn
# when a key is missing so the runtime crash is explained at install time.
if [[ -r "$COMMON_CONFIG" ]]; then
    for key in server_ip server_port server_mac; do
        val="$(awk -v k="$key" '/^llm_gateway:/{f=1;next} f&&/^[^[:space:]#]/{f=0} f&&$1==k":"{print $2;exit}' "$COMMON_CONFIG")"
        val="${val%%#*}"
        val="$(printf '%s' "$val" | sed 's/[[:space:]]*$//')"
        val="${val%\"}"; val="${val#\"}"
        val="${val%\'}"; val="${val#\'}"
        if [[ -z "$val" || "$val" == "null" ]]; then
            echo "warning:   llm_gateway.$key missing in $COMMON_CONFIG — rpi-proxy.py needs it (AI PC identity, INSTALL.md §8)." >&2
        fi
    done
else
    echo "warning:   $COMMON_CONFIG not readable — run 'python rpi-proxy.py' once to create it, then set the AI PC identity (INSTALL.md §8)." >&2
fi

# Stamp the deployment mode so the machine role is explicit in the shared
# config (llm_gateway.mode). Surgical line edit — only that key is touched,
# the file keeps its ownership, and this never aborts the install. The key is
# deliberately absent from the config templates: conf_manager merges template
# keys into every runtime config, which would force one role on every machine.
DEPLOY_MODE="rpi"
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

# Rendered unit copies are staged in a temporary directory under /tmp first —
# the real values never touch the repo, and /etc is only written once every
# copy exists.
STAGE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/lazy-llm-proxy-rpi-units.XXXXXX")"
trap 'rm -rf "$STAGE_DIR"' EXIT
RENDERED=()
for unit in "$SCRIPT_DIR"/*.service; do
    name="$(basename "$unit")"
    sed -e "s|#USER#|$USER_NAME|g" \
        -e "s|#PYTHON_PATH#|$PYTHON_PATH|g" \
        -e "s|#PROJECT_PATH#|$PROJECT_DIR|g" \
        "$unit" > "$STAGE_DIR/$name"
    install -m 0644 "$STAGE_DIR/$name" "$UNITS_DIR/$name"
    echo "installed: $UNITS_DIR/$name"
    RENDERED+=("$name")
done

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

# Open the Pi listen port in the firewall when one is active. rpi-proxy.py
# listens on 0.0.0.0:llm_gateway.port, so the rule accepts connections from
# any interface. The WOL magic packet is an outbound UDP/9 broadcast — no
# inbound rule needed. FIREWALL_PORTS wins.
if [[ -z "${FIREWALL_PORTS:-}" && -r "$COMMON_CONFIG" ]]; then
    listen_port="$(awk '/^llm_gateway:/{f=1;next} f&&/^[^[:space:]#]/{f=0} f&&$1=="port:"{print $2;exit}' "$COMMON_CONFIG")"
    listen_port="${listen_port%\"}"; listen_port="${listen_port#\"}"
    if [[ -n "$listen_port" ]]; then
        FIREWALL_PORTS="$listen_port"
    fi
fi
FIREWALL_PORTS="${FIREWALL_PORTS:-58000}"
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

echo "done — check with: systemctl status rpi-proxy.service or journalctl -u rpi-proxy.service"