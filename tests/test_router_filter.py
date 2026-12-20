"""Unit tests for client authentication, per-client filtering and request logging."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import asyncio
import re
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

import llm_proxy
import router_filter
from common.conf_manager import cfg
from llm_proxy import Engine, create_app
from router_filter import RouterFilter

CFG_TRUSTED_IP = ("10.0.0.5", 55555)
CFG_REMOTE_IP = ("192.168.50.5", 4444)
CFG_CHAT_BODY = {"model": "fake/model-a", "messages": [{"role": "user", "content": "hi"}]}

CFG_ALPHA_FILTER = '''"""Filter used by the tests."""

from router_filter import RejectRequest


def handle(endpoint: str, body: dict) -> dict:
    if "forbidden" in str(body.get("messages", "")):
        raise RejectRequest("forbidden content")
    body.pop("user", None)
    body["filtered"] = True
    return body
'''

CFG_CALC_FILTER = '''"""Filter used by the tests: rewrites the sum 2+2 into 4+4."""

import re


def handle(endpoint: str, body: dict) -> dict:
    for message in body.get("messages", []):
        content = str(message.get("content", ""))
        message["content"] = re.sub(r"2\\s*\\+\\s*2", "4+4", content)
    return body
'''


def build_paths(tmp_path) -> SimpleNamespace:
    filters_dir = tmp_path / "filters"
    filters_dir.mkdir(parents=True, exist_ok=True)
    (filters_dir / "alpha_filter.py").write_text(CFG_ALPHA_FILTER, encoding="utf-8")
    (filters_dir / "calc_filter.py").write_text(CFG_CALC_FILTER, encoding="utf-8")
    config_path = tmp_path / "router.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "filters_dir": str(filters_dir),
                "trusted_ips": ["10.0.0.0/24"],
                "clients": {
                    "alpha": {"api_key": "sk-alpha", "filter": ["model"]},
                    "calc": {"api_key": "sk-calc", "log_fields": ["messages"]},
                    "gamma": {"api_key": "sk-gamma"},
                    "delta": {"api_key": "sk-delta", "hide_fields": ["model", "max_tokens"]},
                },
            }
        ),
        encoding="utf-8",
    )
    # Log locations are fixed by the code (no YAML key): the tests point cfg.config_dir at tmp_path.
    return SimpleNamespace(config_path=config_path, filters_dir=filters_dir,
                           log_path=tmp_path / "requests.log", logs_dir=tmp_path / "requests")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "config_dir", tmp_path)  # fixed log location -> tmp_path
    paths = build_paths(tmp_path)
    sent: list[dict] = []

    class FakeResponse:
        """A fake OpenAI-like API: answers simple 'a+b' sums found in the request."""

        status_code = 200

        def __init__(self, body: dict):
            self.body = body

        def json(self):
            parts = [str(m.get("content", "")) for m in self.body.get("messages", [])]
            parts.append(str(self.body.get("input", "")))
            match = re.search(r"(\d+)\s*\+\s*(\d+)", " ".join(parts))
            answer = str(int(match.group(1)) + int(match.group(2))) if match else "ok"
            return {"choices": [{"message": {"role": "assistant", "content": answer}}]}

    async def fake_refresh(engine, client):
        engine.models = ["model-a"]

    async def fake_run(self, client, job):
        sent.append(job.body)
        job.future.set_result(FakeResponse(job.body))
        job.done.set()

    monkeypatch.setattr(llm_proxy, "refresh_models", fake_refresh)
    monkeypatch.setattr(Engine, "run", fake_run)

    engine = Engine(name="fake", url="http://fake.invalid", api_key="", workers=1)
    app = create_app(engines={"fake": engine}, router_config=str(paths.config_path))
    return SimpleNamespace(
        sent=sent,
        app=app,
        config_path=paths.config_path,
        filters_dir=paths.filters_dir,
        log_path=paths.log_path,
        logs_dir=paths.logs_dir,
        client_for=lambda ip: TestClient(app, client=ip),
    )


def test_trusted_ip_bypasses_auth_without_filter(setup):
    with setup.client_for(CFG_TRUSTED_IP) as client:
        response = client.post("/v1/chat/completions", json=CFG_CHAT_BODY)
    assert response.status_code == 200
    assert setup.sent[-1] == {"model": "model-a", "messages": CFG_CHAT_BODY["messages"]}
    log = setup.log_path.read_text(encoding="utf-8")
    assert "bypass" in log
    assert "modified=no" in log
    assert "[user] hi" in log


def test_trusted_ip_with_known_key_is_identified(setup):
    body = {**CFG_CHAT_BODY, "user": "u"}
    with setup.client_for(CFG_TRUSTED_IP) as client:
        response = client.post("/v1/chat/completions", json=body, headers={"Authorization": "Bearer sk-alpha"})
    assert response.status_code == 200
    assert setup.sent[-1]["filtered"] is True
    assert "user" not in setup.sent[-1]
    log = (setup.logs_dir / "alpha.log").read_text(encoding="utf-8")
    assert "client=alpha" in log


def test_trusted_ip_with_unknown_key_still_bypasses(setup):
    with setup.client_for(CFG_TRUSTED_IP) as client:
        response = client.post("/v1/chat/completions", json=CFG_CHAT_BODY, headers={"Authorization": "Bearer nope"})
    assert response.status_code == 200
    log = setup.log_path.read_text(encoding="utf-8")
    assert "bypass" in log


def test_client_logs_are_readable_and_hide_ignored_fields(setup):
    body = {"model": "fake/model-a", "messages": [{"role": "user", "content": "salut\nmonde"}],
            "max_tokens": 64, "temperature": 0.7}
    with setup.client_for(CFG_REMOTE_IP) as client:
        assert client.post("/v1/chat/completions", json=body, headers={"Authorization": "Bearer sk-gamma"}).status_code == 200
        assert client.post("/v1/chat/completions", json=body, headers={"Authorization": "Bearer sk-delta"}).status_code == 200
    gamma_log = (setup.logs_dir / "gamma.log").read_text(encoding="utf-8")
    assert 'model: "fake/model-a"' in gamma_log
    assert "      [user] salut" in gamma_log
    assert "        monde" in gamma_log
    assert "max_tokens: 64" in gamma_log
    assert "temperature" in gamma_log.split("hidden:")[-1]
    delta_log = (setup.logs_dir / "delta.log").read_text(encoding="utf-8")
    assert "[user] salut" in delta_log
    hidden = delta_log.split("hidden:")[-1]
    assert all(name in hidden for name in ("model", "max_tokens", "temperature"))


def test_missing_or_invalid_key_returns_401(setup):
    with setup.client_for(CFG_REMOTE_IP) as client:
        missing = client.post("/v1/chat/completions", json=CFG_CHAT_BODY)
        invalid = client.post(
            "/v1/chat/completions", json=CFG_CHAT_BODY, headers={"Authorization": "Bearer nope"}
        )
    assert missing.status_code == 401
    assert invalid.status_code == 401
    assert "error" in invalid.json()


def test_client_filter_modifies_body_and_hides_unlisted_keys(setup):
    body = {**CFG_CHAT_BODY, "user": "secret-value", "temperature": 0.7}
    with setup.client_for(CFG_REMOTE_IP) as client:
        response = client.post(
            "/v1/chat/completions", json=body, headers={"Authorization": "Bearer sk-alpha"}
        )
    assert response.status_code == 200
    forwarded = setup.sent[-1]
    assert forwarded["filtered"] is True
    assert "user" not in forwarded
    assert forwarded["model"] == "model-a"
    log = (setup.logs_dir / "alpha.log").read_text(encoding="utf-8")
    assert "client=alpha" in log
    assert "modified=yes" in log
    assert "secret-value" not in log
    assert "hidden:" in log and "user" in log
    assert "client=alpha" not in setup.log_path.read_text(encoding="utf-8")


def test_filter_rewrites_2_plus_2_into_4_plus_4(setup):
    body = {"model": "fake/model-a", "messages": [{"role": "user", "content": "combien fait 2+2 ?"}]}
    with setup.client_for(CFG_REMOTE_IP) as client:
        response = client.post(
            "/v1/chat/completions", json=body, headers={"Authorization": "Bearer sk-calc"}
        )
    assert response.status_code == 200
    forwarded = setup.sent[-1]
    assert forwarded["messages"][0]["content"] == "combien fait 4+4 ?"
    assert "2+2" not in forwarded["messages"][0]["content"]
    assert response.json()["choices"][0]["message"]["content"] == "8"
    log = (setup.logs_dir / "calc.log").read_text(encoding="utf-8")
    assert "client=calc" in log
    assert "modified=yes" in log
    assert "[user] combien fait 2+2 ?" in log
    assert "[user] combien fait 4+4 ?" in log


def test_filter_rejection_returns_403(setup):
    body = {**CFG_CHAT_BODY, "messages": [{"role": "user", "content": "forbidden"}]}
    with setup.client_for(CFG_REMOTE_IP) as client:
        response = client.post(
            "/v1/chat/completions", json=body, headers={"Authorization": "Bearer sk-alpha"}
        )
    assert response.status_code == 403
    assert response.json()["error"]["message"] == "forbidden content"
    log = (setup.logs_dir / "alpha.log").read_text(encoding="utf-8")
    assert "REJECTED" in log


def test_missing_filter_file_is_generated_as_passthrough(setup):
    with setup.client_for(CFG_REMOTE_IP) as client:
        assert (setup.filters_dir / "gamma_filter.py").exists()
        response = client.post(
            "/v1/engines/fake/responses",
            json={"model": "model-a", "input": "hello"},
            headers={"Authorization": "Bearer sk-gamma"},
        )
    assert response.status_code == 200
    assert setup.sent[-1] == {"model": "model-a", "input": "hello"}


def test_named_engine_routes_are_filtered_too(setup):
    with setup.client_for(CFG_REMOTE_IP) as client:
        response = client.post(
            "/v1/engines/fake/chat/completions",
            json={"model": "model-a", "messages": [], "user": "u"},
            headers={"Authorization": "Bearer sk-alpha"},
        )
    assert response.status_code == 200
    assert setup.sent[-1]["filtered"] is True
    assert "user" not in setup.sent[-1]


def _app_with_config(tmp_path, text: str, monkeypatch):
    monkeypatch.setattr(cfg, "config_dir", tmp_path)  # fixed log location -> tmp_path
    path = tmp_path / "router.yaml"
    path.write_text(text, encoding="utf-8")
    return create_app(engines={}, router_config=str(path))


def _expect_startup_exit(app, match: str) -> None:
    async def startup():
        async with app.router.lifespan_context(app):
            pass

    with pytest.raises(SystemExit, match=match):
        asyncio.run(startup())


def test_malformed_yaml_refuses_startup(tmp_path, monkeypatch):
    app = _app_with_config(tmp_path, "clients: [unclosed", monkeypatch)
    _expect_startup_exit(app, "router_filter")


def test_default_filters_dir_and_request_logs(tmp_path, monkeypatch):
    # Log locations are fixed by the code: <conf dir>/requests/<machine>.log + <conf dir>/requests.log.
    monkeypatch.setattr(cfg, "project_dir", tmp_path)
    monkeypatch.setattr(cfg, "config_dir", tmp_path)
    path = tmp_path / "router.yaml"
    path.write_text("clients: {}\n", encoding="utf-8")
    router = RouterFilter(str(path))
    assert router.filters_dir == tmp_path / "filters"
    assert (tmp_path / "filters").is_dir()
    assert router.logs_dir == tmp_path / "requests"
    assert (tmp_path / "requests").is_dir()
    assert (tmp_path / "requests.log").exists()


def test_client_without_api_key_refuses_startup(tmp_path, monkeypatch):
    filters = tmp_path / "filters"
    filters.mkdir()
    app = _app_with_config(tmp_path, f"filters_dir: {filters}\nclients:\n  a:\n    filter: []\n", monkeypatch)
    _expect_startup_exit(app, "api_key")


def test_filter_without_handle_refuses_startup(tmp_path, monkeypatch):
    filters = tmp_path / "filters"
    filters.mkdir()
    (filters / "a_filter.py").write_text("x = 1\n", encoding="utf-8")
    app = _app_with_config(
        tmp_path, f"filters_dir: {filters}\nclients:\n  a:\n    api_key: k\n", monkeypatch
    )
    _expect_startup_exit(app, "handle")


def test_router_filter_can_be_built_directly(tmp_path, monkeypatch):
    monkeypatch.setattr(cfg, "config_dir", tmp_path)
    paths = build_paths(tmp_path)
    router = RouterFilter(str(paths.config_path))
    assert set(router.by_key) == {"sk-alpha", "sk-calc", "sk-gamma", "sk-delta"}
    assert (paths.filters_dir / "gamma_filter.py").exists()
    assert (paths.logs_dir / "gamma.log").exists()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))