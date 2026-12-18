from __future__ import annotations

import asyncio
import logging
import threading

import discord
from discord.ext import voice_recv
from discord.ext.voice_recv.reader import AudioReader
from bot.utils.speech_turns import ActivitySink, configured_activity
from bot.runtime.workers import run_blocking

LOG = logging.getLogger(__name__)


class CaptionAudioReader(AudioReader):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # The pinned upstream passes 5000 to time.sleep(), which expects seconds.
        self.keepalive.delay = 5
        self.closed = threading.Event()

    def _stop(self):
        try:
            super()._stop()
        finally:
            self.closed.set()


class CaptionVoiceClient(voice_recv.VoiceRecvClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._stopping_readers: list[CaptionAudioReader] = []
        self._next_keepalive = 0
        self.speech_activity = configured_activity()
        self._monitor_lock = asyncio.Lock()
        self._audio_observers = {}

    def subscribe_audio(self, name, callback):
        # Copy-on-write: receive callbacks run on the reader's OS thread.
        self._audio_observers = {**getattr(self, '_audio_observers', {}), name: callback}

    def unsubscribe_audio(self, name):
        self._audio_observers = {key: value for key, value in getattr(self, '_audio_observers', {}).items()
                                 if key != name}

    def _dispatch_audio(self, user, data):
        for name, callback in getattr(self, '_audio_observers', {}).items():
            try:
                callback(user, data)
            except Exception:
                # A broken observer must not break captions or voice playback.
                self.unsubscribe_audio(name)
                LOG.exception('Disabled failed audio observer: %s', name)

    async def ensure_speech_monitor(self):
        if not self.speech_activity.enabled and not getattr(self, '_audio_observers', {}):
            return
        async with self._monitor_lock:
            if self.is_listening():
                return
            await self.listen_ready(ActivitySink(self.speech_activity))

    def _remove_ssrc(self, *, user_id):
        activity = getattr(self, 'speech_activity', None)
        if activity is not None:
            activity.remove_user(user_id)
        # The upstream assumes a reader exists when a member leaves, even
        # after stop_listening(). Keep the voice websocket alive while idle.
        ssrc = self._id_to_ssrc.pop(user_id, None)
        if ssrc is not None:
            reader = self._reader
            if reader:
                reader.speaking_timer.drop_ssrc(ssrc)
            self._ssrc_to_id.pop(ssrc, None)

    def stop_listening(self):
        reader = self._reader
        super().stop_listening()
        if isinstance(reader, CaptionAudioReader) and reader not in self._stopping_readers:
            self._stopping_readers.append(reader)
            self._next_keepalive = max(self._next_keepalive, reader.keepalive.counter + 1)

    @staticmethod
    def _wait_stopped(reader: CaptionAudioReader):
        if not reader.closed.wait(5):
            raise RuntimeError("舊的語音接收器尚未關閉，請稍後重新啟用字幕。")
        # PacketRouter.finally calls client.stop_listening(): it must finish
        # before a new reader exists, otherwise it can stop the new reader.
        for worker in (reader.packet_router, reader.event_router):
            worker.join(timeout=2)
            if worker.is_alive():
                raise RuntimeError("舊的語音接收執行緒尚未結束，請稍後再試。")

    async def listen_ready(self, sink, *, after=None):
        for reader in list(self._stopping_readers):
            await run_blocking('voice', self._wait_stopped, reader)
            self._stopping_readers.remove(reader)
        self.listen(sink, after=after)

    def listen(self, sink, *, after=None):
        if not self.is_connected():
            raise discord.ClientException("Not connected to voice.")
        if not isinstance(sink, voice_recv.AudioSink):
            raise TypeError("Expected an AudioSink.")
        if self.is_listening():
            raise discord.ClientException("Already receiving audio.")
        if self._stopping_readers:
            raise discord.ClientException("Use listen_ready() to wait for receiver cleanup.")
        if not isinstance(sink, ActivitySink):
            sink = ActivitySink(self.speech_activity, sink, self._dispatch_audio)
        else:
            sink.observer = self._dispatch_audio
        self._reader = CaptionAudioReader(sink, self, after=after)
        self._reader.keepalive.counter = self._next_keepalive
        self._reader.start()
