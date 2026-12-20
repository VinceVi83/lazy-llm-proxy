"""Live inference tests against the running proxy: engines, chat, streaming and router auth."""

import ipaddress
import json
import re
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest
import yaml

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from common.conf_manager import cfg

# LLM proxy port comes from cfg (deployment-dependent).
CFG_PROXY_URL = f"http://127.0.0.1:{cfg.common.llm_gateway.port}"
CFG_LONG_PROMPT = "Explique en détail, en au moins cinq paragraphes, le fonctionnement d'un moteur d'inférence pour modèles de langage."
CFG_SHORT_PROMPT = "Combien font 17 + 25 ? Réponds uniquement par le chiffre."
CFG_CALC_PROMPT = "Combien font 2+2 ? Réponds uniquement par le chiffre."
CFG_MIN_LONG_LENGTH = 800
CFG_PROJECT_ROOT = Path(__file__).resolve().parent.parent
CFG_ROUTER_CONFIG_PATH = CFG_PROJECT_ROOT / "router.yaml"


def get(path: str, base_url: str | None = None) -> httpx.Response:
    return httpx.get(f"{base_url or CFG_PROXY_URL}{path}", timeout=60)


def post(
    path: str,
    body: dict,
    stream: bool = False,
    base_url: str | None = None,
    headers: dict | None = None,
) -> httpx.Response:
    base = base_url or CFG_PROXY_URL
    if stream:
        return httpx.stream("POST", f"{base}{path}", json=body, timeout=None, headers=headers)
    return httpx.post(f"{base}{path}", json=body, timeout=300, headers=headers)


def active_engines() -> list[str]:
    return get("/v1/engines").json()["data"]


def pick_model(engine: str) -> str:
    body = get(f"/v1/engines/{engine}/models").json()
    return body["default_model"] or body["data"][0]["id"]


ENGINES = active_engines()


def test_engines_endpoint_lists_active_engines():
    body = get("/v1/engines").json()
    assert body["object"] == "list"
    assert body["count"] == len(body["data"])
    assert body["count"] >= 1


@pytest.mark.parametrize("engine", ENGINES)
def test_engine_models_endpoint(engine):
    response = get(f"/v1/engines/{engine}/models")
    assert response.status_code == 200
    body = response.json()
    assert body["data"], f"{engine} has no model"
    assert pick_model(engine) in [m["id"] for m in body["data"]]


def test_unknown_engine_returns_404():
    response = post("/v1/engines/unknown/chat/completions", {"model": "x", "messages": []})
    assert response.status_code == 404
    assert "error" in response.json()


@pytest.mark.parametrize("engine", ENGINES)
def test_engine_chat_completion(engine):
    model = pick_model(engine)
    response = post(
        f"/v1/engines/{engine}/chat/completions",
        {"model": model, "messages": [{"role": "user", "content": "Dis bonjour en un mot."}], "max_tokens": 256},
    )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"]


@pytest.mark.parametrize("engine", ENGINES)
def test_engine_chat_short_answer(engine):
    model = pick_model(engine)
    response = post(
        f"/v1/engines/{engine}/chat/completions",
        {
            "model": model,
            "messages": [{"role": "user", "content": CFG_SHORT_PROMPT}],
            "temperature": 0,
            "max_tokens": 256,
        },
    )
    assert response.status_code == 200
    assert "42" in response.json()["choices"][0]["message"]["content"]


@pytest.mark.parametrize("engine", ENGINES)
def test_engine_chat_long_answer(engine):
    model = pick_model(engine)
    response = post(
        f"/v1/engines/{engine}/chat/completions",
        {
            "model": model,
            "messages": [{"role": "user", "content": CFG_LONG_PROMPT}],
            "temperature": 0,
            "max_tokens": 800,
        },
    )
    assert response.status_code == 200
    choice = response.json()["choices"][0]
    assert len(choice["message"]["content"]) >= CFG_MIN_LONG_LENGTH
    assert choice["finish_reason"] in ("stop", "length")


@pytest.mark.parametrize("engine", ENGINES)
def test_engine_chat_completion_rejects_missing_model(engine):
    response = post(
        f"/v1/engines/{engine}/chat/completions",
        {"messages": [{"role": "user", "content": "bonjour"}]},
    )
    assert response.status_code == 400
    assert "error" in response.json()


@pytest.mark.parametrize("engine", ENGINES)
def test_routed_chat_completion(engine):
    model = pick_model(engine)
    response = post(
        "/v1/chat/completions",
        {"model": f"{engine}/{model}", "messages": [{"role": "user", "content": "Dis bonjour en un mot."}], "max_tokens": 256},
    )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"]


def test_routed_chat_rejects_missing_model():
    response = post("/v1/chat/completions", {"messages": [{"role": "user", "content": "bonjour"}]})
    assert response.status_code == 400
    assert "error" in response.json()


def test_routed_chat_rejects_unknown_model():
    response = post("/v1/chat/completions", {"model": "nope/nope", "messages": []})
    assert response.status_code == 404
    assert "error" in response.json()


@pytest.mark.parametrize("engine", ENGINES)
def test_engine_chat_streaming_long(engine):
    model = pick_model(engine)
    body = {
        "model": model,
        "messages": [{"role": "user", "content": CFG_LONG_PROMPT}],
        "stream": True,
        "temperature": 0,
        "max_tokens": 800,
    }
    chunks = 0
    done = False
    text = ""
    with post(f"/v1/engines/{engine}/chat/completions", body, stream=True) as response:
        assert response.status_code == 200
        for line in response.iter_lines():
            if not line.startswith("data: "):
                continue
            payload = line[len("data: "):]
            if payload == "[DONE]":
                done = True
                break
            data = json.loads(payload)
            delta = data["choices"][0].get("delta", {})
            text += delta.get("content") or ""
            chunks += 1
    assert chunks > 1
    assert len(text) >= CFG_MIN_LONG_LENGTH
    assert done


def load_router_config() -> dict:
    return yaml.safe_load(CFG_ROUTER_CONFIG_PATH.read_text(encoding="utf-8")) or {}


def local_ipv4_addresses() -> list[str]:
    try:
        listing = subprocess.run(
            ["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True, timeout=5
        ).stdout
        addresses = re.findall(r"inet (\d+\.\d+\.\d+\.\d+)/", listing)
    except (OSError, subprocess.SubprocessError):
        addresses = []
    if not addresses:
        try:
            addresses = socket.gethostbyname_ex(socket.gethostname())[2]
        except OSError:
            addresses = []
    return addresses


def untrusted_base_url() -> str | None:
    parsed = urlparse(CFG_PROXY_URL)
    if parsed.hostname not in ("127.0.0.1", "localhost"):
        return None
    trusted = [
        ipaddress.ip_network(item, strict=False)
        for item in load_router_config().get("trusted_ips") or []
    ]
    port = parsed.port or 80
    for candidate in local_ipv4_addresses():
        address = ipaddress.ip_address(candidate)
        if address.is_loopback or any(address in net for net in trusted):
            continue
        url = f"http://{candidate}:{port}"
        try:
            probe = post("/v1/chat/completions", {"model": "nope/nope", "messages": []}, base_url=url)
        except httpx.HTTPError:
            continue
        if probe.status_code == 401:
            return url
    return None


def request_log_text() -> str:
    """Global bypass request log (~/Documents/<project>/requests.log — fixed location); '' when absent."""
    path = cfg.config_dir / "requests.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def client_log_text(name: str) -> str:
    """Per-client request log (~/Documents/<project>/requests/<machine_name>.log); '' when absent."""
    path = cfg.config_dir / "requests" / f"{name}.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


def test_router_trusted_ip_bypasses_without_api_key():
    engine = ENGINES[0]
    response = post(
        "/v1/chat/completions",
        {
            "model": f"{engine}/{pick_model(engine)}",
            "messages": [{"role": "user", "content": CFG_SHORT_PROMPT}],
            "temperature": 0,
        },
    )
    assert response.status_code == 200
    assert "42" in response.json()["choices"][0]["message"]["content"]
    log = request_log_text()
    if log:
        assert "bypass" in log


def test_router_trusted_ip_with_unknown_key_still_bypasses():
    # An unknown key never identifies a client: the trusted IP keeps bypassing auth and the filter.
    # (A known key from a trusted IP now identifies that client — covered by the unit tests.)
    response = post(
        "/v1/chat/completions",
        {"model": "nope/nope", "messages": []},
        headers={"Authorization": "Bearer bogus-key"},
    )
    assert response.status_code == 404
    assert "error" in response.json()


def test_router_untrusted_ip_without_key_returns_401():
    base = untrusted_base_url()
    if base is None:
        pytest.fail("no untrusted local IP: no interface outside trusted_ips")
    body = {"model": "nope/nope", "messages": []}
    missing = post("/v1/chat/completions", body, base_url=base)
    invalid = post(
        "/v1/chat/completions", body, base_url=base, headers={"Authorization": "Bearer nope"}
    )
    assert missing.status_code == 401
    assert invalid.status_code == 401
    assert "error" in invalid.json()


def test_router_untrusted_ip_with_valid_key_reaches_engine():
    base = untrusted_base_url()
    if base is None:
        pytest.fail("no untrusted local IP: no interface outside trusted_ips")
    clients = load_router_config().get("clients") or {}
    if not clients:
        pytest.fail("no client configured in router.yaml")
    name, entry = next(iter(clients.items()))
    api_key = str(entry.get("api_key") or "")
    if not api_key:
        pytest.fail("first client has no api_key in router.yaml")
    engine = ENGINES[0]
    response = post(
        "/v1/chat/completions",
        {
            "model": f"{engine}/{pick_model(engine)}",
            "messages": [{"role": "user", "content": CFG_SHORT_PROMPT}],
            "temperature": 0,
        },
        base_url=base,
        headers={"Authorization": f"Bearer {api_key}"},
    )
    assert response.status_code == 200
    assert "42" in response.json()["choices"][0]["message"]["content"]
    log = client_log_text(name)
    if log:
        assert f"client={name}" in log


def test_router_filter_rewrites_2_plus_2_prompt():
    base = untrusted_base_url()
    if base is None:
        pytest.fail("no untrusted local IP: no interface outside trusted_ips")
    entry = (load_router_config().get("clients") or {}).get("calc") or {}
    api_key = str(entry.get("api_key") or "")
    if not api_key:
        pytest.fail("no 'calc' client with api_key in router.yaml")
    engine = ENGINES[0]
    response = post(
        "/v1/chat/completions",
        {
            "model": f"{engine}/{pick_model(engine)}",
            "messages": [{"role": "user", "content": CFG_CALC_PROMPT}],
            "temperature": 0,
        },
        base_url=base,
        headers={"Authorization": f"Bearer {api_key}"},
    )
    assert response.status_code == 200
    content = response.json()["choices"][0]["message"]["content"]
    assert "8" in content
    log = client_log_text("calc")
    if log:
        assert "client=calc" in log
        assert "4+4" in log


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
