# AI Gateway — LLM Engine Aggregator + Whisper Proxy

A self-hosted FastAPI suite exposing two OpenAI-compatible gateways on the same machine:

- **LLM proxy** (`llm_proxy.py`, port `58000`): aggregates several inference engines (basalt, ollama, …) behind a single OpenAI-compatible API, with `engine/model` prefix routing, per-engine FIFO queues and streaming.
- **Whisper proxy** (`whisper_proxy.py`, port `58001`): OpenAI-compatible speech-to-text (`/v1/audio/transcriptions`) and real-time transcription over WebSocket (`/v1/realtime`), commit-driven by default (client-side endpointing) with optional server VAD.

Designed for a local "device" machine (tested with a Code27 device) woken up by Wake-on-LAN and suspended automatically after inactivity.

## Architecture

```text
OpenAI-compatible client / CODE27
        |
        | HTTP :58000 (LLM proxy)
        v
    llm_proxy.py --> router_filter.py (router.yaml)
        |            ├─ trusted IP, no/unknown key -> bypass -> requests.log
        |            └─ client key (even proxied from a trusted IP)
        |                 -> filters/<client>_filter.py (rewrite / reject 403) + requests/<client>.log
        |
        | GET /v1/models at startup + on missing model --> enabled engines
        |                              ├─ basalt : http://127.0.0.1:34818
        |                              └─ ollama : http://127.0.0.1:11434
        | HTTP, routed calls / FIFO workers
        +------------------------------------------> selected engine

Audio client / LLMGatewayClient
        | HTTP :58001 or WebSocket :58001
        v
    whisper_proxy.py --> openai_audio.py --> WhisperEngine (faster-whisper)

Optional service: activity.py (/wol-ack + inactivity monitor)
        └── /tmp/activity.lock (refreshed by the gateways) --> suspend via systemd after inactivity
```

Listen ports come from the shared config (`llm_gateway.port` for the LLM proxy, `llm_gateway.stt_port` for the Whisper proxy; see `INSTALL.md`); engine URLs are hardcoded defaults — add an entry to the dict in `load_engines()` (`llm_proxy.py`) to enable an engine.

## Project layout

```text
.
├── README.md / INSTALL.md
├── requirements.txt
├── llm_proxy.py          # LLM engine aggregator (port 58000)
├── whisper_proxy.py      # Whisper proxy (port 58001)
├── openai_audio.py       # OpenAI-compatible HTTP/WS audio routes
├── whisper_engine.py     # faster-whisper engine (CPU/GPU)
├── router_filter.py      # client auth, per-client filters, per-client request logs
├── example_filter.py     # public example of a client filter
├── activity.py           # /wol-ack endpoint + inactivity monitor (suspend)
├── rpi-proxy.py          # Raspberry Pi side: WOL wakeup + forward to the AI PC (merged /v1/models, audio to STT port, auth headers relayed)
├── config_example.yaml   # template for the common/ configuration manager
├── router.yaml           # deployment config: trusted IPs, clients, keys (git-ignored)
├── filters/              # per-client filter files, generated at startup (git-ignored)
├── common/               # git submodule: LLM clients + shared config manager
│   ├── conf_manager.py   # YAML config loaded into cfg (~/Documents/<project>/)
│   ├── llm_client.py     # LLMGatewayClient for both gateways + Wake-on-LAN (cfg-driven)
│   ├── CONVENTIONS.md    # coding conventions, shared across projects using the submodule
│   ├── testlib/          # shared progress bar + pytest helpers
│   └── tests/            # test_all.py master runner + client suite
├── linux/                # AI PC side: systemd units, install/uninstall scripts, WOL detection + sleep hook
│   └── rpi/              # Raspberry Pi side (kept separate): rpi-proxy unit + its own install/uninstall
└── tests/                # pytest suites + self-test (see the Testing section below)
```

## Endpoints

### LLM proxy (:58000)

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/v1/models` | Lists all models, prefixed by engine name. |
| `GET` | `/v1/engines` | Lists active engines. |
| `GET` | `/v1/engines/{engine}/models` | Lists one engine's models with its default. |
| `POST` | `/v1/chat/completions` | Routes by `engine/model` prefix. |
| `POST` | `/v1/responses` | Routes by `engine/model` prefix. |
| `POST` | `/v1/engines/{engine}/chat/completions` | Sends to a named engine, bare model name. |
| `POST` | `/v1/engines/{engine}/responses` | Sends to a named engine, bare model name. |

Each engine owns a FIFO queue and a configurable number of workers; a streamed request holds its worker until the stream ends. Errors use the OpenAI format: 400 missing `model`, 401 bad client key, 403 filter rejection, 404 unknown engine/model, 503 engine unavailable, 504 engine timeout. Model lists are re-discovered on demand: a call missing an element (empty `/v1/models` list, unrouted model, engine without models) refreshes the engines once and retries once — failures are logged, there is no background retry — so engines that start after the proxy, or restart, show up without a proxy restart.

### Whisper proxy (:58001)

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Returns `{"status":"ok"}`. |
| `GET` | `/v1/models` | Lists `whisper-1`. |
| `POST` | `/v1/audio/transcriptions` | Transcribes audio; formats: `json`, `text`, `verbose_json`, `srt`, `vtt`. |
| `WS` | `/v1/realtime` | Real-time transcription; mono signed PCM16 at 24 kHz, base64. |

Real-time transcription: by default a phrase is finalized by the client's explicit `input_audio_buffer.commit` (client-side endpointing); the commit is transcribed and answered with the full `input_audio_buffer.committed` → `conversation.item.input_audio_transcription.delta` → `...completed` sequence. `session.turn_detection` accepts a server-VAD object (or `true`) to enable RMS-based auto-finalization (~0.3 s of speech, RMS ≥ 30, followed by ~0.7 s of silence); `turn_detection: null` keeps the commit-driven default. An empty buffer commit returns an error. The `model` field is ignored and bearer tokens are not checked on this proxy.

## Install and run

Python 3.10+. From the project root: `python -m venv .venv`, `source .venv/bin/activate`, `pip install -r requirements.txt`, then run `python whisper_proxy.py` (Whisper proxy, :58001) and `python llm_proxy.py` (LLM proxy, :58000). Both read their port from the shared config (`llm_gateway.stt_port` / `llm_gateway.port`); whisper mode, language and GPU index come from `whisper.mode` / `whisper.language` / `whisper.gpu_index` (multi-GPU: a **CUDA** device index — it can differ from the `nvidia-smi` index; verify with a test transcription and `nvidia-smi`). `INSTALL.md` covers the systemd deployment, WOL and the Raspberry Pi proxy.

## Engines

Edit the dict inside `load_engines()` in `llm_proxy.py` (add or remove entries freely):

```python
engines_config = {
    "basalt": {"enabled": True, "url": "http://127.0.0.1:34818", "api_key": "CHANGE_ME_BASALT_KEY", "workers": 1},
    "ollama": {"enabled": True, "url": "http://127.0.0.1:11434", "api_key": "", "workers": 1},
}
```

`enabled` on/off · `url` OpenAI-compatible address · `api_key` bearer token for upstream calls (empty = none) · `workers` concurrent requests per engine · `default_model` optional default for the `/v1/engines/{engine}/...` routes.

## Client authentication and filtering (`router.yaml`)

Loaded at startup; a malformed YAML or an invalid filter refuses the startup.

```yaml
trusted_ips:                 # bypass unless the request carries a known client key
  - 192.168.0.0/24
  - 127.0.0.1/32
clients:
  code27:                    # machine name = log file name (requests/code27.log)
    api_key: "sk-code27-CHANGE_ME"
    log_fields:              # fields shown in ~/Documents/<project>/requests/code27.log (others listed as hidden)
      - model
      - messages
```

- JSON calls carry `Authorization: Bearer <api_key>`; missing/invalid → 401. Trusted IPs bypass the key and the filter — unless the request carries a **known client key**, in which case that client is identified (filter + logging apply), even when proxied (e.g. rpi-proxy forwards the device's key from a trusted IP).
- `filters_dir` defaults to `filters/` next to the code; override it in `router.yaml` per deployment.
- One `<client>_filter.py` per client; a missing file gets a generic template at startup (see `example_filter.py`).
- A filter exposes `handle(endpoint: str, body: dict) -> dict`: return the body (possibly modified) or raise `RejectRequest("reason")` → 403. Loaded once at startup; restart after editing.
- **Per-client request logs** (fixed location, no YAML key): every identified request is written to `~/Documents/<project>/requests/<machine>.log`, where `<machine>` is the `clients` entry whose `api_key` matches the request: a header line (date, client, IP, endpoint, `modified`, `REJECTED`) followed by the request rendered readably — `messages` as `[role] content` lines, other fields as `key: value`.
- Fields shown: the client's `log_fields` whitelist (the legacy `filter` key is still accepted); without it, every field except ignored ones — the client's `hide_fields`, merged with the top-level `hide_fields` (default: common sampling noise: temperature, top_p, top_k, seed, n, penalties, logprobs). Keys not shown are listed by name in a `hidden:` line.
- Unidentified requests (trusted-IP bypass) go to the global `~/Documents/<project>/requests.log` (fixed location), rendered with the same ignore list.
- Only JSON calls go through the router; audio/multipart traffic is never filtered.

## Examples

```bash
curl http://localhost:58000/v1/engines
curl http://localhost:58000/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer sk-code27-CHANGE_ME" \
  -d '{"model": "ollama/qwen2.5:7b", "messages": [{"role": "user", "content": "Say hello in one word."}]}'
curl -F file=@common/sample.wav -F model=whisper-1 -F language=fr \
  http://localhost:58001/v1/audio/transcriptions
```

OpenAI Python SDK (`pip install openai`): `base_url="http://localhost:58000/v1"` + client key for chat, `base_url="http://localhost:58001/v1"` + any key for transcription.

Wake-on-LAN client (`common/llm_client.py`):

```python
from common.llm_client import llm

print(llm.call("You are helpful.", "Say hello in one word."))
print(llm.transcribe("common/sample.wav"))
print(llm.transcribe_and_call("common/sample.wav", "Summarize in one sentence."))
```

The module-level `llm` is the singleton client: it is built from `cfg.common.llm_gateway` (`server_ip`, `port`, `stt_port`, `server_mac`, `wakeup_port`, `activity_port`, `default_model`) and `LLMGatewayClient()` always returns that same instance. The client TCP-checks both ports, sends one WOL magic packet per offline episode when the machine is off, waits for it to come back, POSTs `/wol-ack` to the activity API (re-arming the suspend monitor), then calls the gateways. Model names resolve through a cached `/v1/models` index — bare names like `qwen2.5:3b` map to the `engine/model` route when the gateway exposes them — and a 404 refreshes the index once and retries once. `call()` also takes a `mode` (`extract`, `instruct`, `summarize`, `creative`) picking the default model and sampling options from `get_llm_config()`. Every method returns `{"content": str}` or `{"error": str}` and has an async variant (`acall`, `atranscribe`, `atranscribe_and_call`, `alist`). Helpers for LLM answers: `clean_tool_name()` (bare tool token, markdown decorations stripped), `extract_json()` (JSON out of fenced prose) and `pick_model()` (first listed model).

## Power management (`activity.py`)

The gateways refresh `/tmp/activity.lock` on each request (except `/health`). `/wol-ack` starts the suspend monitor after a WOL wakeup; after 120 s of inactivity it schedules `sudo systemctl suspend` (30 s delay). `/keep-alive` refreshes the lock file and (re)starts the monitor. `POST /monitor-inactivity/stop` deactivates the monitor and cancels a pending suspend. `POST /idle-threshold?seconds=N` changes the inactivity threshold, `POST /idle-threshold/reset` restores the default (120 s). On the AI PC, `linux/install.sh` installs the API as `activity.service` (`python activity.py --serve`, port `llm_gateway.activity_port`, default `58002`, `Restart=always`); `python activity.py` runs the monitor alone — what `linux/wol-detect.sh` launches at startup when `/tmp/wol` exists. Remote control from the shared lib: `Utils.shutdown_pc()` POSTs `/wol-ack` to `llm_gateway.server_ip:activity_port` so the PC suspends on inactivity, `Utils.send_wol()` broadcasts the magic packet (`wakeup_port`) to wake it back, and `Utils.keep_alive()` / `Utils.set_idle_threshold(seconds)` / `Utils.reset_idle_threshold()` / `Utils.stop_monitor_inactivity()` mirror the `/keep-alive`, `/idle-threshold`, `/idle-threshold/reset` and `/monitor-inactivity/stop` endpoints.

## Testing

| Suite | Command | Needs |
|---|---|---|
| All parts of `tests/` | `python common/tests/test_all.py` | running whisper proxy + LLM proxy + engines; auto-discovers `tests/` under one progress bar; part names filter (`... router selftest`) |
| Router filter units | `python -m pytest tests/test_router_filter.py` | nothing |
| Whisper units (fake engine) | `python -m pytest tests/test_openai_audio.py` | nothing |
| Model re-discovery units | `python -m pytest tests/test_models_refresh.py` | nothing |
| Client tests (contract + integration) | `python -m pytest common/tests/test_llm_client.py` | contract: nothing; live: running LLM proxy + whisper proxy; target from `cfg.common.llm_gateway`, run from repo root |
| LLM proxy integration | `python -m pytest tests/test_inference.py` | running proxy + engines; target from `cfg.common.llm_gateway.port` |
| End-to-end self-test | `python tests/selftest.py` | running whisper proxy, `ffmpeg`, `common/sample.wav` |

`tests/conftest.py` adds a colored progress bar (`PROGRESS_BAR=0/1`) and a per-test recap. The self-test prints one line per check and exits 0 only if all 8 pass. The master runner runs each part as an isolated subprocess under one fractional progress bar and exits 0 only if every part passes.

## Troubleshooting

- **503 (Whisper):** engine not initialized; check startup logs and that `faster-whisper` is installed; the first run may download weights. CUDA failure → set `whisper.mode: CPU` in the config YAML. Multi-GPU box picking the wrong card → set `whisper.gpu_index` to the right **CUDA** device index (0-based; it can differ from the `nvidia-smi` index).
- **404 on chat:** unknown `engine/model` prefix — every call refreshes the model lists once and retries once (an engine started late is picked up without a restart); a 404 after that retry means the model truly does not exist: check the engine's own `/v1/models`.
- **401:** source IP not in `trusted_ips` and missing/invalid `Bearer` key — check `router.yaml`.
- **403:** a filter raised `RejectRequest` — inspect `filters/<client>_filter.py` and the `REJECTED` line in the client's request log (`~/Documents/<project>/requests/<client>.log`; unidentified traffic stays in `requests.log`). Filter edits need a proxy restart.
- **No realtime result:** audio must be little-endian PCM16, mono, 24 kHz; ~0.3 s speech (RMS ≥ 30) then ~0.7 s silence.
- **Machine does not wake:** check the MAC address, the WOL port and that the NIC accepts magic packets.