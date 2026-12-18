"""Wake shadow tests use synthetic PCM and fake decoders, never Discord/APIs."""
import asyncio
import hashlib
import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from bot.services.voice_wake import (KEYWORD_POLICY, WAKE_PHRASES, SherpaWakeEngine,
                                     VoiceWakeObserver, is_allowed_wake_phrase)


class FakeEngine:
    model_id = 'test-cpu-model'

    def __init__(self):
        self.streams = []
        self.calls = []
        self.hit = None
        self.entered = threading.Event()
        self.release = None

    def create_stream(self):
        stream = SimpleNamespace(number=len(self.streams), samples=[])
        self.streams.append(stream)
        return stream

    def feed(self, stream, samples):
        self.calls.append((stream.number, threading.current_thread().name, samples.copy()))
        stream.samples.append(samples.copy())
        self.entered.set()
        if self.release is not None and not self.release.wait(3):
            raise TimeoutError('Synthetic test worker was not released')
        return [dict(self.hit)] if self.hit is not None else []


class ManifestTests(unittest.TestCase):
    def manifest(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        manifest = {'schema_version': 1, 'provider': 'cpu', 'sample_rate': 16000,
                    'model_id': 'test', 'files': {},
                    'keywords': [{'phrase': '嘿四零一', 'target': 'i401'},
                                 {'phrase': '嘿二五零一', 'target': 'u2501'}]}
        for name in ('encoder', 'decoder', 'joiner', 'tokens', 'keywords'):
            data = ('h ēi s ì l íng y ī @嘿四零一\nh ēi èr w ǔ l íng y ī @嘿二五零一\n'.encode('utf-8')
                    if name == 'keywords' else name.encode())
            (root/name).write_bytes(data)
            manifest['files'][name] = {'path': name, 'sha256': hashlib.sha256(data).hexdigest()}
        path = root/'manifest.json'
        path.write_text(json.dumps(manifest), encoding='utf-8')
        return path, manifest

    def test_only_prefixed_phrases_for_matching_role_are_allowed(self):
        for target, phrases in WAKE_PHRASES.items():
            for phrase in phrases:
                self.assertTrue(is_allowed_wake_phrase(phrase, target))
        for phrase, target in (('四零一', 'i401'), ('二五零一', 'u2501'),
                               ('OK 四零一', 'i401'), ('ok四零一', 'i401'),
                               ('你好四零一', 'i401'), ('嘿四零一', 'u2501'),
                               ('OK二五零一', 'i401'), (None, 'i401'),
                               ('嘿四零一', [])):
            with self.subTest(phrase=phrase, target=target):
                self.assertFalse(is_allowed_wake_phrase(phrase, target))

    def test_bare_name_manifest_is_rejected_with_consistent_checksum(self):
        path, manifest = self.manifest()
        manifest['keywords'][0]['phrase'] = '四零一'
        data = 's ì l íng y ī @四零一\nh ēi èr w ǔ l íng y ī @嘿二五零一\n'.encode('utf-8')
        (path.parent/'keywords').write_bytes(data)
        manifest['files']['keywords']['sha256'] = hashlib.sha256(data).hexdigest()
        path.write_text(json.dumps(manifest), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'require 嘿 or OK'):
            SherpaWakeEngine(path)

    def test_prefixed_label_cannot_hide_bare_name_acoustic_tokens(self):
        path, manifest = self.manifest()
        data = 's ì l íng y ī @嘿四零一\nh ēi èr w ǔ l íng y ī @嘿二五零一\n'.encode('utf-8')
        (path.parent/'keywords').write_bytes(data)
        manifest['files']['keywords']['sha256'] = hashlib.sha256(data).hexdigest()
        path.write_text(json.dumps(manifest), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'acoustic tokens'):
            SherpaWakeEngine(path)

    def test_english_ok_prefix_uses_official_phone_units(self):
        path, manifest = self.manifest()
        manifest['keywords'][0]['phrase'] = 'OK四零一'
        data = 'OW1 K EY1 s ì l íng y ī @OK四零一\nh ēi èr w ǔ l íng y ī @嘿二五零一\n'.encode('utf-8')
        (path.parent/'keywords').write_bytes(data)
        manifest['files']['keywords']['sha256'] = hashlib.sha256(data).hexdigest()
        path.write_text(json.dumps(manifest), encoding='utf-8')
        spotter = Mock()
        spotter.is_ready.side_effect = [True, False]
        spotter.get_result.return_value = 'OK四零一'
        constructor = Mock(return_value=spotter)
        with patch.dict('sys.modules', {'sherpa_onnx': SimpleNamespace(KeywordSpotter=constructor)}):
            engine = SherpaWakeEngine(path, targets=('i401',))
        self.addCleanup(engine._keyword_directory.cleanup)
        self.assertEqual(engine.feed(engine.create_stream(), np.zeros(320, np.float32)),
                         [{'target': 'i401', 'phrase': 'OK四零一'}])

    def test_decoder_cannot_publish_a_bare_name(self):
        path, _ = self.manifest()
        spotter = Mock()
        spotter.is_ready.side_effect = [True, False]
        spotter.get_result.return_value = '四零一'
        constructor = Mock(return_value=spotter)
        with patch.dict('sys.modules', {'sherpa_onnx': SimpleNamespace(KeywordSpotter=constructor)}):
            engine = SherpaWakeEngine(path, targets=('i401',))
        self.addCleanup(engine._keyword_directory.cleanup)
        # Even accidentally extending the label map cannot bypass the policy.
        engine.labels['四零一'] = 'i401'
        self.assertEqual(engine.feed(engine.create_stream(), np.zeros(320, np.float32)), [])

    def test_cpu_one_thread_and_manifest_labels_are_used(self):
        path, _ = self.manifest()
        spotter = Mock()
        spotter.is_ready.side_effect = [True, False]
        spotter.get_result.return_value = '嘿四零一'
        constructor = Mock(return_value=spotter)
        with patch.dict('sys.modules', {'sherpa_onnx': SimpleNamespace(KeywordSpotter=constructor)}):
            engine = SherpaWakeEngine(path, threshold=.7, targets=('i401',))
        self.addCleanup(engine._keyword_directory.cleanup)
        constructor.assert_called_once()
        self.assertEqual(constructor.call_args.kwargs['provider'], 'cpu')
        self.assertEqual(constructor.call_args.kwargs['num_threads'], 1)
        self.assertEqual(constructor.call_args.kwargs['keywords_threshold'], .7)
        stream = engine.create_stream()
        self.assertEqual(engine.feed(stream, np.zeros(320, np.float32)),
                         [{'target': 'i401', 'phrase': '嘿四零一'}])
        spotter.reset_stream.assert_called_once_with(stream['i401'])
        stream['i401'].accept_waveform.assert_called_once()

    def test_two_roles_use_independent_detectors_keywords_and_fixed_recipients(self):
        path, _ = self.manifest()
        detectors = []
        keyword_lists = []

        def construct(**kwargs):
            keyword_lists.append(Path(kwargs['keywords_file']).read_text(encoding='utf-8'))
            detector = Mock()
            detector.create_stream.return_value = Mock()
            detector.is_ready.side_effect = [True, False]
            detector.get_result.return_value = '嘿四零一' if not detectors else '嘿二五零一'
            detectors.append(detector)
            return detector

        with patch.dict('sys.modules', {'sherpa_onnx': SimpleNamespace(KeywordSpotter=construct)}):
            engine = SherpaWakeEngine(path)
        self.addCleanup(engine._keyword_directory.cleanup)
        stream = engine.create_stream()
        self.assertEqual(set(stream), {'i401', 'u2501'})
        self.assertIsNot(stream['i401'], stream['u2501'])
        self.assertIn('@嘿四零一', keyword_lists[0])
        self.assertNotIn('@嘿二五零一', keyword_lists[0])
        self.assertIn('@嘿二五零一', keyword_lists[1])
        self.assertNotIn('@嘿四零一', keyword_lists[1])
        self.assertEqual(engine.feed(stream, np.zeros(320, np.float32)), [
            {'target': 'i401', 'phrase': '嘿四零一'}, {'target': 'u2501', 'phrase': '嘿二五零一'}])
        for target, detector in engine.spotters.items():
            detector.decode_stream.assert_called_once_with(stream[target])

    def test_selected_detector_cannot_route_a_sibling_label(self):
        path, _ = self.manifest()
        spotter = Mock()
        spotter.is_ready.side_effect = [True, False]
        spotter.get_result.return_value = '嘿二五零一'
        constructor = Mock(return_value=spotter)
        with patch.dict('sys.modules', {'sherpa_onnx': SimpleNamespace(KeywordSpotter=constructor)}):
            engine = SherpaWakeEngine(path, targets=('i401',))
        self.addCleanup(engine._keyword_directory.cleanup)
        self.assertEqual(engine.feed(engine.create_stream(), np.zeros(320, np.float32)), [])
        constructor.assert_called_once()
        self.assertEqual(set(engine.spotters), {'i401'})

    def test_empty_unknown_or_string_target_selection_is_rejected(self):
        path, _ = self.manifest()
        for targets in ([], ['other'], 'i401'):
            with self.subTest(targets=targets), self.assertRaises(ValueError):
                SherpaWakeEngine(path, targets=targets)

    def test_modified_file_or_manifest_path_escape_fails_before_loading(self):
        path, manifest = self.manifest()
        (path.parent/'encoder').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError, 'checksum'):
            SherpaWakeEngine(path)
        manifest['files']['encoder']['path'] = '../outside.onnx'
        path.write_text(json.dumps(manifest), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'Invalid wake model file'):
            SherpaWakeEngine(path)

    def test_wrong_provider_or_missing_identity_is_rejected(self):
        path, manifest = self.manifest()
        manifest['provider'] = 'cuda'
        path.write_text(json.dumps(manifest), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'Unsupported'):
            SherpaWakeEngine(path)
        manifest['provider'] = 'cpu'
        manifest['keywords'] = manifest['keywords'][:1]
        path.write_text(json.dumps(manifest), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'Both'):
            SherpaWakeEngine(path)


class ObserverTests(unittest.IsolatedAsyncioTestCase):
    async def make_observer(self, **kwargs):
        self.now = 10.0
        self.engine = FakeEngine()
        self.observer = VoiceWakeObserver(clock=lambda: self.now,
                                          engine_factory=lambda: self.engine, **kwargs)
        self.addAsyncCleanup(self.observer.close)
        await self.observer.start()
        self.observer.enable(1, 2)
        self.user = SimpleNamespace(id=3, bot=False)
        self.pcm = np.full(1920, 1000, dtype='<i2').tobytes()
        return self.observer

    async def wait_for(self, predicate):
        deadline = time.monotonic()+3
        while not predicate():
            if time.monotonic() > deadline:
                self.fail('Timed out waiting for synthetic wake worker')
            await asyncio.sleep(.01)

    def channel(self):
        return self.observer.snapshot(1, 2)['channels'][0]

    async def processed(self, count):
        await self.wait_for(lambda: self.channel()['counters'].get('processed_packets', 0) >= count)

    async def test_receive_callback_only_enqueues_and_runs_on_dedicated_thread(self):
        observer = await self.make_observer()
        self.engine.release = threading.Event()
        self.addCleanup(self.engine.release.set)
        before = time.perf_counter()
        self.assertTrue(observer.feed(1, 2, self.user, self.pcm))
        self.assertLess(time.perf_counter()-before, .1)
        await self.wait_for(self.engine.entered.is_set)
        self.assertEqual(self.channel()['counters'].get('processed_packets', 0), 0)
        self.engine.release.set()
        await self.processed(1)
        self.assertTrue(all(name == 'sounder-voice-wake' for _, name, _ in self.engine.calls))
        self.assertEqual(self.channel()['received_audio_seconds'], .02)
        self.assertEqual(self.channel()['processed_audio_seconds'], .02)
        self.assertGreaterEqual(self.channel()['worker_thread_cpu_seconds'], 0)
        self.assertEqual(observer.snapshot()['process_cpu_scope'], 'entire_bot_process_including_other_work')

    async def test_unknown_bots_disabled_channels_and_invalid_pcm_are_ignored(self):
        observer = await self.make_observer()
        for user in (None, SimpleNamespace(id=3, bot=True), SimpleNamespace(bot=False)):
            self.assertFalse(observer.feed(1, 2, user, self.pcm))
        self.assertFalse(observer.feed(1, 5, self.user, self.pcm))
        self.assertFalse(observer.feed(1, 2, self.user, b'x'))
        self.assertFalse(observer.feed(1, 2, self.user, bytes(19204)))
        self.assertFalse(self.engine.calls)

    async def test_only_selected_role_can_publish_or_record_trials(self):
        observer = await self.make_observer(targets=('i401',))
        self.engine.hit = {'target': 'u2501', 'phrase': '嘿二五零一'}
        observer.feed(1, 2, self.user, self.pcm)
        await self.processed(1)
        self.assertEqual(self.channel()['events'], [])
        self.assertEqual(observer.snapshot()['active_targets'], ['i401'])
        self.assertEqual(observer.snapshot()['detector_mode'], 'independent_role_keyword_spotters')
        with self.assertRaises(ValueError):
            observer.record_trial(1, 2, 3, 'u2501', True)
        self.engine.hit = {'target': 'i401', 'phrase': '嘿四零一'}
        observer.feed(1, 2, self.user, self.pcm)
        await self.processed(2)
        self.assertEqual(self.channel()['events'][0]['target'], 'i401')

    async def test_observer_rejects_bare_names_even_from_an_injected_engine(self):
        observed = []
        observer = await self.make_observer(callback=observed.append)
        self.engine.hit = {'target': 'i401', 'phrase': '四零一'}
        observer.feed(1, 2, self.user, self.pcm)
        await self.processed(1)
        self.assertEqual(self.channel()['events'], [])
        self.assertEqual(observed, [])
        self.engine.hit = {'target': 'i401', 'phrase': 'OK四零一'}
        observer.feed(1, 2, self.user, self.pcm)
        await self.processed(2)
        self.assertEqual(self.channel()['events'][0]['phrase'], 'OK四零一')

    async def test_snapshot_reports_loaded_phrases_for_selected_role(self):
        observer = await self.make_observer(targets=('i401',))
        fallback = observer.snapshot()
        self.assertEqual(fallback['keyword_policy'], KEYWORD_POLICY)
        self.assertEqual(fallback['wake_phrases'], {'i401': sorted(WAKE_PHRASES['i401'])})
        self.engine.labels = {'嘿四零一': 'i401', '嘿二五零一': 'u2501'}
        self.assertEqual(observer.snapshot()['wake_phrases'], {'i401': ['嘿四零一']})

    async def test_independent_users_stream_resampling_and_gap_reset(self):
        observer = await self.make_observer()
        # libsoxr buffers its filter startup; feed several real 20ms packets.
        for _ in range(6):
            observer.feed(1, 2, self.user, self.pcm)
            self.now += .02
        await self.processed(6)
        for _ in range(6):
            observer.feed(1, 2, SimpleNamespace(id=4, bot=False), bytes(3840))
            self.now += .02
        await self.processed(12)
        self.assertEqual(len(self.engine.streams), 2)
        self.assertTrue(any(np.any(samples > 0) for samples in self.engine.streams[0].samples))
        self.assertFalse(any(np.any(samples) for samples in self.engine.streams[1].samples))
        self.now += .6
        observer.feed(1, 2, self.user, self.pcm)
        await self.processed(13)
        self.assertEqual(len(self.engine.streams), 3)
        records = {row['user_id']: row for row in self.channel()['users_recent']}
        self.assertAlmostEqual(records[3]['processed_audio_seconds'], .14)

    async def test_idle_padding_finishes_name_without_inflating_audio_hours(self):
        observer = await self.make_observer()
        observer.feed(1, 2, self.user, self.pcm)
        await self.processed(1)
        self.engine.hit = {'target': 'i401', 'phrase': '嘿四零一'}
        self.now += .6
        await self.wait_for(lambda: len(self.channel()['events']) == 1)
        self.assertTrue(any(len(samples) == 11200 and not np.any(samples)
                            for _, _, samples in self.engine.calls))
        self.assertTrue(any(np.any(samples > 0) for _, _, samples in self.engine.calls))
        self.assertEqual(self.channel()['processed_audio_seconds'], .02)
        self.assertEqual(self.channel()['counters']['silence_flushes'], 1)
        await asyncio.sleep(.12)
        self.assertEqual(self.channel()['counters']['silence_flushes'], 1)

    async def test_candidate_labels_and_recall_trials_have_separate_denominators(self):
        observer = await self.make_observer()
        self.engine.hit = {'target': 'i401', 'phrase': '嘿四零一'}
        observer.feed(1, 2, self.user, self.pcm)
        await self.processed(1)
        event = self.channel()['events'][0]
        self.assertEqual(event['user_id'], 3)
        self.assertEqual(event['mode'], 'shadow')
        self.assertNotIn('audio', event)
        with self.assertRaises(ValueError):
            observer.annotate(event['id'], 'confirmed', guild_id=99)
        observer.annotate(event['id'], 'confirmed', guild_id=1, channel_id=2)
        observer.annotate(event['id'], 'false_positive', guild_id=1, channel_id=2)
        observer.record_trial(1, 2, 3, 'i401', True)
        observer.record_trial(1, 2, 3, 'i401', False)
        data = self.channel()
        self.assertEqual(data['annotations']['false_positive'], 1)
        self.assertEqual(data['annotations']['confirmed'], 0)
        self.assertEqual(data['trials']['i401']['recall'], .5)
        self.assertIsNone(data['trials']['u2501']['recall'])
        self.assertEqual(set(event), {'id', 'guild_id', 'channel_id', 'user_id', 'target',
                                    'phrase', 'created_at', 'label', 'audio_received_monotonic',
                                    'queue_delay_ms', 'mode'})

    async def test_cooldown_is_per_identity_and_does_not_hide_other_role(self):
        observer = await self.make_observer()
        self.engine.hit = {'target': 'i401', 'phrase': '嘿四零一'}
        observer.feed(1, 2, self.user, self.pcm)
        await self.processed(1)
        self.now += .02
        observer.feed(1, 2, self.user, self.pcm)
        await self.processed(2)
        self.engine.hit = {'target': 'u2501', 'phrase': '嘿二五零一'}
        self.now += .02
        observer.feed(1, 2, self.user, self.pcm)
        await self.processed(3)
        self.assertEqual(self.channel()['targets'], {'i401': 1, 'u2501': 1})
        self.assertEqual(self.channel()['counters']['cooldown_suppressed'], 1)

    async def test_bounded_queue_drops_instead_of_blocking_receive_thread(self):
        observer = await self.make_observer(queue_size=1)
        self.engine.release = threading.Event()
        self.addCleanup(self.engine.release.set)
        observer.feed(1, 2, self.user, self.pcm)
        await self.wait_for(self.engine.entered.is_set)
        self.assertTrue(observer.feed(1, 2, self.user, self.pcm))
        self.assertFalse(observer.feed(1, 2, self.user, self.pcm))
        self.assertEqual(observer.snapshot()['queue_depth'], 1)
        self.assertEqual(self.channel()['counters']['queue_dropped_packets'], 1)
        self.engine.release.set()
        await self.wait_for(lambda: observer._queue.unfinished_tasks == 0)
        self.assertEqual(self.channel()['counters'].get('processed_packets', 0), 0)
        self.assertEqual(self.channel()['counters']['invalidated_packets'], 2)
        observer.feed(1, 2, self.user, self.pcm)
        await self.processed(1)
        self.assertEqual(len(self.engine.streams), 2)

    async def test_disable_during_inference_suppresses_stale_candidate(self):
        observer = await self.make_observer()
        self.engine.hit = {'target': 'i401', 'phrase': '嘿四零一'}
        self.engine.release = threading.Event()
        self.addCleanup(self.engine.release.set)
        observer.feed(1, 2, self.user, self.pcm)
        await self.wait_for(self.engine.entered.is_set)
        observer.disable(1, 2)
        self.engine.release.set()
        await self.wait_for(lambda: observer._queue.unfinished_tasks == 0)
        self.assertEqual(self.channel()['events'], [])
        self.assertEqual(self.channel()['processed_audio_seconds'], 0)
        self.assertGreater(self.channel()['worker_thread_cpu_seconds'], 0)
        self.assertEqual(self.channel()['counters']['compute_attempts'], 1)
        self.assertFalse(observer.feed(1, 2, self.user, self.pcm))

    async def test_stale_queued_packets_are_skipped(self):
        observer = await self.make_observer()
        self.assertTrue(observer.feed(1, 2, self.user, self.pcm, now=8.0))
        await self.wait_for(lambda: self.channel()['counters'].get('stale_dropped_packets') == 1)
        self.assertFalse(self.engine.calls)
        self.assertEqual(self.channel()['processed_audio_seconds'], 0)

    async def test_remove_reset_stream_bound_and_close_lifecycle(self):
        observer = await self.make_observer(max_streams=2)
        await observer.start()
        for user_id in (3, 4, 5):
            observer.feed(1, 2, SimpleNamespace(id=user_id, bot=False), self.pcm)
        await self.processed(3)
        self.assertLessEqual(observer.snapshot()['stream_count'], 2)
        observer.remove_user(1, 2, 5)
        observer.feed(1, 2, SimpleNamespace(id=5, bot=False), self.pcm)
        await self.processed(4)
        self.assertEqual(len(self.engine.streams), 4)
        observer.reset_channel(1, 2)
        observer.feed(1, 2, self.user, self.pcm)
        await self.processed(5)
        self.assertEqual(len(self.engine.streams), 5)
        await observer.close()
        await observer.close()
        self.assertFalse(observer.snapshot()['ready'])
        self.assertEqual(observer.snapshot()['stream_count'], 0)
        with self.assertRaises(RuntimeError):
            await observer.start()

    async def test_failure_does_not_kill_worker_or_publish_candidate(self):
        observer = await self.make_observer()
        original = self.engine.feed
        self.engine.feed = Mock(side_effect=RuntimeError('synthetic decoder failure'))
        with self.assertLogs('bot.services.voice_wake', 'ERROR'):
            observer.feed(1, 2, self.user, self.pcm)
            await self.wait_for(lambda: self.channel()['counters'].get('inference_errors') == 1)
        self.assertEqual(self.channel()['events'], [])
        self.assertTrue(observer.snapshot()['ready'])
        self.assertGreater(self.channel()['worker_thread_cpu_seconds'], 0)
        self.assertEqual(self.channel()['processed_audio_seconds'], 0)
        self.engine.feed = original
        observer.feed(1, 2, self.user, self.pcm)
        await self.processed(1)

    async def test_close_waits_for_physical_model_load_and_prevents_worker_start(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def load():
            entered.set()
            if not release.wait(3):
                raise TimeoutError('Synthetic model loader was not released')
            return FakeEngine()

        observer = VoiceWakeObserver(engine_factory=load)
        self.addAsyncCleanup(observer.close)
        starting = asyncio.create_task(observer.start())
        await self.wait_for(entered.is_set)
        closing = asyncio.create_task(observer.close())
        await asyncio.sleep(.03)
        self.assertFalse(closing.done())
        release.set()
        with self.assertRaisesRegex(RuntimeError, 'closed during model load'):
            await starting
        await closing
        self.assertIsNone(observer.engine)
        self.assertIsNone(observer._thread)

    async def test_cancelled_start_retains_loader_until_it_physically_finishes(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def load():
            entered.set()
            if not release.wait(3):
                raise TimeoutError('Synthetic model loader was not released')
            return FakeEngine()

        observer = VoiceWakeObserver(engine_factory=load)
        self.addAsyncCleanup(observer.close)
        starting = asyncio.create_task(observer.start())
        await self.wait_for(entered.is_set)
        starting.cancel()
        closing = asyncio.create_task(observer.close())
        await asyncio.sleep(.03)
        self.assertFalse(starting.done())
        self.assertFalse(closing.done())
        starting.cancel()
        await asyncio.sleep(.02)
        self.assertFalse(starting.done())
        self.assertFalse(closing.done())
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await starting
        await closing
        self.assertIsNone(observer._thread)
        self.assertIsNone(observer._loading_task)

    async def test_idle_failure_cost_is_counted_without_counting_synthetic_audio(self):
        observer = await self.make_observer()
        observer.feed(1, 2, self.user, self.pcm)
        await self.processed(1)
        before = self.channel()['worker_thread_cpu_seconds']
        self.engine.feed = Mock(side_effect=RuntimeError('synthetic idle failure'))
        with self.assertLogs('bot.services.voice_wake', 'ERROR'):
            self.now += .6
            await self.wait_for(lambda: self.channel()['counters'].get('inference_errors') == 1)
        self.assertGreater(self.channel()['worker_thread_cpu_seconds'], before)
        self.assertEqual(self.channel()['processed_audio_seconds'], .02)
        self.assertTrue(observer.snapshot()['ready'])

    async def test_retired_scope_during_idle_inference_does_not_kill_worker(self):
        observer = await self.make_observer()
        observer.feed(1, 2, self.user, self.pcm)
        await self.processed(1)
        self.engine.entered.clear()
        self.engine.release = threading.Event()
        self.addCleanup(self.engine.release.set)
        self.now += .6
        await self.wait_for(self.engine.entered.is_set)
        observer.disable(1, 2)
        # Emulate bounded metadata retention retiring a stopped scope.
        with observer._lock:
            observer._metrics.pop((1, 2))
        self.engine.release.set()
        await self.wait_for(lambda: not observer._states or
                            next(iter(observer._states.values())).idle_flushed)
        self.assertTrue(observer.snapshot()['ready'])
        self.assertEqual(observer.snapshot()['channels'], [])

    async def test_trial_settled_waits_for_running_job_and_idle_decoder_flush(self):
        observer = await self.make_observer()
        self.engine.release = threading.Event()
        self.addCleanup(self.engine.release.set)
        observer.feed(1, 2, self.user, self.pcm)
        await self.wait_for(self.engine.entered.is_set)
        self.assertFalse(observer.settled(1, 2, 3, 10.0))
        self.engine.release.set()
        await self.processed(1)
        self.assertFalse(observer.settled(1, 2, 3, 10.0))
        self.engine.entered.clear()
        self.engine.release = threading.Event()
        self.addCleanup(self.engine.release.set)
        self.now += .6
        await self.wait_for(self.engine.entered.is_set)
        self.assertFalse(observer.settled(1, 2, 3, 10.0))
        self.engine.release.set()
        await self.wait_for(lambda: observer.settled(1, 2, 3, 10.0))
        self.assertFalse(observer.settled(1, 2, 3, 9.9))
        observer.remove_user(1, 2, 3)
        self.assertFalse(observer.settled(1, 2, 3, 10.0))

    async def test_pending_generations_are_drained_on_overflow_and_close(self):
        observer = await self.make_observer(queue_size=1)
        self.engine.release = threading.Event()
        self.addCleanup(self.engine.release.set)
        observer.feed(1, 2, self.user, self.pcm)
        await self.wait_for(self.engine.entered.is_set)
        observer.feed(1, 2, self.user, self.pcm)
        self.assertFalse(observer.feed(1, 2, self.user, self.pcm))
        self.assertEqual(observer._pending[(1, 2, 3)], 2)
        closing = asyncio.create_task(observer.close())
        await asyncio.sleep(.02)
        self.assertFalse(closing.done())
        self.assertFalse(observer.settled(1, 2, 3, 10.0))
        self.engine.release.set()
        await closing
        self.assertFalse(observer._pending)
        self.assertFalse(observer.settled(1, 2, 3, 10.0))


if __name__ == '__main__':
    unittest.main()
