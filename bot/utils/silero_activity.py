from __future__ import annotations

import logging
import os
import threading
from pathlib import Path

import numpy as np
import soxr

from bot.utils.speech_turns import SpeechActivity

LOG = logging.getLogger(__name__)
MODEL_PATH = Path(__file__).resolve().parents[2] / 'models' / 'silero-vad' / 'model.onnx'
_ENGINE = None
_ENGINE_LOCK = threading.Lock()


class SileroEngine:
    """CPU-only session shared across channels; recurrent state is NOT shared."""

    def __init__(self, path):
        import onnxruntime as ort

        if not Path(path).is_file():
            raise RuntimeError('Silero model missing; run python -m bot.setup_silero_vad')
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(path), sess_options=options, providers=['CPUExecutionProvider'])
        LOG.info('Silero VAD ready: CPUExecutionProvider, one inference thread, model=%s', path)

    def predict(self, chunk, state, context):
        # Official Silero ONNX streaming contract: 512 samples + 64 context, 16 kHz.
        output, next_state = self.session.run(None, {
            'input': np.concatenate((context, chunk))[None, :],
            'state': state,
            'sr': np.array(16000, dtype=np.int64),
        })
        return float(output.reshape(-1)[0]), next_state


def get_engine():
    global _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is None:
            _ENGINE = SileroEngine(os.getenv('TTS_VAD_MODEL', str(MODEL_PATH)))
        return _ENGINE


class UserStream:
    def __init__(self):
        self.reset()

    def reset(self):
        self.resampler = soxr.ResampleStream(48000, 16000, 1, dtype='float32', quality='LQ')
        self.pending = np.empty(0, dtype=np.float32)
        self.state = np.zeros((2, 1, 128), dtype=np.float32)
        self.context = np.zeros(64, dtype=np.float32)
        self.streak = 0
        self.speaking = False
        self.last_packet = float('-inf')

    def feed(self, pcm, now, engine, threshold):
        if now - self.last_packet > .5:
            self.reset()
        self.last_packet = now
        pcm = pcm[:len(pcm) // 4 * 4]
        mono = np.frombuffer(pcm, dtype='<i2').reshape(-1, 2).mean(axis=1, dtype=np.float32) / np.float32(32768)
        downsampled = self.resampler.resample_chunk(mono)
        self.pending = np.concatenate((self.pending, downsampled))
        detected = False
        while self.pending.size >= 512:
            chunk, self.pending = self.pending[:512], self.pending[512:]
            probability, self.state = engine.predict(chunk, self.state, self.context)
            self.context = chunk[-64:].copy()
            limit = max(.01, threshold - .15) if self.speaking else threshold
            if probability >= limit:
                self.streak += 1
                self.speaking = self.speaking or self.streak >= 2
                detected = detected or self.speaking
            else:
                self.streak = 0
                self.speaking = False
        return detected


class SileroSpeechActivity(SpeechActivity):
    def __init__(self, *, engine=None, threshold=.5, **kwargs):
        super().__init__(**kwargs)
        self.engine = engine if engine is not None else get_engine()
        self.threshold = threshold
        self.streams = {}
        self._vad_lock = threading.Lock()
        self._failed = False

    def feed(self, user, pcm):
        if not self.enabled or user is None or getattr(user, 'bot', False) or not pcm:
            return
        if self._failed:
            return super().feed(user, pcm)
        user_id = getattr(user, 'id', None)
        if user_id is None:
            return
        now = self.clock()
        try:
            with self._vad_lock:
                for key in list(self.streams):
                    if now - self.streams[key].last_packet > 30:
                        del self.streams[key]
                if user_id not in self.streams:
                    if len(self.streams) >= 64:
                        del self.streams[min(self.streams, key=lambda key: self.streams[key].last_packet)]
                    self.streams[user_id] = UserStream()
                detected = self.streams[user_id].feed(pcm, now, self.engine, self.threshold)
            if detected:
                with self._lock:
                    self._last_voice = now
        except Exception:
            # Detection errors must not stop the shared Discord/caption receiver.
            LOG.exception('Silero VAD failed; falling back to RMS for this voice connection')
            self._failed = True
            with self._vad_lock:
                self.streams.clear()
            super().feed(user, pcm)

    def remove_user(self, user_id):
        with self._vad_lock:
            self.streams.pop(user_id, None)

    def reset(self):
        with self._vad_lock:
            self.streams.clear()
        super().reset()
