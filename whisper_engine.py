from faster_whisper import WhisperModel
import logging
import sys
import threading

logger = logging.getLogger(__name__)
DEFAULT_PROMPT = "Alisu, Touhou, Playlist, VLC, Japanese, Mail-moi."


class WhisperEngine:
    """Whisper Speech Recognition Engine

Role: Loads and manages a Whisper model for synchronized audio transcription.

Methods:
  __init__(mode, lang) : Initialize model settings and load the model.
  load() : Load the selected model if it is not already loaded.
  unload() : Release the loaded model.
  transcribe_segments(audio, language, prompt, temperature) : Return timestamped segments and metadata.
  transcribe(audio) : Return joined and cleaned transcript text.
"""

    def __init__(self, mode, lang):
        self.lang = lang
        self.mode = mode
        self.model = None
        self.loaded = False
        self.lock = threading.Lock()
        self.load()

    def load(self):
        if self.loaded:
            return
        if self.mode == "GPU":
            self.model = WhisperModel("large-v3", device="cuda", compute_type="float16")
        else:
            self.model = WhisperModel("medium", device="cpu", compute_type="int8", cpu_threads=12, num_workers=1)
        self.vad_params = dict(threshold=0.35, min_speech_duration_ms=250)
        self.loaded = True
        logger.info("Whisper model loaded (%s mode)", self.mode)

    def unload(self):
        if not self.loaded:
            return
        with self.lock:
            self.model = None
            self.loaded = False
        logger.info("Whisper model unloaded")

    def transcribe_segments(self, audio, language=None, prompt=None, temperature=0.0):
        with self.lock:
            self.load()
            if self.model is None:
                self.unload()
                self.loaded = False
                raise RuntimeError("Whisper model failed to load")
            segments, info = self.model.transcribe(
                audio,
                language=language or self.lang,
                vad_filter=True,
                initial_prompt=prompt if prompt is not None else DEFAULT_PROMPT,
                temperature=temperature,
            )
            result = [{"id": segment.id, "start": segment.start, "end": segment.end, "text": segment.text} for segment in segments]
            metadata = {"language": getattr(info, "language", language or self.lang), "duration": getattr(info, "duration", None)}
            return result, metadata

    def transcribe(self, audio):
        segments, _ = self.transcribe_segments(audio)
        return "".join(segment["text"] for segment in segments).strip()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("audio", help="Path to audio file")
    parser.add_argument("--mode", choices=["GPU", "CPU"], default="GPU")
    parser.add_argument("--lang", default="fr")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    engine = WhisperEngine(args.mode, args.lang)
    try:
        print(f"Transcription: {engine.transcribe(args.audio)}")
    except RuntimeError as error:
        logger.error("Failed: %s", error)
        sys.exit(1)
    finally:
        engine.unload()
