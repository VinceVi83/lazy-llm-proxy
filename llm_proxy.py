"""LLM proxy: OpenAI-compatible aggregator fronting inference engines, with FIFO queues, engine/model routing and client auth."""

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import uvicorn

from common.conf_manager import cfg

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from router_filter import AuthError, RejectRequest, RouterFilter

logger = logging.getLogger(__name__)

CFG_ENGINE_TIMEOUT = httpx.Timeout(connect=10.0, read=600.0, write=30.0, pool=10.0)


@dataclass
class Job:
    """An upstream call queued for an engine, with the future receiving its response and an event closing its stream."""

    method: str
    url: str
    body: dict[str, Any]
    headers: dict[str, str]
    stream: bool
    future: asyncio.Future
    done: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class Engine:
    """Inference engine owning a FIFO queue and a fixed number of workers."""

    name: str
    url: str
    api_key: str
    default_model: str | None = None
    workers: int = 1
    queue: asyncio.Queue | None = None
    models: list[str] = field(default_factory=list)
    tasks: list[asyncio.Task] = field(default_factory=list)

    def headers(self) -> dict[str, str]:
        if self.api_key:
            return {"Authorization": f"Bearer {self.api_key}"}
        return {}

    def start(self, client: httpx.AsyncClient) -> None:
        self.queue = asyncio.Queue()
        self.tasks = [asyncio.create_task(self.worker(client)) for _ in range(self.workers)]

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def worker(self, client: httpx.AsyncClient) -> None:
        while True:
            job: Job = await self.queue.get()
            try:
                await self.run(client, job)
            except Exception as exc:
                if not job.future.done():
                    job.future.set_exception(exc)
                job.done.set()

    async def run(self, client: httpx.AsyncClient, job: Job) -> None:
        if job.stream:
            request = client.build_request(job.method, job.url, json=job.body, headers=job.headers)
            response = await client.send(request, stream=True)
            job.future.set_result(response)
            await job.done.wait()
            await response.aclose()
        else:
            response = await client.request(job.method, job.url, json=job.body, headers=job.headers)
            job.future.set_result(response)
            job.done.set()

    async def submit(self, job: Job) -> None:
        await self.queue.put(job)


def load_engines() -> dict[str, Engine]:
    engines_config = {
        "basalt": {"enabled": True, "url": "http://127.0.0.1:34818", "api_key": "CHANGE_ME_BASALT_KEY", "workers": 1},
        "ollama": {"enabled": True, "url": "http://127.0.0.1:11434", "api_key": "", "workers": 1},
    }
    return {
        name: Engine(
            name=name,
            url=eng_cfg["url"].rstrip("/"),
            api_key=eng_cfg["api_key"],
            default_model=eng_cfg.get("default_model"),
            workers=eng_cfg["workers"],
        )
        for name, eng_cfg in engines_config.items()
        if eng_cfg.get("enabled", False)
    }


async def refresh_models(engine: Engine, client: httpx.AsyncClient) -> None:
    try:
        response = await client.get(f"{engine.url}/v1/models", headers=engine.headers())
        response.raise_for_status()
        engine.models = [item["id"] for item in response.json()["data"]]
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        engine.models = []
        logger.warning("engine '%s': model list refresh failed: %s", engine.name, exc)


def build_routes(engines: dict[str, Engine]) -> dict[str, Engine]:
    routes: dict[str, Engine] = {}
    for engine in engines.values():
        for model in engine.models:
            routes[f"{engine.name}/{model}"] = engine
    return routes


def pick_model(engine: Engine) -> str | None:
    if engine.default_model:
        return engine.default_model
    return engine.models[0] if engine.models else None


def openai_error(status: int, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": "invalid_request_error", "code": None}},
    )


def create_app(
    engines: dict[str, Engine] | None = None,
    router_config: str | None = "router.yaml",
) -> FastAPI:
    state: dict[str, Any] = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        state["router"] = RouterFilter(router_config) if router_config else None
        active = engines if engines is not None else load_engines()
        async with httpx.AsyncClient(timeout=CFG_ENGINE_TIMEOUT) as client:
            await asyncio.gather(*(refresh_models(e, client) for e in active.values()))
            for engine in active.values():
                engine.start(client)
            state["engines"] = active
            state["routes"] = build_routes(active)
            state["client"] = client
            yield
            for engine in active.values():
                await engine.stop()

    app = FastAPI(lifespan=lifespan)

    @app.middleware("http")
    async def refresh_activity_lock(request: Request, call_next):
        if request.url.path != "/health":
            Path("/tmp/activity.lock").touch()
        return await call_next(request)

    async def dispatch(engine: Engine, path: str, body: dict[str, Any]):
        started = time.monotonic()
        model_label = body.get("model", "?")
        stream = bool(body.get("stream"))
        loop = asyncio.get_running_loop()
        job = Job(
            method="POST",
            url=f"{engine.url}{path}",
            body=body,
            headers=engine.headers(),
            stream=stream,
            future=loop.create_future(),
        )
        await engine.submit(job)
        try:
            response = await job.future
        except httpx.TimeoutException as exc:
            logger.warning("%s %s -> 504 after %.1fs", engine.name, model_label, time.monotonic() - started)
            return openai_error(504, f"engine '{engine.name}' timed out after {CFG_ENGINE_TIMEOUT.read:.0f}s: {exc}")
        except httpx.HTTPError as exc:
            logger.warning("%s %s -> 503 after %.1fs", engine.name, model_label, time.monotonic() - started)
            return openai_error(503, f"engine '{engine.name}' unavailable: {exc}")
        logger.info("%s %s -> %d in %.1fs%s", engine.name, model_label, response.status_code,
                    time.monotonic() - started, " (stream)" if stream else "")

        if stream:
            if response.status_code >= 400:
                content = await response.aread()
                await response.aclose()
                job.done.set()
                return StreamingResponse(
                    iter([content]), status_code=response.status_code, media_type="application/json"
                )

            async def relay():
                try:
                    async for chunk in response.aiter_bytes():
                        yield chunk
                finally:
                    # The dispatch INFO line only measured time-to-SSE-headers; this
                    # closes the loop with the real stream duration (and reveals
                    # client disconnects / mid-stream stalls).
                    job.done.set()
                    logger.info("%s %s stream closed after %.1fs", engine.name, model_label,
                                time.monotonic() - started)

            return StreamingResponse(relay(), media_type="text/event-stream")

        return JSONResponse(status_code=response.status_code, content=response.json())

    def guarded(request: Request, endpoint: str, body: dict[str, Any]):
        router: RouterFilter | None = state.get("router")
        if router is None:
            return body, None
        try:
            return router.apply(request, endpoint, body), None
        except AuthError:
            return None, openai_error(401, "invalid or missing API key")
        except RejectRequest as exc:
            return None, openai_error(403, str(exc) or "request rejected by filter")

    async def refresh_all_models() -> None:
        """One on-call re-discovery of every engine.

        A missing element (unrouted model, empty list) means an engine may have
        started after the proxy or restarted: refresh once and let the caller
        retry once — refresh_models logs its own failures, no background loop.
        """
        await asyncio.gather(*(refresh_models(engine, state["client"]) for engine in state["engines"].values()))
        state["routes"] = build_routes(state["engines"])

    def model_snapshot() -> list[dict]:
        return [
            {"id": model_id, "object": "model", "owned_by": engine.name}
            for model_id, engine in state["routes"].items()
        ]

    @app.get("/v1/models")
    async def list_models() -> dict:
        data = model_snapshot()
        if not data:
            await refresh_all_models()  # one retry on call
            data = model_snapshot()
        return {"object": "list", "data": data}

    @app.get("/v1/engines")
    async def list_engines() -> dict:
        names = list(state["engines"].keys())
        return {"object": "list", "count": len(names), "data": names}

    @app.get("/v1/engines/{engine_name}/models")
    async def engine_models(engine_name: str):
        engine = state["engines"].get(engine_name)
        if engine is None:
            return openai_error(404, f"engine '{engine_name}' not found")
        if not engine.models:
            await refresh_models(engine, state["client"])  # one retry on call
            state["routes"] = build_routes(state["engines"])
        return {
            "object": "list",
            "engine": engine.name,
            "default_model": pick_model(engine),
            "data": [{"id": m, "object": "model", "owned_by": engine.name} for m in engine.models],
        }

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        body = await request.json()
        body, error = guarded(request, "/v1/chat/completions", body)
        if error is not None:
            return error
        model_id = body.get("model", "")
        if not model_id:
            return openai_error(400, "missing 'model'")
        engine = state["routes"].get(model_id)
        if engine is None:
            await refresh_all_models()  # one retry on call: the engine may have started late
            engine = state["routes"].get(model_id)
        if engine is None:
            return openai_error(404, f"model '{model_id}' not found")
        body["model"] = model_id.split("/", 1)[1]
        return await dispatch(engine, "/v1/chat/completions", body)

    @app.post("/v1/responses")
    async def responses(request: Request):
        body = await request.json()
        body, error = guarded(request, "/v1/responses", body)
        if error is not None:
            return error
        model_id = body.get("model", "")
        if not model_id:
            return openai_error(400, "missing 'model'")
        engine = state["routes"].get(model_id)
        if engine is None:
            await refresh_all_models()  # one retry on call: the engine may have started late
            engine = state["routes"].get(model_id)
        if engine is None:
            return openai_error(404, f"model '{model_id}' not found")
        body["model"] = model_id.split("/", 1)[1]
        return await dispatch(engine, "/v1/responses", body)

    @app.post("/v1/engines/{engine_name}/chat/completions")
    async def engine_chat_completions(engine_name: str, request: Request):
        body = await request.json()
        body, error = guarded(request, f"/v1/engines/{engine_name}/chat/completions", body)
        if error is not None:
            return error
        engine = state["engines"].get(engine_name)
        if engine is None:
            return openai_error(404, f"engine '{engine_name}' not found")
        if not body.get("model"):
            return openai_error(400, "missing 'model'")
        return await dispatch(engine, "/v1/chat/completions", body)

    @app.post("/v1/engines/{engine_name}/responses")
    async def engine_responses(engine_name: str, request: Request):
        body = await request.json()
        body, error = guarded(request, f"/v1/engines/{engine_name}/responses", body)
        if error is not None:
            return error
        engine = state["engines"].get(engine_name)
        if engine is None:
            return openai_error(404, f"engine '{engine_name}' not found")
        if not body.get("model"):
            return openai_error(400, "missing 'model'")
        return await dispatch(engine, "/v1/responses", body)
    return app


app = create_app()

if __name__ == "__main__":
    RouterFilter("router.yaml")
    uvicorn.run(app, host="0.0.0.0", port=int(cfg.common.llm_gateway.port))
