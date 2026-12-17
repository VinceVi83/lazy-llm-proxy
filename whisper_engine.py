"""faster-whisper engine: CPU/GPU model loading and transcription."""

from faster_whisper import WhisperModel
import logging
import sys
import threading

logger = logging.getLogger(__name__)


class WhisperEngine:
    """Loads a Whisper model (GPU turbo or CPU medium) and transcribes audio.

    transcribe_segments() returns timestamped segments plus metadata,
    transcribe() returns the joined text. Thread-safe via a lock.
    """

    def __init__(self, mode, lang, gpu_index=0):
        self.lang = lang
        self.mode = mode
        self.gpu_index = gpu_index
        self.model = None
        self.loaded = False
        self.lock = threading.Lock()
        self.load()

    def load(self):
        if self.loaded:
            return
        if self.mode == "GPU":
            self.model = WhisperModel("turbo", device="cuda", device_index=self.gpu_index, compute_type="float16")
        else:
            self.model = WhisperModel("medium", device="cpu", compute_type="int8", cpu_threads=6, num_workers=1)
        self.vad_params = dict(threshold=0.35, min_speech_duration_ms=250)
        self.loaded = True
        logger.info("Whisper model loaded (%s mode, gpu_index=%s)", self.mode, self.gpu_index)

    def unload(self):
        if not self.loaded:
            return
        with self.lock:
            self.model = None
            self.loaded = False
        logger.info("Whisper model unloaded")

    def transcribe_segments(self, audio, language=None, prompt=None, temperature=None):
        with self.lock:
            self.load()
            if self.model is None:
                self.loaded = False
                self.model = None
                raise RuntimeError("Whisper model failed to load")
            segments, info = self.model.transcribe(
                audio,
                language=language or self.lang,
                vad_filter=True,
                vad_parameters=dict(
                    min_speech_duration_ms=250,
                    max_speech_duration_s=float("inf"),
                    min_silence_duration_ms=500,
                    speech_pad_ms=100,
                ),
                initial_prompt=prompt,
                temperature=temperature,
                condition_on_previous_text=False,
                beam_size=1,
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
    parser.add_argument("--gpu-index", type=int, default=0, help="CUDA device index in GPU mode (see nvidia-smi)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    engine = WhisperEngine(args.mode, args.lang, args.gpu_index)
    try:
        print(f"Transcription: {engine.transcribe(args.audio)}")
    except RuntimeError as error:
        logger.error("Failed: %s", error)
        sys.exit(1)
    finally:
        engine.unload()
