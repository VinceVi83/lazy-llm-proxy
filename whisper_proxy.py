"""Whisper proxy entrypoint: OpenAI-compatible audio routes on port 58001."""

from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI, Request
from openai_audio import router, set_engine_getter

from common.conf_manager import cfg

@asynccontextmanager
async def lifespan(app):
    from whisper_engine import WhisperEngine
    app.state.whisper = WhisperEngine(cfg.whisper.mode, cfg.whisper.language, cfg.whisper.gpu_index)
    set_engine_getter(lambda: app.state.whisper)
    try:
        yield
    finally:
        app.state.whisper.unload()
        app.state.whisper = None


app = FastAPI(title="Whisper Proxy", lifespan=lifespan)
app.include_router(router)


@app.middleware("http")
async def refresh_activity_lock(request: Request, call_next):
    if request.url.path != "/health":
        Path("/tmp/activity.lock").touch()
    return await call_next(request)


@app.get("/health")
def health():
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(cfg.common.llm_gateway.stt_port))
