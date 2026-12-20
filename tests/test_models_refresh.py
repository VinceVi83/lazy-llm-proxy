"""Unit tests for the on-call model re-discovery: a missing element triggers exactly one refresh + one retry per call, failures are logged."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import logging

from fastapi.testclient import TestClient

import llm_proxy
from common.conf_manager import cfg
from llm_proxy import Engine, create_app


class FakeResponse:
    """Minimal OpenAI-like chat response used by the fake Engine.run."""

    status_code = 200

    def json(self):
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}


def _app_with_engine(monkeypatch, tmp_path, refresh, run=None):
    """create_app() with refresh_models() replaced (and Engine.run optionally faked)."""
    monkeypatch.setattr(cfg, "config_dir", tmp_path)  # fixed log location -> tmp_path
    monkeypatch.setattr(llm_proxy, "refresh_models", refresh)
    if run is not None:
        monkeypatch.setattr(Engine, "run", run)
    engine = Engine(name="fake", url="http://fake.invalid", api_key="", workers=1)
    return create_app(engines={"fake": engine}, router_config=None)


def test_models_endpoint_refreshes_once_when_empty(monkeypatch, tmp_path):
    """An empty list is a missing element: one refresh on the call, no background retry."""
    calls = {"n": 0}

    async def late_refresh(engine, client):
        calls["n"] += 1
        engine.models = [] if calls["n"] == 1 else ["model-a"]

    app = _app_with_engine(monkeypatch, tmp_path, late_refresh)
    with TestClient(app) as client:
        data = client.get("/v1/models").json()["data"]
        assert [model["id"] for model in data] == ["fake/model-a"]
        assert calls["n"] == 2  # startup + the one on-call refresh
        client.get("/v1/models")
        assert calls["n"] == 2  # nothing missing -> no further refresh


def test_missing_model_triggers_one_refresh_and_one_retry(monkeypatch, tmp_path):
    """A chat call for an unrouted model refreshes once, retries once, then routes."""
    calls = {"n": 0}
    sent: list[dict] = []

    async def late_refresh(engine, client):
        calls["n"] += 1
        engine.models = [] if calls["n"] == 1 else ["model-a"]

    async def fake_run(self, client, job):
        sent.append(job.body)
        job.future.set_result(FakeResponse())
        job.done.set()

    app = _app_with_engine(monkeypatch, tmp_path, late_refresh, run=fake_run)
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            json={"model": "fake/model-a", "messages": [{"role": "user", "content": "hi"}]},
        )
    assert response.status_code == 200
    assert calls["n"] == 2  # startup + exactly one on-call refresh
    assert sent == [{"model": "model-a", "messages": [{"role": "user", "content": "hi"}]}]


def test_unknown_model_still_404s_after_the_one_retry(monkeypatch, tmp_path):
    """One retry per call only: a genuinely unknown model still 404s."""
    calls = {"n": 0}

    async def useless_refresh(engine, client):
        calls["n"] += 1
        engine.models = []  # the engine never has the model

    app = _app_with_engine(monkeypatch, tmp_path, useless_refresh)
    with TestClient(app) as client:
        response = client.post("/v1/chat/completions", json={"model": "fake/nope", "messages": []})
    assert response.status_code == 404
    assert calls["n"] == 2  # startup + one refresh, no retry loop


def test_engine_models_endpoint_refreshes_when_empty(monkeypatch, tmp_path):
    """An engine with no models at startup gets one refresh on its models call."""
    calls = {"n": 0}

    async def late_refresh(engine, client):
        calls["n"] += 1
        engine.models = [] if calls["n"] == 1 else ["model-a"]

    app = _app_with_engine(monkeypatch, tmp_path, late_refresh)
    with TestClient(app) as client:
        body = client.get("/v1/engines/fake/models").json()
    assert calls["n"] == 2
    assert [model["id"] for model in body["data"]] == ["model-a"]


def test_refresh_failure_is_logged(monkeypatch, tmp_path, caplog):
    """An unreachable engine logs a warning; the call still answers."""
    monkeypatch.setattr(cfg, "config_dir", tmp_path)
    engine = Engine(name="dead", url="http://127.0.0.1:1", api_key="", workers=1)
    app = create_app(engines={"dead": engine}, router_config=None)
    with TestClient(app) as client:
        with caplog.at_level(logging.WARNING, logger="llm_proxy"):
            response = client.get("/v1/models")
    assert response.status_code == 200
    assert response.json()["data"] == []
    assert "refresh failed" in caplog.text