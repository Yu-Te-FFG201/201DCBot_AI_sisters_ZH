"""Voice questions use fixed-role chat, deferred commits and real speech cleanup."""
import asyncio
from pathlib import Path
import tempfile
from threading import Event
from types import MethodType, SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from bot.application.speech import SpeechApplication
from bot.cogs.tts import TextToSpeech
from bot.runtime.tasks import BackgroundTasks
from bot.services.chat_config import CHAT_BUBBLE_SEPARATOR
from bot.services.chat_generation import ChatGeneration
from bot.services.chat_identity import I401, U2501
from bot.services.chat_types import EventRequest
from bot.services.participation_window import message_text
from bot.services.round_runtime import round_work
from bot.services.wake_chat import WakeChat


def chat_fixture(identity, tts):
    async def prepare(request, member, channel, sources, *, source_kind='message'):
        request.experience_sources[request.source_id] = {'kind': source_kind, 'text': request.source_text}

    chat = NS(
        identity=identity,
        bot=NS(get_cog=lambda name: tts if name == 'TextToSpeech' else None),
        speech=NS(background=NS(closing=False), events={}, muted=Mock(return_value=False)),
        pending=set(), server_pending=set(), latest_human_by_channel={},
        cancel_watch_batch=Mock(), current_chat_history=Mock(return_value=[]),
        explicit_chat_context=AsyncMock(return_value='熟悉的對話背景'),
        event_request=AsyncMock(side_effect=lambda g,c,s,t,**kw:EventRequest(g,c,s,t,[],kw['can_learn'])),
        prepare_auto_memory=Mock(), prepare_experiences=AsyncMock(side_effect=prepare),
        generate=AsyncMock(return_value='我在，想聊什麼？'),
        event_request_still_visible=Mock(return_value=True),
        request_source_channels=Mock(return_value=[10]), apply_event_request=Mock(),
        episode_progress=Mock(), events=NS(register_source_message=Mock()),
        experiences=NS(register_source_message=Mock()),
        recall=NS(sync_experiences=Mock()), remember_reply=Mock(), amend_delivered_history=Mock(),
        familiarity=NS(record=Mock()), participation=NS(observe=Mock()),
    )
    chat.generation = ChatGeneration(chat, jitter=lambda *args: 0)
    chat.send_chat_tail = AsyncMock(wraps=chat.generation.send_chat_tail)
    return chat


class WakeChatTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.valid = True
        self.guild = NS(id=1)
        self.channel = NS(id=10, guild=self.guild, send=AsyncMock())
        self.member = NS(id=7, name='tester', display_name='測試人', guild=self.guild,
                         voice=NS(channel=self.channel))
        self.second = NS(id=201, delete=AsyncMock(), channel=self.channel)
        self.message = NS(id=200, delete=AsyncMock(), channel=self.channel,
                          reply=AsyncMock(return_value=self.second))
        self.channel.send.return_value = self.message
        self.tts = NS(speak_from_chat=AsyncMock())
        async def immediate(*args, **kwargs):
            kwargs['on_finished']()
            return True
        self.tts.speak_from_chat.side_effect = immediate
        self.chat = chat_fixture(I401, self.tts)
        self.service = WakeChat(self.chat)

    async def reply(self, text='今天好嗎？'):
        return await self.service.reply(self.member, self.channel, text,
                                        still_valid=lambda:self.valid, request_id=100)

    async def test_real_generation_keeps_original_speaker_history_and_commits_after_send(self):
        previous = [{'role':'user','parts':[{'text':'前一句'}]}]
        self.chat.current_chat_history.return_value = previous
        async def sent(*args, **kwargs):
            self.chat.apply_event_request.assert_not_called()
            return self.message
        self.channel.send.side_effect = sent
        result = await self.reply()
        self.assertEqual(result.outcome, 'completed')
        self.assertTrue(result.delivered)
        self.assertTrue(result.tts_queued)
        self.assertFalse(result.spoken)
        self.assertEqual(result.speech_status, 'finished')
        model_messages = self.chat.generate.call_args.args[0]
        self.assertEqual(model_messages[0], previous[0])
        self.assertIn('@tester', model_messages[1]['parts'][0]['text'])
        self.assertEqual(model_messages[1]['source_message_id'], 100)
        self.assertEqual(model_messages[1]['source_kind'], 'command')
        self.chat.prepare_experiences.assert_awaited_once()
        self.assertEqual(self.chat.prepare_experiences.call_args.kwargs['source_kind'], 'command')
        request = self.chat.generate.call_args.kwargs['event_request']
        self.assertFalse(request.sibling_consultation_enabled)
        self.assertEqual(request.persona_user_id, 7)
        self.chat.apply_event_request.assert_called_once_with(request)
        self.chat.remember_reply.assert_called_once()
        self.assertEqual(self.chat.remember_reply.call_args.args[:3], (200,10,7))
        self.chat.events.register_source_message.assert_called_once_with(1, 100, 200)
        self.chat.experiences.register_source_message.assert_called_once_with(1, 100, 200)
        self.assertEqual(self.chat.pending, set())
        self.assertEqual(self.chat.server_pending, set())
        self.chat.participation.observe.assert_not_called()

    async def test_reply_waits_for_actual_audio_cleanup(self):
        entered = asyncio.Event()
        callbacks = []
        async def queued(*args, **kwargs):
            callbacks.append(kwargs['on_finished'])
            entered.set()
            return True
        self.tts.speak_from_chat.side_effect = queued
        task = asyncio.create_task(self.reply())
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        self.assertIn((1,7), self.chat.server_pending)
        callbacks[0]()
        result = await asyncio.wait_for(task, 2)
        self.assertTrue(result.tts_queued)
        self.assertEqual(result.speech_status, 'finished')

    async def test_stale_generation_does_not_send_or_apply_learning(self):
        async def answer(*args, **kwargs):
            self.valid = False
            return '這句已過時'
        self.chat.generate.side_effect = answer
        result = await self.reply()
        self.assertEqual(result.outcome, 'cancelled')
        self.channel.send.assert_not_awaited()
        self.chat.apply_event_request.assert_not_called()
        self.chat.episode_progress.assert_not_called()
        self.chat.remember_reply.assert_not_called()

    async def test_cancelling_model_wait_never_applies_finally_learning(self):
        entered = asyncio.Event()
        async def answer(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()
        self.chat.generate.side_effect = answer
        task = asyncio.create_task(self.reply())
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.chat.apply_event_request.assert_not_called()
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.chat.pending, set())

    async def test_stale_send_is_deleted_without_commit_or_speech(self):
        async def sent(*args, **kwargs):
            self.valid = False
            return self.message
        self.channel.send.side_effect = sent
        result = await self.reply()
        self.assertEqual(result.outcome, 'cancelled')
        self.message.delete.assert_awaited_once()
        self.chat.apply_event_request.assert_not_called()
        self.chat.remember_reply.assert_not_called()
        self.tts.speak_from_chat.assert_not_awaited()

    async def test_busy_empty_and_long_questions_do_not_generate(self):
        self.chat.server_pending.add((1,7))
        self.assertEqual((await self.reply()).outcome, 'busy')
        self.chat.server_pending.clear()
        self.assertEqual((await self.reply(' ')).outcome, 'empty')
        self.assertEqual((await self.reply('問'*1001)).outcome, 'too_long')
        self.chat.generate.assert_not_awaited()
        self.chat.apply_event_request.assert_not_called()

    async def test_model_error_notice_has_no_learning_or_tts(self):
        self.chat.generate.return_value = ''
        result = await self.reply()
        self.assertEqual(result.outcome, 'error')
        self.assertTrue(result.delivered)
        self.chat.apply_event_request.assert_not_called()
        self.chat.remember_reply.assert_not_called()
        self.tts.speak_from_chat.assert_not_awaited()

    async def test_mute_retains_text_and_skips_speech(self):
        self.chat.speech.muted.return_value = True
        result = await self.reply()
        self.assertEqual(result.outcome, 'completed')
        self.assertEqual(result.speech_status, 'muted')
        self.assertFalse(result.tts_queued)
        self.tts.speak_from_chat.assert_not_awaited()

    async def test_left_speaker_cancels_queued_audio_and_releases_slot(self):
        entered = asyncio.Event()
        tokens = []
        async def queued(*args, **kwargs):
            tokens.append(args[4])
            entered.set()
            return True
        self.tts.speak_from_chat.side_effect = queued
        task = asyncio.create_task(self.reply())
        await asyncio.wait_for(entered.wait(), 2)
        self.member.voice = None
        result = await asyncio.wait_for(task, 2)
        self.assertEqual(result.speech_status, 'cancelled')
        self.assertTrue(tokens[0].is_set())
        self.assertEqual(self.chat.speech.events, {})
        self.assertEqual(self.chat.server_pending, set())

    async def test_speech_timeout_cancels_queued_event(self):
        tokens = []
        async def queued(*args, **kwargs):
            tokens.append(args[4])
            return True
        self.tts.speak_from_chat.side_effect = queued
        self.service.speech_timeout_seconds = .02
        result = await self.reply()
        self.assertEqual(result.speech_status, 'timeout')
        self.assertTrue(tokens[0].is_set())

    async def test_generation_timeout_notifies_without_commit(self):
        async def wait(*args, **kwargs):
            await asyncio.Event().wait()
        self.chat.generate.side_effect = wait
        self.service.generation_timeout_seconds = .02
        result = await self.reply()
        self.assertEqual(result.outcome, 'timeout')
        self.chat.apply_event_request.assert_not_called()
        self.chat.remember_reply.assert_not_called()

    async def test_standard_answer_preserves_markdown_without_ping_or_question_echo(self):
        self.chat.generate.return_value = '**I-401**\n@everyone <@123> 測試'
        await self.reply()
        kwargs = self.channel.send.call_args.kwargs
        content = self.channel.send.call_args.args[0]
        self.assertEqual(content, self.chat.generate.return_value)
        self.assertNotIn('embed', kwargs)
        self.assertNotIn('reference', kwargs)
        self.assertEqual(kwargs['allowed_mentions'].to_dict(), discord.AllowedMentions.none().to_dict())
        self.assertEqual(message_text(NS(content=content, embeds=[])), content)
        self.assertEqual(self.tts.speak_from_chat.call_args.args[3], content)

    async def test_markdown_heavy_question_and_answer_fit_discord_without_losing_answer(self):
        self.chat.generate.return_value = '*'*1900
        result = await self.reply('*'*1000)
        self.assertEqual(result.outcome, 'completed')
        content = self.channel.send.call_args.args[0]
        self.assertLessEqual(len(content), 2000)
        self.assertEqual(content, '*'*1900)
        self.assertNotIn('embed', self.channel.send.call_args.kwargs)
        stored = self.chat.remember_reply.call_args.args[3]
        self.assertEqual(stored[-1]['parts'][0]['text'], '*'*1900)

    async def test_send_failure_does_not_commit_or_start_audio(self):
        self.channel.send.side_effect = OSError('offline')
        with self.assertRaises(OSError):
            await self.reply()
        self.chat.apply_event_request.assert_not_called()
        self.chat.remember_reply.assert_not_called()
        self.tts.speak_from_chat.assert_not_awaited()
        self.assertEqual(self.chat.server_pending, set())

    async def test_source_invalidated_during_send_deletes_reply_without_learning(self):
        async def sent(*args, **kwargs):
            self.chat.event_request_still_visible.return_value = False
            return self.message
        self.channel.send.side_effect = sent
        result = await self.reply()
        self.assertEqual(result.outcome, 'cancelled')
        self.message.delete.assert_awaited_once()
        self.chat.apply_event_request.assert_not_called()

    async def test_cancelling_audio_wait_retains_cancelled_token_for_queue(self):
        entered, tokens = asyncio.Event(), []
        async def queued(*args, **kwargs):
            tokens.append(args[4])
            entered.set()
            return True
        self.tts.speak_from_chat.side_effect = queued
        task = asyncio.create_task(self.reply())
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(tokens[0].is_set())
        self.assertEqual(self.chat.server_pending, set())

    async def test_unqueued_speech_does_not_claim_it_was_queued(self):
        self.tts.speak_from_chat.side_effect = None
        self.tts.speak_from_chat.return_value = False
        result = await self.reply()
        self.assertEqual(result.speech_status, 'skipped')
        self.assertFalse(result.tts_queued)

    async def test_ordinary_answer_default_still_applies_learning(self):
        request = EventRequest(1,10,100,'你好',[],True)
        await self.chat.generation.answer({'role':'user','parts':[{'text':'你好'}]}, [], event_request=request)
        self.chat.apply_event_request.assert_called_once_with(request)
        self.chat.episode_progress.assert_called_once()

    async def test_target_must_match_the_chat_identity(self):
        self.assertEqual(self.service.target, 'i401')
        self.assertEqual(WakeChat(self.chat, target='i401').target, 'i401')
        secondary = chat_fixture(U2501, self.tts)
        self.assertEqual(WakeChat(secondary).target, 'u2501')
        self.assertEqual(WakeChat(secondary, target='u2501').target, 'u2501')
        for chat, target in ((self.chat, 'u2501'), (secondary, 'i401'),
                             (secondary, 'other'), (secondary, [])):
            with self.subTest(target=target):
                with self.assertRaises(ValueError):
                    WakeChat(chat, target=target)

    async def test_2501_uses_its_context_history_controls_and_tts_when_question_mentions_401(self):
        secondary = chat_fixture(U2501, self.tts)
        previous = [{'role': 'user', 'parts': [{'text': '只在 2501 對話裡的上一句'}]}]
        secondary.current_chat_history.return_value = previous
        service = WakeChat(secondary, target='u2501')
        with patch('bot.services.wake_chat.round_work', wraps=round_work) as work:
            result = await service.reply(self.member, self.channel, '妳妹妹401剛剛說了什麼？',
                                         still_valid=lambda: self.valid, request_id=100)
        self.assertEqual(result.outcome, 'completed')
        work.assert_called_once_with('u2501', 100, 10, self.member)
        secondary.current_chat_history.assert_called_once_with(self.member, self.channel)
        messages = secondary.generate.call_args.args[0]
        self.assertEqual(messages[0], previous[0])
        self.assertIn('401', ''.join(part.get('text', '') for part in messages[1]['parts']))
        self.assertIn('收件角色已固定為 U-2501', secondary.generate.call_args.kwargs['context'])
        self.assertNotIn('收件角色已固定為 I-401', secondary.generate.call_args.kwargs['context'])
        request = secondary.generate.call_args.kwargs['event_request']
        self.assertFalse(request.sibling_consultation_enabled)
        self.assertEqual(request.persona_user_id, self.member.id)
        sent = self.channel.send.call_args.kwargs
        self.assertNotIn('embed', sent)
        self.assertEqual(self.channel.send.call_args.args[0], secondary.generate.return_value)
        self.assertIsNone(sent['view'])
        self.assertIs(self.tts.speak_from_chat.call_args.args[0], self.member)
        secondary.remember_reply.assert_called_once()
        secondary.apply_event_request.assert_called_once()
        self.chat.generate.assert_not_awaited()
        self.chat.remember_reply.assert_not_called()
        self.chat.apply_event_request.assert_not_called()

    async def test_role_specific_busy_and_mute_state_do_not_block_the_other_role(self):
        other_tts = NS(speak_from_chat=AsyncMock(side_effect=self.tts.speak_from_chat.side_effect))
        secondary = chat_fixture(U2501, other_tts)
        secondary.speech.muted.return_value = True
        self.chat.server_pending.add((1, 7))
        result = await WakeChat(secondary).reply(
            self.member, self.channel, '你好', still_valid=lambda: self.valid, request_id=100)
        self.assertEqual(result.outcome, 'completed')
        self.assertEqual(result.speech_status, 'muted')
        other_tts.speak_from_chat.assert_not_awaited()
        self.assertEqual(self.chat.server_pending, {(1, 7)})
        self.chat.generate.assert_not_awaited()
        secondary.remember_reply.assert_called_once()
        self.chat.server_pending.clear()
        result = await self.reply()
        self.assertEqual(result.speech_status, 'finished')
        self.tts.speak_from_chat.assert_awaited_once()

    async def test_2501_notices_and_model_text_use_standard_content(self):
        secondary = chat_fixture(U2501, self.tts)
        service = WakeChat(secondary)
        secondary.server_pending.add((1, 7))
        result = await service.reply(self.member, self.channel, '你好',
                                     still_valid=lambda: self.valid, request_id=100)
        self.assertEqual(result.outcome, 'busy')
        self.assertEqual(self.channel.send.call_args.args[0], '上一句還在回覆中，請稍後重新喚醒。')
        self.assertNotIn('embed', self.channel.send.call_args.kwargs)
        secondary.server_pending.clear()
        secondary.generate.return_value = '**U-2501**\n我是姊姊，401 是妹妹。'
        result = await service.reply(self.member, self.channel, '介紹自己',
                                     still_valid=lambda: self.valid, request_id=101)
        self.assertEqual(result.outcome, 'completed')
        content = self.channel.send.call_args.args[0]
        self.assertEqual(content, secondary.generate.return_value)
        self.assertEqual(message_text(NS(content=content, embeds=[])), content)
        self.assertIsNone(self.channel.send.call_args.kwargs['view'])

    async def test_role_change_during_generation_cancels_instead_of_delivering_as_the_other_role(self):
        async def changed(*args, **kwargs):
            self.chat.identity = U2501
            return '這句不應由其他角色送出'
        self.chat.generate.side_effect = changed
        result = await self.reply()
        self.assertEqual(result.outcome, 'cancelled')
        self.channel.send.assert_not_awaited()
        self.chat.apply_event_request.assert_not_called()
        self.tts.speak_from_chat.assert_not_awaited()

    async def test_standard_two_bubbles_commit_and_speak_only_the_delivered_answer(self):
        self.chat.generate.return_value = '先回答一句。'+CHAT_BUBBLE_SEPARATOR+'再補充一句。'
        result = await self.reply()
        self.assertEqual(result.outcome, 'completed')
        self.assertEqual(self.channel.send.call_args.args[0], '先回答一句。')
        self.assertEqual(self.message.reply.call_args.args[0], '再補充一句。')
        self.chat.send_chat_tail.assert_awaited_once()
        self.assertTrue(self.chat.send_chat_tail.call_args.kwargs['can_send']())
        stored = self.chat.remember_reply.call_args_list
        self.assertEqual(stored[0].args[3][-1]['parts'][0]['text'], '先回答一句。')
        self.assertEqual(stored[1].args[0], self.second.id)
        self.assertFalse(stored[1].kwargs['make_current'])
        self.assertEqual(stored[1].args[3][-1]['parts'][0]['text'], '先回答一句。\n再補充一句。')
        self.chat.amend_delivered_history.assert_called_once()
        self.assertEqual(self.tts.speak_from_chat.call_args.args[3], '先回答一句。\n再補充一句。')

    async def test_newer_human_turn_suppresses_tail_and_keeps_first_history_and_tts(self):
        self.chat.generate.return_value = '先回答一句。'+CHAT_BUBBLE_SEPARATOR+'不應送出的尾段。'

        def newer_turn(*args):
            self.chat.latest_human_by_channel[self.channel.id] += 1
            return 0

        self.chat.generation.jitter = newer_turn
        result = await self.reply()
        self.assertEqual(result.outcome, 'completed')
        self.message.reply.assert_not_awaited()
        self.chat.amend_delivered_history.assert_not_called()
        self.chat.remember_reply.assert_called_once()
        self.assertEqual(self.chat.remember_reply.call_args.args[3][-1]['parts'][0]['text'], '先回答一句。')
        self.assertEqual(self.tts.speak_from_chat.call_args.args[3], '先回答一句。')

    async def test_stop_during_tail_wait_keeps_only_already_delivered_first(self):
        self.chat.generate.return_value = '首段。'+CHAT_BUBBLE_SEPARATOR+'取消的尾段。'
        entered, release = asyncio.Event(), asyncio.Event()

        async def tail(first, text, *, can_send):
            entered.set()
            await release.wait()
            self.assertFalse(can_send())
            return None

        self.chat.send_chat_tail.side_effect = tail
        task = asyncio.create_task(self.reply())
        await asyncio.wait_for(entered.wait(), 2)
        self.valid = False
        release.set()
        result = await asyncio.wait_for(task, 2)
        self.assertEqual(result.outcome, 'cancelled')
        self.chat.remember_reply.assert_called_once()
        self.assertEqual(self.chat.remember_reply.call_args.args[3][-1]['parts'][0]['text'], '首段。')
        self.chat.amend_delivered_history.assert_not_called()
        self.message.delete.assert_not_awaited()
        self.tts.speak_from_chat.assert_not_awaited()

    async def test_tail_sent_during_stop_is_deleted_without_saving_or_speaking_it(self):
        self.chat.generate.return_value = '首段。'+CHAT_BUBBLE_SEPARATOR+'過時的尾段。'

        async def tail(*args, **kwargs):
            self.valid = False
            return self.second

        self.chat.send_chat_tail.side_effect = tail
        result = await self.reply()
        self.assertEqual(result.outcome, 'cancelled')
        self.second.delete.assert_awaited_once()
        self.chat.amend_delivered_history.assert_not_called()
        self.chat.remember_reply.assert_called_once()
        self.assertEqual(self.chat.remember_reply.call_args.args[3][-1]['parts'][0]['text'], '首段。')
        self.tts.speak_from_chat.assert_not_awaited()

    async def test_optional_tail_timeout_still_speaks_and_stores_first(self):
        self.chat.generate.return_value = '首段。'+CHAT_BUBBLE_SEPARATOR+'逾時的尾段。'

        async def tail(*args, **kwargs):
            await asyncio.Future()

        self.chat.send_chat_tail.side_effect = tail
        self.service.generation_timeout_seconds = .02
        result = await self.reply()
        self.assertEqual(result.outcome, 'completed')
        self.chat.remember_reply.assert_called_once()
        self.assertEqual(self.chat.remember_reply.call_args.args[3][-1]['parts'][0]['text'], '首段。')
        self.chat.amend_delivered_history.assert_not_called()
        self.assertEqual(self.tts.speak_from_chat.call_args.args[3], '首段。')

    async def test_source_revoked_during_tail_wait_prevents_more_delivery_and_tts(self):
        self.chat.generate.return_value = '首段。'+CHAT_BUBBLE_SEPARATOR+'不應送出的尾段。'

        async def tail(*args, **kwargs):
            self.chat.event_request_still_visible.return_value = False
            return None

        self.chat.send_chat_tail.side_effect = tail
        result = await self.reply()
        self.assertEqual(result.outcome, 'cancelled')
        self.chat.remember_reply.assert_called_once()
        self.chat.amend_delivered_history.assert_not_called()
        self.tts.speak_from_chat.assert_not_awaited()


class SpeechCompletionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name)/'generated.wav'
        self.path.write_bytes(b'fake')
        self.channel = NS(id=10)
        self.guild = NS(id=1)
        self.voice = NS(channel=self.channel, guild=self.guild, is_playing=lambda:False,
                        is_paused=lambda:False, play=Mock())
        self.guild.voice_client = self.voice
        self.member = NS(voice=NS(channel=self.channel),guild=self.guild)
        self.speech = NS(
            bot=NS(loop=asyncio.get_running_loop(),settings=NS(ffmpeg_executable='ffmpeg'),chat_identity=I401),
            background=BackgroundTasks('wake-completion-test'),
            _sanitize_tts_text=lambda value:value,
            cancel_idle_disconnect=Mock(), schedule_idle_disconnect=Mock(),
            tts=NS(synthesize=AsyncMock(return_value=self.path)),
        )
        self.speech.application = SpeechApplication(self.speech)
        for name in ('_speak','_generate_and_play','_play_audio_path'):
            setattr(self.speech,name,MethodType(getattr(TextToSpeech,name),self.speech))
        self.addAsyncCleanup(self.speech.background.close)

    async def test_full_tts_chain_finishes_once_only_on_queue_cleanup(self):
        done = Mock()
        with patch('bot.cogs.tts.ensure_voice_channel',new=AsyncMock(return_value=self.voice)):
            queued = await TextToSpeech.speak_from_chat(
                self.speech,self.member,self.channel,self.channel,'回答',Event(),on_finished=done)
        self.assertTrue(queued)
        done.assert_not_called()
        queue = self.voice._tts_speech_queue
        queue.cleanup()
        queue.cleanup()
        done.assert_called_once()
        self.assertFalse(self.path.exists())

    async def test_2501_tts_uses_secondary_voice_profile_on_its_own_service(self):
        done = Mock()
        self.speech.bot.chat_identity = U2501
        with patch('bot.cogs.tts.ensure_voice_channel', new=AsyncMock(return_value=self.voice)):
            queued = await TextToSpeech.speak_from_chat(
                self.speech, self.member, self.channel, self.channel, '2501 的回答', Event(), on_finished=done)
        self.assertTrue(queued)
        self.assertEqual(self.speech.tts.synthesize.call_args.args, ('2501 的回答', 'secondary'))
        done.assert_not_called()
        self.voice._tts_speech_queue.cleanup()
        done.assert_called_once()

    async def test_audio_eof_completes_without_cancelling_other_audio(self):
        done = Mock()
        source = NS(read=Mock(side_effect=[bytes(3840),b'']),cleanup=Mock())
        self.speech.application.play_audio(self.voice,self.guild,self.channel,self.path,on_finished=done)
        with patch('bot.application.speech.discord.FFmpegPCMAudio',return_value=source):
            queue = self.voice._tts_speech_queue
            self.assertEqual(len(queue.read()),3840)
            done.assert_not_called()
            self.assertEqual(queue.read(),b'')
        queue.cleanup()
        done.assert_called_once()
        source.cleanup.assert_called_once()

    async def test_synthesis_error_and_cancel_complete_once(self):
        for error in (RuntimeError('failed'),asyncio.CancelledError()):
            with self.subTest(error=type(error).__name__):
                done = Mock()
                self.speech.tts.synthesize.side_effect = error
                with patch('bot.cogs.tts.ensure_voice_channel',new=AsyncMock(return_value=self.voice)):
                    with self.assertRaises(type(error)):
                        await TextToSpeech.speak_from_chat(
                            self.speech,self.member,self.channel,self.channel,'回答',Event(),on_finished=done)
                done.assert_called_once()

    async def test_cancel_after_synthesis_deletes_audio_and_completes_without_enqueue(self):
        done, token = Mock(), Event()
        async def synthesize(*args):
            token.set()
            return self.path
        self.speech.tts.synthesize.side_effect = synthesize
        with patch('bot.cogs.tts.ensure_voice_channel',new=AsyncMock(return_value=self.voice)):
            queued = await TextToSpeech.speak_from_chat(
                self.speech,self.member,self.channel,self.channel,'回答',token,on_finished=done)
        self.assertFalse(queued)
        self.assertFalse(hasattr(self.voice,'_tts_speech_queue'))
        done.assert_called_once()
        self.assertFalse(self.path.exists())

    async def test_stale_before_connection_never_generates(self):
        done, token = Mock(), Event()
        token.set()
        with patch('bot.cogs.tts.ensure_voice_channel',new=AsyncMock()) as ensure:
            queued = await TextToSpeech.speak_from_chat(
                self.speech,self.member,self.channel,self.channel,'回答',token,on_finished=done)
        self.assertFalse(queued)
        ensure.assert_not_awaited()
        self.speech.tts.synthesize.assert_not_awaited()
        done.assert_called_once()

    async def test_connection_failure_completes_once_without_generation(self):
        done = Mock()
        with patch('bot.cogs.tts.ensure_voice_channel',new=AsyncMock(side_effect=RuntimeError('offline'))):
            with self.assertRaises(RuntimeError):
                await TextToSpeech.speak_from_chat(
                    self.speech,self.member,self.channel,self.channel,'回答',Event(),on_finished=done)
        done.assert_called_once()
        self.speech.tts.synthesize.assert_not_awaited()

    async def test_play_failure_completes_once_and_removes_generated_file(self):
        done = Mock()
        self.voice.play.side_effect = RuntimeError('offline')
        with patch('bot.cogs.tts.ensure_voice_channel',new=AsyncMock(return_value=self.voice)):
            with self.assertRaises(RuntimeError):
                await TextToSpeech.speak_from_chat(
                    self.speech,self.member,self.channel,self.channel,'回答',Event(),on_finished=done)
        done.assert_called_once()
        self.assertFalse(self.path.exists())
