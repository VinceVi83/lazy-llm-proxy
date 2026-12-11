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

BASE = "http://127.0.0.1:48000"
WS = "ws://127.0.0.1:48000/v1/realtime"
ROOT = Path(__file__).resolve().parent
SAMPLE = ROOT / "sample.wav"
PAUSE_SECONDS = 1.5
RATE = 24000
CHUNK_SECONDS = 0.25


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
    """Run ffmpeg quietly and raise on failure."""
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args], check=True)


def to_pcm(path: Path) -> bytes:
    """Convert any audio file to raw PCM16 mono 24 kHz."""
    out = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-i", str(path), "-f", "s16le",
         "-ac", "1", "-ar", str(RATE), "-"],
        check=True, capture_output=True,
    )
    return out.stdout


def make_long_wav(tmp: Path) -> Path:
    """Build a multi-sentence WAV with pauses between sentences."""
    base = to_pcm(SAMPLE)
    silence = b"\x00\x00" * int(RATE * PAUSE_SECONDS)
    raw = (base + silence) * 3
    path = tmp / "long.wav"
    ffmpeg("-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i", "-",
           str(path), input=raw) if False else None
    with open(tmp / "long.pcm", "wb") as f:
        f.write(raw)
    ffmpeg("-f", "s16le", "-ar", str(RATE), "-ac", "1",
           "-i", str(tmp / "long.pcm"), str(path))
    return path


def check_health():
    """Check the health endpoint answers ok."""
    r = requests.get(f"{BASE}/health", timeout=5)
    r.raise_for_status()
    return r.text


def check_models():
    """Check the models list contains whisper-1."""
    r = requests.get(f"{BASE}/v1/models", timeout=5)
    r.raise_for_status()
    ids = [m["id"] for m in r.json()["data"]]
    assert "whisper-1" in ids, ids
    return ", ".join(ids)


def check_wav_json():
    """Transcribe the WAV sample as JSON."""
    with open(SAMPLE, "rb") as f:
        r = requests.post(
            f"{BASE}/v1/audio/transcriptions",
            files={"file": ("sample.wav", f, "audio/wav")},
            data={"model": "whisper-1", "language": "fr"},
            timeout=120,
        )
    r.raise_for_status()
    text = r.json()["text"]
    assert text.strip(), "empty transcript"
    return text


def check_ogg(ogg: Path):
    """Transcribe the OGG version of the sample."""
    with open(ogg, "rb") as f:
        r = requests.post(
            f"{BASE}/v1/audio/transcriptions",
            files={"file": ("sample.ogg", f, "audio/ogg")},
            data={"model": "whisper-1", "language": "fr"},
            timeout=120,
        )
    r.raise_for_status()
    text = r.json()["text"]
    assert text.strip(), "empty transcript"
    return text


def check_formats():
    """Check text, srt and verbose_json response formats."""
    for fmt in ("text", "srt", "verbose_json"):
        with open(SAMPLE, "rb") as f:
            r = requests.post(
                f"{BASE}/v1/audio/transcriptions",
                files={"file": ("sample.wav", f, "audio/wav")},
                data={"model": "whisper-1", "response_format": fmt},
                timeout=120,
            )
        r.raise_for_status()
    return "text, srt, verbose_json"


def check_errors():
    """Check that a missing file and a bad format are rejected."""
    r = requests.post(
        f"{BASE}/v1/audio/transcriptions",
        data={"model": "whisper-1"},
        timeout=10,
    )
    assert r.status_code == 422, r.status_code
    with open(SAMPLE, "rb") as f:
        r = requests.post(
            f"{BASE}/v1/audio/transcriptions",
            files={"file": ("sample.wav", f, "audio/wav")},
            data={"model": "whisper-1", "response_format": "bogus"},
            timeout=10,
        )
    assert r.status_code == 400, r.status_code
    return "422 and 400 as expected"


async def live_events(pcm: bytes, pace: bool):
    """Stream PCM while reading events concurrently, return (event, time, sent_at)."""
    chunk = int(RATE * 2 * CHUNK_SECONDS)
    events = []
    state = {"sent_at": None}
    async with websockets.connect(WS, max_size=None) as ws:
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
                await asyncio.sleep(CHUNK_SECONDS)
        state["sent_at"] = time.monotonic() - start
        await ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
        await asyncio.sleep(20 if not pace else 15)
        task.cancel()
    return [(event, t, state["sent_at"]) for event, t in events]


def check_live_single():
    """Stream the sample over the realtime socket and expect a transcript."""
    pcm = to_pcm(SAMPLE)
    events = asyncio.run(live_events(pcm, pace=False))
    done = [e for e, _, _ in events
            if e.get("type") == "conversation.item.input_audio_transcription.completed"]
    assert done, "no completed transcript"
    return done[0]["transcript"]


def check_live_streaming(path: Path):
    """Stream a long WAV and print each segment with its timing."""
    events = asyncio.run(live_events(to_pcm(path), pace=True))
    sent_at = events[0][2]
    completed = [
        (e, t) for e, t, _ in events
        if e.get("type") == "conversation.item.input_audio_transcription.completed"
    ]
    for i, (e, t) in enumerate(completed, 1):
        where = "live" if t < sent_at else "after upload"
        print(f"    segment {i} at {t:5.1f}s ({where}): {e.get('transcript', '').strip()}")
    print(f"    upload finished at {sent_at:.1f}s")
    early = [c for c in completed if c[1] < sent_at]
    assert early, f"only {len(early)} completed before end of upload"
    return f"{len(early)}/{len(completed)} segments before end of upload"


def main():
    """Generate fixtures, run all checks and print a summary."""
    tmp = Path(tempfile.mkdtemp())
    try:
        ogg = tmp / "sample.ogg"
        ffmpeg("-i", str(SAMPLE), str(ogg))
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
        for check in checks:
            check.run()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    failed = 0
    for check in checks:
        status = "PASS" if check.ok else "FAIL"
        failed += not check.ok
        print(f"{status}  {check.name:<16} {check.detail}")
    print(f"\n{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
