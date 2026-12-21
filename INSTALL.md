# Installation

Debian/Ubuntu assumed; see `README.md` for the full documentation.

## 1. Prerequisites

- Python 3.10+.
- The git submodule `common/`:

```bash
git clone --recurse-submodules <repo-url>   # or, after a plain clone:
git submodule update --init
```

## 2. Environment and dependencies

```bash
cd lazy-llm-proxy
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

`fastmcp` (in requirements.txt) is required by `common/conf_manager.py`. The OpenAI SDK is optional: `pip install openai`.

## 3. Configuration

### Router (`router.yaml`)

Git-ignored; create it per deployment with the client API keys, trusted IPs and logged request fields (`log_fields` / `hide_fields`; example in `README.md`, *Client authentication and filtering*). Per-client filter files live in `filters/`, generated from a template at startup if missing; request logs need no key — fixed location `~/Documents/<project>/`: identified clients log to `requests/<machine>.log` (`<machine>` = the `clients` entry matching the request's `api_key`), trusted-IP bypass to `requests.log` next to it.

### Engines

Edit the dict inside `load_engines()` in `llm_proxy.py` (`enabled`, `url`, `api_key`, `workers`, optional `default_model`). The proxy discovers the models of every enabled engine at startup and re-discovers them on demand: any call missing an element (empty model list, unrouted model) triggers exactly one refresh plus one retry — failures are logged, no background retry — so an engine that starts after the proxy is picked up without a restart.

### Shared configuration (`common/`)

On first run the configuration manager creates the runtime YAML under `~/Documents/` from `config_example.yaml` and `common/config_example.yaml`, then merges keys missing from the templates at each start (existing values kept). **Only cross-script shared variables live in the YAML:**

| YAML key | Used by |
|---|---|
| `python_path` (shared config) | `linux/install.sh` (fills `#PYTHON_PATH#` in the rendered units) |
| `whisper.mode`, `whisper.language`, `whisper.gpu_index` | `whisper_proxy.py`, `rpi-proxy.py` (`gpu_index` selects the CUDA device in GPU mode) |
| `llm_gateway.port`, `llm_gateway.stt_port` | listen ports of `llm_proxy.py` (LLM) and `whisper_proxy.py` (STT) |
| `llm_gateway.server_ip`, `server_port`, `server_mac`, `wakeup_port` | WOL + forwarding targets for `rpi-proxy.py` and `common/llm_client.py`; `server_ip` also selects the Wake-on-LAN NIC in `linux/install.sh` |
| `llm_gateway.activity_port` | port of the activity API (`activity.py --serve`, installed as `activity.service`, default 58002): target of `Utils.shutdown_pc()` (`/wol-ack` → suspend on inactivity) and of the `rpi-proxy.py` post-wake ack |
| `llm_gateway.mode` | deployment role of this machine: `pc` (AI PC side) or `rpi` (Pi side) — single source of truth for mode detection, stamped by the respective install script (`linux/install.sh` / `linux/rpi/install.sh`) and read by `rpi-proxy.py` and the test suite (absent = unset, treated as normal/pc mode). Not in the templates on purpose — conf_manager would merge it into every machine's config. |

The gateways read everything from the YAML (ports, whisper mode/language/gpu index); no service reads environment variables.

`linux/install.sh` is the single deployment entry point: it reads the values it needs from the shared config, renders every `linux/*.service` into a temporary directory under `/tmp`, and installs the filled copies into `/etc/systemd/system/`. Repo files keep their `#PROJECT_PATH#`, `#LOG_PATH#`, `#PYTHON_PATH#` and `#USER#` tokens and are never modified in place.

## 4. Run

```bash
python whisper_proxy.py  # Whisper proxy (port: llm_gateway.stt_port)
python llm_proxy.py      # LLM proxy (port: llm_gateway.port)
```

## 5. systemd deployment (optional)

| Unit | Purpose |
|---|---|
| `wol.service` | enables Wake-on-LAN reception (`ethtool -s eth0 wol g`) |
| `wol-detect.service` | oneshot at startup: launches the `activity.py` monitor when `/tmp/wol` exists |
| `llm-proxy.service` | runs the LLM proxy (:58000) with `Restart=always` |
| `whisper-proxy.service` | runs the Whisper proxy (:58001) with `Restart=always` |
| `activity.service` | runs the activity API (:58002, `/wol-ack` + inactivity monitor control) with `Restart=always` |

```bash
sudo install -d -m 0755 /opt/lazy-llm-proxy
sudo cp -r . /opt/lazy-llm-proxy/
cd /opt/lazy-llm-proxy
sudo linux/install.sh    # fill placeholders, install units, enable + start
```

`install.sh` renders every `linux/*.service` (staged in a temporary directory under `/tmp`) into `/etc/systemd/system/` (the `#PLACEHOLDER#` tokens are filled in the copies only; the repo files keep theirs and are never modified — the rendered `wol-detect.service` passes the real paths to `linux/wol-detect.sh` through `Environment=`). Overrides (environment variables): `PYTHON_PATH` (default: `python_path` from the shared config `~/Documents/alisu_config/config.yaml`, then `.venv/bin/python` when present, else `python3`; the config file itself can be redirected with `COMMON_CONFIG`), `LOG_PATH`, `IFACE` (NIC for Wake-on-LAN, default: the NIC carrying `llm_gateway.server_ip` from the shared config, then the NIC of the default route, else `eth0`), `FIREWALL_PORTS` (TCP ports opened in an active ufw/firewalld for the 0.0.0.0 listeners, default: `llm_gateway.port`/`llm_gateway.stt_port` from the shared config plus `58002`; skipped when no firewall is active). `install.sh` warns — without failing — when the resolved `PYTHON_PATH` cannot import the service dependencies or when `IFACE` does not exist. To remove everything: `sudo linux/uninstall.sh` (units and firewall rules are removed, the project tree is left untouched). Any additional `linux/*.service` file is picked up the same way. Alongside the units, `install.sh` activates Wake-on-LAN on the OS: it runs `ethtool -s <iface> wol g` immediately and verifies the NIC reports `Wake-on: g` (warning — with a BIOS/UEFI hint — when ethtool is missing or the setting does not take), and it installs a system-sleep hook at `/etc/systemd/system-sleep/lazy-llm-proxy-wol.sh` (rendered from `linux/wol-sleep.sh`) that re-arms WoL before suspend and after resume so magic-packet wake survives suspend cycles.

## 6. Verification

```bash
curl http://127.0.0.1:58001/health        # {"status":"ok"}
curl http://127.0.0.1:58000/v1/engines    # active engines
curl -X POST http://127.0.0.1:58002/wol-ack  # {"status":"ok"} — re-arms the inactivity monitor (disarm: POST /monitor-inactivity/stop)
python common/tests/test_all.py           # full suite (both services running)
sudo ethtool eth0 | grep -i 'Wake-on'     # expect: Wake-on: g
```

## 7. Client side

Use `common/llm_client.py` (`LLMGatewayClient`): it wakes the machine via WOL when needed, then calls the gateways. See the *Wake-on-LAN client* example in `README.md`.

## 8. Raspberry Pi proxy (optional)

`rpi-proxy.py` forwards requests to the AI PC and wakes it via WOL. The Pi deployment is deliberately separate from the AI PC one: the Pi **sends** the magic packets (outbound UDP broadcast to `255.255.255.255:9`) and never receives them, so `linux/rpi/` carries its own `install.sh`/`uninstall.sh` and its own `rpi-proxy.service` — no WoL reception, no sleep hook, and `linux/install.sh` (which globs `linux/*.service` only, no recursion) never picks the Pi unit up; the reverse holds too.

On the Pi port, `GET /v1/models` returns the AI PC gateway model list merged with the whisper entries (fetched from `llm_gateway.stt_port`; the LLM-only list when STT is unreachable). `/v1/audio/*` and the `/v1/realtime` WebSocket are routed to the STT port, everything else to the LLM gateway (`llm_gateway.server_port`). Client auth headers (`Authorization`, `x-api-key`, `api-key`, `openai-beta`) are relayed unchanged on HTTP and WebSocket, so the AI PC identifies the real client even from the Pi's trusted IP. While the AI PC is still booting, audio HTTP calls get `503` + `Retry-After: 60` with a `pc_waking_up` error, and `/v1/realtime` accepts the handshake, sends the same `pc_waking_up` error event, then closes with code 1013 (a bare HTTP 403 there would be read by devices as `AUTH_INVALID`). `linux/rpi/install.sh` stamps `llm_gateway.mode: rpi` in the shared config (and `linux/install.sh` stamps `pc` on the AI PC side), so the machine role is explicit in the YAML; `rpi-proxy.py` and the test suite read it.

1. Copy the repository to the Pi (submodule included) and `pip install -r requirements.txt`.
2. First run creates the runtime YAML under `~/Documents/` on the Pi (its own config, independent from the AI PC).
3. Set the AI PC identity in the shared `llm_gateway` section: `server_ip`, `server_port`, `server_mac`. The Pi listens on `llm_gateway.port` and broadcasts WOL on UDP port 9.
4. Run it: `python rpi-proxy.py` — or as a systemd service from the repo copy on the Pi:

```bash
sudo linux/rpi/install.sh    # renders rpi-proxy.service, enables + starts it, opens the listen port
sudo linux/rpi/uninstall.sh  # stops + disables + removes the unit and the firewall rule
```

`linux/rpi/install.sh` mirrors the AI PC script's conventions: `PYTHON_PATH` override > `python_path` from the shared config > project `.venv` > `python3`; `COMMON_CONFIG` redirect; units staged in `/tmp` then installed (repo files never modified); warn-don't-fail checks for the rpi-proxy dependencies (`fastapi`, `uvicorn`, `httpx`, `websockets`, `yaml`, `requests`, `fastmcp`) and for the `llm_gateway.server_ip`/`server_port`/`server_mac` identity keys. `FIREWALL_PORTS` overrides the TCP port opened in an active ufw/firewalld (default: `llm_gateway.port` from the shared config, else `58000`) — the WOL broadcast is outbound and needs no rule under the default outbound-allow policies.

## Troubleshooting

- WOL not working: enable it in BIOS/UEFI, check `ethtool -s eth0 wol g`, UDP broadcast (port 9) and Wi-Fi filtering.
- 401/403 from the LLM proxy: see `router.yaml`, `filters/<client>_filter.py` and the request logs in `~/Documents/<project>/` (`requests/<client>.log` for identified clients, `requests.log` for bypass).
- Suspension not triggered: the monitor needs `/tmp/activity.lock` untouched for 120 s; `sudo pkill -f activity.py` to prevent suspension during diagnosis.