# Whisper Gateway

A minimal FastAPI service that wraps `faster-whisper` with an OpenAI-compatible audio transcription endpoint and a basic WebSocket transcription protocol. The gateway is Whisper-only: it does not include an LLM, Ollama integration, chat completion endpoints, or model inference beyond speech recognition.

## What is implemented

- `GET /health` for a lightweight health check.
- `GET /v1/models`, which lists the single compatibility model name `whisper-1`.
- `POST /v1/audio/transcriptions`, supporting `json`, `text`, `verbose_json`, `srt`, and `vtt` response formats.
- `WS /v1/realtime` for mono, signed PCM16 audio at 24 kHz sent as base64. This implementation transcribes a phrase after at least 0.3 seconds of detected speech followed by 0.7 seconds of silence. It does not provide word-by-word streaming; results arrive per phrase. Explicit buffer commit is also supported.

The model field is accepted but ignored, and bearer authorization headers are accepted but not checked. The real-time implementation is intentionally simple and one live client at a time is sufficient. Audio file uploads are passed to the installed Whisper model; the service does not validate that an uploaded file's extension matches its media content.

## Install

Use Python 3.10 or newer. From the project directory, create and activate a virtual environment, then install the dependencies:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

For CPU inference, the CPU configuration uses the `medium` model with int8 compute. Set `WHISPER_MODE=GPU` to select `large-v3` on CUDA with float16. GPU execution requires a compatible CUDA/CTranslate2 setup. Model weights are downloaded by `faster-whisper` when needed.

## Run

Run directly:

```bash
python llm_gateway.py
```

Or run with Uvicorn:

```bash
uvicorn llm_gateway:app --host 0.0.0.0 --port 48000
```

Configuration environment variables:

| Variable | Default | Description |
|---|---|---|
| `WHISPER_MODE` | `CPU` | `CPU` selects medium/int8; `GPU` selects large-v3/float16 CUDA. |
| `WHISPER_LANG` | `fr` | Default language code supplied to Whisper. |
| `HOST` | `0.0.0.0` | Host used by `python llm_gateway.py`. |
| `PORT` | `48000` | Port used by `python llm_gateway.py`. |

Example:

```bash
WHISPER_MODE=CPU WHISPER_LANG=fr PORT=48000 python llm_gateway.py
```

The engine loads during FastAPI lifespan startup and unloads during shutdown. Importing `llm_gateway` does not import `faster-whisper`; the dependency is loaded lazily when the application starts.

## HTTP endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | Returns `{"status":"ok"}`. |
| `GET` | `/v1/models` | Lists `whisper-1`. |
| `POST` | `/v1/audio/transcriptions` | Transcribes multipart-uploaded audio. |
| `WS` | `/v1/realtime` | Accepts real-time transcription session events and PCM audio. |

The transcription upload requires `file`. Optional multipart fields are `model`, `language`, `prompt`, `temperature`, and `response_format`. Unsupported response formats return HTTP 400, missing files return HTTP 422, an unavailable engine returns HTTP 503, and engine errors return HTTP 500.

### curl examples for each response format

```bash
curl -F file=@sample.wav -F model=whisper-1 -F response_format=json http://localhost:48000/v1/audio/transcriptions
```

```bash
curl -F file=@sample.wav -F response_format=text http://localhost:48000/v1/audio/transcriptions
```

```bash
curl -F file=@sample.wav -F response_format=verbose_json http://localhost:48000/v1/audio/transcriptions
```

```bash
curl -F file=@sample.wav -F response_format=srt http://localhost:48000/v1/audio/transcriptions
```

```bash
curl -F file=@sample.wav -F response_format=vtt http://localhost:48000/v1/audio/transcriptions
```

Optional fields can be supplied as multipart values:

```bash
curl -F file=@sample.wav -F language=fr -F 'prompt=Proper names and vocabulary' -F temperature=0.2 http://localhost:48000/v1/audio/transcriptions
```

### OpenAI Python SDK example

Install the SDK separately with `pip install openai`:

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:48000/v1", api_key="unused")
with open("sample.wav", "rb") as audio:
    result = client.audio.transcriptions.create(model="whisper-1", file=audio, response_format="json")
print(result.text)
```

The SDK sends an authorization header, but this service does not verify it.

### Simple client wrapper example

```python
import httpx


def transcribe_file(url, path, language="fr", response_format="json"):
    with open(path, "rb") as audio:
        response = httpx.post(
            f"{url.rstrip('/')}/v1/audio/transcriptions",
            files={"file": (path, audio)},
            data={"model": "whisper-1", "language": language, "response_format": response_format},
            timeout=300,
        )
    response.raise_for_status()
    return response.json() if response_format in {"json", "verbose_json"} else response.text
```

## Realtime WebSocket protocol

Connect to `ws://localhost:48000/v1/realtime`. The server first emits `transcription_session.created`. Send JSON client events:

- `{"type":"transcription_session.update","language":"fr","prompt":"Names to recognize"}` updates the transcription language and prompt. The server replies with `transcription_session.updated`.
- `{"type":"input_audio_buffer.append","audio":"..."}` appends base64-encoded little-endian signed PCM16 mono audio sampled at 24 kHz.
- `{"type":"input_audio_buffer.commit"}` submits the pending phrase immediately when sufficient speech has been buffered.
- `{"type":"input_audio_buffer.clear"}` drops the current buffered audio and replies with `input_audio_buffer.cleared`.

A completed non-empty phrase produces `input_audio_buffer.committed`, then `conversation.item.input_audio_transcription.delta`, then `conversation.item.input_audio_transcription.completed`. The delta is a per-phrase transcript, not token-by-token output. Unknown events and invalid base64 audio produce an `error` event. If the engine is unavailable, an error event is sent and the connection is closed.

Convert an input file to raw PCM suitable for this protocol with FFmpeg:

```bash
ffmpeg -i input.mp3 -f s16le -acodec pcm_s16le -ac 1 -ar 24000 output.pcm
```

A minimal Python client using `websockets` can read chunks from this raw file and send them as JSON:

```python
import asyncio
import base64
import json
import websockets


async def stream_pcm(path):
    async with websockets.connect("ws://localhost:48000/v1/realtime") as socket:
        print(await socket.recv())
        with open(path, "rb") as audio:
            while chunk := audio.read(4800):
                await socket.send(json.dumps({"type": "input_audio_buffer.append", "audio": base64.b64encode(chunk).decode("ascii")}))
        await socket.send(json.dumps({"type": "input_audio_buffer.commit"}))
        try:
            while True:
                print(await asyncio.wait_for(socket.recv(), timeout=10))
        except asyncio.TimeoutError:
            pass


asyncio.run(stream_pcm("output.pcm"))
```

## Testing

The automated tests use a fake engine and do not require `faster-whisper` or model downloads. Install the test dependencies, then run the requested command from the project root:

```bash
pip install fastapi uvicorn python-multipart websockets httpx pytest
python -m pytest -v
```

`faster-whisper` is listed as a runtime dependency, but the tests intentionally do not import it except in the optional real-model test. `tests/test_real_whisper.py` is skipped unless both `tests/sample.wav` and an importable `faster-whisper` installation are available. If both are available, the test loads the CPU model and transcribes that sample, which may download model weights.

Manual health check:

```bash
curl http://localhost:48000/health
```

Manual model listing:

```bash
curl http://localhost:48000/v1/models
```

Manual transcription tests can use any supported format from the curl examples above. Real inference requires the appropriate model and audio dependencies; the unit suite does not.

## Troubleshooting

- **Import or model download failure:** confirm the Python environment has `faster-whisper` installed and can access model files. The first run may download weights.
- **CUDA initialization failure:** use `WHISPER_MODE=CPU`, or install a CUDA-compatible CTranslate2 environment before selecting GPU mode.
- **HTTP 503:** the application engine is not initialized; check startup logs and model availability.
- **HTTP 500:** inspect the detail field and service logs for the underlying transcription exception.
- **No realtime phrase result:** ensure the audio is little-endian PCM16, mono, 24 kHz. The detector expects RMS at least 500 for speech and requires at least 0.3 seconds of speech; silence must persist for 0.7 seconds to trigger automatic transcription. You can send `input_audio_buffer.commit` to submit explicitly.
- **Upload response format error:** only `json`, `text`, `verbose_json`, `srt`, and `vtt` are accepted.

## Project layout

```text
whisper_gateway/
├── README.md
├── conftest.py
├── llm_gateway.py
├── openai_audio.py
├── requirements.txt
├── whisper_engine.py
└── tests/
    ├── test_llm_gateway.py
    ├── test_openai_audio.py
    └── test_real_whisper.py
```

## Roadmap

An LLM integration may be considered later. It is intentionally out of scope for this Whisper-only gateway.

## How to test

Three levels, from fastest to most complete.

### 1. Unit tests (no server, no GPU, fake engine)

```
pytest tests/test_openai_audio.py tests/test_llm_gateway.py -v
```

They check: model list, the five response formats, parameter forwarding, any model name, Bearer header, `400`/`422`/`500`/`503` errors, `.ogg` upload, SRT/VTT timestamps, silence detection, the realtime event sequence, `session.update`, `clear`, unknown events, missing engine.

### 2. End-to-end self-test (running server, real Whisper)

Terminal 1:

```
python llm_gateway.py
```

Terminal 2:

```
pip install requests websockets
python tests/selftest.py
```

Optional arguments: `python tests/selftest.py [wav_file] [base_url]`.

It needs `tests/sample.wav` (a short speech file). The OGG file and the long WAV used for the streaming check are generated and deleted by the script.

It runs 8 checks and prints one line per check, then a total:

```
PASS  health           {"status":"ok"}
PASS  models           whisper-1
PASS  wav json         ...
PASS  ogg              ...
PASS  formats          text, srt, verbose_json
PASS  errors           422 and 400 as expected
PASS  live single      ...
PASS  live streaming   2/3 segments before end of upload

8/8 passed
```

The `live streaming` check also prints each segment with its arrival time. A segment marked `live` arrived before the end of the upload, which proves transcription happens as you speak. The last segment normally arrives after the upload, because it is triggered by the final commit.

The exit code is `0` if everything passes, `1` otherwise.

### 3. Real Whisper through pytest (optional)

Put a short speech file at `tests/sample.wav`, then:

```
pytest tests/test_real_whisper.py -v
```

### Manual checks

```
curl -s http://localhost:PORT/v1/models
curl -s http://localhost:PORT/v1/audio/transcriptions -F file=@tests/sample.wav -F response_format=verbose_json
python tests/live_demo.py tests/sample.wav
```

Legacy endpoints are untouched: `curl http://localhost:PORT/health` still returns `{"status": "ok"}`.