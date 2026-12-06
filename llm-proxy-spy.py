import json
import logging
import time
import uuid
from pathlib import Path
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from ollama import Client

from common.conf_manager import cfg

OLLAMA_HOST = "http://192.168.0.16:11434"
PORT = 38080
FORWARD_MODEL = "qwen2.5:7b-instruct"
ACTIVITY_FILE = Path("/tmp/activity.lock")
MAX_BODY_LOG = 0

STRIP_SYSTEM_PROMPT = False
FORCE_SYSTEM_PROMPT = ""
PROMPT_REPLACEMENTS = {}

ollama = Client(host=OLLAMA_HOST)

logger = logging.getLogger(__name__)
app = FastAPI()


def pretty_request(body: dict) -> str:
    lines = [
        "=" * 60,
        f"REQUEST model={body.get('model')} stream={body.get('stream', False)}",
    ]
    tools = body.get("tools") or []
    names = [t.get("function", {}).get("name", "?") for t in tools]
    lines.append(f"  tools({len(names)}): {', '.join(names) if names else '-'}")
    for m in body.get("messages", []):
        content = m.get("content") or ""
        if isinstance(content, list):
            content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
        lines.append(f"  [{m.get('role')}]")
        for line in str(content).splitlines() or [""]:
            lines.append(f"      {line}")
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function", {})
            lines.append(f"      -> tool_call {fn.get('name')} {fn.get('arguments')}")
    return "\n".join(lines)

def pretty_response(label: str, text=None, tool_calls=None) -> str:
    lines = ["-" * 60, f"RESPONSE {label}"]
    if text:
        lines.append(f"  text: {text}")
    for tc in tool_calls or []:
        fn = tc.get("function", {})
        lines.append(f"  tool_call {fn.get('name')} {fn.get('arguments')}")
    lines.append("=" * 60)
    return "\n".join(lines)

def now():
    return int(time.time())


class SpyMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        chunks = []
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        body_bytes = b"".join(chunks)

        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        path = scope["path"]
        client = scope["client"][0] if scope.get("client") else None

        try:
            body_json = json.loads(body_bytes) if body_bytes else None
        except Exception:
            body_json = None

        logger.info(f">>> {scope['method']} {path} [{headers.get('content-type')}] "
                    f"{len(body_bytes)}B from {client}")
        logger.info(f"    query: {scope.get('query_string', b'').decode('latin-1')}")
        logger.info(f"    headers: {json.dumps(headers, ensure_ascii=False)}")
        if body_json is not None:
            logger.info(f"    body: {pretty_request(body_json)}")
        elif body_bytes:
            logger.info(f"    body (raw): {body_bytes.decode('utf-8', 'replace')}")

        ACTIVITY_FILE.write_text("")

        replayed = False

        async def replay_receive():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": body_bytes, "more_body": False}
            return await receive()

        status = {"code": None}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        await self.app(scope, replay_receive, send_wrapper)
        logger.info(f"<<< {status['code']} {path}")


app.add_middleware(SpyMiddleware)


def clean_messages(messages: list) -> list:
    cleaned = []
    for m in messages:
        role = m.get("role")
        content = m.get("content")
        if content is None:
            content = ""
        if isinstance(content, list):
            content = " ".join(p.get("text", "") for p in content if isinstance(p, dict))
        if role == "system" and STRIP_SYSTEM_PROMPT:
            continue
        for old, new in PROMPT_REPLACEMENTS.items():
            content = content.replace(old, new)
        msg = {"role": role, "content": content.strip()}
        if role == "tool":
            if m.get("name"):
                msg["name"] = m["name"]
            if m.get("tool_call_id"):
                msg["tool_call_id"] = m["tool_call_id"]
        if role == "assistant" and m.get("tool_calls"):
            calls = []
            for tc in m["tool_calls"]:
                fn = tc.get("function", {})
                args = fn.get("arguments", {})
                if isinstance(args, str):
                    try:
                        args = json.loads(args) if args else {}
                    except Exception:
                        args = {}
                calls.append({"function": {"name": fn.get("name", ""), "arguments": args}})
            msg["tool_calls"] = calls
        cleaned.append(msg)
    if FORCE_SYSTEM_PROMPT:
        cleaned = [m for m in cleaned if m["role"] != "system"]
        cleaned.insert(0, {"role": "system", "content": FORCE_SYSTEM_PROMPT})
    return cleaned


KEEP_TOOL_PREFIXES = ("ext_", "animation_select_action_tags")

def clean_tools(tools):
    if not tools:
        return None
    kept = [t for t in tools
            if t.get("function", {}).get("name", "").startswith(KEEP_TOOL_PREFIXES)]
    return kept or None

def map_options(body: dict) -> dict:
    mapping = {
        "temperature": "temperature",
        "top_p": "top_p",
        "top_k": "top_k",
        "max_tokens": "num_predict",
        "max_completion_tokens": "num_predict",
        "num_predict": "num_predict",
        "seed": "seed",
        "stop": "stop",
        "frequency_penalty": "frequency_penalty",
        "presence_penalty": "presence_penalty",
    }
    opts = {ok: body[k] for k, ok in mapping.items() if body.get(k) is not None}
    opts["num_ctx"] = 16384
    return opts

def to_openai_tool_calls(tool_calls):
    out = []
    for i, tc in enumerate(tool_calls or []):
        fn = tc["function"]
        out.append({
            "index": i,
            "id": f"call_{uuid.uuid4().hex[:24]}",
            "type": "function",
            "function": {"name": fn["name"],
                         "arguments": json.dumps(dict(fn["arguments"]), ensure_ascii=False)},
        })
    return out


@app.get("/v1/models")
@app.get("/models")
def list_models():
    items = []
    for m in ollama.list()["models"]:
        items.append({"id": m["model"], "object": "model", "created": now(), "owned_by": "ollama"})
    return {"object": "list", "data": items}


@app.get("/v1/models/{model_id}")
def get_model(model_id: str):
    return {"id": model_id, "object": "model", "created": now(), "owned_by": "ollama"}


@app.post("/v1/chat/completions")
@app.post("/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    logger.info("REQUEST_BODY %s", json.dumps(body, ensure_ascii=False))
    requested_model = body.get("model", "?")
    messages = clean_messages(body.get("messages", []))
    tools = clean_tools(body.get("tools"))
    options = map_options(body)
    stream = bool(body.get("stream", False))
    fmt = None
    rf = body.get("response_format")
    if isinstance(rf, dict):
        if rf.get("type") == "json_object":
            fmt = "json"
        elif rf.get("type") == "json_schema":
            fmt = (rf.get("json_schema") or {}).get("schema") or "json"
    logger.info(f"Chat: requested={requested_model!r} -> used={FORWARD_MODEL!r}, "
                f"stream={stream}, tools={len(tools) if tools else 0}, options={options}")
    logger.info(pretty_request({"model": requested_model, "messages": messages, "tools": tools or []}))
    logger.info(f"Response format: {fmt}")

    cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"

    if stream:
        def gen():
            full = []
            sent_tools = False
            try:
                first = {"id": cid, "object": "chat.completion.chunk", "created": now(),
                         "model": requested_model,
                         "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""},
                                      "finish_reason": None}]}
                yield f"data: {json.dumps(first)}\n\n"
                for chunk in ollama.chat(model=FORWARD_MODEL, messages=messages,
         options=options, stream=True, format=fmt, tools=tools):
                    msg = chunk["message"]
                    piece = msg.get("content") or ""
                    if piece:
                        full.append(piece)
                        data = {"id": cid, "object": "chat.completion.chunk", "created": now(),
                                "model": requested_model,
                                "choices": [{"index": 0, "delta": {"content": piece},
                                             "finish_reason": None}]}
                        yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
                    if msg.get("tool_calls"):
                        sent_tools = True
                        tcs = to_openai_tool_calls(msg["tool_calls"])
                        logger.info(pretty_response("Tool Calls", tool_calls=tcs))
                        data = {"id": cid, "object": "chat.completion.chunk", "created": now(),
                                "model": requested_model,
                                "choices": [{"index": 0, "delta": {"tool_calls": tcs},
                                             "finish_reason": None}]}
                        yield f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
                end = {"id": cid, "object": "chat.completion.chunk", "created": now(),
                       "model": requested_model,
                       "choices": [{"index": 0, "delta": {},
                                    "finish_reason": "tool_calls" if sent_tools else "stop"}]}
                yield f"data: {json.dumps(end)}\n\n"
                logger.info(pretty_response("Stream Reply", text="".join(full)))
            except Exception as e:
                logger.error(f"Stream error: {e}")
                yield f"data: {json.dumps({'error': str(e)})}\n\n"
            yield "data: [DONE]\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")

    try:
        resp = ollama.chat(model=FORWARD_MODEL, messages=messages, options=options,
                   format=fmt, tools=tools)
    except Exception as e:
        logger.error(f"Ollama error: {e}")
        return JSONResponse(status_code=500, content={"error": {"message": str(e), "type": "server_error"}})

    msg = resp["message"]
    out_msg = {"role": "assistant", "content": msg.get("content") or None}
    finish = "stop"
    if msg.get("tool_calls"):
        out_msg["tool_calls"] = to_openai_tool_calls(msg["tool_calls"])
        finish = "tool_calls"
        logger.info(pretty_response("Tool Calls", tool_calls=out_msg["tool_calls"]))
    logger.info(pretty_response("Reply", text=msg.get("content")))
    pt = resp.get("prompt_eval_count", 0) or 0
    ct = resp.get("eval_count", 0) or 0
    return {
        "id": cid, "object": "chat.completion", "created": now(), "model": requested_model,
        "choices": [{"index": 0, "message": out_msg, "finish_reason": finish}],
        "usage": {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct},
    }


@app.post("/v1/completions")
@app.post("/completions")
async def completions(request: Request):
    body = await request.json()
    prompt = body.get("prompt", "")
    if isinstance(prompt, list):
        prompt = "\n".join(map(str, prompt))
    for old, new in PROMPT_REPLACEMENTS.items():
        prompt = prompt.replace(old, new)
    messages = [{"role": "user", "content": prompt}]
    if FORCE_SYSTEM_PROMPT:
        messages.insert(0, {"role": "system", "content": FORCE_SYSTEM_PROMPT})
    try:
        resp = ollama.chat(model=FORWARD_MODEL, messages=messages, options=map_options(body))
    except Exception as e:
        logger.error(f"Completion error: {e}")
        return JSONResponse(status_code=500, content={"error": {"message": str(e)}})
    logger.info(pretty_response("Completion Reply", text=resp["message"]["content"]))
    return {
        "id": f"cmpl-{uuid.uuid4().hex[:24]}", "object": "text_completion", "created": now(),
        "model": body.get("model", FORWARD_MODEL),
        "choices": [{"index": 0, "text": resp["message"]["content"], "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


@app.post("/v1/embeddings")
async def embeddings(request: Request):
    body = await request.json()
    inp = body.get("input", "")
    inputs = inp if isinstance(inp, list) else [inp]
    data = []
    for i, text in enumerate(inputs):
        try:
            emb = ollama.embeddings(model=FORWARD_MODEL, prompt=str(text))["embedding"]
        except Exception as e:
            logger.error(f"Embedding error: {e}")
            emb = []
        data.append({"object": "embedding", "index": i, "embedding": emb})
    return {"object": "list", "data": data, "model": body.get("model", FORWARD_MODEL),
            "usage": {"prompt_tokens": 0, "total_tokens": 0}}


@app.post("/v1/audio/transcriptions")
async def audio_transcriptions():
    logger.warning("Audio transcription received (not implemented, empty response)")
    return {"text": ""}


@app.api_route("/{full_path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
async def catch_all(full_path: str, request: Request):
    logger.warning(f"UNKNOWN ENDPOINT: {request.method} /{full_path}")
    return JSONResponse(status_code=404, content={
        "error": {"message": f"Unknown endpoint /{full_path}", "type": "invalid_request_error"}
    })


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=PORT)
