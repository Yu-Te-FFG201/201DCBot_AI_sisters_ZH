from __future__ import annotations

import asyncio
import audioop
import io
import logging
import secrets
import threading
import time
import wave
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone

import aiohttp
from discord.ext import voice_recv

from bot.services.translation_service import TranslationService
from bot.runtime.tasks import BackgroundTasks

LOG = logging.getLogger(__name__)
FRAME_BYTES = 3840
BYTES_PER_SECOND = 48000 * 2 * 2


def pcm_wav(pcm: bytes) -> bytes:
    payload = io.BytesIO()
    with wave.open(payload, "wb") as audio:
        audio.setnchannels(2)
        audio.setsampwidth(2)
        audio.setframerate(48000)
        audio.writeframes(pcm)
    return payload.getvalue()


class SpeechBuffer:
    """Bounded per-user PCM buffer, called under the sink's lock."""
    def __init__(self, silence_seconds=0.7, max_seconds=10) -> None:
        self.silence_seconds = silence_seconds
        self.max_bytes = int(max_seconds * BYTES_PER_SECOND)
        self.pcm = bytearray()
        self.preroll = deque(maxlen=5)
        self.last_voice = 0.0
        self.last_packet = 0.0
        self.voiced_frames = 0
        self.timestamp = ""

    def feed(self, frame: bytes, now: float) -> bytes | None:
        if len(frame) != FRAME_BYTES:
            return None
        voiced = audioop.rms(frame, 2) >= 100
        if not self.pcm and not voiced:
            self.preroll.append(frame)
            return None
        if not self.pcm:
            self.timestamp = datetime.now(timezone.utc).isoformat()
            self.pcm.extend(b"".join(self.preroll))
            self.preroll.clear()
        elif self.last_packet:
            # Discord suppresses silence packets; preserve short gaps within speech.
            gap_frames = min(25, max(0, int((now - self.last_packet) / 0.02) - 1))
            self.pcm.extend(b"\0" * (gap_frames * FRAME_BYTES))
        self.last_packet = now
        self.pcm.extend(frame)
        if voiced:
            self.last_voice = now
            self.voiced_frames += 1
        if len(self.pcm) >= self.max_bytes:
            return self.take()
        return None

    def flush(self, now: float) -> bytes | None:
        if self.pcm and now - self.last_voice >= self.silence_seconds:
            return self.take()
        return None

    def take(self) -> bytes | None:
        result = bytes(self.pcm[:self.max_bytes]) if self.voiced_frames >= 3 else None
        if result and len(result) < BYTES_PER_SECOND // 2:
            result += b"\0" * (BYTES_PER_SECOND // 2 - len(result))
        self.pcm.clear()
        self.last_packet = 0
        self.voiced_frames = 0
        return result


class CaptionSink(voice_recv.AudioSink):
    def __init__(self, loop: asyncio.AbstractEventLoop, callback) -> None:
        super().__init__()
        self.loop = loop
        self.callback = callback
        self.lock = threading.Lock()
        self.targets: dict[int, tuple[str, SpeechBuffer]] = {}
        self.received: dict[str, int] = {}

    def wants_opus(self) -> bool:
        return False

    def add(self, user_id: int, session_id: str) -> None:
        with self.lock:
            self.targets[user_id] = (session_id, SpeechBuffer())
            self.received[session_id] = 0

    def remove(self, user_id: int) -> None:
        with self.lock:
            target = self.targets.pop(user_id, None)
            if target:
                self.received.pop(target[0], None)

    def write(self, user, data) -> None:
        if user is None or not data.pcm:
            return
        with self.lock:
            target = self.targets.get(user.id)
            if target is None:
                return
            session_id, buffer = target
            self.received[session_id] += 1
            pcm = buffer.feed(data.pcm, time.monotonic())
            if pcm:
                self.loop.call_soon_threadsafe(self.callback, session_id, pcm, buffer.timestamp)

    def flush(self) -> dict[str, int]:
        with self.lock:
            for session_id, buffer in self.targets.values():
                pcm = buffer.flush(time.monotonic())
                if pcm:
                    self.loop.call_soon_threadsafe(self.callback, session_id, pcm, buffer.timestamp)
            return dict(self.received)

    def cleanup(self) -> None:
        with self.lock:
            self.targets.clear()
            self.received.clear()


@dataclass
class CaptionSession:
    guild_id: int
    channel_id: int
    channel_name: str
    target_id: int
    target_name: str
    owner_id: int
    language: str
    id: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    active: bool = True
    reason: str = ""
    error: str = ""
    stopped_at: float = 0
    pending: int = 0
    received_frames: int = 0
    dropped_chunks: int = 0
    lines: deque = field(default_factory=lambda: deque(maxlen=200))
    next_line: int = 1

    def add_line(self, text: str, language: str, timestamp: str) -> None:
        if not self.active or not text.strip():
            return
        self.lines.append({"id": self.next_line, "text": text.strip(), "language": language,
                           "timestamp": timestamp, "author": self.target_name})
        self.next_line += 1

    def payload(self) -> dict:
        return {"id": self.id, "active": self.active, "reason": self.reason, "error": self.error,
                "target_name": self.target_name, "target_id": str(self.target_id),
                "channel_name": self.channel_name, "language": self.language,
                "pending": self.pending, "received_frames": self.received_frames,
                "dropped_chunks": self.dropped_chunks, "lines": [dict(line) for line in self.lines]}


@dataclass
class CaptionGroup:
    guild_id: int
    channel_id: int
    channel_name: str
    owner_id: int
    session_ids: list[str]
    id: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    stopped_at: float = 0


class CaptionPipeline:
    def __init__(self, settings) -> None:
        self.settings = settings
        self.sessions: dict[str, CaptionSession] = {}
        self.groups: dict[str, CaptionGroup] = {}
        self.queue = asyncio.Queue(maxsize=24)
        self.http: aiohttp.ClientSession | None = None
        self.worker: asyncio.Task | None = None
        self.translator = TranslationService(settings)
        self.translation_cache: OrderedDict = OrderedDict()
        self.translation_limit = asyncio.Semaphore(2)
        self.closed = False
        self._background = BackgroundTasks('captions')
        self._translations = BackgroundTasks('caption-translations')
        self.translation_tasks = self._translations.tasks
        self._shutdown: asyncio.Task | None = None

    async def start(self) -> None:
        if self.closed:
            raise RuntimeError('字幕服務正在關閉，請稍後再試。')
        if self.http is None:
            self.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25))
            self.worker = self._background.create(self._work(), name="stt-worker")

    async def check_health(self) -> None:
        await self.start()
        assert self.http is not None
        try:
            async with self.http.get(self.settings.stt_api_url + "/health", timeout=aiohttp.ClientTimeout(total=3)) as response:
                data = await response.json()
                if response.status != 200 or not data.get("ready"):
                    raise RuntimeError("本地辨識服務尚未就緒。")
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            raise RuntimeError("無法連線本地辨識服務，請確認 STT_Whisper 已啟動。") from exc

    def prune(self) -> None:
        for group_id, group in list(self.groups.items()):
            if group.stopped_at and time.monotonic() - group.stopped_at > 1800:
                self.groups.pop(group_id)
        if len(self.groups) >= 128:
            stopped = next((g for g in self.groups.values() if g.stopped_at), None)
            if stopped:
                self.groups.pop(stopped.id)
        retained = {sid for group in self.groups.values() for sid in group.session_ids}
        for session_id, session in list(self.sessions.items()):
            if session_id not in retained and not session.active and time.monotonic() - session.stopped_at > 1800:
                self.sessions.pop(session_id)
        if len(self.sessions) >= 128:
            stopped = next((s for s in self.sessions.values() if not s.active and s.id not in retained), None)
            if stopped:
                self.sessions.pop(stopped.id)

    def enqueue(self, session_id: str, pcm: bytes, timestamp: str) -> None:
        session = self.sessions.get(session_id)
        if not session or not session.active or self.closed:
            return
        try:
            self.queue.put_nowait((session_id, pcm, timestamp))
            session.pending += 1
        except asyncio.QueueFull:
            session.dropped_chunks += 1
            session.error = "辨識佇列已滿，部分語音片段已略過。"

    async def _work(self) -> None:
        assert self.http is not None
        while True:
            session_id, pcm, timestamp = await self.queue.get()
            session = self.sessions.get(session_id)
            try:
                if not session or not session.active:
                    continue
                for attempt in range(3):
                    async with self.http.post(
                        self.settings.stt_api_url + "/transcribe",
                        params={"language": session.language}, data=io.BytesIO(pcm_wav(pcm)),
                        headers={"Content-Type": "audio/wav"},
                    ) as response:
                        if response.status == 503 and attempt < 2:
                            await response.read()
                            await asyncio.sleep(1)
                            continue
                        if response.status != 200:
                            raise RuntimeError(f"辨識服務回報 HTTP {response.status}，這段語音未能辨識。")
                        result = await response.json()
                    session.add_line(str(result.get("text", "")), result.get("language", "auto"), timestamp)
                    if session.active:
                        session.error = ""
                    break
            except asyncio.CancelledError:
                raise
            except Exception:
                LOG.exception("Caption recognition failed")
                if session and session.active:
                    session.error = "辨識服務暫時無法處理這段語音，下一段會自動重試。"
                    session.dropped_chunks += 1
            finally:
                if session:
                    session.pending = max(0, session.pending - 1)
                self.queue.task_done()

    def snapshot(self, session_id: str, target: str | None = None) -> dict:
        if session_id in self.groups:
            return self.group_snapshot(session_id, target)
        session = self.sessions.get(session_id)
        if not session:
            raise KeyError(session_id)
        payload = session.payload()
        return self.translate_payload(session_id, payload, target)

    def group_snapshot(self, group_id: str, target: str | None = None) -> dict:
        group = self.groups[group_id]
        sessions = [self.sessions[sid] for sid in group.session_ids if sid in self.sessions]
        members = [{"user_id": str(s.target_id), "name": s.target_name, "active": s.active,
                    "reason": s.reason, "received_frames": s.received_frames,
                    "pending": s.pending, "language": s.language} for s in sessions]
        lines, keys = [], {}
        for session in sessions:
            for original in session.lines:
                line = dict(original)
                line["id"] = f"{session.target_id}:{original['id']}"
                line["author_id"] = str(session.target_id)
                keys[line["id"]] = (session.id, original["id"])
                lines.append(line)
        lines.sort(key=lambda line: (line["timestamp"], line["author_id"], int(line["id"].split(":")[1])))
        active = any(s.active for s in sessions)
        payload = {"id": group.id, "kind": "group", "active": active,
                   "reason": "" if active else "群組字幕已結束。",
                   "target_name": "多人字幕", "channel_name": group.channel_name,
                   "members": members, "pending": sum(s.pending for s in sessions),
                   "received_frames": sum(s.received_frames for s in sessions),
                   "dropped_chunks": sum(s.dropped_chunks for s in sessions),
                   "error": "；".join(f"{s.target_name}：{s.error}" for s in sessions if s.active and s.error),
                   "lines": lines[-200:]}
        return self.translate_payload(group_id, payload, target, source_keys=keys)

    def translate_payload(self, session_id, payload, target, *, source_keys=None):
        payload["translation_target"] = target
        if target:
            target = self.translator._normalize_target(target)
            for line in reversed(payload["lines"]):
                source_id, line_id = source_keys[line["id"]] if source_keys is not None else (session_id, line["id"])
                key = (source_id, line_id, target)
                cached = self.translation_cache.get(key)
                if cached is None and not self.closed and len(self.translation_tasks) < 16:
                    cached = {"status": "pending", "text": ""}
                    self.translation_cache[key] = cached
                    self._translations.create(self._translate(key, line["text"], target), name='translate')
                line["translation"] = dict(cached) if cached else {"status": "pending", "text": ""}
            while len(self.translation_cache) > 2048:
                key, value = next(iter(self.translation_cache.items()))
                if value["status"] == "pending":
                    break
                self.translation_cache.pop(key)
        return payload

    async def _translate(self, key, text: str, target: str) -> None:
        try:
            async with self.translation_limit:
                translated = await self.translator.translate(text, target=target)
            self.translation_cache[key] = {"status": "done", "text": translated}
        except asyncio.CancelledError:
            self.translation_cache.pop(key, None)
            raise
        except Exception:
            self.translation_cache[key] = {"status": "error", "text": "翻譯暫時無法使用。"}
            LOG.exception("Caption translation failed")

    async def close(self) -> None:
        if self._shutdown is None:
            self.closed = True
            self._shutdown = asyncio.create_task(self._close(), name='captions-shutdown')
        try:
            await asyncio.shield(self._shutdown)
        except asyncio.CancelledError:
            await asyncio.shield(self._shutdown)
            raise

    async def _close(self) -> None:
        self._background.cancel()
        self._translations.cancel()
        try:
            await asyncio.gather(self._background.close(), self._translations.close())
        finally:
            while not self.queue.empty():
                session_id, _, _ = self.queue.get_nowait()
                session = self.sessions.get(session_id)
                if session:
                    session.pending = max(0, session.pending-1)
                self.queue.task_done()
            if self.http:
                await self.http.close()
