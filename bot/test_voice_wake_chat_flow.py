"""Wake-to-AI orchestration with synthetic PCM and no external services."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from bot import test_voice_wake_transcription_flow as fixtures
from bot.cogs.voice_wake import VoiceWake


class WakeChatFlowTests(unittest.IsolatedAsyncioTestCase):
    event = fixtures.WakeTranscriptionFlowTests.event

    async def asyncSetUp(self):
        await fixtures.WakeTranscriptionFlowTests.asyncSetUp(self)
        # These tests isolate the original 401 flow. Native dual-Bot routing
        # has separate integration fixtures with distinct guild/client caches.
        self.cog.active_targets = ('i401',)
        self.chat = NS(identity=NS(key='i401'))
        self.wake_chat = NS(
            chat=self.chat,
            reply=AsyncMock(return_value=NS(outcome='completed', message_id=2000,
                                            delivered=True, tts_queued=True,
                                            spoken=True, speech_status='finished')),
            close=AsyncMock())
        self.cog.wake_chat = self.wake_chat
        self.bot.get_cog = lambda name: {
            'GeminiChat': self.chat, 'TextToSpeech': self.tts}.get(name)
        self.post = NS(id=123456789, delete=AsyncMock())
        self.channel.send.return_value = self.post

    def captured(self, *, mode='chat'):
        result, session, *audio = fixtures.WakeTranscriptionFlowTests.captured(self)
        session['mode'] = mode
        self.cog._session_modes[(1, 10)] = mode
        if mode == 'chat':
            self.cog._chat_turns[(1, 10)] = (result.event_id, result.user_id)
            self.cog._transcription_keys[(1, 10, 7)] = result.event_id
        return result, session, *audio

    async def test_chat_mode_checks_ai_and_whisper_before_join(self):
        steps = []

        async def health():
            steps.append('health')
            return {'ready': True}

        async def connect(*args, **kwargs):
            steps.append('connect')
            return self.client

        self.transcriber.check_health.side_effect = health
        self.connect.side_effect = connect
        with patch.object(self.cog, '_ensure_chat', side_effect=lambda target: steps.append('ai')):
            await self.cog.start_session(self.member, mode='chat')
        self.assertEqual(steps, ['ai', 'health', 'connect'])
        self.assertEqual(self.cog.sessions[1]['mode'], 'chat')
        self.assertEqual(self.cog.active_targets, ('i401',))
        self.wake_chat.reply.assert_not_awaited()

    async def test_absent_or_other_identity_ai_rejects_start_before_join(self):
        for chat in (None, NS(identity=NS(key='u2501'))):
            with self.subTest(chat=chat):
                self.bot.get_cog = lambda name: chat if name == 'GeminiChat' else self.tts
                with self.assertRaisesRegex(ValueError, '401 AI'):
                    await self.cog.start_session(self.member, mode='chat')
                self.assertFalse(self.cog.sessions)
        self.connect.assert_not_awaited()
        self.transcriber.check_health.assert_not_awaited()

    async def test_chat_mode_is_explicit_and_default_remains_wake(self):
        mode = next(option for option in VoiceWake.voicewake.parameters if option.name == 'mode')
        self.assertEqual(mode.default, 'wake')
        self.assertEqual([choice.value for choice in mode.choices], ['wake', 'transcribe', 'chat'])

    async def test_chat_uses_original_speaker_and_internal_command_id_without_transcript_notice(self):
        result, session, *_ = self.captured()
        await self.cog._run_transcription(result, session)
        self.transcriber.transcribe.assert_awaited_once()
        self.wake_chat.reply.assert_awaited_once()
        args, kwargs = self.wake_chat.reply.call_args
        self.assertEqual(args, (self.member, self.channel, self.result.text))
        self.assertIs(type(kwargs['request_id']), int)
        self.assertGreater(kwargs['request_id'], 0)
        self.assertNotEqual(kwargs['request_id'], self.post.id)
        self.assertNotEqual(kwargs['request_id'], result.event_id)
        self.assertGreater(self.cog._voice_request_id(), kwargs['request_id'])
        self.assertTrue(kwargs['still_valid']())
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.cog.active_targets, ('i401',))
        self.assertNotIn(self.result.raw_text, repr(self.cog._metadata.call_args_list))
        self.assertNotIn(self.result.text, repr(self.cog._metadata.call_args_list))

    async def test_transcription_mode_displays_text_without_requesting_ai(self):
        result, session, *_ = self.captured(mode='transcribe')
        await self.cog._run_transcription(result, session)
        self.transcriber.transcribe.assert_awaited_once()
        self.channel.send.assert_awaited_once()
        self.wake_chat.reply.assert_not_awaited()

    async def test_blank_and_wake_only_transcripts_never_request_ai(self):
        for raw, reason in (('', 'no_text'), ('嘿401', 'wake_only')):
            with self.subTest(reason=reason):
                result, session, *_ = self.captured()
                self.transcriber.transcribe.return_value = replace(
                    self.result, raw_text=raw, text='', empty=True, empty_reason=reason)
                await self.cog._run_transcription(result, session)
        self.wake_chat.reply.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_deleted_speaker_or_replaced_session_never_requests_ai(self):
        for invalidation in ('left', 'replaced'):
            with self.subTest(invalidation=invalidation):
                result, session, *_ = self.captured()
                if invalidation == 'left':
                    self.cog.capture.remove_user(1, 10, 7)
                else:
                    self.cog.sessions[1] = dict(session)
                await self.cog._run_transcription(result, session)
        self.wake_chat.reply.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_departure_during_whisper_never_reaches_ai(self):
        result, session, *_ = self.captured()

        async def transcribe(*args, **kwargs):
            self.member.voice = None
            return self.result

        self.transcriber.transcribe.side_effect = transcribe
        await self.cog._run_transcription(result, session)
        self.wake_chat.reply.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_departure_after_whisper_metadata_never_reaches_ai_or_publishes_transcript(self):
        result, session, *_ = self.captured()

        def metadata(event):
            if event.get('kind') == 'transcription' and event.get('outcome') == 'completed':
                self.member.voice = None

        self.cog._metadata.side_effect = metadata
        await self.cog._run_transcription(result, session)
        self.wake_chat.reply.assert_not_awaited()
        self.channel.send.assert_not_awaited()

    async def test_chat_does_not_depend_on_transcript_publish_or_a_message_reference(self):
        result, session, *_ = self.captured()
        self.channel.send.side_effect = RuntimeError('synthetic publish failure')
        await self.cog._run_transcription(result, session)
        self.wake_chat.reply.assert_awaited_once()
        self.channel.send.assert_not_awaited()
        self.assertNotIn('reference', self.wake_chat.reply.call_args.kwargs)

    async def test_chat_turn_stays_reserved_until_ai_and_tts_wait_finishes(self):
        result, session, *_ = self.captured()
        entered, release, done = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def reply(*args, **kwargs):
            entered.set()
            await release.wait()
            self.assertTrue(kwargs['still_valid']())
            done.set()
            return NS(outcome='completed', delivered=True, tts_queued=True,
                      spoken=True, speech_status='finished')

        self.wake_chat.reply.side_effect = reply
        worker = asyncio.create_task(self.cog._transcription_worker())
        try:
            self.cog._transcription_queue.put_nowait((result, session))
            await asyncio.wait_for(entered.wait(), 3)
            self.assertEqual(self.cog._chat_turns[(1, 10)], (result.event_id, 7))
            self.assertEqual(self.cog._transcription_keys[(1, 10, 7)], result.event_id)
            self.assertFalse(self.cog._capture_begin(self.event(id='overlap', user_id=8), session))
            self.assertFalse(done.is_set())
            release.set()
            await asyncio.wait_for(self.cog._transcription_queue.join(), 3)
            self.assertNotIn((1, 10), self.cog._chat_turns)
            self.assertNotIn((1, 10, 7), self.cog._transcription_keys)
            self.assertGreater(self.cog._transcription_echo_until[(1, 10)], time.monotonic())
            self.cog.observer.reset_channel.assert_called_with(1, 10)
        finally:
            release.set()
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_stop_cancels_active_ai_wait_and_clears_scope_reservation(self):
        result, session, *_ = self.captured()
        entered, cancelled = asyncio.Event(), asyncio.Event()

        async def reply(*args, **kwargs):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        self.wake_chat.reply.side_effect = reply
        worker = asyncio.create_task(self.cog._transcription_worker())
        try:
            self.cog._transcription_queue.put_nowait((result, session))
            await asyncio.wait_for(entered.wait(), 3)
            await self.cog.stop_session(1)
            await asyncio.wait_for(cancelled.wait(), 3)
            await asyncio.wait_for(self.cog._transcription_queue.join(), 3)
            self.assertNotIn((1, 10), self.cog._chat_turns)
            self.assertNotIn((1, 10, 7), self.cog._transcription_keys)
            self.assertFalse(self.wake_chat.reply.call_args.kwargs['still_valid']())
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_speaker_leave_clears_turn_and_cancels_active_ai_wait(self):
        result, session, *_ = self.captured()
        entered, cancelled = asyncio.Event(), asyncio.Event()

        async def reply(*args, **kwargs):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        self.wake_chat.reply.side_effect = reply
        worker = asyncio.create_task(self.cog._transcription_worker())
        try:
            self.cog._transcription_queue.put_nowait((result, session))
            await asyncio.wait_for(entered.wait(), 3)
            self.member.voice = None
            await self.cog.on_voice_state_update(
                self.member, NS(channel=self.channel), NS(channel=None))
            await asyncio.wait_for(cancelled.wait(), 3)
            await asyncio.wait_for(self.cog._transcription_queue.join(), 3)
            self.assertNotIn((1, 10), self.cog._chat_turns)
            self.assertFalse(self.wake_chat.reply.call_args.kwargs['still_valid']())
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_release_clears_preroll_without_invalidating_original_capture(self):
        result, session, *_ = self.captured()
        self.cog.capture.feed(1, 10, self.member, b'\x01\x10'*1920)
        self.assertGreater(self.cog.capture.snapshot(1, 10)['ring_bytes'], 0)
        self.cog._release_transcription(result)
        self.assertEqual(self.cog.capture.snapshot(1, 10)['ring_bytes'], 0)
        self.assertTrue(self.cog.capture.is_current(result))
        self.assertNotIn((1, 10), self.cog._chat_turns)

    async def test_old_completion_cannot_release_a_newer_chat_turn(self):
        result, session, *_ = self.captured()
        self.cog._chat_turns[(1, 10)] = ('newer-wake', 7)
        self.cog._transcription_keys[(1, 10, 7)] = 'newer-wake'
        self.cog._release_transcription(result)
        self.assertEqual(self.cog._chat_turns[(1, 10)], ('newer-wake', 7))
        self.assertEqual(self.cog._transcription_keys[(1, 10, 7)], 'newer-wake')

    async def test_busy_ai_reports_status_and_worker_releases_for_next_wake(self):
        result, session, *_ = self.captured()
        self.wake_chat.reply.return_value = NS(outcome='busy', tts_queued=False)
        await self.cog._run_transcription(result, session)
        self.assertEqual(self.cog._transcription_counts[(1, 10)]['ai_busy'], 1)
        self.cog._release_transcription(result)
        self.assertNotIn((1, 10), self.cog._chat_turns)

    async def test_ai_exception_reports_bounded_error_and_no_raw_log_text(self):
        result, session, *_ = self.captured()
        self.wake_chat.reply.side_effect = RuntimeError('SensitiveProviderMarker')
        with self.assertLogs('bot.cogs.voice_wake', level='WARNING') as logs:
            await self.cog._run_transcription(result, session)
        self.assertEqual(self.cog._transcription_counts[(1, 10)]['ai_errors'], 1)
        self.channel.send.assert_awaited_once()
        self.assertIn('401 AI', self.channel.send.call_args.args[0])
        self.assertNotIn('embed', self.channel.send.call_args.kwargs)
        self.assertNotIn('SensitiveProviderMarker', '\n'.join(logs.output))
        self.assertNotIn('SensitiveProviderMarker', repr(self.cog._metadata.call_args_list))

    async def test_ai_unavailable_midturn_reports_error_without_replacing_recipient(self):
        result, session, *_ = self.captured()
        self.chat.identity.key = 'u2501'
        with self.assertLogs('bot.cogs.voice_wake', level='WARNING'):
            await self.cog._run_transcription(result, session)
        self.wake_chat.reply.assert_not_awaited()
        self.channel.send.assert_awaited_once()
        self.assertNotIn('embed', self.channel.send.call_args.kwargs)
        self.assertEqual(self.cog._transcription_counts[(1, 10)]['ai_errors'], 1)

    async def test_expired_chat_clip_is_not_sent_to_whisper_or_ai(self):
        result, session, *_ = self.captured()
        result = replace(result, ended_at=time.monotonic()-31)
        await self.cog._run_transcription(result, session)
        self.transcriber.transcribe.assert_not_awaited()
        self.wake_chat.reply.assert_not_awaited()
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.cog._transcription_counts[(1, 10)]['expired'], 1)

    async def test_chat_audio_owner_sleeps_kws_and_accepts_only_original_capture_audio(self):
        await self.cog.start_session(self.member, mode='chat')
        session = self.cog.sessions[1]
        frame = NS(pcm=b'\x01\x10'*1920)
        feed = self.client._audio_observers['voice-wake-shadow']
        feed(self.member, frame)
        self.cog.observer.feed.assert_called_once()
        self.assertTrue(self.cog._capture_begin(self.event(), session))
        self.cog.observer.feed.reset_mock()
        with patch.object(self.cog.capture, 'feed', wraps=self.cog.capture.feed) as capture_feed:
            feed(self.other, frame)
            feed(self.member, frame)
            self.assertEqual(capture_feed.call_count, 1)
            self.assertIs(capture_feed.call_args.args[2], self.member)
        self.cog.observer.feed.assert_not_called()
        # Captured audio is frozen while ASR/AI/TTS runs: no microphones feed
        # either KWS or pre-roll until this entire turn releases its owner.
        self.cog._capture_sessions.pop('wake-1')
        with patch.object(self.cog.capture, 'feed', wraps=self.cog.capture.feed) as capture_feed:
            feed(self.member, frame)
            feed(self.other, frame)
            capture_feed.assert_not_called()
        self.cog.observer.feed.assert_not_called()

    async def test_post_reply_echo_guard_sleeps_audio_then_resumes_named_wake_monitor(self):
        await self.cog.start_session(self.member, mode='chat')
        feed = self.client._audio_observers['voice-wake-shadow']
        frame = NS(pcm=b'\x01\x10'*1920)
        self.cog._transcription_echo_until[(1, 10)] = time.monotonic()+2
        feed(self.member, frame)
        self.cog.observer.feed.assert_not_called()
        self.assertEqual(self.cog.capture.snapshot(1, 10)['ring_bytes'], 0)
        self.cog._transcription_echo_until[(1, 10)] = time.monotonic()-1
        feed(self.member, frame)
        self.cog.observer.feed.assert_called_once()
        self.assertGreater(self.cog.capture.snapshot(1, 10)['ring_bytes'], 0)

    async def test_chat_snapshot_exposes_current_scope_reservation(self):
        result, session, *_ = self.captured()
        snapshot = self.cog.snapshot(1, 10)
        self.assertEqual(snapshot['transcription']['mode'], 'chat')
        self.assertTrue(snapshot['transcription']['chat_busy'])
        self.cog._release_transcription(result)
        self.assertFalse(self.cog.snapshot(1, 10)['transcription']['chat_busy'])

    async def test_chat_status_distinguishes_ai_reply_and_current_turn_from_text_test(self):
        result, session, *_ = self.captured()
        self.cog.observer.snapshot.return_value = {'channels': [{
            'enabled': True, 'counters': {}, 'targets': {'i401': 1},
            'elapsed_seconds': 60, 'processed_audio_seconds': 1,
            'worker_cpu_one_core_percent': .4, 'trials': {'i401': {}}, 'events': [],
        }]}
        self.cog._transcription_count((1, 10), 'ai_requests')
        self.cog._transcription_count((1, 10), 'ai_completed')
        text = self.cog.status_text(self.cog.snapshot(1, 10))
        self.assertIn('對應角色的 AI 文字與語音回覆', text)
        self.assertIn('每輪都需喚醒', text)
        self.assertIn('AI 問答：請求 1／回覆 1', text)
        self.assertIn('處理中，暫停新喚醒', text)
        self.assertIn('2501 未啟用', text)
        self.assertNotIn('不接 AI 回答', text)


if __name__ == '__main__':
    unittest.main()
