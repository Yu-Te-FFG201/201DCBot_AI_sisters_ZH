"""Wake observers share voice audio without taking ownership of captions."""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.ext import voice_recv

from bot.cogs.tts import TextToSpeech
from bot.cogs.voice_wake import VoiceWake
from bot.runtime.workers import close_worker_pools
from bot.utils.receiving_voice_client import CaptionVoiceClient
from bot.utils.speech_turns import ActivitySink, SpeechActivity
from bot.utils.voice_connection import ensure_voice_channel


class RecordingSink(voice_recv.AudioSink):
    def __init__(self):
        super().__init__()
        self.frames = []
        self.cleaned = False

    def wants_opus(self):
        return False

    def write(self, user, data):
        self.frames.append((user, data))

    def cleanup(self):
        self.cleaned = True


class FakeReader:
    def __init__(self, sink, client, after=None):
        self.sink = sink
        self.client = client
        self.after = after
        self.active = False
        self.keepalive = NS(counter=0)
        self.closed = threading.Event()
        self.packet_router = Mock()
        self.packet_router.is_alive.return_value = False
        self.event_router = Mock()
        self.event_router.is_alive.return_value = False

    def start(self):
        self.active = True

    def is_listening(self):
        return self.active

    def stop(self):
        self.active = False
        self.closed.set()


def voice_client():
    # Keep the tests independent of Discord connections, tokens and devices.
    client = object.__new__(CaptionVoiceClient)
    client._reader = None
    client._stopping_readers = []
    client._next_keepalive = 0
    client._monitor_lock = asyncio.Lock()
    client._audio_observers = {}
    client.speech_activity = SpeechActivity()
    client.is_connected = lambda: True
    return client


class SharedAudioTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.addAsyncCleanup(close_worker_pools)
        self.client = voice_client()
        self.reader_patch = patch('bot.utils.receiving_voice_client.CaptionAudioReader', FakeReader)
        self.reader_patch.start()
        self.addCleanup(self.reader_patch.stop)
        self.user = NS(id=7, bot=False)
        self.frame = NS(pcm=b'\0' * 3840)

    async def test_observer_and_caption_child_each_receive_frame_once(self):
        captions = RecordingSink()
        observer = Mock()
        activity = Mock(enabled=True)
        self.client.speech_activity = activity
        self.client.subscribe_audio('wake', observer)
        await self.client.listen_ready(captions)
        self.client._reader.sink.write(self.user, self.frame)
        activity.feed.assert_called_once_with(self.user, self.frame.pcm)
        observer.assert_called_once_with(self.user, self.frame)
        self.assertEqual(captions.frames, [(self.user, self.frame)])

    async def test_failed_observer_is_removed_without_interrupting_other_consumers(self):
        captions = RecordingSink()
        broken = Mock(side_effect=RuntimeError('synthetic observer failure'))
        healthy = Mock()
        self.client.subscribe_audio('broken', broken)
        self.client.subscribe_audio('healthy', healthy)
        await self.client.listen_ready(captions)
        with self.assertLogs('bot.utils.receiving_voice_client', level='ERROR'):
            self.client._reader.sink.write(self.user, self.frame)
        self.client._reader.sink.write(self.user, self.frame)
        self.assertEqual(broken.call_count, 1)
        self.assertEqual(healthy.call_count, 2)
        self.assertEqual(len(captions.frames), 2)
        self.assertNotIn('broken', self.client._audio_observers)
        self.assertTrue(self.client.is_listening())

    async def test_subscribing_after_reader_start_is_visible_without_restart(self):
        captions = RecordingSink()
        await self.client.listen_ready(captions)
        reader = self.client._reader
        reader.sink.write(self.user, self.frame)
        observer = Mock()
        self.client.subscribe_audio('wake', observer)
        await self.client.ensure_speech_monitor()
        reader.sink.write(self.user, self.frame)
        self.assertIs(self.client._reader, reader)
        observer.assert_called_once_with(self.user, self.frame)
        self.assertEqual(len(captions.frames), 2)

    async def test_disabled_vad_still_starts_monitor_when_wake_is_subscribed(self):
        self.client.speech_activity.enabled = False
        await self.client.ensure_speech_monitor()
        self.assertIsNone(self.client._reader)
        observer = Mock()
        self.client.subscribe_audio('wake', observer)
        await self.client.ensure_speech_monitor()
        self.assertTrue(self.client.is_listening())
        self.client._reader.sink.write(self.user, self.frame)
        observer.assert_called_once_with(self.user, self.frame)

    async def test_replacement_caption_reader_keeps_dynamic_wake_dispatch(self):
        observer = Mock()
        self.client.subscribe_audio('wake', observer)
        first = RecordingSink()
        await self.client.listen_ready(first)
        old_reader = self.client._reader
        old_reader.sink.write(self.user, self.frame)
        self.client.stop_listening()
        replacement = RecordingSink()
        await self.client.listen_ready(replacement)
        self.assertIsNot(self.client._reader, old_reader)
        self.assertIsInstance(self.client._reader.sink, ActivitySink)
        self.client._reader.sink.write(self.user, self.frame)
        self.assertEqual(observer.call_count, 2)
        self.assertEqual(len(first.frames), 1)
        self.assertEqual(len(replacement.frames), 1)

    async def test_unsubscribing_wake_does_not_stop_or_clean_caption_reader(self):
        observer = Mock()
        self.client.subscribe_audio('wake', observer)
        captions = RecordingSink()
        await self.client.listen_ready(captions)
        reader = self.client._reader
        self.client.unsubscribe_audio('wake')
        reader.sink.write(self.user, self.frame)
        observer.assert_not_called()
        self.assertIs(self.client._reader, reader)
        self.assertTrue(reader.active)
        self.assertFalse(captions.cleaned)
        self.assertEqual(captions.frames, [(self.user, self.frame)])

    async def test_preexisting_activity_wrapper_is_not_double_wrapped(self):
        captions = RecordingSink()
        wrapper = ActivitySink(self.client.speech_activity, captions)
        observer = Mock()
        self.client.subscribe_audio('wake', observer)
        await self.client.listen_ready(wrapper)
        self.assertIs(self.client._reader.sink, wrapper)
        wrapper.write(self.user, self.frame)
        observer.assert_called_once_with(self.user, self.frame)
        self.assertEqual(len(captions.frames), 1)


class WakeVoiceOwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def test_active_wake_prevents_moving_receiver_to_other_channel(self):
        guild = NS(id=1)
        old_channel = NS(id=10, guild=guild)
        destination = NS(id=11, guild=guild)
        current = NS(channel=old_channel, move_to=AsyncMock())
        guild.voice_client = current
        wake = NS(has_active_in_voice_channel=Mock(return_value=True))
        bot = NS(get_cog=lambda name: wake if name == 'VoiceWake' else None)
        with self.assertRaisesRegex(RuntimeError, 'voicewake'):
            await ensure_voice_channel(bot, destination)
        current.move_to.assert_not_awaited()
        wake.has_active_in_voice_channel.assert_called_once_with(1, 10)

    async def test_tts_idle_check_holds_only_channel_with_active_wake(self):
        wake = NS(has_active_in_voice_channel=lambda guild, channel: (guild, channel) == (1, 10))
        cog = TextToSpeech.__new__(TextToSpeech)
        cog.bot = NS(get_cog=lambda name: wake if name == 'VoiceWake' else None)
        cog.auto_tts_users = {}
        self.assertTrue(cog.has_auto_tts_in_voice_channel(1, 10))
        self.assertFalse(cog.has_auto_tts_in_voice_channel(1, 11))
        self.assertFalse(cog.has_auto_tts_in_voice_channel(2, 10))

    async def test_active_wake_prevents_new_tts_idle_disconnect_task(self):
        wake = NS(has_active_in_voice_channel=lambda *_: True)
        cog = TextToSpeech.__new__(TextToSpeech)
        cog.bot = NS(get_cog=lambda name: wake if name == 'VoiceWake' else None)
        cog.auto_tts_users = {}
        cog.idle_tasks = {}
        cog.background = NS(closing=False, create=Mock())
        guild = NS(id=1, voice_client=NS(channel=NS(id=10)))
        cog.schedule_idle_disconnect(guild)
        self.assertFalse(cog.idle_tasks)
        cog.background.create.assert_not_called()


class WakeCogTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.addAsyncCleanup(close_worker_pools)
        self.reader_patch = patch('bot.utils.receiving_voice_client.CaptionAudioReader', FakeReader)
        self.reader_patch.start()
        self.addCleanup(self.reader_patch.stop)
        self.channel = Mock(spec=discord.VoiceChannel)
        self.channel.id = 10
        self.channel.permissions_for.return_value = NS(manage_channels=True)
        self.guild = NS(id=1)
        self.channel.guild = self.guild
        self.member = Mock(spec=discord.Member)
        self.member.id = 7
        self.member.bot = False
        self.member.guild = self.guild
        self.member.voice = NS(channel=self.channel)
        self.channel.members = [self.member]
        self.guild.get_channel = lambda key: self.channel if key == 10 else None
        self.guild.get_member = lambda key: self.member if key == 7 else None
        self.client = voice_client()
        self.client.channel = self.channel
        self.guild.voice_client = self.client
        self.tts = NS(cancel_idle_disconnect=Mock(), schedule_idle_disconnect=Mock())
        self.bot = NS(user=NS(id=100), get_guild=lambda key: self.guild if key == 1 else None,
                      get_cog=lambda name: self.tts if name == 'TextToSpeech' else None)
        self.cog = VoiceWake(self.bot)
        self.cog._metadata = Mock()
        self.engine = NS(start=AsyncMock(), close=AsyncMock(), enable=Mock(), disable=Mock(),
                         feed=Mock(), remove_user=Mock(), reset_channel=Mock(), record_trial=Mock(), annotate=Mock(),
                         snapshot=Mock(return_value={'mode': 'shadow', 'channels': []}))
        self.cog.observer = self.engine
        self.addAsyncCleanup(self.cog.shutdown)
        self.connect_patch = patch('bot.cogs.voice_wake.ensure_voice_channel',
                                   AsyncMock(return_value=self.client))
        self.connect = self.connect_patch.start()
        self.addCleanup(self.connect_patch.stop)

    def interaction(self, member=None):
        return NS(guild_id=1, guild=self.guild, user=member or self.member,
                  response=NS(send_message=AsyncMock(), defer=AsyncMock()),
                  followup=NS(send=AsyncMock()))

    async def command(self, interaction, action, **kwargs):
        await VoiceWake.voicewake.callback(self.cog, interaction, action=action, **kwargs)

    async def test_start_registers_one_observer_and_preserves_existing_caption_reader(self):
        captions = RecordingSink()
        await self.client.listen_ready(captions)
        reader = self.client._reader
        await self.cog.start_session(self.member)
        await self.cog.start_session(self.member)
        self.assertIs(self.client._reader, reader)
        self.engine.start.assert_awaited_once()
        self.engine.enable.assert_called_once_with(1, 10)
        self.connect.assert_awaited_once_with(self.bot, self.channel, allow_move=False)
        self.assertTrue(self.cog.has_active_in_voice_channel(1, 10))
        self.client._reader.sink.write(self.member, NS(pcm=b'\0' * 3840))
        self.engine.feed.assert_called_once_with(1, 10, self.member, b'\0' * 3840)
        self.assertEqual(len(captions.frames), 1)
        self.tts.cancel_idle_disconnect.assert_called_once_with(self.guild)

    async def test_registered_feed_ignores_member_who_has_left_observed_channel(self):
        await self.cog.start_session(self.member)
        self.member.voice = NS(channel=NS(id=11))
        self.client._reader.sink.write(self.member, NS(pcm=b'\0' * 3840))
        self.engine.feed.assert_not_called()

    async def test_failed_monitor_start_rolls_back_subscription_and_enabled_state(self):
        self.client.ensure_speech_monitor = AsyncMock(side_effect=RuntimeError('synthetic reader failure'))
        with self.assertRaisesRegex(RuntimeError, 'reader failure'):
            await self.cog.start_session(self.member)
        self.assertFalse(self.cog.sessions)
        self.assertFalse(self.client._audio_observers)
        self.engine.disable.assert_called_once_with(1, 10)

    async def test_stop_preserves_caption_audio_and_schedules_idle_check(self):
        captions = RecordingSink()
        await self.client.listen_ready(captions)
        await self.cog.start_session(self.member)
        reader = self.client._reader
        self.engine.feed.reset_mock()
        with patch.object(self.client, 'stop_listening', wraps=self.client.stop_listening) as stop_reader:
            await self.cog.stop_session(1)
            await self.cog.stop_session(1)
            stop_reader.assert_not_called()
        reader.sink.write(self.member, NS(pcm=b'\0' * 3840))
        self.engine.feed.assert_not_called()
        self.engine.disable.assert_called_once_with(1, 10)
        self.assertTrue(reader.active)
        self.assertEqual(len(captions.frames), 1)
        self.tts.schedule_idle_disconnect.assert_called_once_with(self.guild)

    async def test_shutdown_drains_owned_background_work_and_closes_engine_once(self):
        await self.cog.start_session(self.member)
        started, drained = asyncio.Event(), asyncio.Event()

        async def pending_trial():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                drained.set()

        task = self.cog.background.create(pending_trial(), name='synthetic-trial')
        await started.wait()
        await self.cog.shutdown()
        await self.cog.shutdown()
        self.assertTrue(drained.is_set())
        self.assertTrue(task.cancelled())
        self.assertFalse(self.cog.sessions)
        self.assertFalse(self.client._audio_observers)
        self.engine.close.assert_awaited_once()

    async def test_start_command_requires_channel_management_permission(self):
        self.channel.permissions_for.return_value = NS(manage_channels=False)
        interaction = self.interaction()
        await self.command(interaction, 'start')
        interaction.response.send_message.assert_awaited_once()
        self.assertTrue(interaction.response.send_message.call_args.kwargs['ephemeral'])
        interaction.response.defer.assert_not_awaited()
        self.engine.start.assert_not_awaited()
        self.connect.assert_not_awaited()

    async def test_command_requires_member_to_be_in_voice_channel(self):
        self.member.voice = None
        interaction = self.interaction()
        await self.command(interaction, 'start')
        interaction.response.send_message.assert_awaited_once()
        interaction.response.defer.assert_not_awaited()
        self.connect.assert_not_awaited()

    async def test_session_owner_can_stop_after_losing_management_permission(self):
        await self.cog.start_session(self.member)
        self.channel.permissions_for.return_value = NS(manage_channels=False)
        interaction = self.interaction()
        await self.command(interaction, 'stop')
        self.assertFalse(self.cog.sessions)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        interaction.followup.send.assert_awaited_once()

    async def test_other_member_cannot_stop_or_export_session(self):
        self.bot.is_owner = AsyncMock(return_value=False)
        await self.cog.start_session(self.member)
        self.channel.permissions_for.return_value = NS(manage_channels=False)
        other = Mock(spec=discord.Member)
        other.id = 8
        other.voice = NS(channel=self.channel)
        for action in ('stop', 'export'):
            with self.subTest(action=action):
                interaction = self.interaction(other)
                await self.command(interaction, action)
                interaction.response.send_message.assert_awaited_once()
                interaction.response.defer.assert_not_awaited()
        self.assertTrue(self.cog.has_active_in_voice_channel(1, 10))

    async def test_member_cannot_annotate_another_speakers_candidate(self):
        self.channel.permissions_for.return_value = NS(manage_channels=False)
        self.engine.snapshot.return_value = {'channels': [{'events': [
            {'id': 'other-event', 'user_id': 8, 'target': 'i401', 'label': 'uncertain'}]}]}
        interaction = self.interaction()
        await self.command(interaction, 'label', event_id='other-event', verdict='confirmed')
        self.engine.annotate.assert_not_called()
        self.assertIn('自己的候選', interaction.followup.send.call_args.args[0])

    async def test_member_can_annotate_own_candidate_with_channel_scope(self):
        self.channel.permissions_for.return_value = NS(manage_channels=False)
        event = {'id': 'own-event', 'user_id': 7, 'target': 'i401', 'label': 'uncertain'}
        self.engine.snapshot.return_value = {'channels': [{'events': [event]}]}
        self.engine.annotate.return_value = {**event, 'label': 'confirmed'}
        interaction = self.interaction()
        await self.command(interaction, 'label', event_id='own-event', verdict='confirmed')
        self.engine.annotate.assert_called_once_with('own-event', 'confirmed', guild_id=1, channel_id=10)
        interaction.followup.send.assert_awaited_once()

    async def test_leaving_member_discards_only_that_speakers_stream(self):
        await self.cog.start_session(self.member)
        await self.cog.on_voice_state_update(self.member, NS(channel=self.channel), NS(channel=None))
        self.engine.remove_user.assert_called_once_with(1, 10, 7)
        self.assertTrue(self.cog.has_active_in_voice_channel(1, 10))

    async def test_bot_disconnect_stops_wake_session(self):
        await self.cog.start_session(self.member)
        bot_member = NS(id=100, guild=self.guild)
        await self.cog.on_voice_state_update(bot_member, NS(channel=self.channel), NS(channel=None))
        self.assertFalse(self.cog.sessions)
        self.engine.disable.assert_called_once_with(1, 10)

    async def test_member_moving_while_model_loads_cannot_start_observation(self):
        async def change_channel():
            self.member.voice = NS(channel=NS(id=11))

        self.engine.start.side_effect = change_channel
        with self.assertRaisesRegex(RuntimeError, '離開'):
            await self.cog.start_session(self.member)
        self.engine.enable.assert_not_called()
        self.connect.assert_not_awaited()
        self.assertFalse(self.cog.sessions)

    async def test_cancelled_shutdown_waits_for_model_worker_close(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def close_worker():
            started.set()
            await release.wait()

        self.engine.close.side_effect = close_worker
        shutdown = asyncio.create_task(self.cog.shutdown())
        await started.wait()
        shutdown.cancel()
        await asyncio.sleep(0)
        self.assertFalse(shutdown.done())
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await shutdown
        await self.cog.shutdown()
        self.engine.close.assert_awaited_once()

    async def run_trial(self, before, after, *, packets=1, deadline=100.0, sleeper=None, expected_phrase=None):
        await self.cog.start_session(self.member)
        session = self.cog.sessions[1]
        key = (1, 10, 7)
        self.cog.trials.add(key)
        self.cog._trial_packets[key] = packets
        self.engine.snapshot.return_value = {'channels': [after]}
        interaction = self.interaction()
        with patch('bot.cogs.voice_wake.asyncio.sleep', new=AsyncMock(side_effect=sleeper)):
            await self.cog._trial(interaction, self.channel, 'i401', session, before, deadline, expected_phrase)
        self.assertNotIn(key, self.cog.trials)
        self.assertNotIn(key, self.cog._trial_packets)
        return interaction

    async def test_trial_cannot_count_another_speakers_wake_as_hit(self):
        before = {'events': [], 'counters': {}}
        after = {'events': [{'id': 'other-speaker', 'user_id': 8, 'target': 'i401'}], 'counters': {}}
        await self.run_trial(before, after)
        self.engine.record_trial.assert_called_once_with(1, 10, 7, 'i401', False)

    async def test_wrong_trial_prefix_is_invalid_instead_of_a_model_miss(self):
        before = {'events': [], 'counters': {}}
        after = {'events': [{'id': 'wrong-prefix', 'user_id': 7, 'target': 'i401', 'phrase': 'OK四零一'}], 'counters': {}}
        interaction = await self.run_trial(before, after, expected_phrase='嘿四零一')
        self.engine.record_trial.assert_not_called()
        self.assertIn('這次不列入命中率', interaction.followup.send.call_args.args[0])

    async def test_ok_trial_records_the_expected_and_detected_phrase(self):
        before = {'events': [], 'counters': {}}
        after = {'events': [{'id': 'ok-hit', 'user_id': 7, 'target': 'i401', 'phrase': 'OK四零一'}], 'counters': {}}
        await self.run_trial(before, after, expected_phrase='OK四零一')
        self.engine.record_trial.assert_called_once_with(1, 10, 7, 'i401', True)
        record = next(call.args[0] for call in self.cog._metadata.call_args_list if call.args[0].get('kind') == 'trial')
        self.assertEqual(record['expected_phrase'], 'OK四零一')
        self.assertEqual(record['observed_phrases'], ['OK四零一'])

    async def test_trial_counts_only_new_candidate_for_expected_speaker_and_role(self):
        before = {'events': [], 'counters': {}}
        after = {'events': [{'id': 'own-hit', 'user_id': 7, 'target': 'i401'},
                            {'id': 'other-hit', 'user_id': 8, 'target': 'u2501'}], 'counters': {}}
        await self.run_trial(before, after)
        self.engine.record_trial.assert_called_once_with(1, 10, 7, 'i401', True)
        trial_metadata = next(call.args[0] for call in self.cog._metadata.call_args_list
                              if call.args[0]['kind'] == 'trial')
        self.assertEqual(trial_metadata['observed_targets'], ['i401'])

    async def test_trial_cannot_count_preexisting_or_wrong_role_candidate_as_hit(self):
        existing = {'id': 'old-hit', 'user_id': 7, 'target': 'i401'}
        before = {'events': [existing], 'counters': {}}
        after = {'events': [existing, {'id': 'wrong-role', 'user_id': 7, 'target': 'u2501'}],
                 'counters': {}}
        await self.run_trial(before, after)
        self.engine.record_trial.assert_called_once_with(1, 10, 7, 'i401', False)

    async def test_trial_with_unfinished_decoder_is_invalid_instead_of_miss(self):
        self.engine.settled = Mock(return_value=False)
        snapshot = {'events': [], 'counters': {}}
        interaction = await self.run_trial(snapshot, snapshot)
        self.engine.settled.assert_called_once_with(1, 10, 7, 100.0)
        self.engine.record_trial.assert_not_called()
        self.assertIn('音訊尚未處理完', interaction.followup.send.call_args.args[0])

    async def test_trial_without_audio_is_invalid_instead_of_miss(self):
        snapshot = {'events': [], 'counters': {}}
        interaction = await self.run_trial(snapshot, snapshot, packets=0)
        self.engine.record_trial.assert_not_called()
        self.assertIn('沒有收到你的音訊', interaction.followup.send.call_args.args[0])

    async def test_decoder_tail_can_deliver_candidate_from_final_in_window_packet(self):
        before = {'events': [], 'counters': {}}
        after = {'events': [], 'counters': {}}
        waits = []

        async def decoder_finishes_during_tail(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                after['events'].append({'id': 'tail-hit', 'user_id': 7, 'target': 'i401',
                                        'audio_received_monotonic': 99.99})

        await self.run_trial(before, after, deadline=100.0, sleeper=decoder_finishes_during_tail)
        self.assertEqual(waits, [10, 1.6])
        self.engine.record_trial.assert_called_once_with(1, 10, 7, 'i401', True)

    async def test_audio_received_after_trial_deadline_cannot_count_as_hit(self):
        before = {'events': [], 'counters': {}}
        after = {'events': [{'id': 'late-hit', 'user_id': 7, 'target': 'i401',
                             'audio_received_monotonic': 100.01}], 'counters': {}}
        await self.run_trial(before, after, deadline=100.0)
        self.engine.record_trial.assert_called_once_with(1, 10, 7, 'i401', False)

    async def test_leaving_and_rejoining_during_trial_invalidates_the_trial(self):
        before = {'events': [], 'counters': {}}
        after = {'events': [{'id': 'returned-hit', 'user_id': 7, 'target': 'i401',
                             'audio_received_monotonic': 99.0}], 'counters': {}}
        departed = False

        async def leave_and_return(seconds):
            nonlocal departed
            if departed:
                return
            departed = True
            self.member.voice = None
            await self.cog.on_voice_state_update(self.member, NS(channel=self.channel), NS(channel=None))
            self.member.voice = NS(channel=self.channel)
            await self.cog.on_voice_state_update(self.member, NS(channel=None), NS(channel=self.channel))

        interaction = await self.run_trial(before, after, sleeper=leave_and_return)
        self.engine.record_trial.assert_not_called()
        self.assertIn('離開測試頻道', interaction.followup.send.call_args.args[0])
        self.assertNotIn((1, 10, 7), self.cog._invalid_trials)

    async def test_trial_with_dropped_audio_is_invalid_instead_of_miss(self):
        before = {'events': [], 'counters': {}}
        after = {'events': [], 'counters': {'queue_dropped_packets': 1}}
        interaction = await self.run_trial(before, after)
        self.engine.record_trial.assert_not_called()
        self.assertIn('不列入統計', interaction.followup.send.call_args.args[0])

    async def test_trial_baseline_precedes_prompt_delivery(self):
        await self.cog.start_session(self.member)
        before = {'events': [], 'counters': {}}
        self.engine.snapshot.return_value = {'channels': [before]}
        interaction = self.interaction()

        async def candidate_during_prompt(*args, **kwargs):
            self.engine.snapshot.assert_called_once_with(1, 10)
            self.engine.snapshot.return_value = {'channels': [{
                'events': [{'id': 'immediate-hit', 'user_id': 7, 'target': 'i401', 'phrase': '嘿四零一'}], 'counters': {}}]}
            self.cog._trial_packets[(1, 10, 7)] = 1

        interaction.followup.send.side_effect = candidate_during_prompt
        # Capture the background work so this assertion does not depend on a real ten-second timer.
        captured = []

        def capture(coroutine, **kwargs):
            captured.append(coroutine)

        with patch.object(self.cog.background, 'create', side_effect=capture):
            await self.command(interaction, 'trial', target='401')
        self.engine.remove_user.assert_called_once_with(1, 10, 7)
        self.assertEqual(len(captured), 1)
        interaction.followup.send.side_effect = None
        with patch('bot.cogs.voice_wake.asyncio.sleep', new=AsyncMock()):
            await captured[0]
        self.engine.record_trial.assert_called_once_with(1, 10, 7, 'i401', True)

    async def test_monitor_failure_stops_wake_without_stopping_caption_reader(self):
        captions = RecordingSink()
        await self.client.listen_ready(captions)
        await self.cog.start_session(self.member)
        self.client.ensure_speech_monitor = AsyncMock(side_effect=RuntimeError('synthetic receive failure'))
        with self.assertLogs('bot.cogs.voice_wake', level='ERROR'):
            with patch('bot.cogs.voice_wake.asyncio.sleep', new=AsyncMock(side_effect=asyncio.CancelledError)):
                with self.assertRaises(asyncio.CancelledError):
                    await self.cog._watch()
        self.assertFalse(self.cog.sessions)
        self.assertTrue(self.client.is_listening())
        self.assertFalse(captions.cleaned)
        self.engine.disable.assert_called_once_with(1, 10)

    async def test_monitor_does_not_interfere_with_caption_reader_transition(self):
        await self.cog.start_session(self.member)
        self.client.ensure_speech_monitor = AsyncMock()
        captions = NS(starting_receivers={1})
        self.bot.get_cog = lambda name: captions if name == 'SpeechCaptions' else None
        with patch('bot.cogs.voice_wake.asyncio.sleep', new=AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await self.cog._watch()
        self.client.ensure_speech_monitor.assert_not_awaited()
        self.assertTrue(self.cog.has_active_in_voice_channel(1, 10))

    async def test_restoring_reader_resets_decoder_and_invalidates_current_trial(self):
        await self.cog.start_session(self.member)
        key = (1, 10, 7)
        self.cog.trials.add(key)
        self.cog._trial_packets[key] = 1
        self.client._reader.active = False
        self.client.ensure_speech_monitor = AsyncMock()
        with patch('bot.cogs.voice_wake.asyncio.sleep', new=AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await self.cog._watch()
        self.engine.reset_channel.assert_called_once_with(1, 10)
        self.assertIn(key, self.cog._invalid_trials)
        self.client.ensure_speech_monitor.assert_awaited_once()
        snapshot = {'events': [], 'counters': {}}
        await self.run_trial(snapshot, snapshot)
        self.engine.record_trial.assert_not_called()

    async def test_shutdown_rejects_later_start_before_loading_or_connecting(self):
        await self.cog.shutdown()
        self.engine.start.reset_mock()
        with self.assertRaisesRegex(RuntimeError, '關閉'):
            await self.cog.start_session(self.member)
        self.engine.start.assert_not_awaited()
        self.connect.assert_not_awaited()
        self.engine.enable.assert_not_called()

    async def test_shutdown_during_voice_connect_cannot_leave_enabled_observer(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def delayed_connect(*args, **kwargs):
            started.set()
            await release.wait()
            return self.client

        self.connect.side_effect = delayed_connect
        starting = asyncio.create_task(self.cog.start_session(self.member))
        await started.wait()
        closing = asyncio.create_task(self.cog.shutdown())
        await asyncio.sleep(0)
        release.set()
        with self.assertRaisesRegex(RuntimeError, '關閉'):
            await starting
        await closing
        self.engine.enable.assert_not_called()
        self.assertFalse(self.cog.sessions)
        self.assertFalse(self.client._audio_observers)
        self.engine.close.assert_awaited_once()

    async def test_metadata_storage_error_does_not_prevent_observer_shutdown(self):
        self.cog._metadata = VoiceWake._metadata.__get__(self.cog, VoiceWake)
        with patch.object(self.cog._handler, 'handle', side_effect=OSError('synthetic disk failure')):
            with self.assertLogs('bot.cogs.voice_wake', level='ERROR'):
                await self.cog.start_session(self.member)
            await self.cog.shutdown()
        self.assertEqual(self.cog._log_error, 'OSError')
        self.engine.close.assert_awaited_once()
        self.assertFalse(self.cog.sessions)
        self.assertFalse(self.client._audio_observers)


if __name__ == '__main__':
    unittest.main()
