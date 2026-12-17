#!/usr/bin/env bash
# systemd system-sleep hook — keep Wake-on-LAN armed across suspend cycles.
#
# The machine is suspended after inactivity and must stay reachable by a WOL
# magic packet, but some NIC/driver combinations drop the WoL setting during a
# suspend cycle. systemd calls this script around every suspend/resume; it
# re-applies the setting before suspend (pre) and after resume (post).
#
# Installed by linux/install.sh to /etc/systemd/system-sleep/lazy-llm-proxy-wol.sh
# with the real NIC name rendered into IFACE below.
set -u

IFACE="eth0"

if command -v ethtool >/dev/null 2>&1; then
    ETHTOOL=ethtool
elif [[ -x /usr/sbin/ethtool ]]; then
    ETHTOOL=/usr/sbin/ethtool
else
    exit 0
fi

case "${1:-}" in
    pre|post)
        "$ETHTOOL" -s "$IFACE" wol g >/dev/null 2>&1 || true
        ;;
esac