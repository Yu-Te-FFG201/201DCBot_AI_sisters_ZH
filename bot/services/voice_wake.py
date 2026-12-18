"""CPU-only wake-word observation. No transcription, replies, or audio storage.

The Discord receive thread only submits bounded PCM packets. One dedicated
worker owns the selected role detectors and independent user decoder/resampler states.
Candidates are observations, not ground truth; manual trial and candidate labels
are intentionally separate so an unlabeled candidate never becomes an accuracy
claim.
"""
from __future__ import annotations

import asyncio
from collections import Counter, OrderedDict, deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import logging
import math
from pathlib import Path
import queue
import tempfile
import threading
import time
from typing import Callable
import uuid

import numpy as np
import soxr


LOG = logging.getLogger(__name__)
TARGETS = frozenset({'i401', 'u2501'})
KEYWORD_POLICY = 'hey_or_ok_prefix_v1'
WAKE_PHRASES = {
    'i401': frozenset({'嘿四零一', 'OK四零一'}),
    'u2501': frozenset({'嘿二五零一', 'OK二五零一'}),
}
# These are the model's official phone+ppinyin units. Check the acoustic units
# as well as the display label, so relabeling bare-name tokens cannot bypass
# the required prefix. English OK comes from the pinned model's en.phone.
_WAKE_TOKENS = {
    '嘿四零一': ('h', 'ēi', 's', 'ì', 'l', 'íng', 'y', 'ī'),
    'OK四零一': ('OW1', 'K', 'EY1', 's', 'ì', 'l', 'íng', 'y', 'ī'),
    '嘿二五零一': ('h', 'ēi', 'èr', 'w', 'ǔ', 'l', 'íng', 'y', 'ī'),
    'OK二五零一': ('OW1', 'K', 'EY1', 'èr', 'w', 'ǔ', 'l', 'íng', 'y', 'ī'),
}
DEFAULT_THRESHOLD = 0.15
from bot.config import PROJECT_ROOT

DEFAULT_MANIFEST = PROJECT_ROOT / 'models' / 'voice-wake' / 'manifest.json'


def is_allowed_wake_phrase(phrase, target):
    """Only an explicit 嘿/OK plus the matching role is a wake phrase.

    This constrains the phrase itself; it does not require the phrase to begin
    at the first audio frame of an utterance or introduce semantic routing.
    """
    return (isinstance(phrase, str) and isinstance(target, str)
            and phrase in WAKE_PHRASES.get(target, ()))


def selected_targets(targets=None):
    if targets is None:
        return tuple(sorted(TARGETS))
    if isinstance(targets, str):
        raise ValueError('Voice-wake targets must be a collection of identities')
    values = frozenset(targets)
    if not values or not values <= TARGETS:
        raise ValueError('Voice-wake targets must contain i401 and/or u2501')
    return tuple(sorted(values))


class SherpaWakeEngine:
    """One CPU KeywordSpotter per selected role; each caller owns its streams.

    ``feed`` accepts normalized float32 mono samples at 16 kHz. It is also the
    small synchronous API used by the offline evaluator, outside receive threads.
    """

    def __init__(self, manifest_path=DEFAULT_MANIFEST, *, threshold=DEFAULT_THRESHOLD, score=1.0, targets=None):
        self.targets = selected_targets(targets)
        if not math.isfinite(threshold) or not 0 < threshold <= 1:
            raise ValueError('Wake threshold must be in (0, 1]')
        if not math.isfinite(score) or score < 0:
            raise ValueError('Wake boosting score must be finite and nonnegative')
        manifest_path = Path(manifest_path).resolve()
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        if (manifest.get('schema_version') != 1 or manifest.get('sample_rate') != 16000
                or manifest.get('provider') != 'cpu'):
            raise ValueError('Unsupported voice-wake manifest')
        paths = {}
        for name in ('encoder', 'decoder', 'joiner', 'tokens', 'keywords'):
            spec = manifest['files'][name]
            path = (manifest_path.parent / spec['path']).resolve()
            if not path.is_relative_to(manifest_path.parent) or not path.is_file():
                raise ValueError('Invalid wake model file: '+name)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest != spec.get('sha256'):
                raise ValueError('Wake model checksum mismatch: '+name)
            paths[name] = str(path)
        self.labels = {}
        for keyword in manifest['keywords']:
            phrase, target = keyword['phrase'], keyword['target']
            if not is_allowed_wake_phrase(phrase, target):
                raise ValueError('Wake keywords must require 嘿 or OK plus the matching identity; reinstall voice-wake assets')
            if phrase in self.labels and self.labels[phrase] != target:
                raise ValueError('Ambiguous wake keyword')
            self.labels[phrase] = target
        if set(self.labels.values()) != TARGETS:
            raise ValueError('Both voice-wake identities must be configured')
        role_lines = {target: [] for target in self.targets}
        for line in Path(paths['keywords']).read_text(encoding='utf-8').splitlines():
            if not line.strip():
                continue
            encoded, separator, phrase = line.rpartition('@')
            phrase = phrase.strip()
            if not separator or not encoded.strip() or phrase not in self.labels:
                raise ValueError('Wake keyword file does not match manifest labels')
            if tuple(encoded.split()) != _WAKE_TOKENS[phrase]:
                raise ValueError('Wake keyword acoustic tokens do not match required prefix and identity')
            target = self.labels[phrase]
            if target in role_lines:
                role_lines[target].append(line)
        if any(not lines for lines in role_lines.values()):
            raise ValueError('Selected voice-wake identity has no encoded keywords')
        import sherpa_onnx

        self.model_id = str(manifest['model_id'])
        self.threshold = threshold
        self.score = score
        # The installed API's create_stream(keywords) *adds* keywords to the
        # constructor's list, so it cannot isolate an existing two-role list.
        # Give each selected detector its own strict list at construction.
        self._keyword_directory = tempfile.TemporaryDirectory(prefix='sounder-wake-keywords-')
        self.spotters = {}
        for target in self.targets:
            keyword_path = Path(self._keyword_directory.name) / (target+'.txt')
            keyword_path.write_text('\n'.join(role_lines[target])+'\n', encoding='utf-8')
            self.spotters[target] = sherpa_onnx.KeywordSpotter(
                tokens=paths['tokens'], encoder=paths['encoder'], decoder=paths['decoder'],
                joiner=paths['joiner'], keywords_file=str(keyword_path),
                num_threads=1, provider='cpu', keywords_threshold=threshold,
                keywords_score=score,
            )

    def create_stream(self):
        return {target: spotter.create_stream() for target, spotter in self.spotters.items()}

    def reset(self, stream):
        for target, spotter in self.spotters.items():
            spotter.reset_stream(stream[target])

    def feed(self, stream, samples):
        samples = np.asarray(samples, dtype=np.float32)
        if samples.ndim != 1 or len(samples) > 16000:
            raise ValueError('Feed at most one second of 16 kHz mono audio at once')
        detected = []
        for target, spotter in self.spotters.items():
            decoder = stream[target]
            decoder.accept_waveform(16000, samples)
            iterations = 0
            while spotter.is_ready(decoder):
                iterations += 1
                if iterations > 256:
                    raise RuntimeError('Wake decoder failed to consume audio')
                spotter.decode_stream(decoder)
                result = spotter.get_result(decoder)
                phrase = result if isinstance(result, str) else getattr(result, 'keyword', '')
                if phrase:
                    spotter.reset_stream(decoder)
                    # The detector fixes the recipient. A mislabel cannot
                    # invite its sibling or start another local-model pass.
                    if self.labels.get(phrase) == target and is_allowed_wake_phrase(phrase, target):
                        detected.append({'target': target, 'phrase': phrase})
        return detected


@dataclass
class _UserStream:
    decoder: object
    resampler: object
    version: tuple
    last_packet: float
    last_duration: float = .02
    idle_flushed: bool = False


@dataclass
class _Metrics:
    started: float
    elapsed: float = 0
    enabled_since: float | None = None
    received_audio_seconds: float = 0
    processed_audio_seconds: float = 0
    inference_wall_seconds: float = 0
    worker_thread_cpu_seconds: float = 0
    max_queue_delay_seconds: float = 0
    counters: Counter = field(default_factory=Counter)
    targets: Counter = field(default_factory=Counter)
    annotations: Counter = field(default_factory=Counter)
    users: OrderedDict = field(default_factory=OrderedDict)
    events: deque = field(default_factory=lambda: deque(maxlen=100))
    trials: dict = field(default_factory=lambda: {key: Counter() for key in TARGETS})


class VoiceWakeObserver:
    """Thread-safe shadow observer shared by the voice-service bot.

    ``enable/disable/feed/remove_user/reset_channel/snapshot`` are synchronous
    and safe from Discord's receive thread. ``start/close`` are awaited on the
    application's event loop. The optional callback runs on the worker thread
    and receives metadata only; it must return promptly.
    """

    def __init__(self, manifest_path=DEFAULT_MANIFEST, *, queue_size=256, max_streams=64,
                 callback: Callable[[dict], None] | None = None, threshold=DEFAULT_THRESHOLD, score=1.0,
                 cooldown_seconds=2.0, stale_seconds=1.0, clock=time.monotonic,
                 engine_factory=None, targets=None):
        if (not 1 <= queue_size <= 4096 or not 1 <= max_streams <= 256
                or not .1 <= cooldown_seconds <= 30 or not .1 <= stale_seconds <= 10):
            raise ValueError('Invalid voice-wake runtime limits')
        self.manifest_path = Path(manifest_path)
        self.targets = selected_targets(targets)
        self.threshold, self.score = threshold, score
        self.max_streams = max_streams
        self.callback = callback
        self.cooldown_seconds, self.stale_seconds = cooldown_seconds, stale_seconds
        self.clock = clock
        self.engine_factory = engine_factory
        self.engine = None
        self._queue = queue.Queue(maxsize=queue_size)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self._start_lock = asyncio.Lock()
        self._loading_task = None
        self._close_task = None
        self._active = {}
        self._metrics = OrderedDict()
        self._user_versions = {}
        self._discontinuous = set()
        self._pending = Counter()
        self._idle_flushing = set()
        self._states = {}
        self._last_candidates = {}
        self._version = 0
        self._error = ''
        self._process_started = time.process_time()
        self._wall_started = self.clock()

    async def start(self):
        async with self._start_lock:
            if self._stop.is_set():
                raise RuntimeError('Voice-wake observer is closed')
            if self._thread is not None:
                return
            factory = self.engine_factory or (
                lambda: SherpaWakeEngine(self.manifest_path, threshold=self.threshold, score=self.score,
                                        targets=self.targets))
            # Loading/checksums and ONNX initialization cannot block the UI loop.
            self._loading_task = asyncio.create_task(asyncio.to_thread(factory), name='voice-wake-model-load')
            try:
                try:
                    self.engine = await asyncio.shield(self._loading_task)
                except asyncio.CancelledError:
                    # A Python cancellation cannot stop ONNX initialization in
                    # its physical thread. Retain ownership until it completes.
                    while not self._loading_task.done():
                        try:
                            await asyncio.shield(self._loading_task)
                        except asyncio.CancelledError:
                            continue
                        except Exception:
                            break
                    if not self._loading_task.cancelled():
                        self._loading_task.exception()
                    raise
            finally:
                self._loading_task = None
            if self._stop.is_set():
                self.engine = None
                raise RuntimeError('Voice-wake observer closed during model load')
            self._thread = threading.Thread(target=self._run, name='sounder-voice-wake', daemon=True)
            self._thread.start()

    def enable(self, guild_id, channel_id):
        scope = (int(guild_id), int(channel_id))
        with self._lock:
            if self._stop.is_set() or self._thread is None:
                raise RuntimeError('Voice-wake observer is not running')
            if scope in self._active:
                return
            if len(self._active) >= 32:
                raise RuntimeError('Voice-wake channel limit reached')
            now = self.clock()
            self._version += 1
            self._active[scope] = self._version
            metrics = self._metrics.setdefault(scope, _Metrics(now))
            metrics.enabled_since = now
            self._metrics.move_to_end(scope)
            while len(self._metrics) > 128:
                victim = next((key for key in self._metrics if key not in self._active), None)
                if victim is None:
                    break
                del self._metrics[victim]

    def disable(self, guild_id, channel_id):
        scope = (int(guild_id), int(channel_id))
        with self._lock:
            self._active.pop(scope, None)
            metrics = self._metrics.get(scope)
            if metrics is not None and metrics.enabled_since is not None:
                metrics.elapsed += max(0, self.clock()-metrics.enabled_since)
                metrics.enabled_since = None
            self._forget_scope_versions(scope)

    def _forget_scope_versions(self, scope):
        for key in list(self._user_versions):
            if key[:2] == scope:
                del self._user_versions[key]
        self._discontinuous = {key for key in self._discontinuous if key[:2] != scope}

    def reset_channel(self, guild_id, channel_id):
        scope = (int(guild_id), int(channel_id))
        with self._lock:
            if scope in self._active:
                self._version += 1
                self._active[scope] = self._version
            self._forget_scope_versions(scope)

    def remove_user(self, guild_id, channel_id, user_id):
        key = (int(guild_id), int(channel_id), int(user_id))
        with self._lock:
            self._user_versions[key] = self._user_versions.get(key, 0)+1
            self._discontinuous.add(key)
            self._last_candidates.pop(key, None)
            if len(self._user_versions) > self.max_streams*4:
                # Invalidate the whole scope before discarding tombstones;
                # queued packets from a former member must not become valid.
                self.reset_channel(guild_id, channel_id)

    def feed(self, guild_id, channel_id, user, pcm, *, now=None):
        if (user is None or getattr(user, 'bot', False) or type(getattr(user, 'id', None)) is not int
                or not pcm or len(pcm) % 4 or len(pcm) > 19200):
            return False
        scope = (int(guild_id), int(channel_id))
        key = (*scope, user.id)
        with self._lock:
            generation = self._active.get(scope)
            if generation is None or self._stop.is_set():
                return False
            metrics = self._metrics[scope]
            metrics.counters['received_packets'] += 1
            metrics.received_audio_seconds += len(pcm)/192000
            user_metrics = self._user_metrics(metrics, user.id)
            user_metrics['received_audio_seconds'] += len(pcm)/192000
            packet = (key, (generation, self._user_versions.get(key, 0)),
                      self.clock() if now is None else now, bytes(pcm))
            try:
                self._queue.put_nowait(packet)
                self._pending[key] += 1
                return True
            except queue.Full:
                metrics.counters['queue_dropped_packets'] += 1
                # A flag alone could be consumed by an older queued packet.
                # Invalidate all pre-drop packets for this user, including an
                # in-flight inference, so no decoder spans a missing phoneme.
                self._user_versions[key] = self._user_versions.get(key, 0)+1
                self._discontinuous.add(key)
                return False

    @staticmethod
    def _user_metrics(metrics, user_id):
        record = metrics.users.setdefault(user_id, Counter())
        metrics.users.move_to_end(user_id)
        while len(metrics.users) > 256:
            metrics.users.popitem(last=False)
        return record

    def _valid(self, key, version):
        return (not self._stop.is_set() and self._active.get(key[:2]) == version[0]
                and self._user_versions.get(key, 0) == version[1])

    def settled(self, guild_id, channel_id, user_id, cutoff):
        """Whether a controlled trial's final accepted audio has fully drained.

        Count queued and physically running jobs across all generations. A
        disabled/replaced stream or speech continuing beyond the trial cutoff
        cannot establish a measured miss.
        """
        key = (int(guild_id), int(channel_id), int(user_id))
        with self._lock:
            if self._pending.get(key, 0) or key in self._idle_flushing:
                return False
            stream = self._states.get(key)
            return bool(stream is not None and self._valid(key, stream.version)
                        and stream.idle_flushed and stream.last_packet <= cutoff)

    def _finished_packet(self, key):
        with self._lock:
            self._pending[key] -= 1
            if self._pending[key] <= 0:
                del self._pending[key]

    def _prune(self, now):
        with self._lock:
            for key, stream in list(self._states.items()):
                if not self._valid(key, stream.version) or now-stream.last_packet > 30:
                    del self._states[key]
                    self._last_candidates.pop(key, None)

    def _stream(self, key, version, now):
        stream = self._states.get(key)
        with self._lock:
            discontinuous = key in self._discontinuous
            self._discontinuous.discard(key)
        if (stream is None or stream.version != version or now-stream.last_packet > .5
                or stream.idle_flushed or discontinuous):
            if stream is None and len(self._states) >= self.max_streams:
                oldest = min(self._states, key=lambda item: self._states[item].last_packet)
                del self._states[oldest]
                self._last_candidates.pop(oldest, None)
            stream = _UserStream(self.engine.create_stream(),
                                 soxr.ResampleStream(48000, 16000, 1, dtype='float32', quality='LQ'),
                                 version, now)
            self._states[key] = stream
        return stream

    @contextmanager
    def _measure(self, scope):
        wall_start, cpu_start = time.perf_counter(), time.thread_time()
        try:
            yield
        finally:
            wall_elapsed = time.perf_counter()-wall_start
            cpu_elapsed = time.thread_time()-cpu_start
            with self._lock:
                # Stopping a channel invalidates candidates, not physical CPU
                # already spent. A retired/evicted scope needs no further write.
                metrics = self._metrics.get(scope)
                if metrics is not None:
                    metrics.inference_wall_seconds += wall_elapsed
                    metrics.worker_thread_cpu_seconds += cpu_elapsed
                    metrics.counters['compute_attempts'] += 1

    def _process(self, packet):
        key, version, received, pcm = packet
        now = self.clock()
        with self._lock:
            if not self._valid(key, version):
                metrics = self._metrics.get(key[:2])
                if metrics is not None:
                    metrics.counters['invalidated_packets'] += 1
                return
            metrics = self._metrics[key[:2]]
            delay = max(0, now-received)
            metrics.max_queue_delay_seconds = max(metrics.max_queue_delay_seconds, delay)
            if delay > self.stale_seconds:
                metrics.counters['stale_dropped_packets'] += 1
                self._discontinuous.add(key)
                return
        with self._measure(key[:2]):
            stream = self._stream(key, version, received)
            # Restore short packet-suppression gaps, otherwise separated syllables
            # become adjacent in the decoder's audio timeline.
            gap = max(0, received-stream.last_packet-stream.last_duration)
            detections = []
            if 0.025 < gap <= .5:
                padding = stream.resampler.resample_chunk(np.zeros(int(gap*48000), dtype=np.float32))
                detections.extend(self.engine.feed(stream.decoder, padding))
            mono = np.frombuffer(pcm, dtype='<i2').reshape(-1, 2).mean(axis=1, dtype=np.float32)/np.float32(32768)
            samples = stream.resampler.resample_chunk(mono)
            detections.extend(self.engine.feed(stream.decoder, samples))
        stream.last_packet = received
        stream.last_duration = len(pcm)/192000
        with self._lock:
            if not self._valid(key, version):
                metrics.counters['invalidated_packets'] += 1
                self._states.pop(key, None)
                return
            metrics.processed_audio_seconds += len(pcm)/192000
            self._user_metrics(metrics, key[2])['processed_audio_seconds'] += len(pcm)/192000
            metrics.counters['processed_packets'] += 1
        self._publish(key, version, received, delay, detections)

    def _publish(self, key, version, received, delay, detections):
        published = []
        with self._lock:
            if not self._valid(key, version):
                return
            metrics = self._metrics[key[:2]]
            for hit in detections:
                target = hit.get('target')
                if target not in self.targets or not is_allowed_wake_phrase(hit.get('phrase'), target):
                    continue
                metrics.counters['raw_candidates'] += 1
                last = self._last_candidates.setdefault(key, {})
                if received-last.get(target, float('-inf')) < self.cooldown_seconds:
                    metrics.counters['cooldown_suppressed'] += 1
                    continue
                last[target] = received
                event = {'id': uuid.uuid4().hex[:16], 'guild_id': key[0], 'channel_id': key[1],
                         'user_id': key[2], 'target': target, 'phrase': str(hit.get('phrase', '')),
                         'created_at': datetime.now(timezone.utc).isoformat(), 'label': 'unlabeled',
                         'audio_received_monotonic': received,
                         'queue_delay_ms': round(delay*1000, 2), 'mode': 'shadow'}
                metrics.counters['candidates'] += 1
                metrics.targets[target] += 1
                self._user_metrics(metrics, key[2])['candidates_'+target] += 1
                metrics.annotations['unlabeled'] += 1
                metrics.events.append(event)
                published.append(dict(event))
        if self.callback is not None:
            for event in published:
                try:
                    self.callback(event)
                except Exception:
                    LOG.exception('Voice-wake metadata callback failed')

    def _flush_idle(self, now):
        # Discord omits silence packets. Without explicit tail padding, a name
        # at the end of an utterance can remain inside the model's lookahead
        # forever. Padding is decoder input, never counted as listened audio.
        for key, stream in list(self._states.items()):
            if stream.idle_flushed or now-stream.last_packet < .5:
                continue
            with self._lock:
                if not self._valid(key, stream.version):
                    continue
                self._idle_flushing.add(key)
            try:
                with self._measure(key[:2]):
                    # libsoxr keeps a filter tail. Drain it before model silence,
                    # otherwise the last phoneme can be lost on a short utterance.
                    tail = stream.resampler.resample_chunk(np.empty(0, dtype=np.float32), last=True)
                    hits = self.engine.feed(stream.decoder, tail) if tail.size else []
                    hits.extend(self.engine.feed(stream.decoder, np.zeros(11200, dtype=np.float32)))
                    stream.idle_flushed = True
                with self._lock:
                    metrics = self._metrics.get(key[:2])
                    if metrics is not None:
                        metrics.counters['silence_flushes'] += 1
                self._publish(key, stream.version, stream.last_packet, 0, hits)
            except Exception:
                self._states.pop(key, None)
                with self._lock:
                    metrics = self._metrics.get(key[:2])
                    if metrics is not None:
                        metrics.counters['inference_errors'] += 1
                    self._error = 'Wake inference failed; see service log'
                LOG.exception('Voice-wake silence flush failed')
            finally:
                with self._lock:
                    self._idle_flushing.discard(key)

    def _run(self):
        try:
            while not self._stop.is_set():
                self._prune(self.clock())
                if self._queue.empty():
                    self._flush_idle(self.clock())
                try:
                    packet = self._queue.get(timeout=.05)
                except queue.Empty:
                    continue
                try:
                    self._process(packet)
                except Exception:
                    key = packet[0]
                    self._states.pop(key, None)
                    with self._lock:
                        metrics = self._metrics.get(key[:2])
                        if metrics is not None:
                            metrics.counters['inference_errors'] += 1
                        self._error = 'Wake inference failed; see service log'
                    LOG.exception('Voice-wake shadow inference failed')
                finally:
                    self._finished_packet(packet[0])
                    self._queue.task_done()
        finally:
            self._states.clear()
            self._last_candidates.clear()
            while True:
                try:
                    packet = self._queue.get_nowait()
                    self._finished_packet(packet[0])
                    self._queue.task_done()
                except queue.Empty:
                    break

    def annotate(self, event_id, label, *, guild_id=None, channel_id=None):
        if label not in {'confirmed', 'false_positive', 'uncertain'}:
            raise ValueError('Invalid wake candidate label')
        with self._lock:
            for scope, metrics in self._metrics.items():
                if guild_id is not None and scope[0] != guild_id:
                    continue
                if channel_id is not None and scope[1] != channel_id:
                    continue
                for event in metrics.events:
                    if event['id'] == event_id:
                        metrics.annotations[event['label']] -= 1
                        metrics.annotations[label] += 1
                        event['label'] = label
                        return dict(event)
        raise ValueError('Wake candidate is no longer available')

    def record_trial(self, guild_id, channel_id, user_id, target, detected):
        if target not in self.targets or type(detected) is not bool or type(user_id) is not int:
            raise ValueError('Invalid wake trial')
        with self._lock:
            metrics = self._metrics.get((int(guild_id), int(channel_id)))
            if metrics is None:
                raise ValueError('No observation session for this channel')
            metrics.trials[target]['hit' if detected else 'miss'] += 1
            return dict(metrics.trials[target])

    def snapshot(self, guild_id=None, channel_id=None):
        with self._lock:
            now = self.clock()
            labels = getattr(self.engine, 'labels', None)
            wake_phrases = {
                target: sorted(phrase for phrase, owner in labels.items()
                               if owner == target and is_allowed_wake_phrase(phrase, target))
                if isinstance(labels, dict) else sorted(WAKE_PHRASES[target])
                for target in self.targets
            }
            channels = []
            for scope, metrics in self._metrics.items():
                if guild_id is not None and scope[0] != guild_id:
                    continue
                if channel_id is not None and scope[1] != channel_id:
                    continue
                elapsed = metrics.elapsed+(max(0, now-metrics.enabled_since)
                                           if metrics.enabled_since is not None else 0)
                labels = Counter(event['label'] for event in metrics.events)
                channels.append({
                    'guild_id': scope[0], 'channel_id': scope[1], 'enabled': scope in self._active,
                    'elapsed_seconds': elapsed,
                    'received_audio_seconds': metrics.received_audio_seconds,
                    'processed_audio_seconds': metrics.processed_audio_seconds,
                    'speaker_audio_hours': metrics.processed_audio_seconds/3600,
                    'inference_wall_seconds': metrics.inference_wall_seconds,
                    'worker_thread_cpu_seconds': metrics.worker_thread_cpu_seconds,
                    'worker_cpu_one_core_percent': 100*metrics.worker_thread_cpu_seconds/elapsed if elapsed else 0,
                    'compute_wall_per_audio_second': (metrics.inference_wall_seconds/metrics.processed_audio_seconds
                                                      if metrics.processed_audio_seconds else None),
                    'max_queue_delay_seconds': metrics.max_queue_delay_seconds,
                    'counters': dict(metrics.counters), 'targets': dict(metrics.targets),
                    'candidate_labels_recent': dict(labels),
                    'annotations': dict(metrics.annotations),
                    'users_recent': [{'user_id': user_id, **dict(record),
                                      'speaker_audio_hours': record['processed_audio_seconds']/3600}
                                     for user_id, record in metrics.users.items()],
                    'events': [dict(event) for event in metrics.events],
                    'trials': {target: {**dict(counts), 'recall': (counts['hit']/(counts['hit']+counts['miss'])
                                if counts['hit']+counts['miss'] else None)}
                               for target, counts in metrics.trials.items()},
                })
            return {'mode': 'shadow', 'active_targets': list(self.targets),
                    'keyword_policy': KEYWORD_POLICY, 'wake_phrases': wake_phrases,
                    'detector_mode': 'independent_role_keyword_spotters',
                    'ready': (self._thread is not None and self._thread.is_alive()
                                               and not self._stop.is_set()),
                    'model_id': getattr(self.engine, 'model_id', ''), 'threshold': self.threshold,
                    'score': self.score, 'queue_depth': self._queue.qsize(),
                    'queue_capacity': self._queue.maxsize, 'stream_count': len(self._states),
                    'error': self._error, 'channels': channels,
                    'process_cpu_seconds_since_start': time.process_time()-self._process_started,
                    'process_cpu_scope': 'entire_bot_process_including_other_work',
                    'wall_seconds_since_start': max(0, now-self._wall_started)}

    async def _close(self):
        with self._lock:
            for scope in list(self._active):
                self.disable(*scope)
            self._stop.set()
        # start() keeps this lock until the physical loader completes, even
        # when its requesting coroutine has been cancelled.
        async with self._start_lock:
            if self._thread is not None:
                await asyncio.to_thread(self._thread.join)
            self.engine = None

    async def close(self):
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close(), name='voice-wake-shutdown')
        try:
            await asyncio.shield(self._close_task)
        except asyncio.CancelledError:
            await asyncio.shield(self._close_task)
            raise
