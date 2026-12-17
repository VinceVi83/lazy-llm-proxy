"""End-to-end audio API checks (HTTP transcription + realtime WebSocket) against a running whisper proxy."""

import asyncio
import base64
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests
import websockets

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common.conf_manager import cfg
from common.testlib.progress_bar import ProgressBar

# Whisper proxy port comes from cfg (deployment-dependent).
CFG_STT_PORT = int(cfg.common.llm_gateway.stt_port)


def _rpi_mode() -> bool:
    # /proxy-health exists only in rpi-proxy.py (Pi side); llm_proxy answers 404.
    # Keep in sync with tests/conftest.py (same probe, same mode notion).
    import httpx

    try:
        response = httpx.get(f"http://127.0.0.1:{int(cfg.common.llm_gateway.port)}/proxy-health", timeout=5)
        return response.status_code == 200 and "audio_mode" in response.json()
    except (httpx.HTTPError, OSError, ValueError):
        return False


# rpi mode: no whisper proxy runs on the Pi — the STT service lives on the AI PC,
# which is what every Pi-side client (llm_client) reaches directly anyway.
CFG_RPI_MODE = _rpi_mode()
CFG_STT_HOST = cfg.common.llm_gateway.server_ip if CFG_RPI_MODE else "127.0.0.1"
CFG_BASE_URL = f"http://{CFG_STT_HOST}:{CFG_STT_PORT}"
CFG_WS_URL = f"ws://{CFG_STT_HOST}:{CFG_STT_PORT}/v1/realtime"
CFG_SAMPLE_PATH = Path(_ROOT) / "common" / "sample.wav"
CFG_PAUSE_SECONDS = 1.5
CFG_REPEATS = 6
CFG_SAMPLE_RATE = 24000
CFG_CHUNK_SECONDS = 0.25

BAR_OPTIONS = {"title": "selftest", "cell_width": 3}

_BAR = None


def _paint(text: str, color: str) -> str:
    return _BAR.paint(text, color) if _BAR is not None else text


def _say(line: str) -> None:
    if _BAR is not None:
        _BAR.say(line)
    else:
        print(line)


class Check:
    """Run one named check and record whether it passed."""

    def __init__(self, name, func):
        self.name = name
        self.func = func
        self.ok = False
        self.detail = ""

    def run(self):
        try:
            self.detail = self.func() or ""
            self.ok = True
        except Exception as exc:
            self.detail = f"{type(exc).__name__}: {exc}"
            self.ok = False


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args], check=True)


def to_pcm(path: Path) -> bytes:
    out = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", str(path), "-f", "s16le",
         "-ac", "1", "-ar", str(CFG_SAMPLE_RATE), "-"],
        check=True, capture_output=True,
    )
    return out.stdout


def make_long_wav(tmp: Path) -> Path:
    base = to_pcm(CFG_SAMPLE_PATH)
    silence = b"\x00\x00" * int(CFG_SAMPLE_RATE * CFG_PAUSE_SECONDS)
    raw = (base + silence) * CFG_REPEATS
    path = tmp / "long.wav"
    ffmpeg("-f", "s16le", "-ar", str(CFG_SAMPLE_RATE), "-ac", "1", "-i", "-",
           str(path), input=raw) if False else None
    with open(tmp / "long.pcm", "wb") as f:
        f.write(raw)
    ffmpeg("-f", "s16le", "-ar", str(CFG_SAMPLE_RATE), "-ac", "1",
           "-i", str(tmp / "long.pcm"), str(path))
    return path


def check_health():
    r = requests.get(f"{CFG_BASE_URL}/health", timeout=5)
    r.raise_for_status()
    return r.text


def check_models():
    r = requests.get(f"{CFG_BASE_URL}/v1/models", timeout=5)
    r.raise_for_status()
    ids = [m["id"] for m in r.json()["data"]]
    assert "whisper-1" in ids, ids
    return ", ".join(ids)


def check_wav_json():
    with open(CFG_SAMPLE_PATH, "rb") as f:
        r = requests.post(
            f"{CFG_BASE_URL}/v1/audio/transcriptions",
            files={"file": ("sample.wav", f, "audio/wav")},
            data={"model": "whisper-1", "language": "fr"},
            timeout=120,
        )
    r.raise_for_status()
    text = r.json()["text"]
    assert text.strip(), "empty transcript"
    return text


def check_ogg(ogg: Path):
    with open(ogg, "rb") as f:
        r = requests.post(
            f"{CFG_BASE_URL}/v1/audio/transcriptions",
            files={"file": ("sample.ogg", f, "audio/ogg")},
            data={"model": "whisper-1", "language": "fr"},
            timeout=120,
        )
    r.raise_for_status()
    text = r.json()["text"]
    assert text.strip(), "empty transcript"
    return text


def check_formats():
    for fmt in ("text", "srt", "verbose_json"):
        with open(CFG_SAMPLE_PATH, "rb") as f:
            r = requests.post(
                f"{CFG_BASE_URL}/v1/audio/transcriptions",
                files={"file": ("sample.wav", f, "audio/wav")},
                data={"model": "whisper-1", "response_format": fmt},
                timeout=120,
            )
        r.raise_for_status()
    return "text, srt, verbose_json"


def check_errors():
    r = requests.post(
        f"{CFG_BASE_URL}/v1/audio/transcriptions",
        data={"model": "whisper-1"},
        timeout=10,
    )
    assert r.status_code == 422, r.status_code
    with open(CFG_SAMPLE_PATH, "rb") as f:
        r = requests.post(
            f"{CFG_BASE_URL}/v1/audio/transcriptions",
            files={"file": ("sample.wav", f, "audio/wav")},
            data={"model": "whisper-1", "response_format": "bogus"},
            timeout=10,
        )
    assert r.status_code == 400, r.status_code
    return "422 and 400 as expected"


async def live_events(pcm: bytes, pace: bool):
    chunk = int(CFG_SAMPLE_RATE * 2 * CFG_CHUNK_SECONDS)
    events = []
    state = {"sent_at": None}
    async with websockets.connect(CFG_WS_URL, max_size=None) as ws:
        start = time.monotonic()

        async def reader():
            async for raw in ws:
                events.append((json.loads(raw), time.monotonic() - start))

        task = asyncio.create_task(reader())
        for i in range(0, len(pcm), chunk):
            await ws.send(json.dumps({
                "type": "input_audio_buffer.append",
                "audio": base64.b64encode(pcm[i:i + chunk]).decode(),
            }))
            if pace:
                await asyncio.sleep(CFG_CHUNK_SECONDS)
        state["sent_at"] = time.monotonic() - start
        await ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
        await asyncio.sleep(20 if not pace else 15)
        task.cancel()
    return [(event, t, state["sent_at"]) for event, t in events]


def check_live_single():
    pcm = to_pcm(CFG_SAMPLE_PATH)
    events = asyncio.run(live_events(pcm, pace=False))
    done = [e for e, _, _ in events
            if e.get("type") == "conversation.item.input_audio_transcription.completed"]
    assert done, "no completed transcript"
    return done[0]["transcript"]


def check_live_streaming(path: Path):
    events = asyncio.run(live_events(to_pcm(path), pace=True))
    sent_at = events[0][2]
    completed = [
        (e, t) for e, t, _ in events
        if e.get("type") == "conversation.item.input_audio_transcription.completed"
    ]
    for i, (e, t) in enumerate(completed, 1):
        where = "live" if t < sent_at else "after upload"
        _say(f"    segment {i} at {t:5.1f}s ({where}): {e.get('transcript', '').strip()}")
    _say(f"    upload finished at {sent_at:.1f}s")
    early = [c for c in completed if c[1] < sent_at]
    assert early, f"only {len(early)} completed before end of upload"
    return f"{len(early)}/{len(completed)} segments before end of upload"


def main():
    global _BAR
    tmp = Path(tempfile.mkdtemp())
    try:
        ogg = tmp / "sample.ogg"
        ffmpeg("-i", str(CFG_SAMPLE_PATH), str(ogg))
        long_wav = make_long_wav(tmp)
        checks = [
            Check("health", check_health),
            Check("models", check_models),
            Check("wav json", check_wav_json),
            Check("ogg", lambda: check_ogg(ogg)),
            Check("formats", check_formats),
            Check("errors", check_errors),
            Check("live single", check_live_single),
            Check("live streaming", lambda: check_live_streaming(long_wav)),
        ]
        total = len(checks)
        _BAR = ProgressBar(total, options=BAR_OPTIONS, env="PROGRESS_BAR")
        _BAR.start()
        if CFG_RPI_MODE:
            _BAR.say(f"[rpi mode] STT checks target {CFG_STT_HOST}:{CFG_STT_PORT} (AI PC)")
        for i, check in enumerate(checks):
            _BAR.begin(i, check.name)
            check.run()
            status = _paint("PASS", "32") if check.ok else _paint("FAIL", "31")
            detail = f"[{i + 1}/{total}] {status}  {check.name:<16} {check.detail}"
            _BAR.record("ok" if check.ok else "fail")
            _BAR.say(detail)
    finally:
        if _BAR is not None:
            _BAR.stop()
            _BAR.redraw(end="\n")
        shutil.rmtree(tmp, ignore_errors=True)

    failed = [check for check in checks if not check.ok]
    summary = f"{len(checks) - len(failed)}/{len(checks)} passed"
    if failed:
        summary += " - failed: " + ", ".join(check.name for check in failed)
    print(f"\n{_paint(summary, '32' if not failed else '31')}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
