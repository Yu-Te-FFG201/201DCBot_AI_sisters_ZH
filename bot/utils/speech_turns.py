from __future__ import annotations

import logging
import math
import os
import sys
import threading
import time
from array import array
from collections import deque
from dataclasses import dataclass
from typing import Callable

import discord
import numpy as np
from discord.ext import voice_recv

LOG = logging.getLogger(__name__)
SILENCE = bytes(3840)
DUCK_VOLUME = 0.3


class SpeechActivity:
    """Keep only activity timestamps; PCM is never retained or transcribed."""

    def __init__(self, quiet_seconds=0.5, rms_threshold=180, clock=time.monotonic):
        self.quiet_seconds = quiet_seconds
        self.rms_threshold = rms_threshold
        self.clock = clock
        self.enabled = True
        self._last_voice = float('-inf')
        self._lock = threading.Lock()

    def feed(self, user, pcm):
        if not self.enabled or user is None or getattr(user, 'bot', False) or not pcm:
            return
        samples = array('h')
        samples.frombytes(pcm[:len(pcm) // 2 * 2])
        if sys.byteorder != 'little':
            samples.byteswap()
        if samples and math.sqrt(sum(s * s for s in samples) / len(samples)) >= self.rms_threshold:
            with self._lock:
                self._last_voice = self.clock()

    def may_speak(self):
        with self._lock:
            return not self.enabled or self.clock() - self._last_voice >= self.quiet_seconds

    def reset(self):
        with self._lock:
            self._last_voice = float('-inf')

    def remove_user(self, user_id):
        pass


class ActivitySink(voice_recv.AudioSink):
    def __init__(self, activity, destination=None, observer=None):
        self.activity = activity
        self.observer = observer
        super().__init__(destination)

    def wants_opus(self):
        return False

    def write(self, user, data):
        self.activity.feed(user, data.pcm)
        if self.observer is not None:
            self.observer(user, data)
        if self.child is not None:
            self.child.write(user, data)

    def cleanup(self):
        pass


@dataclass
class SpeechItem:
    factory: Callable[[], discord.AudioSource]
    after: Callable[[], None]
    expires: float
    cancelled: threading.Event | None = None
    source: discord.AudioSource | None = None


class SpeechQueueSource(discord.AudioSource):
    """Serialize TTS, reducing its PCM amplitude while a person is speaking."""

    def __init__(self, activity, *, max_items=20, max_wait=120, clock=time.monotonic):
        self.activity = activity
        self.max_items = max_items
        self.max_wait = max_wait
        self.clock = clock
        self.items = deque()
        self.finished = False
        self._lock = threading.RLock()

    def is_opus(self):
        return False

    def enqueue(self, factory, after, *, cancelled: threading.Event | None = None):
        with self._lock:
            if self.finished:
                return False
            if len(self.items) >= self.max_items:
                raise RuntimeError('TTS 等候佇列已滿，請稍後再試。')
            self.items.append(SpeechItem(factory, after, self.clock() + self.max_wait, cancelled=cancelled))
            return True

    @staticmethod
    def _finish(item):
        try:
            if item.source is not None:
                item.source.cleanup()
        finally:
            item.after()

    def read(self):
        with self._lock:
            while self.items:
                item = self.items[0]
                if (
                    (item.cancelled is not None and item.cancelled.is_set())
                    or (item.source is None and self.clock() >= item.expires)
                ):
                    self.items.popleft()
                    self._finish(item)
                    continue
                try:
                    if item.source is None:
                        item.source = item.factory()
                    frame = item.source.read()
                except Exception:
                    LOG.exception('TTS audio source failed')
                    frame = b''
                if frame:
                    if not self.activity.may_speak():
                        return (np.frombuffer(frame, dtype='<i2') * DUCK_VOLUME).astype('<i2').tobytes()
                    return frame
                self.items.popleft()
                self._finish(item)
            self.finished = True
            return b''

    def cleanup(self):
        with self._lock:
            self.finished = True
            while self.items:
                self._finish(self.items.popleft())


def configured_activity():
    activity = SpeechActivity()
    enabled = os.getenv('TTS_TURN_TAKING', 'true').lower() not in {'0', 'false', 'off'}
    backend = os.getenv('TTS_VAD_BACKEND', 'silero').lower()
    if enabled and backend != 'rms':
        try:
            from bot.utils.silero_activity import SileroSpeechActivity
            threshold = float(os.getenv('TTS_VAD_THRESHOLD', '0.5'))
            if not math.isfinite(threshold) or not .01 <= threshold <= .99:
                raise ValueError('TTS_VAD_THRESHOLD must be between 0.01 and 0.99')
            activity = SileroSpeechActivity(threshold=threshold)
        except Exception:
            LOG.exception('Cannot initialize Silero VAD; falling back to RMS')
    activity.enabled = os.getenv('TTS_TURN_TAKING', 'true').lower() not in {'0', 'false', 'off'}
    try:
        activity.quiet_seconds = min(5.0, max(0.2, float(os.getenv('TTS_QUIET_SECONDS', '0.5'))))
        activity.rms_threshold = min(10000, max(1, int(os.getenv('TTS_SPEECH_RMS', '180'))))
    except ValueError:
        LOG.warning('Invalid TTS turn-taking settings; using defaults')
        activity.quiet_seconds, activity.rms_threshold = 0.5, 180
    return activity
