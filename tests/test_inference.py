import json
import os
import sys

import httpx
import pytest

PROXY_URL = os.environ.get("PROXY_URL", "http://127.0.0.1:48001")
LONG_PROMPT = "Explique en détail, en au moins cinq paragraphes, le fonctionnement d'un moteur d'inférence pour modèles de langage."
SHORT_PROMPT = "Combien font 17 + 25 ? Réponds uniquement par le chiffre."
MIN_LONG_LENGTH = 800


def get(path: str) -> httpx.Response:
    """Send a GET request to the proxy."""
    return httpx.get(f"{PROXY_URL}{path}", timeout=60)


def post(path: str, body: dict, stream: bool = False) -> httpx.Response:
    """Send a POST request to the proxy with a JSON body."""
    if stream:
        return httpx.stream("POST", f"{PROXY_URL}{path}", json=body, timeout=None)
    return httpx.post(f"{PROXY_URL}{path}", json=body, timeout=300)


def active_engines() -> list[str]:
    """Return the names of the active engines reported by the proxy."""
    return get("/v1/engines").json()["data"]


def pick_model(engine: str) -> str:
    """Choose the model used for tests: default_model if set, else the first model of the engine."""
    body = get(f"/v1/engines/{engine}/models").json()
    return body["default_model"] or body["data"][0]["id"]


ENGINES = active_engines()


def test_engines_endpoint_lists_active_engines():
    """The engines endpoint returns a count matching the names list."""
    body = get("/v1/engines").json()
    assert body["object"] == "list"
    assert body["count"] == len(body["data"])
    assert body["count"] >= 1


@pytest.mark.parametrize("engine", ENGINES)
def test_engine_models_endpoint(engine):
    """Each active engine exposes its models, and a model is available for tests."""
    response = get(f"/v1/engines/{engine}/models")
    assert response.status_code == 200
    body = response.json()
    assert body["data"], f"{engine} has no model"
    assert pick_model(engine) in [m["id"] for m in body["data"]]


def test_unknown_engine_returns_404():
    """An unknown engine name is rejected in OpenAI error format."""
    response = post("/v1/engines/unknown/chat/completions", {"model": "x", "messages": []})
    assert response.status_code == 404
    assert "error" in response.json()


@pytest.mark.parametrize("engine", ENGINES)
def test_engine_chat_completion(engine):
    """A simple chat request through the engine endpoint returns a completion."""
    model = pick_model(engine)
    response = post(
        f"/v1/engines/{engine}/chat/completions",
        {"model": model, "messages": [{"role": "user", "content": "Dis bonjour en un mot."}], "max_tokens": 256},
    )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"]


@pytest.mark.parametrize("engine", ENGINES)
def test_engine_chat_short_answer(engine):
    """A deterministic short question returns the expected answer."""
    model = pick_model(engine)
    response = post(
        f"/v1/engines/{engine}/chat/completions",
        {
            "model": model,
            "messages": [{"role": "user", "content": SHORT_PROMPT}],
            "temperature": 0,
            "max_tokens": 256,
        },
    )
    assert response.status_code == 200
    assert "42" in response.json()["choices"][0]["message"]["content"]


@pytest.mark.parametrize("engine", ENGINES)
def test_engine_chat_long_answer(engine):
    """A long non-streamed answer is long enough and ends normally."""
    model = pick_model(engine)
    response = post(
        f"/v1/engines/{engine}/chat/completions",
        {
            "model": model,
            "messages": [{"role": "user", "content": LONG_PROMPT}],
            "temperature": 0,
            "max_tokens": 800,
        },
    )
    assert response.status_code == 200
    choice = response.json()["choices"][0]
    assert len(choice["message"]["content"]) >= MIN_LONG_LENGTH
    assert choice["finish_reason"] in ("stop", "length")


@pytest.mark.parametrize("engine", ENGINES)
def test_engine_chat_completion_rejects_missing_model(engine):
    """Without model in the body, the proxy returns 400 even if a default exists for tests."""
    response = post(
        f"/v1/engines/{engine}/chat/completions",
        {"messages": [{"role": "user", "content": "bonjour"}]},
    )
    assert response.status_code == 400
    assert "error" in response.json()


@pytest.mark.parametrize("engine", ENGINES)
def test_routed_chat_completion(engine):
    """The prefixed model on /v1/chat/completions routes to the right engine."""
    model = pick_model(engine)
    response = post(
        "/v1/chat/completions",
        {"model": f"{engine}/{model}", "messages": [{"role": "user", "content": "Dis bonjour en un mot."}], "max_tokens": 256},
    )
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"]


def test_routed_chat_rejects_missing_model():
    """Without model, /v1/chat/completions returns 400 in OpenAI error format."""
    response = post("/v1/chat/completions", {"messages": [{"role": "user", "content": "bonjour"}]})
    assert response.status_code == 400
    assert "error" in response.json()


def test_routed_chat_rejects_unknown_model():
    """An unknown prefixed model returns 404 in OpenAI error format."""
    response = post("/v1/chat/completions", {"model": "nope/nope", "messages": []})
    assert response.status_code == 404
    assert "error" in response.json()


@pytest.mark.parametrize("engine", ENGINES)
def test_engine_chat_streaming_long(engine):
    """A long streamed answer delivers several chunks, a long assembled text, and the end marker."""
    model = pick_model(engine)
    body = {
        "model": model,
        "messages": [{"role": "user", "content": LONG_PROMPT}],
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
    assert len(text) >= MIN_LONG_LENGTH
    assert done


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
