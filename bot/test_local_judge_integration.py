"""Local admission must preserve hard gates, fallback and reversible modes."""
import asyncio
import os
import sqlite3
import unittest
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import discord
import httpx

from bot.cogs.gemini_chat import GeminiChat
from bot.services.chat_types import EventRequest


class LocalJudgeIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.db = sqlite3.connect(':memory:')
        self.bot = NS(user=NS(id=99), get_guild=lambda guild_id: None)
        with patch.dict(os.environ, {'LOCAL_REPLY_JUDGE_MODE': 'off'}):
            self.cog = GeminiChat(self.bot, 'synthetic-test-key', self.db)
        await self.cog.client.aclose()
        self.original_judge = self.cog.local_judge
        self.cog.local_judge = NS(
            enabled=True, judge=AsyncMock(return_value={'decision': 'reply'}),
            evaluate=AsyncMock(return_value=NS(decision='reply', reason='followup')),
            record_control=Mock(), busy=False,
            status=Mock(return_value='本機接話判斷：旁觀；最新判斷：值得接話。'),
            close=AsyncMock(),
        )
        self.cog.local_judge_mode = 'shadow'
        self.now = 100.0
        self.cog.watch.monotonic = lambda: self.now
        self.cog.proactive_channels.add(10)
        self.permissions = NS(view_channel=True, read_message_history=True)
        self.channel = Mock(spec=discord.TextChannel)
        self.channel.id = 10
        self.channel.overwrites = {}
        self.channel.permissions_for = lambda viewer: self.permissions
        self.guild = NS(id=1, me=NS(id=99), voice_client=None)
        self.guild.get_channel_or_thread = lambda channel_id: self.channel if channel_id == 10 else None
        self.channel.guild = self.guild
        self.entries = [
            NS(content='最新的前文', author=NS(id=8, bot=False, display_name='乙')),
            NS(content='401上一句', author=NS(id=99, bot=True, display_name='I-401')),
            NS(content='其他bot上一句', author=NS(id=88, bot=True, display_name='別的bot')),
            NS(content='最早的前文', author=NS(id=7, bot=False, display_name='甲')),
        ]
        self.channel.history = Mock(side_effect=lambda **kwargs: self.history())
        self.cog.capture_local_event = Mock(return_value=None)
        self.cog.episode_progress = Mock(return_value=[])
        self.cog.current_chat_history = Mock(return_value=[])
        self.cog.explicit_chat_context = AsyncMock(return_value='')
        self.cog.event_request = AsyncMock(return_value=EventRequest(1, 10, 100, '', [], False))
        self.cog.prepare_auto_memory = Mock()
        self.cog.prepare_experiences = AsyncMock()
        self.cog.apply_event_request = Mock()
        self.cog.event_request_still_visible = Mock(return_value=True)
        self.cog.proactive_budget_available = Mock(return_value=True)
        self.cog.generate = AsyncMock(return_value='SKIP')

    async def asyncTearDown(self):
        await self.cog.watch.close()
        await self.original_judge.close()
        await self.cog.client.aclose()
        self.db.close()

    async def history(self):
        for entry in self.entries:
            yield entry

    def message(self, text='我又忘記存檔了，好想找地方哭', source_id=100):
        return NS(
            id=source_id, content=text, guild=self.guild, channel=self.channel,
            author=NS(id=7, display_name='甲', name='test_member', bot=False),
            webhook_id=None, reply=AsyncMock(), created_at=discord.utils.utcnow(),
        )

    async def drain(self):
        await asyncio.gather(*list(self.cog.watch.watch_tasks), return_exceptions=True)

    def activate(self, decision='reply', reason='followup'):
        self.cog.local_judge_mode = 'active'
        self.cog.local_judge.evaluate.return_value = NS(decision=decision, reason=reason)

    async def test_shadow_reply_cannot_override_lottery_rejection(self):
        message = self.message()
        with patch('bot.cogs.gemini_chat.random', return_value=.99):
            await self.cog.reply_proactively(message, message.content, before=message)
        await self.drain()
        self.cog.local_judge.judge.assert_awaited_once()
        self.assertEqual(self.cog.local_judge.judge.await_args.kwargs['legacy_outcome'], 'random_skip')
        self.cog.generate.assert_not_awaited()
        message.reply.assert_not_awaited()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM requests').fetchone()[0], 0)

    async def test_shadow_reply_cannot_override_short_text_rejection(self):
        message = self.message('好累喔')
        with patch('bot.cogs.gemini_chat.random') as lottery:
            await self.cog.reply_proactively(message, message.content, before=message)
        await self.drain()
        lottery.assert_not_called()
        self.assertEqual(self.cog.local_judge.judge.await_args.kwargs['legacy_outcome'], 'short_skip')
        self.cog.generate.assert_not_awaited()

    async def test_shadow_reply_cannot_override_budget_rejection(self):
        self.cog.proactive_budget_available.return_value = False
        message = self.message()
        with patch('bot.cogs.gemini_chat.random', return_value=0):
            await self.cog.reply_proactively(message, message.content, before=message)
        await self.drain()
        self.assertEqual(self.cog.local_judge.judge.await_args.kwargs['legacy_outcome'], 'rate_limited')
        self.cog.generate.assert_not_awaited()
        message.reply.assert_not_awaited()

    async def test_shadow_failure_does_not_change_single_original_generation(self):
        self.cog.observe_watch_batch = AsyncMock(side_effect=RuntimeError('synthetic local failure'))
        message = self.message()
        with patch('bot.cogs.gemini_chat.random', return_value=0):
            await self.cog.reply_proactively(message, message.content, before=message)
        with self.assertLogs('bot.services.chat_watch', level='WARNING'):
            await self.drain()
            await asyncio.sleep(0)
        self.cog.generate.assert_awaited_once()
        self.assertFalse(self.cog.pending or self.cog.server_pending)
        message.reply.assert_not_awaited()

    async def test_context_is_same_channel_chronological_and_anchored_before_batch(self):
        anchor, message = self.message(source_id=90), self.message(source_id=100)
        await self.cog.observe_watch_batch(message, message.content, before=anchor, legacy_outcome='random_skip')
        self.channel.history.assert_called_once_with(limit=100, before=anchor)
        args = self.cog.local_judge.judge.await_args.kwargs
        self.assertEqual((args['guild_id'], args['channel_id'], args['source_id']), (1, 10, 100))
        self.assertTrue(args['recent_lines'][0].endswith('最早的前文'))
        self.assertTrue(args['recent_lines'][-1].endswith('最新的前文'))
        self.assertIn('其他bot', args['recent_lines'][1])
        self.assertIn('I-401', args['recent_lines'][2])
        self.cog.explicit_chat_context.assert_not_awaited()
        self.cog.generate.assert_not_awaited()

    async def test_missing_view_or_history_permissions_prevents_local_read(self):
        message = self.message()
        for field in ('view_channel', 'read_message_history'):
            setattr(self.permissions, field, False)
            await self.cog.observe_watch_batch(message, message.content, before=message, legacy_outcome='random_skip')
            setattr(self.permissions, field, True)
        self.channel.history.assert_not_called()
        self.cog.local_judge.judge.assert_not_awaited()

    async def test_permission_revocation_during_history_read_prevents_inference(self):
        async def revoked_history(**kwargs):
            yield self.entries[0]
            self.permissions.view_channel = False
        self.channel.history = revoked_history
        message = self.message()
        await self.cog.observe_watch_batch(message, message.content, before=message, legacy_outcome='random_skip')
        self.cog.local_judge.judge.assert_not_awaited()

    async def test_history_http_failure_is_visible_without_inference_or_gemini(self):
        failure = discord.HTTPException(NS(status=503, reason='Synthetic failure'), 'Unavailable')
        self.channel.history = Mock(side_effect=failure)
        message = self.message()
        with patch('bot.cogs.gemini_chat.random', return_value=.99):
            await self.cog.reply_proactively(message, message.content, before=message)
        await self.drain()
        status = self.cog.watch.observation_status(10)
        self.assertIn('近期訊息讀取失敗或逾時', status)
        self.cog.local_judge.judge.assert_not_awaited()
        self.cog.generate.assert_not_awaited()
        message.reply.assert_not_awaited()

    async def test_missing_history_permission_has_diagnostic_status(self):
        self.permissions.read_message_history = False
        message = self.message()
        await self.cog.observe_watch_batch(message, message.content, before=message, legacy_outcome='random_skip')
        status = self.cog.watch.observation_status(10)
        self.assertIn('本次旁觀未執行', status)
        self.assertIn('讀取歷史權限不符', status)
        self.channel.history.assert_not_called()
        self.cog.local_judge.judge.assert_not_awaited()
        self.cog.generate.assert_not_awaited()

    async def test_sampler_has_no_queue_and_respects_ten_second_gap(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def blocked(*args, **kwargs):
            entered.set()
            await release.wait()
        self.cog.observe_watch_batch = AsyncMock(side_effect=blocked)
        message = self.message()
        watch = self.cog.watch
        watch.observe_batch(message, message.content, before=message, legacy_outcome='short_skip')
        await entered.wait()
        self.now += 30
        watch.observe_batch(message, message.content, before=message, legacy_outcome='short_skip')
        self.assertEqual(len(watch.watch_tasks), 1)
        release.set()
        await self.drain()
        self.assertEqual(self.cog.observe_watch_batch.await_count, 1)
        # The minimum interval is measured from the last started sample.
        watch.observe_batch(message, message.content, before=message, legacy_outcome='short_skip')
        await self.drain()
        self.assertEqual(self.cog.observe_watch_batch.await_count, 2)
        self.now += 9
        watch.observe_batch(message, message.content, before=message, legacy_outcome='short_skip')
        self.assertEqual(self.cog.observe_watch_batch.await_count, 2)
        self.assertEqual(watch.observation_skips[10], 2)

    async def test_stopping_channel_cancels_active_shadow_without_changing_quota(self):
        entered = asyncio.Event()
        async def blocked(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()
        self.cog.observe_watch_batch = AsyncMock(side_effect=blocked)
        message = self.message()
        self.cog.watch.observe_batch(message, message.content, before=message, legacy_outcome='random_skip')
        await entered.wait()
        task = self.cog.watch.observation_task
        self.cog.set_channel_watch(10, False)
        await self.drain()
        self.assertTrue(task.cancelled())
        self.assertNotIn(10, self.cog.proactive_channels)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM requests').fetchone()[0], 0)

    async def test_status_is_ephemeral_and_includes_local_shadow_result(self):
        interaction = NS(channel=self.channel, response=NS(send_message=AsyncMock()))
        await GeminiChat.chatwatch(self.cog, interaction, action='status')
        args = interaction.response.send_message.await_args
        self.assertTrue(args.kwargs['ephemeral'])
        self.assertIn('旁觀', args.args[0])
        self.assertIn('值得接話', args.args[0])
        self.cog.local_judge.status.assert_called_once_with(10)

    async def test_active_reply_replaces_lottery_without_second_shadow_judgment(self):
        self.activate()
        message = self.message()
        with patch('bot.cogs.gemini_chat.random', return_value=.99):
            await self.cog.reply_proactively(message, message.content, before=message)
        await self.drain()
        self.cog.local_judge.evaluate.assert_awaited_once()
        self.cog.local_judge.judge.assert_not_awaited()
        self.cog.generate.assert_awaited_once()
        self.assertFalse(self.cog.pending or self.cog.server_pending)

    async def test_active_followup_can_admit_short_text_once(self):
        self.activate()
        message = self.message('你試試')
        with patch('bot.cogs.gemini_chat.random', return_value=.99):
            await self.cog.reply_proactively(message, message.content, before=message)
        await self.drain()
        self.cog.local_judge.evaluate.assert_awaited_once()
        self.cog.generate.assert_awaited_once()

    async def test_active_skip_does_not_call_gemini_even_if_lottery_would_pass(self):
        self.activate('skip', 'other_person')
        message = self.message('Mio你在哪裡呀')
        with patch('bot.cogs.gemini_chat.random', return_value=0):
            await self.cog.reply_proactively(message, message.content, before=message)
        await self.drain()
        self.cog.local_judge.evaluate.assert_awaited_once()
        self.cog.generate.assert_not_awaited()
        message.reply.assert_not_awaited()

    async def test_active_hard_budget_rejection_prevents_both_models(self):
        self.activate()
        self.cog.proactive_budget_available.return_value = False
        message = self.message()
        with patch('bot.cogs.gemini_chat.random', return_value=0):
            await self.cog.reply_proactively(message, message.content, before=message)
        await self.drain()
        self.cog.local_judge.evaluate.assert_not_awaited()
        self.cog.local_judge.judge.assert_not_awaited()
        self.cog.generate.assert_not_awaited()

    async def test_unavailable_active_model_stays_quiet_even_when_the_lottery_passes(self):
        self.activate()
        self.cog.local_judge.evaluate.return_value = None
        message = self.message()
        with patch('bot.cogs.gemini_chat.random', return_value=0):
            await self.cog.reply_proactively(message, message.content, before=message)
        await self.drain()
        self.cog.local_judge.evaluate.assert_awaited_once()
        self.cog.generate.assert_not_awaited()
        message.reply.assert_not_awaited()

    async def test_unavailable_active_model_keeps_original_lottery_rejection(self):
        self.activate()
        self.cog.local_judge.evaluate.return_value = None
        message = self.message()
        with patch('bot.cogs.gemini_chat.random', return_value=.99):
            await self.cog.reply_proactively(message, message.content, before=message)
        await self.drain()
        self.cog.generate.assert_not_awaited()
        self.cog.local_judge.judge.assert_not_awaited()

    async def test_active_history_failure_stays_quiet(self):
        self.activate()
        failure = discord.HTTPException(NS(status=503, reason='Synthetic failure'), 'Unavailable')
        self.channel.history = Mock(side_effect=failure)
        message = self.message()
        with patch('bot.cogs.gemini_chat.random', return_value=0):
            await self.cog.reply_proactively(message, message.content, before=message)
        self.cog.local_judge.evaluate.assert_not_awaited()
        self.cog.generate.assert_not_awaited()
        self.assertIn('保持安靜', self.cog.watch.observation_status(10))

    async def test_active_defer_stays_quiet_even_when_the_lottery_passes(self):
        self.activate()
        self.cog.local_judge.evaluate.return_value = NS(decision='defer', reason='new_topic')
        message = self.message()
        with patch('bot.cogs.gemini_chat.random', return_value=0):
            await self.cog.reply_proactively(message, message.content, before=message)
        self.cog.local_judge.evaluate.assert_awaited_once()
        self.cog.generate.assert_not_awaited()
        message.reply.assert_not_awaited()

    async def test_active_budget_is_rechecked_after_inference(self):
        self.activate()
        self.cog.proactive_budget_available.side_effect = [True, False]
        message = self.message()
        with patch('bot.cogs.gemini_chat.random', return_value=0):
            await self.cog.reply_proactively(message, message.content, before=message)
        self.cog.local_judge.evaluate.assert_awaited_once()
        self.cog.generate.assert_not_awaited()

    async def test_stopping_watch_during_inference_cannot_emit_late_reply(self):
        self.activate()
        entered, release = asyncio.Event(), asyncio.Event()
        async def blocked(**kwargs):
            entered.set()
            await release.wait()
            return NS(decision='reply', reason='followup')
        self.cog.local_judge.evaluate.side_effect = blocked
        message = self.message()
        task = asyncio.create_task(self.cog.reply_proactively(message, message.content, before=message))
        await asyncio.wait_for(entered.wait(), 1)
        self.cog.set_channel_watch(10, False)
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        self.cog.generate.assert_not_awaited()
        self.assertFalse(self.cog.pending or self.cog.server_pending)

    async def test_rollback_during_inference_invalidates_old_local_decision(self):
        self.activate()
        entered, release = asyncio.Event(), asyncio.Event()
        async def blocked(**kwargs):
            entered.set()
            await release.wait()
            return NS(decision='reply', reason='followup')
        self.cog.local_judge.evaluate.side_effect = blocked
        message = self.message()
        task = asyncio.create_task(self.cog.reply_proactively(message, message.content, before=message))
        await asyncio.wait_for(entered.wait(), 1)
        self.cog.watch.set_judge_mode(10, 'off')
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        self.cog.generate.assert_not_awaited()

    async def test_active_off_active_cycle_invalidates_earlier_judgment(self):
        self.activate()
        entered, release = asyncio.Event(), asyncio.Event()
        async def blocked(**kwargs):
            entered.set()
            await release.wait()
            return NS(decision='reply', reason='followup')
        self.cog.local_judge.evaluate.side_effect = blocked
        message = self.message()
        task = asyncio.create_task(self.cog.reply_proactively(message, message.content, before=message))
        await asyncio.wait_for(entered.wait(), 1)
        self.cog.watch.set_judge_mode(10, 'off')
        self.cog.watch.set_judge_mode(10, 'active')
        release.set()
        await task
        self.cog.generate.assert_not_awaited()

    async def test_watch_stop_start_cycle_invalidates_earlier_judgment(self):
        self.activate()
        entered, release = asyncio.Event(), asyncio.Event()
        async def blocked(**kwargs):
            entered.set()
            await release.wait()
            return NS(decision='reply', reason='followup')
        self.cog.local_judge.evaluate.side_effect = blocked
        message = self.message()
        task = asyncio.create_task(self.cog.reply_proactively(message, message.content, before=message))
        await asyncio.wait_for(entered.wait(), 1)
        self.cog.set_channel_watch(10, False)
        self.cog.set_channel_watch(10, True)
        release.set()
        await task
        self.cog.generate.assert_not_awaited()

    async def test_newer_human_message_during_inference_prevents_stale_reply(self):
        self.activate()
        message = self.message()
        async def newer_message(**kwargs):
            self.cog.latest_human_by_channel[10] = message.id + 1
            return NS(decision='reply', reason='followup')
        self.cog.local_judge.evaluate.side_effect = newer_message
        await self.cog.reply_proactively(message, message.content, before=message)
        self.cog.generate.assert_not_awaited()

    async def test_busy_active_sampler_stays_quiet_without_building_inference_queue(self):
        self.activate()
        entered, release = asyncio.Event(), asyncio.Event()
        async def blocked(**kwargs):
            entered.set()
            await release.wait()
            return NS(decision='reply', reason='followup')
        self.cog.local_judge.evaluate.side_effect = blocked
        first = self.message(source_id=100)
        task = asyncio.create_task(self.cog.reply_proactively(first, first.content, before=first))
        await asyncio.wait_for(entered.wait(), 1)
        with patch('bot.cogs.gemini_chat.random', return_value=0):
            for source in range(101, 106):
                newer = self.message(source_id=source)
                self.cog.latest_human_by_channel[10] = source
                await self.cog.reply_proactively(newer, newer.content, before=newer)
        self.cog.local_judge.evaluate.assert_awaited_once()
        self.assertEqual(self.cog.watch.observation_skips[10], 5)
        self.assertFalse(self.cog.watch.watch_tasks)
        self.cog.generate.assert_not_awaited()
        release.set()
        await task
        self.assertFalse(self.cog.watch.active_judging)
        self.cog.generate.assert_not_awaited()

    async def test_duplicate_source_during_local_inference_cannot_generate_twice(self):
        self.activate()
        entered, release = asyncio.Event(), asyncio.Event()
        async def blocked(**kwargs):
            entered.set()
            await release.wait()
            return NS(decision='reply', reason='followup')
        self.cog.local_judge.evaluate.side_effect = blocked
        message = self.message()
        task = asyncio.create_task(self.cog.reply_proactively(message, message.content, before=message))
        await asyncio.wait_for(entered.wait(), 1)
        with patch('bot.cogs.gemini_chat.random', return_value=0):
            await self.cog.reply_proactively(message, message.content, before=message)
        release.set()
        await task
        self.cog.generate.assert_awaited_once()
        self.cog.local_judge.evaluate.assert_awaited_once()

    async def test_mio_other_person_guard_survives_sampler_and_service_busy(self):
        from bot.services.local_reply_judge import LocalReplyJudge
        self.activate()
        calls = []
        async def forbidden_network(request):
            calls.append(request)
            raise AssertionError('Known other-person call must not require inference')
        service = LocalReplyJudge(self.db, enabled=True,
                                  client=httpx.AsyncClient(transport=httpx.MockTransport(forbidden_network)))
        self.cog.local_judge = service
        service._busy = True
        self.cog.watch.active_judging = True
        self.cog.watch.observation_started = self.now
        message = self.message('Mio?')
        try:
            with patch('bot.cogs.gemini_chat.random', return_value=0):
                await self.cog.reply_proactively(message, message.content, before=message)
            self.assertEqual(calls, [])
            self.channel.history.assert_not_called()
            self.cog.generate.assert_not_awaited()
            row = self.db.execute('SELECT decision,reason,control_outcome FROM chat_local_reply_judgments '
                                  'WHERE source_id=?', (message.id,)).fetchone()
            self.assertEqual(row, ('skip', 'other_person', 'local_skip'))
        finally:
            service._busy = False
            await service.close()

    async def test_active_read_permission_revocation_while_inference_blocks_reply(self):
        self.activate()
        async def revoked(**kwargs):
            self.permissions.view_channel = False
            return NS(decision='reply', reason='followup')
        self.cog.local_judge.evaluate.side_effect = revoked
        message = self.message()
        with patch('bot.cogs.gemini_chat.random', return_value=0):
            await self.cog.reply_proactively(message, message.content, before=message)
        self.cog.generate.assert_not_awaited()

    async def test_active_voice_audience_loss_while_inference_blocks_reply(self):
        self.activate()
        voice = Mock(spec=discord.VoiceChannel)
        voice.id, voice.guild, voice.overwrites = 10, self.guild, {}
        voice.permissions_for = lambda viewer: self.permissions
        voice.history = self.channel.history
        voice.members = [NS(bot=False)]
        self.channel = voice
        async def emptied(**kwargs):
            voice.members = []
            return NS(decision='reply', reason='followup')
        self.cog.local_judge.evaluate.side_effect = emptied
        message = self.message()
        with patch('bot.cogs.gemini_chat.random', return_value=0):
            await self.cog.reply_proactively(message, message.content, before=message)
        self.cog.local_judge.evaluate.assert_awaited_once()
        self.cog.generate.assert_not_awaited()

    async def test_active_very_old_source_cannot_trigger_a_late_reply(self):
        self.activate()
        message = self.message()
        message.created_at = discord.utils.utcnow() - timedelta(minutes=10)
        with patch('bot.cogs.gemini_chat.random', return_value=0):
            await self.cog.reply_proactively(message, message.content, before=message)
        self.cog.generate.assert_not_awaited()

    async def test_rollback_during_gemini_generation_prevents_posted_reply(self):
        self.activate()
        async def rolled_back(*args, **kwargs):
            self.cog.watch.set_judge_mode(10, 'off')
            return '可以先到語音設定看看。'
        self.cog.generate.side_effect = rolled_back
        message = self.message()
        with patch('bot.cogs.gemini_chat.random', return_value=0):
            await self.cog.reply_proactively(message, message.content, before=message)
        self.cog.generate.assert_awaited_once()
        message.reply.assert_not_awaited()

    async def test_per_channel_rollback_is_persisted_without_changing_other_channels(self):
        from bot.services.chat_watch import ChatWatchScheduler
        self.activate()
        self.cog.watch.set_judge_mode(10, 'shadow')
        restarted = ChatWatchScheduler(self.cog, self.cog.history)
        try:
            self.assertEqual(restarted.judge_mode(10), 'shadow')
            self.assertEqual(restarted.judge_mode(20), 'active')
            self.cog.watch.set_judge_mode(10, 'off')
            again = ChatWatchScheduler(self.cog, self.cog.history)
            try:
                self.assertEqual(again.judge_mode(10), 'off')
            finally:
                await again.close()
        finally:
            await restarted.close()

    async def test_judge_command_keeps_existing_actions_and_optional_mode(self):
        parameters = {parameter.name: parameter for parameter in GeminiChat.ai_command.parameters}
        choices = {choice.value for choice in parameters['action'].choices}
        self.assertEqual({choice for choice in choices if choice.startswith('watch')},
                         {'watch', 'watch_start', 'watch_stop', 'watch_judge_off',
                          'watch_judge_shadow', 'watch_judge_active'})
        self.assertTrue(parameters['action'].required)

    async def test_judge_command_rolls_back_this_channel_ephemerally(self):
        self.activate()
        interaction = NS(channel=self.channel, permissions=discord.Permissions(manage_channels=True), response=NS(send_message=AsyncMock()))
        await GeminiChat.chatwatch(self.cog, interaction, action='judge', judge_mode='shadow')
        self.assertEqual(self.cog.watch.judge_mode(10), 'shadow')
        self.assertEqual(self.cog.watch.judge_mode(20), 'active')
        self.assertIn(10, self.cog.proactive_channels)
        self.assertTrue(interaction.response.send_message.await_args.kwargs['ephemeral'])
        self.cog.generate.assert_not_awaited()

    async def test_judge_command_permission_check_still_requires_channel_management(self):
        interaction = NS(permissions=discord.Permissions.none(), guild_id=1,
                         channel=self.channel, response=NS(send_message=AsyncMock()))
        await GeminiChat.chatwatch(self.cog, interaction, action='judge', judge_mode='off')
        self.assertIn("管理頻道", interaction.response.send_message.await_args.args[0])


if __name__ == '__main__':
    unittest.main()
