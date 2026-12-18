"""Two native Bot caches keep wake roles isolated without Discord or AI calls."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from threading import Event
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from bot.cogs.voice_wake import VoiceWake
from bot.runtime.workers import close_worker_pools
from bot.services.chat_identity import I401, U2501
from bot.services.wake_capture import WakeCapture
from bot.services.wake_transcription import WakeTranscript
from bot.test_voice_wake_integration import FakeReader, voice_client


class DualVoiceWakeFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.addAsyncCleanup(close_worker_pools)
        self.reader_patch = patch('bot.utils.receiving_voice_client.CaptionAudioReader', FakeReader)
        self.reader_patch.start()
        self.addCleanup(self.reader_patch.stop)
        self.contexts = {}
        for identity, bot_id in ((I401, 100), (U2501, 200)):
            channel = Mock(spec=discord.VoiceChannel)
            channel.id = 10
            channel.send = AsyncMock(return_value=NS(id=bot_id*10000+1, delete=AsyncMock()))
            channel.permissions_for.return_value = NS(
                manage_channels=True, view_channel=True, send_messages=True, embed_links=True,
                connect=True, speak=True, read_message_history=True)
            guild = NS(id=1, me=NS(id=bot_id))
            channel.guild = guild
            members = {}
            for user_id in (7, 8):
                member = Mock(spec=discord.Member)
                member.id, member.bot = user_id, False
                member.display_name = f'Native {identity.key} speaker {user_id}'
                member.guild, member.voice = guild, NS(channel=channel)
                members[user_id] = member
            channel.members = list(members.values())
            guild.get_channel = lambda key, channel=channel: channel if key == 10 else None
            guild.get_channel_or_thread = guild.get_channel
            guild.get_member = lambda key, members=members: members.get(key)
            client = voice_client()
            client.channel = channel
            client.disconnect = AsyncMock()
            client.move_to = AsyncMock()
            guild.voice_client = client
            tts = NS(application=NS(play_cue=AsyncMock(return_value=True)),
                     cancel_idle_disconnect=Mock(), schedule_idle_disconnect=Mock())
            chat = NS(identity=identity)
            bot = NS(user=NS(id=bot_id), chat_identity=identity, is_ready=lambda: True, is_closed=lambda: False,
                     settings=NS(stt_api_url='http://127.0.0.1:9'), voice_clients=[client])
            bot.get_guild = lambda key, guild=guild: guild if key == 1 else None
            bot.get_cog = lambda name, chat=chat, tts=tts: {'GeminiChat': chat, 'TextToSpeech': tts}.get(name)
            service = NS(chat=chat, reply=AsyncMock(return_value=NS(
                outcome='completed', delivered=True, message_id=bot_id*10000+2,
                tts_queued=True, speech_status='finished')))
            self.contexts[identity.key] = NS(bot=bot, guild=guild, channel=channel,
                                            member=members[7], other=members[8],
                                            client=client, tts=tts, chat=chat, service=service)
        self.primary, self.sister = self.contexts['i401'], self.contexts['u2501']
        router = NS(bots={target: item.bot for target, item in self.contexts.items()},
                    route=AsyncMock(side_effect=AssertionError('Wake target must never be reclassified')))
        for item in self.contexts.values():
            item.bot.twin_router = router
        self.cog = VoiceWake(self.primary.bot)
        self.cog._loop = asyncio.get_running_loop()
        self.cog._metadata = Mock()
        self.cog.observer = NS(start=AsyncMock(), close=AsyncMock(), enable=Mock(), disable=Mock(),
                               feed=Mock(return_value=True), remove_user=Mock(), reset_channel=Mock(),
                               snapshot=Mock(return_value={'channels': []}), threshold=.25, score=1.0)
        self.cog.wake_chat = self.primary.service
        self.cog._wake_chats = {target: item.service for target, item in self.contexts.items()}
        self.transcript = WakeTranscript(
            raw_text='嘿二五零一，請談談四零一剛才的說法', text='請談談四零一剛才的說法',
            language='zh', duration_seconds=.2, processing_seconds=.1,
            latency_seconds=.2, model='synthetic-whisper', empty=False, empty_reason=None)
        self.transcriber = NS(check_health=AsyncMock(return_value={'ready': True}),
                              transcribe=AsyncMock(return_value=self.transcript), close=AsyncMock())
        self.cog.transcriber = self.transcriber

        async def connect(bot, channel, **kwargs):
            self.assertFalse(kwargs.get('allow_move', True))
            owner = next(item for item in self.contexts.values() if item.bot is bot)
            self.assertIs(channel, owner.channel)
            owner.guild.voice_client = owner.client
            return owner.client

        self.connect_patch = patch('bot.cogs.voice_wake.ensure_voice_channel', AsyncMock(side_effect=connect))
        self.connect = self.connect_patch.start()
        self.addCleanup(self.connect_patch.stop)
        self.addAsyncCleanup(self.cog.shutdown)

    def event(self, target='u2501', **changes):
        return {'id': f'wake-{target}', 'guild_id': 1, 'channel_id': 10, 'user_id': 7,
                'target': target, 'phrase': '嘿二五零一' if target == 'u2501' else '嘿四零一',
                'audio_received_monotonic': time.monotonic(), **changes}

    def captured(self, target='u2501', *, mode='chat'):
        now = time.monotonic()
        capture = self.cog.capture = WakeCapture(clock=lambda: now)
        capture.enable(1, 10)
        first, question = b'\x01\x10'*1920, b'\x02\x10'*1920
        capture.feed(1, 10, self.primary.member, first, now=now-5.5, voiced=True)
        event = self.event(target, audio_received_monotonic=now-5.4)
        self.assertTrue(capture.begin(event, now=now-5.3))
        capture.feed(1, 10, self.primary.member, question, now=now-4.9, voiced=True)
        result = capture.tick(now=now-1)[0]
        session = {'channel_id': 10, 'owner_id': 7, 'client': self.primary.client,
                   'mode': mode, 'started_monotonic': now-10,
                   'output_bots': {target: item.bot for target, item in self.contexts.items()},
                   'output_clients': {target: item.client for target, item in self.contexts.items()}}
        self.cog.sessions[1] = session
        self.cog._session_modes[(1, 10)] = mode
        if mode == 'chat':
            self.cog._chat_turns[(1, 10)] = (result.event_id, 7)
            self.cog._transcription_keys[(1, 10, 7)] = result.event_id
        return result, session

    async def test_chat_start_prepares_both_native_clients_without_moving_either(self):
        await self.cog.start_session(self.primary.member, mode='chat')
        self.assertEqual(self.cog.active_targets, ('i401', 'u2501'))
        session = self.cog.sessions[1]
        self.assertIs(session['output_bots']['u2501'], self.sister.bot)
        self.assertIs(session['output_clients']['i401'], self.primary.client)
        self.assertIs(session['output_clients']['u2501'], self.sister.client)
        self.assertEqual({id(call.args[0]) for call in self.connect.call_args_list},
                         {id(self.primary.bot), id(self.sister.bot)})
        self.sister.client.move_to.assert_not_awaited()
        self.primary.service.reply.assert_not_awaited()
        self.sister.service.reply.assert_not_awaited()

    async def test_2501_native_context_never_reuses_401_guild_channel_or_member(self):
        selected = self.cog._target_context('u2501', 1, 10, 7)
        self.assertIs(selected['bot'], self.sister.bot)
        self.assertIs(selected['guild'], self.sister.guild)
        self.assertIs(selected['channel'], self.sister.channel)
        self.assertIs(selected['member'], self.sister.member)
        self.assertIs(selected['tts'], self.sister.tts)
        self.assertIsNot(selected['member'], self.primary.member)
        self.assertIsNot(selected['channel'], self.primary.channel)

    async def test_chat_start_can_join_2501_when_it_has_no_existing_voice_connection(self):
        self.sister.guild.voice_client = None
        await self.cog.start_session(self.primary.member, mode='chat')
        self.assertIs(self.cog.sessions[1]['output_clients']['u2501'], self.sister.client)
        self.assertIs(self.sister.guild.voice_client, self.sister.client)
        self.sister.client.move_to.assert_not_awaited()

    async def test_unready_2501_bot_rejects_chat_without_join_or_fallback(self):
        self.sister.bot.is_ready = lambda: False
        with self.assertRaisesRegex((ValueError, RuntimeError), '連線|2501'):
            await self.cog.start_session(self.primary.member, mode='chat')
        self.connect.assert_not_awaited()
        self.primary.service.reply.assert_not_awaited()

    async def test_2501_chat_uses_internal_source_id_and_native_member_without_transcript_post(self):
        result, session = self.captured()
        await self.cog._run_transcription(result, session)
        self.primary.channel.send.assert_not_awaited()
        self.sister.channel.send.assert_not_awaited()
        self.sister.service.reply.assert_awaited_once()
        self.primary.service.reply.assert_not_awaited()
        args, kwargs = self.sister.service.reply.call_args
        self.assertEqual(args, (self.sister.member, self.sister.channel, self.transcript.text))
        self.assertIs(type(kwargs['request_id']), int)
        self.assertGreater(kwargs['request_id'], 0)
        self.assertNotEqual(kwargs['request_id'], self.sister.channel.send.return_value.id)
        self.assertNotEqual(kwargs['request_id'], result.event_id)
        self.assertTrue(kwargs['still_valid']())
        self.assertEqual(self.transcriber.transcribe.call_args.kwargs['wake_phrase'], '嘿二五零一')
        self.primary.bot.twin_router.route.assert_not_awaited()
        self.assertNotIn(self.transcript.raw_text, repr(self.cog._metadata.call_args_list))
        self.assertNotIn(self.transcript.text, repr(self.cog._metadata.call_args_list))

    async def test_401_response_uses_401_even_when_transcript_mentions_2501(self):
        result, session = self.captured('i401')
        self.transcriber.transcribe.return_value = replace(
            self.transcript, raw_text='嘿四零一，二五零一剛才說了什麼？', text='二五零一剛才說了什麼？')
        await self.cog._run_transcription(result, session)
        self.primary.service.reply.assert_awaited_once()
        self.sister.service.reply.assert_not_awaited()
        self.assertIs(self.primary.service.reply.call_args.args[0], self.primary.member)
        self.assertIs(type(self.primary.service.reply.call_args.kwargs['request_id']), int)
        self.assertGreater(self.primary.service.reply.call_args.kwargs['request_id'], 0)
        self.primary.channel.send.assert_not_awaited()
        self.sister.channel.send.assert_not_awaited()

    async def test_chat_request_ids_are_distinct_across_both_roles_without_discord_posts(self):
        sister_result, sister_session = self.captured('u2501')
        await self.cog._run_transcription(sister_result, sister_session)
        primary_result, primary_session = self.captured('i401')
        await self.cog._run_transcription(primary_result, primary_session)
        sister_id = self.sister.service.reply.call_args.kwargs['request_id']
        primary_id = self.primary.service.reply.call_args.kwargs['request_id']
        self.assertIs(type(sister_id), int)
        self.assertIs(type(primary_id), int)
        self.assertNotEqual(sister_id, primary_id)
        self.assertGreater(min(sister_id, primary_id), 0)
        self.primary.channel.send.assert_not_awaited()
        self.sister.channel.send.assert_not_awaited()

    async def test_foreign_name_in_2501_transcript_cannot_reroute_to_401(self):
        result, session = self.captured()
        self.transcriber.transcribe.return_value = replace(
            self.transcript, raw_text='OK I-401，Whisper 看錯名字', text='OK I-401，Whisper 看錯名字')
        await self.cog._run_transcription(result, session)
        self.sister.service.reply.assert_awaited_once()
        self.primary.service.reply.assert_not_awaited()
        self.assertEqual(self.sister.service.reply.call_args.args[2], 'OK I-401，Whisper 看錯名字')

    async def test_each_role_plays_its_own_begin_and_end_sound_through_native_bot(self):
        for target, selected in self.contexts.items():
            with self.subTest(target=target):
                result, session = self.captured(target)
                event = self.event(target)
                self.cog._cue_pending[(1, 10)] = {
                    'event_id': event['id'], 'session': session, 'cancelled': Event(),
                    'timer': None, 'stage': 'wake', 'user_id': 7}
                await self.cog._deliver_cue(event, session)
                self.cog._cue_finished((1, 10), event['id'])
                await self.cog._deliver_capture_end_cue(result, session)
                calls = selected.tts.application.play_cue.await_args_list[-2:]
                self.assertEqual(len(calls), 2)
                for call in calls:
                    self.assertIs(call.args[0], selected.client)
                    self.assertEqual(call.args[1], self.cog.prompt_paths[target])
                self.cog._cue_finished((1, 10), result.id+':end')

    async def test_peer_disconnect_drops_2501_work_without_401_fallback(self):
        result, session = self.captured()
        self.sister.client.is_connected = lambda: False
        self.assertFalse(self.cog._transcription_current(result, session))
        await self.cog._run_transcription(result, session)
        self.transcriber.transcribe.assert_not_awaited()
        self.sister.service.reply.assert_not_awaited()
        self.primary.service.reply.assert_not_awaited()
        self.primary.channel.send.assert_not_awaited()

    async def test_peer_voice_client_replacement_invalidates_frozen_2501_work(self):
        result, session = self.captured()
        replacement = voice_client()
        replacement.channel = self.sister.channel
        self.sister.guild.voice_client = replacement
        self.assertFalse(self.cog._transcription_current(result, session))
        await self.cog._run_transcription(result, session)
        self.sister.service.reply.assert_not_awaited()

    async def test_peer_leaving_during_whisper_never_posts_as_the_other_bot(self):
        result, session = self.captured()
        async def transcribe(*args, **kwargs):
            self.sister.client.is_connected = lambda: False
            return self.transcript
        self.transcriber.transcribe.side_effect = transcribe
        await self.cog._run_transcription(result, session)
        self.sister.channel.send.assert_not_awaited()
        self.primary.channel.send.assert_not_awaited()
        self.sister.service.reply.assert_not_awaited()
        self.primary.service.reply.assert_not_awaited()

    async def test_missing_2501_ai_rejects_chat_before_any_voice_join(self):
        self.sister.bot.get_cog = lambda name: self.sister.tts if name == 'TextToSpeech' else None
        with self.assertRaisesRegex((ValueError, RuntimeError), '2501'):
            await self.cog.start_session(self.primary.member, mode='chat')
        self.connect.assert_not_awaited()
        self.assertFalse(self.cog.sessions)

    async def test_wrong_native_identity_is_rejected_instead_of_using_401_ai(self):
        self.sister.chat.identity = I401
        with self.assertRaisesRegex((ValueError, RuntimeError), '2501'):
            await self.cog.start_session(self.primary.member, mode='chat')
        self.connect.assert_not_awaited()
        self.primary.service.reply.assert_not_awaited()

    async def test_peer_in_another_voice_channel_is_not_moved_or_stopped(self):
        other = Mock(spec=discord.VoiceChannel)
        other.id = 99
        self.sister.client.channel = other
        with self.assertRaises((ValueError, RuntimeError)):
            await self.cog.start_session(self.primary.member, mode='chat')
        self.connect.assert_not_awaited()
        self.sister.client.move_to.assert_not_awaited()
        self.sister.client.disconnect.assert_not_awaited()

    async def test_both_roles_share_one_channel_turn_until_answer_and_playback_finish(self):
        result, session = self.captured()
        entered, release = asyncio.Event(), asyncio.Event()
        async def reply(*args, **kwargs):
            entered.set()
            await release.wait()
            return NS(outcome='completed', tts_queued=True)
        self.sister.service.reply.side_effect = reply
        worker = asyncio.create_task(self.cog._transcription_worker())
        try:
            self.cog._transcription_queue.put_nowait((result, session))
            await asyncio.wait_for(entered.wait(), 3)
            self.assertFalse(self.cog._capture_begin(self.event('i401', id='overlap', user_id=8), session))
            self.assertEqual(self.cog._chat_turns[(1, 10)], (result.event_id, 7))
            release.set()
            await asyncio.wait_for(self.cog._transcription_queue.join(), 3)
            self.assertNotIn((1, 10), self.cog._chat_turns)
            self.assertGreater(self.cog._transcription_echo_until[(1, 10)], time.monotonic())
        finally:
            release.set()
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_stopping_shared_session_cancels_pending_2501_ai(self):
        result, session = self.captured()
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def reply(*args, **kwargs):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        self.sister.service.reply.side_effect = reply
        worker = asyncio.create_task(self.cog._transcription_worker())
        try:
            self.cog._transcription_queue.put_nowait((result, session))
            await asyncio.wait_for(entered.wait(), 3)
            await self.cog.stop_session(1)
            await asyncio.wait_for(cancelled.wait(), 3)
            await asyncio.wait_for(self.cog._transcription_queue.join(), 3)
            self.assertFalse(self.sister.service.reply.call_args.kwargs['still_valid']())
            self.assertNotIn((1, 10), self.cog._chat_turns)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_transcribe_2501_displays_controller_text_without_either_ai(self):
        result, session = self.captured(mode='transcribe')
        await self.cog._run_transcription(result, session)
        self.primary.channel.send.assert_awaited_once()
        self.sister.channel.send.assert_not_awaited()
        self.primary.service.reply.assert_not_awaited()
        self.sister.service.reply.assert_not_awaited()

    async def test_wake_only_starts_both_detectors_without_using_ai_or_joining_peer(self):
        await self.cog.start_session(self.primary.member, mode='wake')
        self.assertEqual(self.cog.active_targets, ('i401', 'u2501'))
        self.assertEqual(self.connect.await_count, 1)
        self.assertIs(self.connect.call_args.args[0], self.primary.bot)
        self.transcriber.check_health.assert_not_awaited()
        self.transcriber.transcribe.assert_not_awaited()
        self.primary.service.reply.assert_not_awaited()
        self.sister.service.reply.assert_not_awaited()

    async def test_2501_trial_accepts_its_own_ok_prefix_without_requesting_ai(self):
        await self.cog.start_session(self.primary.member, mode='wake')
        interaction = NS(user=self.primary.member, guild_id=1, guild=self.primary.guild,
                         response=NS(defer=AsyncMock(), send_message=AsyncMock()),
                         followup=NS(send=AsyncMock()))
        with patch.object(self.cog, 'snapshot', return_value={'channels': [{'events': []}]}), \
                patch.object(self.cog, '_trial', new=AsyncMock()) as trial:
            await VoiceWake.voicewake.callback(self.cog, interaction, action='trial', target='2501', prefix='OK')
            await asyncio.sleep(0)
            trial.assert_awaited_once()
            self.assertEqual(trial.call_args.args[2], 'u2501')
            self.assertEqual(trial.call_args.args[-1], 'OK二五零一')
        self.primary.service.reply.assert_not_awaited()
        self.sister.service.reply.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
