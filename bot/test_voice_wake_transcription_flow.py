"""401 wake-to-text integration with synthetic PCM and a fake recognizer."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from bot.cogs.voice_wake import VoiceWake
from bot.runtime.workers import close_worker_pools
from bot.services.participation_window import is_conversation_reply, message_text
from bot.services.wake_capture import WakeCapture
from bot.services.wake_transcription import (
    WakeTranscript, WakeTranscriptionCancelled, WakeTranscriptionError,
)
from bot.test_voice_wake_integration import FakeReader, voice_client


class WakeTranscriptionFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.addAsyncCleanup(close_worker_pools)
        self.reader_patch = patch('bot.utils.receiving_voice_client.CaptionAudioReader', FakeReader)
        self.reader_patch.start()
        self.addCleanup(self.reader_patch.stop)
        self.channel = Mock(spec=discord.VoiceChannel)
        self.channel.id = 10
        self.channel.send = AsyncMock()
        self.channel.permissions_for.return_value = NS(
            manage_channels=True, view_channel=True, send_messages=True,
            read_message_history=True, connect=True, speak=True, embed_links=True)
        self.guild = NS(id=1, me=NS(id=100))
        self.channel.guild = self.guild
        self.member = Mock(spec=discord.Member)
        self.member.id = 7
        self.member.bot = False
        self.member.display_name = 'Test Speaker'
        self.member.guild = self.guild
        self.member.voice = NS(channel=self.channel)
        self.other = Mock(spec=discord.Member)
        self.other.id = 8
        self.other.bot = False
        self.other.display_name = 'Other Speaker'
        self.other.guild = self.guild
        self.other.voice = NS(channel=self.channel)
        self.channel.members = [self.member, self.other]
        self.guild.get_channel = lambda key: self.channel if key == 10 else None
        self.guild.get_channel_or_thread = self.guild.get_channel
        self.guild.get_member = lambda key: {7: self.member, 8: self.other}.get(key)
        self.client = voice_client()
        self.client.channel = self.channel
        self.guild.voice_client = self.client
        self.tts = NS(application=NS(play_cue=AsyncMock(return_value=True)),
                      cancel_idle_disconnect=Mock(), schedule_idle_disconnect=Mock())

        def get_cog(name):
            if name == 'GeminiChat':
                raise AssertionError('Whisper testing must never call the AI chat Cog')
            return self.tts if name == 'TextToSpeech' else None

        self.bot = NS(user=NS(id=100), settings=NS(stt_api_url='http://127.0.0.1:9'),
                      get_guild=lambda key: self.guild if key == 1 else None, get_cog=get_cog)
        self.cog = VoiceWake(self.bot)
        self.cog._loop = asyncio.get_running_loop()
        self.cog._metadata = Mock()
        self.cog.observer = NS(start=AsyncMock(), close=AsyncMock(), enable=Mock(), disable=Mock(),
                               feed=Mock(return_value=True), remove_user=Mock(), reset_channel=Mock(),
                               snapshot=Mock(return_value={'channels': []}), threshold=.25, score=1.0)
        self.result = WakeTranscript(
            raw_text='嘿401，請測試原發話者', text='請測試原發話者', language='zh',
            duration_seconds=.2, processing_seconds=.1, latency_seconds=.2,
            model='synthetic-whisper', empty=False, empty_reason=None)
        self.transcriber = NS(check_health=AsyncMock(return_value={'ready': True, 'model': 'synthetic-whisper'}),
                              transcribe=AsyncMock(return_value=self.result), close=AsyncMock())
        self.cog.transcriber = self.transcriber
        self.connect_patch = patch('bot.cogs.voice_wake.ensure_voice_channel',
                                   AsyncMock(return_value=self.client))
        self.connect = self.connect_patch.start()
        self.addCleanup(self.connect_patch.stop)
        self.addAsyncCleanup(self.cog.shutdown)

    def event(self, **changes):
        return {'id': 'wake-1', 'guild_id': 1, 'channel_id': 10, 'user_id': 7,
                'target': 'i401', 'phrase': '嘿四零一',
                'audio_received_monotonic': time.monotonic(), **changes}

    def captured(self):
        """Produce a current result from a real capture without wall-clock waits."""
        now = time.monotonic()
        capture = WakeCapture(clock=lambda: now)
        self.cog.capture = capture
        capture.enable(1, 10)
        first = b'\x01\x10'*1920
        question = b'\x02\x10'*1920
        other = b'\x03\x10'*1920
        capture.feed(1, 10, self.member, first, now=now-5.5, voiced=True)
        event = self.event(audio_received_monotonic=now-5.4)
        self.assertTrue(capture.begin(event, now=now-5.3))
        capture.feed(1, 10, self.other, other, now=now-5.0, voiced=True)
        capture.feed(1, 10, self.member, question, now=now-4.9, voiced=True)
        result = capture.tick(now=now-1)[0]
        session = {'channel_id': 10, 'owner_id': 7, 'client': self.client, 'mode': 'transcribe',
                   'started_monotonic': now-10}
        self.cog.sessions[1] = session
        return result, session, first, question, other

    async def finish_capture(self, result, session, *, events=None):
        """Drive one real capture-watch pass without starting a model or timer loop."""
        self.cog._capture_sessions[result.event_id] = (
            session, (result.guild_id, result.channel_id, result.user_id))
        results = iter(([result],))
        self.cog.capture.tick = Mock(side_effect=lambda: next(results, []))
        processed = asyncio.Event()
        enqueue = self.cog._enqueue_transcription

        def record_enqueue(*args):
            if events is not None:
                events.append('enqueue')
            try:
                return enqueue(*args)
            finally:
                processed.set()

        with patch.object(self.cog, '_enqueue_transcription', side_effect=record_enqueue):
            task = asyncio.create_task(self.cog._capture_watch())
            try:
                await asyncio.wait_for(processed.wait(), 3)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def recognize_queued_capture(self):
        result, session = self.cog._transcription_queue.get_nowait()
        try:
            await self.cog._run_transcription(result, session)
        finally:
            self.cog._transcription_queue.task_done()

    async def test_wake_only_mode_does_not_check_or_call_whisper(self):
        await self.cog.start_session(self.member, mode='wake')
        self.transcriber.check_health.assert_not_awaited()
        self.transcriber.transcribe.assert_not_awaited()
        self.connect.assert_awaited_once()

    async def test_transcription_mode_checks_health_before_join_and_enables_capture(self):
        events = []

        async def health():
            events.append('health')
            return {'ready': True}

        async def connect(*args, **kwargs):
            events.append('connect')
            return self.client

        self.transcriber.check_health.side_effect = health
        self.connect.side_effect = connect
        await self.cog.start_session(self.member, mode='transcribe')
        self.assertEqual(events[:2], ['health', 'connect'])
        self.assertEqual(self.cog.sessions[1]['mode'], 'transcribe')
        self.assertTrue(self.cog.capture.feed(1, 10, self.member, b'\0'*3840))

    async def test_unavailable_whisper_does_not_join_or_enable_a_partial_session(self):
        self.transcriber.check_health.side_effect = WakeTranscriptionError('synthetic unavailable')
        with self.assertRaises(WakeTranscriptionError):
            await self.cog.start_session(self.member, mode='transcribe')
        self.connect.assert_not_awaited()
        self.assertFalse(self.cog.sessions)

    async def test_captured_pcm_belongs_only_to_the_original_speaker(self):
        result, session, first, question, other = self.captured()
        await self.cog._run_transcription(result, session)
        pcm = self.transcriber.transcribe.call_args.args[0]
        self.assertIn(first, pcm)
        self.assertIn(question, pcm)
        self.assertNotIn(other, pcm)
        self.assertEqual(self.transcriber.transcribe.call_args.kwargs['wake_phrase'], '嘿四零一')
        self.assertTrue(self.transcriber.transcribe.call_args.kwargs['still_valid']())
        self.channel.send.assert_awaited_once()

    async def test_display_is_embed_only_with_no_mentions_or_chat_anchor(self):
        capture, session, *_ = self.captured()
        self.transcriber.transcribe.return_value = replace(
            self.result, raw_text='嘿401，<@everyone> **I-401** SensitiveTranscriptMarker',
            text='<@everyone> **I-401** SensitiveTranscriptMarker')
        await self.cog._run_transcription(capture, session)
        args, kwargs = self.channel.send.call_args
        self.assertFalse(args)
        self.assertFalse(kwargs.get('content'))
        mentions = kwargs['allowed_mentions']
        self.assertFalse(mentions.everyone)
        self.assertFalse(mentions.users)
        self.assertFalse(mentions.roles)
        embed = kwargs['embed']
        self.assertIn('SensitiveTranscriptMarker', str(embed.to_dict()))
        message = NS(id=1000, author=NS(id=100, bot=True), content='', embeds=[embed])
        self.assertEqual(message_text(message), '')
        self.assertFalse(is_conversation_reply(message, 100))
        self.assertNotIn('SensitiveTranscriptMarker', repr(self.cog._metadata.call_args_list))

    async def test_stale_capture_or_replaced_session_never_reaches_whisper(self):
        capture, session, *_ = self.captured()
        self.cog.capture.remove_user(1, 10, 7)
        await self.cog._run_transcription(capture, session)
        self.transcriber.transcribe.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_replaced_same_channel_session_never_reaches_whisper(self):
        capture, session, *_ = self.captured()
        self.cog.sessions[1] = {**session}
        await self.cog._run_transcription(capture, session)
        self.transcriber.transcribe.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_stop_while_recognizing_never_posts_old_text(self):
        capture, session, *_ = self.captured()
        entered, release = asyncio.Event(), asyncio.Event()

        async def transcribe(*args, **kwargs):
            entered.set()
            await release.wait()
            return self.result

        self.transcriber.transcribe.side_effect = transcribe
        task = asyncio.create_task(self.cog._run_transcription(capture, session))
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.wait_for(self.cog.stop_session(1), 1)
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        self.channel.send.assert_not_awaited()

    async def test_speaker_leave_while_recognizing_never_posts_old_text(self):
        capture, session, *_ = self.captured()
        entered, release = asyncio.Event(), asyncio.Event()

        async def transcribe(*args, **kwargs):
            entered.set()
            await release.wait()
            return self.result

        self.transcriber.transcribe.side_effect = transcribe
        task = asyncio.create_task(self.cog._run_transcription(capture, session))
        await asyncio.wait_for(entered.wait(), 1)
        self.member.voice = None
        await self.cog.on_voice_state_update(self.member, NS(channel=self.channel), NS(channel=None))
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        self.channel.send.assert_not_awaited()

    async def test_empty_recognition_still_does_not_invoke_ai_or_publish_a_chat_turn(self):
        capture, session, *_ = self.captured()
        self.transcriber.transcribe.return_value = replace(
            self.result, raw_text='嘿401', text='', empty=True, empty_reason='wake_only')
        await self.cog._run_transcription(capture, session)
        self.channel.send.assert_awaited_once()
        kwargs = self.channel.send.call_args.kwargs
        self.assertFalse(kwargs.get('content'))
        message = NS(author=NS(id=100, bot=True), content='', embeds=[kwargs['embed']])
        self.assertFalse(is_conversation_reply(message, 100))

    async def test_client_stale_cancellation_does_not_post_an_error(self):
        capture, session, *_ = self.captured()
        self.transcriber.transcribe.side_effect = WakeTranscriptionCancelled('synthetic stopped')
        await self.cog._run_transcription(capture, session)
        self.channel.send.assert_not_awaited()

    async def test_transcription_queue_is_bounded_without_sending_audio_in_the_callback(self):
        capture, session, *_ = self.captured()
        self.assertEqual(self.cog._transcription_queue.maxsize, 2)
        first = replace(capture, id='capture-1', event_id='wake-1')
        second = replace(capture, id='capture-2', event_id='wake-2')
        third = replace(capture, id='capture-3', event_id='wake-3')
        self.assertTrue(self.cog._enqueue_transcription(first, session))
        self.assertTrue(self.cog._enqueue_transcription(second, session))
        self.assertFalse(self.cog._enqueue_transcription(third, session))
        self.assertEqual(self.cog._transcription_queue.qsize(), 2)
        self.transcriber.transcribe.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_cancelling_one_speaker_preserves_another_speakers_queued_job(self):
        capture, session, *_ = self.captured()
        other = replace(capture, id='capture-other', event_id='wake-other', user_id=8)
        self.assertTrue(self.cog._enqueue_transcription(capture, session))
        self.assertTrue(self.cog._enqueue_transcription(other, session))
        self.cog._cancel_transcriptions(1, 10, user_id=7)
        self.assertEqual(self.cog._transcription_queue.qsize(), 1)
        self.assertEqual(self.cog._transcription_queue.get_nowait()[0].user_id, 8)
        self.cog._transcription_queue.task_done()

    async def test_controlled_wake_trial_never_starts_whisper_capture(self):
        _, session, *_ = self.captured()
        self.cog.trials.add((1, 10, 7))
        self.assertFalse(self.cog._capture_begin(self.event(), session))
        self.transcriber.transcribe.assert_not_awaited()

    async def test_wake_only_session_never_starts_whisper_capture(self):
        _, session, *_ = self.captured()
        session['mode'] = 'wake'
        self.assertFalse(self.cog._capture_begin(self.event(), session))
        self.transcriber.transcribe.assert_not_awaited()

    async def test_rejected_capture_suppresses_start_cue_but_trial_can_still_play_it(self):
        _, session, *_ = self.captured()
        played = asyncio.Event()

        async def play(*args, **kwargs):
            played.set()
            return True

        self.tts.application.play_cue.side_effect = play
        with patch.object(self.cog, '_capture_begin', return_value=False) as begin:
            self.cog._on_candidate(self.event(id='rejected-wake'))
            await asyncio.sleep(0)
            self.tts.application.play_cue.assert_not_awaited()
            self.assertNotIn((1, 10), self.cog._cue_pending)
            self.assertTrue(any(call.args[0].get('outcome') == 'suppressed_capture_unavailable'
                                for call in self.cog._metadata.call_args_list))
            self.cog.trials.add((1, 10, 7))
            self.cog._on_candidate(self.event(id='trial-wake'))
            await asyncio.wait_for(played.wait(), 3)
            self.assertEqual(begin.call_count, 2)
            self.tts.application.play_cue.assert_awaited_once()
            self.assertEqual(self.cog._cue_pending[(1, 10)]['stage'], 'wake')
        self.assertIs(self.cog.sessions[1], session)
        self.transcriber.transcribe.assert_not_awaited()

    async def test_prune_releases_internally_invalidated_scope_and_preserves_live_work(self):
        now = time.monotonic()
        capture = self.cog.capture = WakeCapture(max_users=2, clock=lambda: now)
        capture.enable(1, 10)
        capture.enable(2, 20)
        session = {'channel_id': 10, 'client': self.client, 'mode': 'transcribe',
                   'started_monotonic': now-1}
        survivor = {**session, 'channel_id': 20}
        self.cog.sessions.update({1: session, 2: survivor})
        first = self.event(id='invalidated-capture', audio_received_monotonic=now)
        other = self.event(id='live-capture', guild_id=2, channel_id=20, user_id=8,
                           audio_received_monotonic=now)
        capture.feed(1, 10, self.member, b'\x01\x10'*1920, now=now, voiced=True)
        self.assertTrue(self.cog._capture_begin(first, session))
        capture.feed(2, 20, self.other, b'\x02\x10'*1920, now=now, voiced=True)
        self.assertTrue(self.cog._capture_begin(other, survivor))
        self.assertEqual(set(capture.snapshot()['active_event_ids']),
                         {'invalidated-capture', 'live-capture'})
        self.assertEqual(capture.snapshot(1, 10)['active_event_ids'], ['invalidated-capture'])
        # Queued or currently recognizing work has no active-capture owner and
        # must retain its admission slot until its own completion/cancellation.
        queued_key = (3, 30, 9)
        self.cog._transcription_keys[queued_key] = 'already-queued'
        # Exceed the bounded departed-user tombstone map. WakeCapture resets
        # this scope internally, without going through the Cog's stop method.
        for user_id in range(100, 109):
            capture.remove_user(1, 10, user_id)
        self.assertEqual(capture.snapshot()['active_event_ids'], ['live-capture'])
        self.assertIn('invalidated-capture', self.cog._capture_sessions)
        self.cog._prune_capture_owners()
        self.assertEqual(set(self.cog._capture_sessions), {'live-capture'})
        self.assertEqual(self.cog._transcription_keys,
                         {(2, 20, 8): 'live-capture', queued_key: 'already-queued'})

    async def test_prune_keeps_receive_thread_completed_clip_until_tick_delivers_it(self):
        now = time.monotonic()
        capture = self.cog.capture = WakeCapture(wait_seconds=0, clock=lambda: now)
        capture.enable(1, 10)
        session = {'channel_id': 10, 'client': self.client, 'mode': 'transcribe',
                   'started_monotonic': now-1}
        self.cog.sessions[1] = session
        event = self.event(id='ready-capture', audio_received_monotonic=now)
        capture.feed(1, 10, self.member, b'\x01\x10'*1920, now=now, voiced=True)
        self.assertTrue(self.cog._capture_begin(event, session))
        # feed() can complete a clip while capture-watch is awaiting a cue or
        # metadata write. It is ready, although it is no longer active.
        capture.feed(1, 10, self.member, b'\0'*3840, now=now+2, voiced=False)
        snapshot = capture.snapshot()
        self.assertEqual(snapshot['active_event_ids'], [])
        self.assertEqual(snapshot['ready_event_ids'], ['ready-capture'])
        self.cog._prune_capture_owners()
        self.assertIn('ready-capture', self.cog._capture_sessions)
        self.assertEqual(self.cog._transcription_keys[(1, 10, 7)], 'ready-capture')
        result = capture.tick(now=now+2)[0]
        self.assertEqual(result.event_id, 'ready-capture')
        owner, _ = self.cog._capture_sessions.pop(result.event_id)
        self.assertTrue(self.cog._enqueue_transcription(result, owner))
        self.cog._prune_capture_owners()
        self.assertEqual(capture.snapshot()['ready_event_ids'], [])
        self.assertFalse(self.cog._capture_sessions)
        self.assertEqual(self.cog._transcription_keys[(1, 10, 7)], 'ready-capture')
        self.assertEqual(self.cog._transcription_queue.qsize(), 1)

    async def test_frozen_capture_plays_one_end_cue_before_queue_and_recognition(self):
        result, session, *_ = self.captured()
        frozen = result.pcm
        events = []

        async def play(*args, **kwargs):
            events.append('end_cue')
            self.transcriber.transcribe.assert_not_awaited()
            # New microphone packets, including possible playback echo, cannot
            # change a clip that has already completed.
            self.cog.capture.feed(1, 10, self.member, b'\x04\x10'*1920, voiced=True)
            self.assertEqual(result.pcm, frozen)
            return True

        async def transcribe(*args, **kwargs):
            events.append('whisper')
            self.assertEqual(args[0], frozen)
            return self.result

        self.tts.application.play_cue.side_effect = play
        self.transcriber.transcribe.side_effect = transcribe
        # A recently played wake cue must not suppress the end cue.
        self.cog._cue_cooldown[(1, 10)] = time.monotonic()+2
        await self.finish_capture(result, session, events=events)
        await self.recognize_queued_capture()
        self.assertEqual(events, ['end_cue', 'enqueue', 'whisper'])
        self.tts.application.play_cue.assert_awaited_once()
        args, kwargs = self.tts.application.play_cue.call_args
        self.assertEqual(args, (self.client, self.cog.prompt_paths['i401']))
        self.assertEqual(kwargs['max_wait'], 1.0)
        self.assertFalse(kwargs['cancelled'].is_set())
        records = [call.args[0] for call in self.cog._metadata.call_args_list
                   if call.args and call.args[0].get('kind') == 'cue']
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['stage'], 'capture_end')
        self.assertEqual(records[0]['capture_id'], result.id)
        self.assertEqual(records[0]['event_id'], result.id+':end')
        self.assertEqual(records[0]['outcome'], 'queued')
        self.assertNotIn('pcm', records[0])
        kwargs['on_finished']()
        await asyncio.sleep(0)
        self.assertNotIn((1, 10), self.cog._cue_pending)
        self.assertGreater(self.cog._transcription_echo_until[(1, 10)], time.monotonic())

    async def test_stale_capture_does_not_play_an_end_cue_or_queue_whisper(self):
        result, session, *_ = self.captured()
        self.cog.capture.remove_user(1, 10, 7)
        await self.finish_capture(result, session)
        self.tts.application.play_cue.assert_not_awaited()
        self.assertTrue(self.cog._transcription_queue.empty())
        self.transcriber.transcribe.assert_not_awaited()

    async def test_failed_end_cue_does_not_prevent_recognition(self):
        result, session, *_ = self.captured()
        self.tts.application.play_cue.side_effect = RuntimeError('synthetic playback failure')
        with self.assertLogs('bot.cogs.voice_wake', level='ERROR'):
            await self.finish_capture(result, session)
        await self.recognize_queued_capture()
        self.transcriber.transcribe.assert_awaited_once()
        self.channel.send.assert_awaited_once()
        self.assertNotIn((1, 10), self.cog._cue_pending)
        self.assertTrue(any(call.args[0].get('stage') == 'capture_end'
                            and call.args[0].get('outcome') == 'error'
                            for call in self.cog._metadata.call_args_list))

    async def test_busy_end_cue_does_not_prevent_recognition(self):
        result, session, *_ = self.captured()
        self.tts.application.play_cue.return_value = False
        await self.finish_capture(result, session)
        await self.recognize_queued_capture()
        self.tts.application.play_cue.assert_awaited_once()
        self.transcriber.transcribe.assert_awaited_once()
        self.channel.send.assert_awaited_once()
        self.assertNotIn((1, 10), self.cog._cue_pending)

    async def assert_end_cue_cancelled_on_departure(self, *, stop):
        result, session, *_ = self.captured()
        entered, release = asyncio.Event(), asyncio.Event()

        async def play(*args, **kwargs):
            entered.set()
            await release.wait()
            return True

        self.tts.application.play_cue.side_effect = play
        task = asyncio.create_task(self.finish_capture(result, session))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            cancelled = self.tts.application.play_cue.call_args.kwargs['cancelled']
            if stop:
                await self.cog.stop_session(1)
            else:
                self.member.voice = None
                await self.cog.on_voice_state_update(
                    self.member, NS(channel=self.channel), NS(channel=None))
            self.assertTrue(cancelled.is_set())
            release.set()
            await asyncio.wait_for(task, 3)
            self.assertTrue(self.cog._transcription_queue.empty())
            self.transcriber.transcribe.assert_not_awaited()
            self.channel.send.assert_not_awaited()
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_stop_cancels_pending_end_cue_and_prevents_old_recognition(self):
        await self.assert_end_cue_cancelled_on_departure(stop=True)

    async def test_speaker_leave_cancels_pending_end_cue_and_prevents_old_recognition(self):
        await self.assert_end_cue_cancelled_on_departure(stop=False)


if __name__ == '__main__':
    unittest.main()
