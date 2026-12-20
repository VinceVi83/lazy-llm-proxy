"""Raspberry Pi side proxy: forwards requests to the AI PC and wakes it up via Wake-on-LAN."""

import asyncio
import logging
import os
import socket
import time
from contextlib import asynccontextmanager

import httpx
import websockets
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import Response, JSONResponse, StreamingResponse

import openai_audio
from common.conf_manager import cfg

logger = logging.getLogger(__name__)

READINESS_PATH = "/v1/models"
CFG_HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
                  "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length"}
FWD_AUTH_HEADERS = ("authorization", "x-api-key", "api-key", "openai-beta")

class WakeManager:
    """Tracks the AI PC: TCP checks, WOL magic packets every 5s while it sleeps, post-wake readiness."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.waking = False
        self.wake_started = 0.0
        self.last_wol = 0.0
        self.logged = set()
        self.need_post_wake = False

    def _tcp_check_once(self):
        try:
            with socket.create_connection((cfg.common.llm_gateway.server_ip, cfg.common.llm_gateway.server_port), timeout=1.0):
                return True
        except OSError:
            return False

    async def is_up(self):
        for _ in range(2):
            if await asyncio.to_thread(self._tcp_check_once):
                return True
        return False

    def _send_wol(self):
        mac = cfg.common.llm_gateway.server_mac.replace(":", "").replace("-", "")
        if len(mac) != 12:
            raise ValueError(f"Invalid MAC: {cfg.common.llm_gateway.server_mac}")
        packet = b"\xff" * 6 + bytes.fromhex(mac) * 16
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.sendto(packet, ("255.255.255.255", 9))

    async def _post_wake(self):
        self.need_post_wake = False
        self.waking = False
        self.logged.clear()
        async with httpx.AsyncClient(timeout=5) as client:
            try:
                r = await client.get(f"http://{cfg.common.llm_gateway.server_ip}:{cfg.common.llm_gateway.server_port}{READINESS_PATH}")
                logger.info("Readiness %s -> %s", READINESS_PATH, r.status_code)
            except httpx.HTTPError as e:
                logger.warning("Readiness check failed: %s", e)
            activity_port = getattr(cfg.common.llm_gateway, "activity_port", None) or cfg.common.llm_gateway.server_port
            try:
                r = await client.post(f"http://{cfg.common.llm_gateway.server_ip}:{activity_port}/wol-ack")
                r.raise_for_status()
                logger.info("wol-ack sent")
            except httpx.HTTPError as e:
                logger.info("wol-ack failed (non bloquant): %s", e)

    async def ensure_up(self):
        if await self.is_up():
            if self.need_post_wake:
                async with self.lock:
                    if self.need_post_wake:
                        await self._post_wake()
            return True
        now = time.time()
        if not self.waking:
            self.waking = True
            self.wake_started = now
            self.logged.clear()
            self.need_post_wake = True
            logger.info("PC AI unreachable, starting WOL")
        elapsed = now - self.wake_started
        for threshold in (30, 60, 90):
            if elapsed >= threshold and threshold not in self.logged:
                self.logged.add(threshold)
                logger.warning("PC AI still not up after %ss", threshold)
        if now - self.last_wol >= 5:
            self.last_wol = now
            await asyncio.to_thread(self._send_wol)
            logger.info("WOL packet sent")
        return False


wake = WakeManager()
whisper_engine = None

AUDIO_MODE = "reject"
RETRY_AFTER = 60


def is_audio_path(path: str) -> bool:
    return any(path.startswith(p) for p in ("/v1/audio/", "/v1/realtime")) or path == "/v1/models" and AUDIO_MODE == "local"


def not_ready_response():
    return JSONResponse(
        status_code=503,
        headers={"Retry-After": str(RETRY_AFTER)},
        content={"error": {"message": f"PC AI need to boot, wait {RETRY_AFTER}s to retry",
                           "type": "pc_waking_up"}},
    )


@asynccontextmanager
async def lifespan(app):
    global whisper_engine
    mode = getattr(cfg.common.llm_gateway, "mode", None)
    logger.info("Deployment mode from config: %s", mode or "unset")
    if mode == "pc":
        logger.warning("llm_gateway.mode is 'pc' but this is the Pi-side proxy — "
                       "re-run linux/rpi/install.sh to stamp 'rpi'")
    if AUDIO_MODE == "local":
        from whisper_engine import WhisperEngine
        whisper_engine = await asyncio.to_thread(WhisperEngine, cfg.whisper.mode, cfg.whisper.lang)
        openai_audio.set_engine_getter(lambda: whisper_engine)
        logger.info("Audio mode=local: embedded Whisper active")
    app.state.http = httpx.AsyncClient(
        base_url=f"http://{cfg.common.llm_gateway.server_ip}:{cfg.common.llm_gateway.server_port}",
        timeout=httpx.Timeout(120.0, connect=5.0),
    )
    # STT reads are as long as LLM ones: a transcription (cold engine, long
    # audio) can outlive a short timeout — cutting it here would answer the
    # device with the misleading 503 "PC AI need to boot".
    app.state.http_stt = httpx.AsyncClient(
        base_url=f"http://{cfg.common.llm_gateway.server_ip}:{cfg.common.llm_gateway.stt_port}",
        timeout=httpx.Timeout(120.0, connect=5.0),
    )
    try:
        yield
    finally:
        await app.state.http.aclose()
        await app.state.http_stt.aclose()
        if whisper_engine is not None:
            whisper_engine.unload()


app = FastAPI(title="AI Proxy", lifespan=lifespan)


@app.get("/proxy-health")
def proxy_health():
    return {"status": "ok", "audio_mode": AUDIO_MODE,
            "mode": getattr(cfg.common.llm_gateway, "mode", None)}


async def _whisper_models(client: httpx.AsyncClient):
    """Whisper entries from the STT side; empty list when it cannot be reached."""
    try:
        # Short per-request timeout: the merged model list must stay fast even
        # when the STT side answers slowly (transcriptions get the long one).
        resp = await client.get("/v1/models", timeout=10.0)
        resp.raise_for_status()
        return resp.json().get("data", [])
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("Whisper models unreachable, listing LLM models only: %s", e)
        return []


@app.get("/v1/models")
async def merged_models(request: Request):
    """Gateway LLM models merged with the whisper entries, deduplicated by id."""
    if not await wake.ensure_up():
        return not_ready_response()
    client: httpx.AsyncClient = request.app.state.http
    try:
        resp = await client.get("/v1/models")
        resp.raise_for_status()
        data = resp.json().get("data", [])
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("Models forward failed: %s", e)
        return not_ready_response()
    if AUDIO_MODE == "local":
        whisper_data = openai_audio.list_models()["data"]
    else:
        whisper_data = await _whisper_models(request.app.state.http_stt)
    seen = set()
    merged = []
    for model in data + whisper_data:
        if model.get("id") in seen:
            continue
        seen.add(model.get("id"))
        merged.append(model)
    return JSONResponse({"object": "list", "data": merged})


if AUDIO_MODE == "local":
    app.include_router(openai_audio.router)


async def _relay_ws(client_ws: WebSocket, backend_ws, pending):
    for msg in pending:
        await backend_ws.send(msg)

    async def c2b():
        try:
            while True:
                m = await client_ws.receive()
                if m["type"] == "websocket.disconnect":
                    break
                if m.get("text") is not None:
                    await backend_ws.send(m["text"])
                elif m.get("bytes") is not None:
                    await backend_ws.send(m["bytes"])
        finally:
            await backend_ws.close()

    async def b2c():
        try:
            async for m in backend_ws:
                if isinstance(m, bytes):
                    await client_ws.send_bytes(m)
                else:
                    await client_ws.send_text(m)
        finally:
            try:
                await client_ws.close()
            except Exception:
                pass

    await asyncio.gather(c2b(), b2c(), return_exceptions=True)


if AUDIO_MODE != "local":
    @app.websocket("/v1/realtime")
    async def realtime_proxy(ws: WebSocket):
        backend_url = f"ws://{cfg.common.llm_gateway.server_ip}:{cfg.common.llm_gateway.stt_port}/v1/realtime"
        query = ws.url.query
        if query:
            backend_url += f"?{query}"
        headers = [(k, v) for k, v in ws.headers.items() if k.lower() in FWD_AUTH_HEADERS]

        if AUDIO_MODE == "reject":
            if not await wake.ensure_up():
                # Accept first: closing before accept makes uvicorn answer the
                # handshake with a bare HTTP 403 the device reads as AUTH_INVALID.
                await ws.accept()
                await ws.send_json({"type": "error",
                                    "error": {"message": f"PC AI need to boot, wait {RETRY_AFTER}s to retry",
                                              "type": "pc_waking_up"}})
                await ws.close(code=1013)
                return
            await ws.accept()
            async with websockets.connect(backend_url, additional_headers=headers) as backend:
                await _relay_ws(ws, backend, [])
            return

        await ws.accept()
        pending = []
        start = time.time()
        notified = False
        while not await wake.ensure_up():
            if time.time() - start > 90:
                await ws.send_json({"type": "error", "error": {"message": "PC AI did not wake up in time"}})
                await ws.close(code=1013)
                return
            if not notified:
                await ws.send_json({"type": "proxy.status", "status": "waking_up",
                                    "retry_after": RETRY_AFTER})
                notified = True
            try:
                m = await asyncio.wait_for(ws.receive(), timeout=1.0)
                if m["type"] == "websocket.disconnect":
                    return
                if m.get("text") is not None and len(pending) < 200:
                    pending.append(m["text"])
            except asyncio.TimeoutError:
                pass
        async with websockets.connect(backend_url, additional_headers=headers) as backend:
            await _relay_ws(ws, backend, pending)


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
async def forward(path: str, request: Request):
    if not await wake.ensure_up():
        return not_ready_response()

    url = "/" + path
    # Everything but hop-by-hop headers passes through: the device's api_key
    # (Authorization / x-api-key) reaches the AI PC exactly as sent.
    headers = {k: v for k, v in request.headers.items() if k.lower() not in CFG_HOP_BY_HOP}
    body = await request.body()
    client: httpx.AsyncClient = request.app.state.http_stt if is_audio_path(url) else request.app.state.http
    req = client.build_request(request.method, url, params=request.query_params,
                               headers=headers, content=body)
    try:
        resp = await client.send(req, stream=True)
    except httpx.HTTPError as e:
        logger.warning("Forward failed: %s", e)
        return not_ready_response()

    out_headers = {k: v for k, v in resp.headers.items() if k.lower() not in CFG_HOP_BY_HOP}

    async def body_iter():
        try:
            async for chunk in resp.aiter_raw():
                yield chunk
        finally:
            await resp.aclose()

    return StreamingResponse(body_iter(), status_code=resp.status_code, headers=out_headers)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=cfg.common.llm_gateway.port)
