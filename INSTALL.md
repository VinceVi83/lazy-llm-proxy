# Installation

The commands below assume Debian/Ubuntu, an administrator account, and the exact project paths delivered.

## Server PC side installation

### 2. Copy scripts and units

```bash
sudo install -d -m 0755 /opt/wol-system
sudo install -m 0755 pc-server/wakeup-server.py /opt/wol-system/
sudo install -m 0755 pc-server/wol-detect.sh /opt/wol-system/
sudo install -m 0755 pc-server/auto-suspend.py /opt/wol-system/
sudo install -m 0755 pc-server/llm_gateway.py /opt/wol-system/
sudo install -m 0644 pc-server/wol.service /etc/systemd/system/
sudo install -m 0644 pc-server/wakeup-server.service /etc/systemd/system/
sudo install -m 0644 pc-server/wol-detect.service /etc/systemd/system/
sudo systemctl daemon-reload
```

Adjust `eth0` in `/etc/systemd/system/wol.service` if necessary. Check the interface with `ip a` and the MAC address with `ip link show eth0` (or `ifconfig`). The detection service uses exactly `/opt/wol-system/auto-suspend.py`.

### 3. Enable and start

```bash
sudo systemctl enable --now wol.service
sudo systemctl enable --now wakeup-server.service
sudo systemctl enable wol-detect.service
sudo systemctl start wol-detect.service
```

`wol-detect.service` is oneshot and replays on each startup thanks to its activation. The gateway can be launched manually:

```bash
sudo /usr/bin/python3 /opt/wol-system/llm_gateway.py
```

Optionally, create `/etc/systemd/system/llm-gateway.service` with `After=network.target`, `Restart=always`, `ExecStart=/usr/bin/python3 /opt/wol-system/llm_gateway.py`, then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now llm-gateway.service
```

### 4. PC side verification

```bash
sudo ethtool eth0 | grep -i 'Wake-on'
nc -vz 127.0.0.1 9999                 # or: ncat -vz 127.0.0.1 9999
printf '{"prompt":"test"}' | curl -sS -X POST http://127.0.0.1:48000/generate -H 'Content-Type: application/json' -d @-
sudo journalctl -u wakeup-server.service -u wol-detect.service -f
```

For a local simulation of the marker: `sudo touch /tmp/wol`, then observe `journalctl -u wol-detect.service`. The monitor launched by this test will effectively suspend the machine after 10 minutes without POST; use a test environment.

## Raspberry Pi client side installation

### 1. Prerequisites

```bash
sudo apt update
sudo apt install -y python3 openssh-client
```

No `wakeonlan` library is required: `llm_gateway_checker.py` builds the magic UDP broadcast packet itself. (The external `wakeonlan` lib could be used instead, but this project does not depend on it.) SSH keys must already be installed and authorized on the PC.

### 2. Copy and configure

```bash
sudo install -d -m 0755 /opt/wol-client
sudo install -m 0755 rpi-client/llm_gateway_checker.py /opt/wol-client/
sudo install -m 0755 rpi-client/test_wol_flow.py /opt/wol-client/
```

At the top of `llm_gateway_checker.py`, adjust `PC_IP`, `PC_MAC`, `SSH_USER` and `SSH_PORT`; or pass `--ip`, `--mac`, `--ssh-user`, `--ssh-port`. The MAC is retrieved on the PC side with `ip link`; `PC_IP` must be the reachable address of the PC.

### 3. Tests

```bash
cd /opt/wol-client
python3 llm_gateway_checker.py --ip 192.168.1.100 --mac AA:BB:CC:DD:EE:FF --ssh-user user 'test prompt'
python3 test_wol_flow.py --ip 192.168.1.100 --mac AA:BB:CC:DD:EE:FF --prompt 'manual test'
```

The checker skips WOL and SSH if `9999` responds on the first try. Otherwise it sends the packet, waits a maximum of 60 seconds (polling every 2 seconds), executes `touch /tmp/wol` via SSH, then calls `POST http://PC_IP:48000/generate`.

## Troubleshooting

- WOL not working: enable WOL in BIOS/UEFI, check correct suspended state, interface and `sudo ethtool eth0` / `sudo ethtool -s eth0 wol g`.
- Check network, UDP broadcast (port 9), VLAN and Wi-Fi filtering; test from the same network segment.
- Port 9999 closed: `sudo systemctl status wakeup-server.service`, `journalctl -u wakeup-server.service`, firewall and port conflict.
- SSH fails: test `ssh -p 22 user@PC_IP`, check the key and `touch /tmp/wol` manually.
- API fails: start `llm_gateway.py`, check port 48000 and `curl` locally.
- Suspension not triggered: inspect `journalctl -u wol-detect.service`; `/tmp/wol` must appear within 18 seconds after availability and `/tmp/activity.lock` must not be updated for more than 10 minutes.
- To prevent suspension during diagnosis, stop the monitor launched: `sudo pkill -f /opt/wol-system/auto-suspend.py`.
