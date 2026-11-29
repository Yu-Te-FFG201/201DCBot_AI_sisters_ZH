from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from aiohttp import web
from dotenv import load_dotenv
from faster_whisper import WhisperModel

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
LOG = logging.getLogger("sounder.stt")
MAX_BYTES = 10 * 1024 * 1024
LANGUAGES = {"auto", "zh", "en", "ja", "de", "es"}


def validate_wav(body: bytes, max_seconds: int) -> float:
    try:
        with wave.open(io.BytesIO(body), "rb") as audio:
            channels = audio.getnchannels()
            rate = audio.getframerate()
            frames = audio.getnframes()
            if channels not in {1, 2} or audio.getsampwidth() != 2:
                raise ValueError("WAV must be PCM16 mono or stereo")
            if not 8000 <= rate <= 48000:
                raise ValueError("Sample rate must be 8000-48000 Hz")
            duration = frames / rate
            if not 0 < duration <= max_seconds:
                raise ValueError(f"Audio duration must be 0-{max_seconds} seconds")
            if len(audio.readframes(frames)) != frames * channels * 2:
                raise ValueError("WAV is truncated")
            return duration
    except (wave.Error, EOFError) as exc:
        raise ValueError("Body must contain a PCM16 WAV file") from exc


class RecognitionService:
    def __init__(self) -> None:
        self.model_name = os.getenv("STT_MODEL", "small")
        self.device = os.getenv("STT_DEVICE", "cuda")
        self.compute_type = os.getenv("STT_COMPUTE_TYPE", "int8_float16")
        self.port = int(os.getenv("STT_PORT", "40202"))
        self.host = os.getenv("STT_HOST", "127.0.0.1")
        self.max_seconds = int(os.getenv("STT_MAX_SECONDS", "60"))
        self.beam_size = int(os.getenv("STT_BEAM_SIZE", "5"))
        self.busy = False
        self.model: WhisperModel | None = None
        self.diarizer = None
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="whisper")

    def load_model(self) -> None:
        self.model = WhisperModel(
            self.model_name,
            device=self.device,
            compute_type=self.compute_type,
            cpu_threads=4,
            num_workers=1,
            download_root=str(ROOT / "models"),
        )
        # Trigger CUDA/cuDNN initialization before advertising readiness.
        import numpy as np

        list(self.model.transcribe(np.zeros(16000, dtype=np.float32), language="en")[0])
        try:
            from speaker_diarization import Diarizer
            self.diarizer = Diarizer(ROOT / 'models' / 'diarization')
        except Exception:
            LOG.exception('Speaker diarization unavailable; basic transcription remains ready')
        LOG.info("Model ready: %s / %s / %s", self.model_name, self.device, self.compute_type)

    def transcribe(self, body: bytes, language: str, duration: float, session: str = '') -> dict:
        assert self.model is not None
        started = time.perf_counter()
        segments, info = self.model.transcribe(
            io.BytesIO(body),
            language=None if language == "auto" else language,
            task="transcribe",
            beam_size=self.beam_size,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 500},
            condition_on_previous_text=False,
            word_timestamps=bool(session),
        )
        rows = []
        words = []
        for segment in segments:
            # Whisper can extend its final timestamp into padded audio.
            start = max(0.0, min(duration, segment.start))
            end = max(start, min(duration, segment.end))
            rows.append({"start": round(start, 3), "end": round(end, 3), "text": segment.text.strip()})
            if session:
                words.extend({'start': float(max(0.0, min(duration, word.start))),
                              'end': float(max(0.0, min(duration, word.end))), 'word': word.word}
                             for word in (segment.words or []))
        if session:
            rows = self.diarizer.classify(body, words, session)
        return {
            "text": " ".join(s["text"] for s in rows).strip(),
            "language": info.language,
            "language_probability": round(info.language_probability, 4),
            "duration_seconds": round(duration, 3),
            "processing_seconds": round(time.perf_counter() - started, 3),
            "segments": rows,
            "model": self.model_name,
        }

    async def health(self, request: web.Request) -> web.Response:
        return web.json_response({
            "ready": self.model is not None,
            "busy": self.busy,
            "model": self.model_name,
            "device": self.device,
            "compute_type": self.compute_type,
            "languages": sorted(LANGUAGES),
            "max_audio_seconds": self.max_seconds,
            "speaker_diarization": self.diarizer is not None,
        })

    async def handle_transcribe(self, request: web.Request) -> web.Response:
        language = request.query.get("language", "auto")
        session = request.query.get('speaker_session', '')
        if session and not re.fullmatch(r'[a-f0-9]{64}', session):
            return web.json_response({'error': 'Invalid speaker session'}, status=400)
        if session and self.diarizer is None:
            return web.json_response({'error': 'Speaker diarization unavailable'}, status=503)
        if language not in LANGUAGES:
            return web.json_response({"error": "language must be auto, zh, en, ja, de, or es"}, status=400)
        body = await request.read()
        try:
            duration = validate_wav(body, self.max_seconds)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        if self.busy:
            return web.json_response({"error": "Recognizer busy; retry later"}, status=503,
                                     headers={"Retry-After": "1"})
        self.busy = True
        future = asyncio.get_running_loop().run_in_executor(
            self.executor, self.transcribe, body, language, duration, session,
        )
        try:
            result = await asyncio.shield(future)
            return web.json_response(result)
        except asyncio.CancelledError:
            # Keep ownership until the GPU worker finishes even if a client leaves.
            await asyncio.shield(future)
            raise
        except Exception:
            LOG.exception("Transcription failed")
            return web.json_response({"error": "Transcription failed; inspect STT log"}, status=500)
        finally:
            self.busy = False

    async def lifecycle(self, app: web.Application):
        try:
            await asyncio.get_running_loop().run_in_executor(self.executor, self.load_model)
            yield
        finally:
            self.executor.shutdown(wait=True, cancel_futures=True)

    def application(self) -> web.Application:
        app = web.Application(client_max_size=MAX_BYTES)
        app.cleanup_ctx.append(self.lifecycle)
        app.router.add_get("/health", self.health)
        app.router.add_post("/transcribe", self.handle_transcribe)
        return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    service = RecognitionService()
    web.run_app(service.application(), host=service.host, port=service.port, print=LOG.info)
