import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

ENGINES_CONFIG = {
    "basalt": {"enabled": True, "url": "http://127.0.0.1:34818", "api_key": "CHANGE_ME_BASALT_KEY", "workers": 1},
    "ollama": {"enabled": True, "url": "http://127.0.0.1:11434", "api_key": "", "workers": 1},
    # "strata": {"enabled": True, "url": "http://127.0.0.1:34819", "api_key": "CHANGE_ME_STRATA_KEY", "workers": 1},
}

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
        """Build upstream headers, adding the bearer token when one is set."""
        if self.api_key:
            return {"Authorization": f"Bearer {self.api_key}"}
        return {}

    def start(self, client: httpx.AsyncClient) -> None:
        """Create the FIFO queue and launch the workers."""
        self.queue = asyncio.Queue()
        self.tasks = [asyncio.create_task(self.worker(client)) for _ in range(self.workers)]

    async def stop(self) -> None:
        """Cancel the workers and wait for them to finish."""
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def worker(self, client: httpx.AsyncClient) -> None:
        """Take jobs in arrival order and execute them until cancelled."""
        while True:
            job: Job = await self.queue.get()
            try:
                await self.run(client, job)
            except Exception as exc:
                if not job.future.done():
                    job.future.set_exception(exc)
                job.done.set()

    async def run(self, client: httpx.AsyncClient, job: Job) -> None:
        """Execute one job; a streamed job keeps the worker until its stream ends."""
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
        """Place a job at the end of this engine's queue."""
        await self.queue.put(job)


def load_engines() -> dict[str, Engine]:
    """Build Engine objects from ENGINES_CONFIG, keeping only enabled engines."""
    return {
        name: Engine(
            name=name,
            url=cfg["url"].rstrip("/"),
            api_key=cfg["api_key"],
            default_model=cfg.get("default_model"),
            workers=cfg["workers"],
        )
        for name, cfg in ENGINES_CONFIG.items()
        if cfg["enabled"]
    }


async def refresh_models(engine: Engine, client: httpx.AsyncClient) -> None:
    """Fetch the engine model list once; an unreachable engine exposes no models."""
    try:
        response = await client.get(f"{engine.url}/v1/models", headers=engine.headers())
        response.raise_for_status()
        engine.models = [item["id"] for item in response.json()["data"]]
    except (httpx.HTTPError, KeyError, ValueError):
        engine.models = []


def build_routes(engines: dict[str, Engine]) -> dict[str, Engine]:
    """Map every prefixed model id (engine/model) to the engine that serves it."""
    routes: dict[str, Engine] = {}
    for engine in engines.values():
        for model in engine.models:
            routes[f"{engine.name}/{model}"] = engine
    return routes


def pick_model(engine: Engine) -> str | None:
    """Return the default model when set, otherwise the first model of the engine."""
    if engine.default_model:
        return engine.default_model
    return engine.models[0] if engine.models else None


def openai_error(status: int, message: str) -> JSONResponse:
    """Return an error in the OpenAI error format."""
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": "invalid_request_error", "code": None}},
    )


def create_app(engines: dict[str, Engine] | None = None) -> FastAPI:
    """Create the proxy application; engines can be injected for tests."""
    state: dict[str, Any] = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        active = engines if engines is not None else load_engines()
        async with httpx.AsyncClient(timeout=None) as client:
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

    async def dispatch(engine: Engine, path: str, body: dict[str, Any]):
        """Queue an upstream call on the engine and return its response to the client."""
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
        response = await job.future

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
                    job.done.set()

            return StreamingResponse(relay(), media_type="text/event-stream")

        return JSONResponse(status_code=response.status_code, content=response.json())

    @app.get("/v1/models")
    async def list_models() -> dict:
        """List every model of the active engines, prefixed by engine name."""
        data = [
            {"id": model_id, "object": "model", "owned_by": engine.name}
            for model_id, engine in state["routes"].items()
        ]
        return {"object": "list", "data": data}

    @app.get("/v1/engines")
    async def list_engines() -> dict:
        """Return the number of active engines and their names."""
        names = list(state["engines"].keys())
        return {"object": "list", "count": len(names), "data": names}

    @app.get("/v1/engines/{engine_name}/models")
    async def engine_models(engine_name: str):
        """List the models of one engine, with its default model."""
        engine = state["engines"].get(engine_name)
        if engine is None:
            return openai_error(404, f"engine '{engine_name}' not found")
        return {
            "object": "list",
            "engine": engine.name,
            "default_model": pick_model(engine),
            "data": [{"id": m, "object": "model", "owned_by": engine.name} for m in engine.models],
        }

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        """Route a chat request to the engine owning the prefixed model."""
        body = await request.json()
        model_id = body.get("model", "")
        if not model_id:
            return openai_error(400, "missing 'model'")
        engine = state["routes"].get(model_id)
        if engine is None:
            return openai_error(404, f"model '{model_id}' not found")
        body["model"] = model_id.split("/", 1)[1]
        return await dispatch(engine, "/v1/chat/completions", body)

    @app.post("/v1/responses")
    async def responses(request: Request):
        """Route a responses request to the engine owning the prefixed model."""
        body = await request.json()
        model_id = body.get("model", "")
        if not model_id:
            return openai_error(400, "missing 'model'")
        engine = state["routes"].get(model_id)
        if engine is None:
            return openai_error(404, f"model '{model_id}' not found")
        body["model"] = model_id.split("/", 1)[1]
        return await dispatch(engine, "/v1/responses", body)

    @app.post("/v1/engines/{engine_name}/chat/completions")
    async def engine_chat_completions(engine_name: str, request: Request):
        """Send a chat request to a named engine, using the bare model name."""
        engine = state["engines"].get(engine_name)
        if engine is None:
            return openai_error(404, f"engine '{engine_name}' not found")
        body = await request.json()
        if not body.get("model"):
            return openai_error(400, "missing 'model'")
        return await dispatch(engine, "/v1/chat/completions", body)

    @app.post("/v1/engines/{engine_name}/responses")
    async def engine_responses(engine_name: str, request: Request):
        """Send a responses request to a named engine, using the bare model name."""
        engine = state["engines"].get(engine_name)
        if engine is None:
            return openai_error(404, f"engine '{engine_name}' not found")
        body = await request.json()
        if not body.get("model"):
            return openai_error(400, "missing 'model'")
        return await dispatch(engine, "/v1/responses", body)
    return app


app = create_app()

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="192.168.0.16", port=48001)
