"""OpenAI-compatible audio routes: file transcription and realtime WebSocket session."""

import asyncio
import base64
import json
import logging
import math
import os
import struct
import tempfile
import uuid
import wave
from fastapi import APIRouter, File, Form, Header, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import PlainTextResponse

from common.conf_manager import cfg

logger = logging.getLogger("realtime")

router = APIRouter()
_engine_getter = lambda: None


def set_engine_getter(getter):
    global _engine_getter
    _engine_getter = getter


def format_timestamp(seconds, separator=","):
    milliseconds = max(0, int(round(float(seconds) * 1000)))
    hours, remainder = divmod(milliseconds, 3600000)
    minutes, remainder = divmod(remainder, 60000)
    whole_seconds, millis = divmod(remainder, 1000)
    return f"{hours:02}:{minutes:02}:{whole_seconds:02}{separator}{millis:03}"


def rms(audio):
    usable = len(audio) - len(audio) % 2
    if usable == 0:
        return 0.0
    samples = struct.unpack("<" + "h" * (usable // 2), audio[:usable])
    return math.sqrt(sum(sample * sample for sample in samples) / len(samples))


def _transcribe(engine, path, language=None, prompt=None, temperature=0.0):
    if hasattr(engine, "transcribe_segments"):
        segments, metadata = engine.transcribe_segments(path, language=language, prompt=prompt, temperature=temperature)
        return segments, metadata
    text = engine.transcribe(path)
    return ([{"id": 0, "start": 0.0, "end": 0.0, "text": text}], {"language": language, "duration": None})


def _srt(segments, vtt=False):
    blocks = []
    for index, segment in enumerate(segments, 1):
        start = format_timestamp(segment.get("start", 0), "." if vtt else ",")
        end = format_timestamp(segment.get("end", 0), "." if vtt else ",")
        prefix = "" if vtt else f"{index}\n"
        blocks.append(f"{prefix}{start} --> {end}\n{segment.get('text', '').strip()}")
    body = "\n\n".join(blocks)
    return ("WEBVTT\n\n" + body + "\n" if vtt else body + ("\n" if body else ""))


@router.get("/v1/models")
def list_models():
    return {"object": "list", "data": [{"id": "whisper-1", "object": "model", "created": 0, "owned_by": "openai-internal"}]}


@router.post("/v1/audio/transcriptions")
async def create_transcription(
    file: UploadFile = File(...),
    model: str = Form("whisper-1"),
    language: str | None = Form(None),
    prompt: str | None = Form(None),
    response_format: str = Form("json"),
    temperature: float = Form(0.0),
    authorization: str | None = Header(None),
):
    if response_format not in {"json", "text", "verbose_json", "srt", "vtt"}:
        raise HTTPException(status_code=400, detail="Unsupported response_format")
    engine = _engine_getter()
    if engine is None:
        raise HTTPException(status_code=503, detail="Whisper engine is not available")
    suffix = os.path.splitext(file.filename or "audio")[1]
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as temporary:
            temporary_path = temporary.name
            while chunk := await file.read(1024 * 1024):
                temporary.write(chunk)
        segments, metadata = await asyncio.to_thread(_transcribe, engine, temporary_path, language, prompt, temperature)
        transcript = "".join(segment.get("text", "") for segment in segments).strip()
        if response_format == "text":
            return PlainTextResponse(transcript)
        if response_format == "srt":
            return PlainTextResponse(_srt(segments))
        if response_format == "vtt":
            return PlainTextResponse(_srt(segments, True), media_type="text/vtt")
        if response_format == "verbose_json":
            return {"task": "transcribe", "language": metadata.get("language"), "duration": metadata.get("duration"), "text": transcript, "segments": segments}
        return {"text": transcript}
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(status_code=500, detail=str(error)) from error
    finally:
        await file.close()
        if temporary_path and os.path.exists(temporary_path):
            os.unlink(temporary_path)


class RealtimeSession:
    """Buffers PCM16 audio and transcribes phrases.

    By default a phrase is finalized by the client's explicit ``input_audio_buffer.commit``
    (client-side endpointing): the commit is transcribed and answered with the full
    ``committed`` -> ``delta`` -> ``completed`` sequence. Setting ``turn_detection`` in the
    session to a server-VAD object (or ``true``) enables RMS-based auto-finalization
    (~0.3 s of speech, RMS >= 30, followed by ~0.7 s of silence); ``turn_detection: null``
    keeps the commit-driven default.
    """

    def __init__(self, engine):
        self.engine = engine
        self.language = None
        self.prompt = None
        self.buffer = bytearray()
        self.speech_samples = 0
        self.silence_samples = 0
        self.item_index = 0
        self.server_vad = False
        self.session_echo = {}
        self.levels = []
        self._speaking = False

    def _write_wav(self, audio):
        temporary = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
        path = temporary.name
        temporary.close()
        with wave.open(path, "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(24000)
            output.writeframes(audio)
        return path

    def _reset_buffer(self):
        self.buffer.clear()
        self.speech_samples = 0
        self.silence_samples = 0
        self.levels = []
        self._speaking = False

    def _flush_levels(self, state, clear=True):
        """Log the accumulated chunk levels on a state change: one line, not one per chunk."""
        if self.levels:
            logger.info("state=%s levels=%s", state, self.levels)
            if clear:
                self.levels = []

    @staticmethod
    def _server_vad_enabled(turn_detection):
        """OpenAI semantics: null disables server VAD; a server_vad object (or true) enables it."""
        if turn_detection is None:
            return False
        if isinstance(turn_detection, dict):
            return str(turn_detection.get("type", "server_vad")).lower() not in {"none", "disabled"}
        return bool(turn_detection)

    def _finish_phrase(self, force=False):
        logger.info("finish speech=%s buffer=%s force=%s", self.speech_samples, len(self.buffer), force)
        self._flush_levels("finish")
        if not self.buffer:
            self._reset_buffer()
            return []
        if not force and not self.speech_samples:
            self._reset_buffer()
            return [{"type": "input_audio_buffer.committed"}]
        speech_samples = self.speech_samples
        audio = bytes(self.buffer)
        path = self._write_wav(audio)
        try:
            segments, _ = _transcribe(self.engine, path, self.language, self.prompt, 0.0)
        finally:
            if os.path.exists(path):
                os.unlink(path)
        transcript = "".join(item.get("text", "") for item in segments).strip()
        self._reset_buffer()
        logger.info("phrase speech=%s transcript=%r", speech_samples, transcript)
        if not transcript:
            return [{"type": "input_audio_buffer.committed"}] if force else []
        item_id = f"item_{uuid.uuid4().hex}"
        self.item_index += 1
        return [
            {"type": "input_audio_buffer.committed"},
            {"type": "conversation.item.input_audio_transcription.delta", "item_id": item_id, "content_index": 0, "delta": transcript},
            {"type": "conversation.item.input_audio_transcription.completed", "item_id": item_id, "content_index": 0, "transcript": transcript},
        ]

    def handle_event(self, event):
        event_type = event.get("type")
        if event_type == "session.update":
            session = event.get("session", {})
            logger.info("session payload=%s", session)
            self.language = session.get("language", self.language)
            self.prompt = session.get("prompt", self.prompt)
            if "turn_detection" in session:
                self.server_vad = self._server_vad_enabled(session.get("turn_detection"))
                logger.info("server_vad=%s", self.server_vad)
            self.session_echo = {**session, "language": self.language, "prompt": self.prompt}
            return [{"type": "session.updated", "session": self.session_echo}]
        if event_type == "transcription_session.update":
            logger.info("transcription_session payload=%s", {k: v for k, v in event.items() if k != "type"})
            self.language = event.get("language", self.language)
            self.prompt = event.get("prompt", self.prompt)
            if "turn_detection" in event:
                self.server_vad = self._server_vad_enabled(event.get("turn_detection"))
                logger.info("server_vad=%s", self.server_vad)
            return [{"type": "transcription_session.updated", "session": {"language": self.language, "prompt": self.prompt}}]
        if event_type == "input_audio_buffer.clear":
            self._reset_buffer()
            return [{"type": "input_audio_buffer.cleared"}]
        if event_type == "input_audio_buffer.commit":
            if not self.buffer:
                return [{"type": "error", "error": {"message": "Buffer is empty."}}]
            return self._finish_phrase(force=True)
        if event_type == "input_audio_buffer.append":
            try:
                audio = base64.b64decode(event.get("audio", ""), validate=True)
            except (ValueError, TypeError):
                return [{"type": "error", "error": {"message": "Invalid base64 audio"}}]
            if not audio:
                return []
            chunk_samples = len(audio) // 2
            level = rms(audio)
            self.buffer.extend(audio[:chunk_samples * 2])
            if level >= 30:
                if not self._speaking:
                    self._speaking = True
                    state = "speech_resume" if self.silence_samples else "speech_start"
                else:
                    state = None
                self.levels.append(round(level, 1))
                if len(self.levels) > 240:
                    del self.levels[:120]
                if state:
                    self._flush_levels(state, clear=False)
                self.speech_samples += chunk_samples
                self.silence_samples = 0
            elif self._speaking:
                self._speaking = False
                self.silence_samples += chunk_samples
                self._flush_levels("speech_end")
            if self.server_vad and self.speech_samples >= 7200 and self.silence_samples >= 16800:
                return self._finish_phrase()
            return []
        return [{"type": "error", "error": {"message": f"Unknown event type: {event_type}"}}]


@router.websocket("/v1/realtime")
async def realtime(websocket: WebSocket):
    await websocket.accept()
    engine = _engine_getter()
    await websocket.send_json({"type": "transcription_session.created", "session": {"id": f"sess_{uuid.uuid4().hex}", "object": "realtime.transcription_session"}})
    if engine is None:
        await websocket.send_json({"type": "error", "error": {"message": "Whisper engine is not available"}})
        await websocket.close(code=1011)
        return
    session = RealtimeSession(engine)
    try:
        while True:
            event = await websocket.receive_json()
            event_type = event.get("type")
            if event_type != "input_audio_buffer.append":
                logger.info("event type=%s keys=%s", event_type, list(event.keys()))
            results = await asyncio.to_thread(session.handle_event, event)
            for result in results:
                logger.info("sent %s", result)
                await websocket.send_json(result)
    except WebSocketDisconnect:
        logger.info("device disconnected")
        return
    except Exception as error:
        logger.exception("realtime session failed")
        try:
            await websocket.send_json({"type": "error", "error": {"message": str(error)}})
        except Exception:
            pass
