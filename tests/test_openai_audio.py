import base64
import logging
import os
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openai_audio import RealtimeSession, format_timestamp, rms, router, set_engine_getter


class FakeEngine:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def transcribe_segments(self, audio, language=None, prompt=None, temperature=0.0):
        self.calls.append((audio, language, prompt, temperature))
        if self.fail:
            raise RuntimeError("fake failure")
        return ([{"id": 0, "start": 0.1, "end": 1.2, "text": " hello "}], {"language": language or "fr", "duration": 1.2})


class EmptyEngine:
    def __init__(self):
        self.calls = []

    def transcribe_segments(self, audio, language=None, prompt=None, temperature=0.0):
        self.calls.append(audio)
        return ([], {"language": language or "fr", "duration": None})


def client_for(engine):
    app = FastAPI()
    app.include_router(router)
    set_engine_getter(lambda: engine)
    return TestClient(app)


def test_models_list():
    with client_for(FakeEngine()) as client:
        response = client.get("/v1/models")
    assert response.status_code == 200
    assert [item["id"] for item in response.json()["data"]] == ["whisper-1"]


@pytest.mark.parametrize("response_format", ["json", "text", "verbose_json", "srt", "vtt"])
def test_transcription_formats(response_format):
    engine = FakeEngine()
    with client_for(engine) as client:
        response = client.post("/v1/audio/transcriptions", files={"file": ("clip.wav", b"wave", "audio/wav")}, data={"model": "any-model", "response_format": response_format}, headers={"Authorization": "Bearer anything"})
    assert response.status_code == 200
    if response_format == "json":
        assert response.json() == {"text": "hello"}
    elif response_format == "text":
        assert response.text == "hello"
    elif response_format == "verbose_json":
        assert response.json()["segments"][0]["text"] == " hello "
    elif response_format == "srt":
        assert "00:00:00,100 --> 00:00:01,200" in response.text
    else:
        assert response.text.startswith("WEBVTT")
        assert "00:00:00.100 --> 00:00:01.200" in response.text


def test_parameters_and_ogg_and_temporary_file_removed(monkeypatch):
    engine = FakeEngine()
    paths = []
    original = engine.transcribe_segments
    def capture(path, **kwargs):
        paths.append(path)
        return original(path, **kwargs)
    engine.transcribe_segments = capture
    with client_for(engine) as client:
        response = client.post("/v1/audio/transcriptions", files={"file": ("clip.ogg", b"oggbytes", "audio/ogg")}, data={"model": "ignored", "language": "ja", "prompt": "hint", "temperature": "0.4"})
    assert response.status_code == 200
    assert engine.calls[0][1:] == ("ja", "hint", 0.4)
    assert paths[0].endswith(".ogg")
    assert not os.path.exists(paths[0])


def test_invalid_format_and_missing_file():
    with client_for(FakeEngine()) as client:
        invalid = client.post("/v1/audio/transcriptions", files={"file": ("a.wav", b"x")}, data={"response_format": "xml"})
        missing = client.post("/v1/audio/transcriptions", data={})
    assert invalid.status_code == 400
    assert missing.status_code == 422


def test_unavailable_and_exception():
    with client_for(None) as client:
        unavailable = client.post("/v1/audio/transcriptions", files={"file": ("a.wav", b"x")})
    with client_for(FakeEngine(fail=True)) as client:
        failed = client.post("/v1/audio/transcriptions", files={"file": ("a.wav", b"x")})
    assert unavailable.status_code == 503
    assert failed.status_code == 500


def test_helpers():
    assert format_timestamp(1.234) == "00:00:01,234"
    assert format_timestamp(61.5, ".") == "00:01:01.500"
    assert rms(struct.pack("<hhhh", 500, -500, 1000, -1000)) > 700
    assert rms(b"") == 0


def pcm(value, sample_count):
    return struct.pack("<h", value) * sample_count


def test_realtime_silence_cut_transcript_and_event_sequence():
    engine = FakeEngine()
    session = RealtimeSession(engine)
    updated = session.handle_event({"type": "session.update", "session": {"turn_detection": {"type": "server_vad"}}})
    assert updated[0]["session"]["turn_detection"] == {"type": "server_vad"}
    assert session.handle_event({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm(1200, 8000)).decode()}) == []
    results = session.handle_event({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm(0, 17000)).decode()})
    assert [item["type"] for item in results] == ["input_audio_buffer.committed", "conversation.item.input_audio_transcription.delta", "conversation.item.input_audio_transcription.completed"]
    assert results[-1]["transcript"] == "hello"
    assert engine.calls[0][0].endswith(".wav")


def test_realtime_commit_driven_default_no_auto_finish():
    engine = FakeEngine()
    session = RealtimeSession(engine)
    assert session.handle_event({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm(1200, 8000)).decode()}) == []
    assert session.handle_event({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm(0, 17000)).decode()}) == []
    assert not engine.calls
    results = session.handle_event({"type": "input_audio_buffer.commit"})
    assert [item["type"] for item in results] == ["input_audio_buffer.committed", "conversation.item.input_audio_transcription.delta", "conversation.item.input_audio_transcription.completed"]
    assert results[-1]["transcript"] == "hello"
    assert len(engine.calls) == 1


def test_realtime_turn_detection_null_keeps_commit_driven():
    engine = FakeEngine()
    session = RealtimeSession(engine)
    session.handle_event({"type": "session.update", "session": {"turn_detection": None}})
    session.handle_event({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm(1200, 8000)).decode()})
    assert session.handle_event({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm(0, 17000)).decode()}) == []
    assert not engine.calls
    assert session.handle_event({"type": "input_audio_buffer.commit"})[0]["type"] == "input_audio_buffer.committed"


def test_realtime_silence_commit_transcribed_acked_and_empty_commit_errors():
    engine = EmptyEngine()
    session = RealtimeSession(engine)
    session.handle_event({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm(0, 24000)).decode()})
    assert session.handle_event({"type": "input_audio_buffer.commit"}) == [{"type": "input_audio_buffer.committed"}]
    assert len(engine.calls) == 1
    assert session.handle_event({"type": "input_audio_buffer.commit"})[0]["type"] == "error"
    session.handle_event({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm(1000, 8000)).decode()})
    cleared = session.handle_event({"type": "input_audio_buffer.clear"})
    assert cleared == [{"type": "input_audio_buffer.cleared"}]
    assert session.handle_event({"type": "input_audio_buffer.commit"})[0]["type"] == "error"
    assert session.handle_event({"type": "not.real"})[0]["type"] == "error"


def test_realtime_redundant_commit_after_vad_yields_full_cycle():
    engine = FakeEngine()
    session = RealtimeSession(engine)
    session.handle_event({"type": "session.update", "session": {"turn_detection": {"type": "server_vad"}}})
    session.handle_event({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm(1200, 8000)).decode()})
    auto = session.handle_event({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm(0, 17000)).decode()})
    assert [item["type"] for item in auto] == ["input_audio_buffer.committed", "conversation.item.input_audio_transcription.delta", "conversation.item.input_audio_transcription.completed"]
    session.handle_event({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm(0, 2000)).decode()})
    ack = session.handle_event({"type": "input_audio_buffer.commit"})
    assert [item["type"] for item in ack] == ["input_audio_buffer.committed", "conversation.item.input_audio_transcription.delta", "conversation.item.input_audio_transcription.completed"]
    assert len(engine.calls) == 2


def test_realtime_levels_logged_on_state_changes_only(caplog):
    session = RealtimeSession(FakeEngine())
    with caplog.at_level(logging.INFO, logger="realtime"):
        for _ in range(3):
            session.handle_event({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm(0, 2000)).decode()})
        assert "levels=" not in caplog.text
        session.handle_event({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm(1200, 2000)).decode()})
        session.handle_event({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm(1200, 2000)).decode()})
        session.handle_event({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm(0, 2000)).decode()})
        session.handle_event({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm(1200, 2000)).decode()})
        session.handle_event({"type": "input_audio_buffer.commit"})
    assert "state=speech_start levels=[1200.0]" in caplog.text
    assert "state=speech_end levels=[1200.0, 1200.0]" in caplog.text
    assert "state=speech_resume levels=[1200.0]" in caplog.text
    assert "state=finish levels=[1200.0]" in caplog.text
    assert caplog.text.count("levels=") == 4
    assert not [record for record in caplog.records if record.getMessage().startswith("level=")]


def test_realtime_transcription_session_update():
    session = RealtimeSession(FakeEngine())
    updated = session.handle_event({"type": "transcription_session.update", "language": "ja", "prompt": "names"})
    assert updated == [{"type": "transcription_session.updated", "session": {"language": "ja", "prompt": "names"}}]


def test_realtime_engine_missing():
    with client_for(None) as client:
        with client.websocket_connect("/v1/realtime") as websocket:
            assert websocket.receive_json()["type"] == "transcription_session.created"
            assert websocket.receive_json()["type"] == "error"
            with pytest.raises(Exception):
                websocket.receive_json()


def test_realtime_websocket_update_and_silence_sequence():
    engine = FakeEngine()
    with client_for(engine) as client:
        with client.websocket_connect("/v1/realtime") as websocket:
            assert websocket.receive_json()["type"] == "transcription_session.created"
            websocket.send_json({"type": "transcription_session.update", "language": "ja", "prompt": "guide", "turn_detection": {"type": "server_vad"}})
            assert websocket.receive_json()["type"] == "transcription_session.updated"
            websocket.send_json({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm(1000, 8000)).decode()})
            websocket.send_json({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm(0, 17000)).decode()})
            assert [websocket.receive_json()["type"] for _ in range(3)] == ["input_audio_buffer.committed", "conversation.item.input_audio_transcription.delta", "conversation.item.input_audio_transcription.completed"]
    assert engine.calls[0][1:] == ("ja", "guide", 0.0)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
