"""Bounded, speaker-isolated PCM capture after a confirmed KWS candidate.

No file, network, ASR or model operations occur here. The receive thread may
call feed while the event loop calls begin/tick/cancellation methods.
"""
from __future__ import annotations

import audioop
from collections import Counter, OrderedDict, deque
from dataclasses import dataclass, field
import math
import threading
import time
import uuid

from bot.services.voice_wake import is_allowed_wake_phrase


PCM_BYTES_PER_SECOND = 48000 * 2 * 2


@dataclass(frozen=True)
class CaptureResult:
    id: str
    guild_id: int
    channel_id: int
    user_id: int
    target: str
    phrase: str
    event_id: str
    pcm: bytes = field(repr=False)
    started_at: float
    wake_at: float
    ended_at: float
    reason: str
    token: tuple[int, int]
    received_audio_seconds: float
    followup_voice: bool

    def metadata(self) -> dict:
        """Metadata may be logged; PCM must stay out of the event journal."""
        return {
            'capture_id': self.id, 'guild_id': self.guild_id,
            'channel_id': self.channel_id, 'user_id': self.user_id,
            'target': self.target, 'phrase': self.phrase, 'event_id': self.event_id,
            'started_at': self.started_at, 'wake_at': self.wake_at,
            'ended_at': self.ended_at, 'reason': self.reason,
            'audio_seconds': len(self.pcm)/PCM_BYTES_PER_SECOND,
            'received_audio_seconds': self.received_audio_seconds,
            'followup_voice': self.followup_voice,
        }


@dataclass
class _Packet:
    at: float
    pcm: bytes
    voiced: bool


@dataclass
class _Capture:
    id: str
    key: tuple[int, int, int]
    token: tuple[int, int]
    target: str
    phrase: str
    event_id: str
    started_at: float
    wake_at: float
    opened_at: float
    pcm: bytearray = field(default_factory=bytearray)
    last_packet: float | None = None
    last_duration: float = .02
    last_voice: float | None = None
    received_audio_seconds: float = 0
    followup_voice: bool = False
    full: bool = False


class WakeCapture:
    """Two-second per-speaker pre-roll and one bounded utterance per wake.

    Endpointing uses a cheap RMS gate, or the caller's optional voiced flag.
    It is a speech-activity heuristic, not an ASR or semantic decision. A four
    second initial window lets someone hear the hit cue before speaking. After
    that window, one second without that speaker's voice completes the clip.
    """

    def __init__(self, *, preroll_seconds=2.0, silence_seconds=1.0,
                 max_seconds=20.0, wait_seconds=4.0, max_users=64,
                 max_captures=4, rms_threshold=120, clock=time.monotonic):
        values = (preroll_seconds, silence_seconds, max_seconds, wait_seconds)
        if (any(not isinstance(value, (int, float)) or not math.isfinite(value) for value in values)
                or not .1 <= preroll_seconds <= 5 or not .2 <= silence_seconds <= 3
                or not 2 <= max_seconds <= 60 or not 0 <= wait_seconds <= max_seconds
                or not 1 <= max_users <= 256 or not 1 <= max_captures <= 16
                or not 0 <= rms_threshold <= 32767):
            raise ValueError('Invalid wake capture limits')
        self.preroll_seconds = float(preroll_seconds)
        self.silence_seconds = float(silence_seconds)
        self.max_seconds = float(max_seconds)
        self.wait_seconds = float(wait_seconds)
        self.max_users, self.max_captures = max_users, max_captures
        self.rms_threshold = rms_threshold
        self.clock = clock
        self.ring_limit = int(preroll_seconds*PCM_BYTES_PER_SECOND)//4*4
        self.capture_limit = int((preroll_seconds+max_seconds)*PCM_BYTES_PER_SECOND)//4*4
        self._lock = threading.RLock()
        self._active = {}
        self._version = 0
        self._users = {}
        self._rings = OrderedDict()
        self._ring_sizes = {}
        self._captures = {}
        self._ready = deque()
        self._metrics = OrderedDict()
        self.closed = False

    @staticmethod
    def _scope(guild_id, channel_id):
        return int(guild_id), int(channel_id)

    def _count(self, scope, name, amount=1):
        counters = self._metrics.setdefault(scope, Counter())
        counters[name] += amount
        self._metrics.move_to_end(scope)
        while len(self._metrics) > 128:
            victim = next((key for key in self._metrics if key not in self._active), None)
            if victim is None:
                break
            self._metrics.pop(victim, None)

    def enable(self, guild_id, channel_id):
        scope = self._scope(guild_id, channel_id)
        with self._lock:
            if self.closed:
                raise RuntimeError('Wake capture is closed')
            if scope not in self._active:
                if len(self._active) >= 32:
                    raise RuntimeError('Wake capture channel limit reached')
                self._version += 1
                self._active[scope] = self._version
                self._count(scope, 'enabled')

    def _drop_scope(self, scope):
        for key in list(self._rings):
            if key[:2] == scope:
                self._rings.pop(key, None)
                self._ring_sizes.pop(key, None)
        for key in list(self._captures):
            if key[:2] == scope:
                self._captures.pop(key, None)
                self._count(scope, 'cancelled')
        self._ready = deque(result for result in self._ready
                            if (result.guild_id, result.channel_id) != scope)
        self._users = {key: version for key, version in self._users.items() if key[:2] != scope}

    def disable(self, guild_id, channel_id):
        scope = self._scope(guild_id, channel_id)
        with self._lock:
            self._active.pop(scope, None)
            self._drop_scope(scope)

    def reset_channel(self, guild_id, channel_id):
        scope = self._scope(guild_id, channel_id)
        with self._lock:
            if scope in self._active:
                self._version += 1
                self._active[scope] = self._version
            self._drop_scope(scope)

    def clear_preroll(self, guild_id, channel_id):
        """Forget buffered microphone echo without invalidating a frozen clip."""
        scope = self._scope(guild_id, channel_id)
        with self._lock:
            for key in list(self._rings):
                if key[:2] == scope:
                    self._rings.pop(key, None)
                    self._ring_sizes.pop(key, None)

    def remove_user(self, guild_id, channel_id, user_id):
        key = (*self._scope(guild_id, channel_id), int(user_id))
        with self._lock:
            self._users[key] = self._users.get(key, 0)+1
            self._rings.pop(key, None)
            self._ring_sizes.pop(key, None)
            if self._captures.pop(key, None) is not None:
                self._count(key[:2], 'cancelled')
            self._ready = deque(result for result in self._ready
                                if (result.guild_id, result.channel_id, result.user_id) != key)
            # Keep departed-user tombstones bounded without reviving old work.
            if len(self._users) > self.max_users*4:
                self.reset_channel(*key[:2])

    def _token(self, key):
        return self._active.get(key[:2]), self._users.get(key, 0)

    def _valid(self, key, token):
        return not self.closed and token[0] is not None and self._token(key) == token

    def is_current(self, result: CaptureResult):
        with self._lock:
            return self._valid((result.guild_id, result.channel_id, result.user_id), result.token)

    def _prune_rings(self, now):
        for key, ring in list(self._rings.items()):
            size = self._ring_sizes[key]
            while ring and (now-ring[0].at > self.preroll_seconds or size > self.ring_limit):
                size -= len(ring.popleft().pcm)
            if not ring:
                self._rings.pop(key, None)
                self._ring_sizes.pop(key, None)
            else:
                self._ring_sizes[key] = size

    def _append(self, capture, packet):
        if capture.last_packet is not None:
            gap = max(0, packet.at-capture.last_packet-capture.last_duration)
            gap_bytes = min(int(gap*PCM_BYTES_PER_SECOND)//4*4,
                            max(0, self.capture_limit-len(capture.pcm)))
            if gap_bytes:
                capture.pcm.extend(bytes(gap_bytes))
        remaining = self.capture_limit-len(capture.pcm)
        capture.pcm.extend(packet.pcm[:remaining])
        capture.received_audio_seconds += min(len(packet.pcm), remaining)/PCM_BYTES_PER_SECOND
        capture.last_packet = packet.at
        capture.last_duration = len(packet.pcm)/PCM_BYTES_PER_SECOND
        if packet.voiced:
            capture.last_voice = packet.at
            if packet.at > capture.wake_at+.1:
                capture.followup_voice = True
        capture.full = len(capture.pcm) >= self.capture_limit

    def feed(self, guild_id, channel_id, user, pcm, *, now=None, voiced=None):
        """Accept valid human PCM only; no audio inference or I/O occurs here."""
        if (user is None or getattr(user, 'bot', False) or type(getattr(user, 'id', None)) is not int
                or not isinstance(pcm, bytes) or not pcm or len(pcm) % 4 or len(pcm) > 19200):
            return False
        now = self.clock() if now is None else now
        if not isinstance(now, (int, float)) or not math.isfinite(now):
            return False
        key = (*self._scope(guild_id, channel_id), user.id)
        with self._lock:
            if key[:2] not in self._active or self.closed:
                return False
            ring = self._rings.get(key)
            if ring and now < ring[-1].at:
                self._count(key[:2], 'out_of_order_packets')
                return False
            if ring is None:
                if len(self._rings) >= self.max_users:
                    victim = next((candidate for candidate in self._rings if candidate not in self._captures), None)
                    if victim is None:
                        self._count(key[:2], 'user_limit_drops')
                        return False
                    self._rings.pop(victim, None)
                    self._ring_sizes.pop(victim, None)
                ring = deque()
                self._rings[key] = ring
                self._ring_sizes[key] = 0
            self._rings.move_to_end(key)
            packet = _Packet(float(now), pcm, audioop.rms(pcm, 2) >= self.rms_threshold
                             if voiced is None else bool(voiced))
            ring.append(packet)
            self._ring_sizes[key] += len(pcm)
            self._count(key[:2], 'received_packets')
            capture = self._captures.get(key)
            if capture is not None:
                # The event loop can be delayed. Do not attach a later sentence
                # after the original one had already reached its endpoint.
                reason = self._finish_reason(capture, now)
                if reason is not None:
                    self._finish(key, reason, now)
                else:
                    self._append(capture, packet)
            self._prune_rings(now)
            return True

    def begin(self, event, *, now=None):
        """Start one clip from the waking speaker's own recent packets."""
        if (not is_allowed_wake_phrase(event.get('phrase'), event.get('target'))
                or any(type(event.get(name)) is not int for name in ('guild_id', 'channel_id', 'user_id'))):
            return False
        now = self.clock() if now is None else now
        wake_at = event.get('audio_received_monotonic', now)
        if (not isinstance(wake_at, (int, float)) or not math.isfinite(wake_at)
                or not isinstance(now, (int, float)) or not math.isfinite(now)
                or not 0 <= now-wake_at <= 3):
            return False
        key = (event['guild_id'], event['channel_id'], event['user_id'])
        with self._lock:
            if key[:2] not in self._active or self.closed:
                return False
            if key in self._captures:
                self._count(key[:2], 'busy_speaker')
                return False
            if len(self._captures)+len(self._ready) >= self.max_captures:
                self._count(key[:2], 'capture_limit_drops')
                return False
            self._prune_rings(now)
            ring = self._rings.get(key)
            if not ring:
                self._count(key[:2], 'missing_preroll')
                return False
            first = ring[0]
            capture = _Capture(uuid.uuid4().hex[:16], key, self._token(key), event['target'], event['phrase'],
                               str(event.get('id', ''))[:128], first.at-len(first.pcm)/PCM_BYTES_PER_SECOND,
                               float(wake_at), float(now))
            for packet in ring:
                self._append(capture, packet)
            self._captures[key] = capture
            self._count(key[:2], 'started')
            return True

    def _finish_reason(self, capture, now):
        if capture.full or now-capture.opened_at >= self.max_seconds:
            return 'max_duration'
        if now-capture.opened_at < self.wait_seconds:
            return None
        last_voice = capture.last_voice if capture.last_voice is not None else capture.wake_at
        if now-last_voice >= self.silence_seconds:
            return 'silence' if capture.followup_voice else 'no_followup'
        return None

    def _finish(self, key, reason, now):
        capture = self._captures.pop(key)
        if not self._valid(key, capture.token):
            return
        # The total number of active plus ready clips is admission-bounded.
        self._ready.append(CaptureResult(
            capture.id, *key, capture.target, capture.phrase, capture.event_id,
            bytes(capture.pcm), capture.started_at, capture.wake_at, float(now),
            reason, capture.token, capture.received_audio_seconds, capture.followup_voice))
        self._count(key[:2], 'completed_'+reason)

    def tick(self, now=None):
        now = self.clock() if now is None else now
        with self._lock:
            for key, capture in list(self._captures.items()):
                reason = self._finish_reason(capture, now)
                if reason is not None:
                    self._finish(key, reason, now)
            self._prune_rings(now)
            results = [result for result in self._ready if self.is_current(result)]
            self._ready.clear()
            return results

    def snapshot(self, guild_id=None, channel_id=None):
        with self._lock:
            matches = lambda scope: ((guild_id is None or scope[0] == guild_id)
                                     and (channel_id is None or scope[1] == channel_id))
            active = [capture for key, capture in self._captures.items() if matches(key[:2])]
            counters = Counter()
            for scope, record in self._metrics.items():
                if matches(scope):
                    counters.update(record)
            return {
                'active_captures': len(active), 'max_captures': self.max_captures,
                'active_event_ids': [capture.event_id for capture in active],
                'ready_event_ids': [result.event_id for result in self._ready
                                    if matches((result.guild_id, result.channel_id))],
                'max_users': self.max_users, 'max_capture_bytes': self.capture_limit,
                'max_ring_bytes_per_user': self.ring_limit,
                'ring_users': sum(matches(key[:2]) for key in self._rings),
                'ring_bytes': sum(size for key, size in self._ring_sizes.items() if matches(key[:2])),
                'capture_bytes': sum(len(capture.pcm) for capture in active),
                'ready_clips': sum(matches((result.guild_id, result.channel_id)) for result in self._ready),
                'ready_bytes': sum(len(result.pcm) for result in self._ready
                                   if matches((result.guild_id, result.channel_id))),
                'preroll_seconds': self.preroll_seconds, 'silence_seconds': self.silence_seconds,
                'max_seconds': self.max_seconds, 'wait_seconds': self.wait_seconds,
                'endpoint': 'rms_or_caller_voiced',
                'counters': dict(counters),
                'channels': [{'guild_id': scope[0], 'channel_id': scope[1], 'counters': dict(counters)}
                             for scope, counters in self._metrics.items() if matches(scope)],
            }

    def close(self):
        with self._lock:
            self.closed = True
            for scope in list(self._active):
                self.disable(*scope)
            self._ready.clear()
            self._rings.clear()
            self._ring_sizes.clear()


# A descriptive alias is convenient for callers that name controller services.
WakeCaptureManager = WakeCapture
