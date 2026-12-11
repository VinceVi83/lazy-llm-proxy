import os
from contextlib import asynccontextmanager
from fastapi import FastAPI
from openai_audio import router, set_engine_getter


@asynccontextmanager
async def lifespan(app):
    from whisper_engine import WhisperEngine
    mode = os.getenv("WHISPER_MODE", "CPU")
    language = os.getenv("WHISPER_LANG", "fr")
    app.state.whisper = WhisperEngine(mode, language)
    set_engine_getter(lambda: app.state.whisper)
    try:
        yield
    finally:
        app.state.whisper.unload()
        app.state.whisper = None


app = FastAPI(title="Whisper Gateway", lifespan=lifespan)
app.include_router(router)


@app.get("/health")
def health():
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "48000")))
