"""Real SQLite feedback with Discord controls and in-flight delivery guards."""
import re
import sqlite3
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord

from bot.services.channel_silence import ChannelSilence
from bot.services.chat_silence import (RejectConversationButton, reject_conversation,
    register_rejection, rejection_view)


class RejectionControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.now = 1000.0
        self.service = ChannelSilence(self.db, clock=lambda: self.now)
        self.guild = NS(id=1, get_channel=Mock(return_value=Mock(spec=discord.VoiceChannel)))
        self.channel = NS(id=2, guild=self.guild)
        self.source = NS(id=30, guild=self.guild, channel=self.channel,
                         content='誤接話的回答', author=NS(id=401), delete=AsyncMock(),
                         components=[NS(children=[NS(custom_id='i401:speech:20:mute')])])
        self.member = NS(id=8, name='tester', display_name='測試員', bot=False)
        self.one = NS(set_speech_muted=Mock(), watch_batches={(2,8):object(),(3,8):object()},
                      cancel_watch_batch=Mock(), identity=NS(key='i401'))
        self.two = NS(set_speech_muted=Mock(), watch_batches={(2,9):object()},
                      cancel_watch_batch=Mock(), identity=NS(key='u2501'))
        self.client = NS(user=NS(id=401),channel_silence=self.service,
                         get_cog=lambda name:self.one)
        peer = NS(get_cog=lambda name:self.two)
        self.client.twin_router = NS(bots={'i401':self.client,'u2501':peer})
        self.one.bot = self.two.bot = self.client
        self.interaction = NS(id=40, guild=self.guild, channel_id=2, channel=self.channel,
            user=self.member, message=self.source, client=self.client,
            response=NS(send_message=AsyncMock(),defer=AsyncMock(),is_done=Mock(return_value=False)),
            delete_original_response=AsyncMock())

    def offer(self):
        register_rejection(self.one,self.source,10,context_snapshot={'prompt':'給其他人的話'})

    async def test_text_only_proactive_has_persistent_button_and_keeps_speech_controls(self):
        view = rejection_view(self.one,self.channel)
        self.assertIsNone(view.timeout)
        self.assertEqual(view.children[0].item.label,'不是和你講話!')
        existing = discord.ui.View(timeout=None)
        existing.add_item(discord.ui.Button(label='放送',custom_id='speech'))
        self.assertIs(rejection_view(self.one,self.channel,existing=existing),existing)
        self.assertEqual(len(existing.children),2)
        rejection_view(self.one,self.channel,existing=existing)
        self.assertEqual(len(existing.children),2)

    async def test_press_uses_existing_voice_mute_and_pauses_both_proactive_batches(self):
        self.offer()

        async def delete_after_confirmation():
            self.interaction.response.send_message.assert_awaited_once()
            self.assertEqual(self.service.events()[0]['reply_message_id'], self.source.id)

        self.source.delete.side_effect = delete_after_confirmation
        await reject_conversation(self.interaction,'i401',2)
        self.assertTrue(self.service.is_blocked(1,2))
        self.assertFalse(self.service.is_blocked(1,3))
        self.one.set_speech_muted.assert_called_once_with(20, True)
        self.two.set_speech_muted.assert_not_called()
        self.assertFalse(self.service.is_blocked(1,20))
        self.two.cancel_watch_batch.assert_called_once_with((2,9))
        self.one.cancel_watch_batch.assert_called_once_with((2,8))
        self.interaction.response.send_message.assert_awaited_once()
        text = self.interaction.response.send_message.call_args.args[0]
        self.assertEqual(text,'使用者測試員叫你閉嘴! 401/2501 接下來 5 分鐘不主動參與這個頻道的對話。')
        self.assertFalse(self.interaction.response.send_message.call_args.kwargs['allowed_mentions'].everyone)
        event = self.service.events()[0]
        self.assertEqual(event['source_message_id'],10)
        self.assertEqual(event['context_snapshot']['prompt'],'給其他人的話')
        self.assertEqual(event['context_snapshot']['reply_text'],self.source.content)
        self.assertEqual(event['user_id'],8)
        self.source.delete.assert_awaited_once_with()
        self.interaction.delete_original_response.assert_not_awaited()

    async def test_forged_channel_and_bot_actor_cannot_activate_control(self):
        self.offer()
        self.interaction.channel_id=3
        await reject_conversation(self.interaction,'i401',2)
        self.assertFalse(self.service.is_blocked(1,2))
        self.interaction.channel_id=2
        self.member.bot=True
        await reject_conversation(self.interaction,'i401',2)
        self.assertEqual(self.service.events(),[])
        self.source.delete.assert_not_awaited()

    async def test_any_channel_member_can_press_without_admin_or_source_ownership(self):
        self.offer()
        self.member.id = 999
        self.member.guild_permissions = NS(administrator=False, manage_guild=False, manage_messages=False)
        self.member.roles = []
        await reject_conversation(self.interaction,'i401',2)
        self.assertTrue(self.service.is_blocked(1,2))
        self.assertEqual(self.service.events()[0]['user_id'],999)

    async def test_voice_mute_write_failure_keeps_the_proactive_pause(self):
        self.offer()
        self.one.set_speech_muted.side_effect=sqlite3.OperationalError('synthetic write failure')
        with self.assertLogs('bot.services.chat_silence',level='ERROR'):
            await reject_conversation(self.interaction,'i401',2)
        self.two.cancel_watch_batch.assert_called_once_with((2,9))
        self.interaction.response.send_message.assert_awaited_once()

    async def test_persistent_button_reconstructs_after_restart(self):
        self.offer()
        pattern = re.compile(r'(?P<identity>i401|u2501):reject-conversation:(?P<channel_id>[0-9]+)')
        button = await RejectConversationButton.from_custom_id(self.interaction,None,
            pattern.fullmatch('i401:reject-conversation:2'))
        await button.callback(self.interaction)
        self.assertTrue(self.service.is_blocked(1,2))

    async def test_2501_button_deletes_the_verified_2501_reply(self):
        self.client.user.id = self.source.author.id = 2501
        self.one.identity.key = 'u2501'
        self.source.components = []
        self.offer()
        await reject_conversation(self.interaction,'u2501',2)
        self.assertEqual(self.service.events()[0]['bot_identity'],'u2501')
        self.source.delete.assert_awaited_once_with()

    async def test_retransmitted_interaction_does_not_extend_or_post_twice(self):
        self.offer()
        await reject_conversation(self.interaction,'i401',2)
        self.now+=60
        await reject_conversation(self.interaction,'i401',2)
        self.assertEqual(self.service.remaining(1,2),240)
        self.interaction.response.send_message.assert_awaited_once()
        self.source.delete.assert_awaited_once_with()

    async def test_already_deleted_reply_does_not_undo_feedback(self):
        self.offer()
        self.source.delete.side_effect = discord.NotFound(NS(status=404, reason='Not Found'), 'Unknown Message')
        await reject_conversation(self.interaction,'i401',2)
        self.assertEqual(self.service.remaining(1,2),300)
        self.assertEqual(len(self.service.events()),1)
        self.interaction.response.send_message.assert_awaited_once()

    async def test_forbidden_delete_keeps_the_pause_and_the_feedback(self):
        self.offer()
        self.source.delete.side_effect = discord.Forbidden(NS(status=403, reason='Forbidden'), 'Missing Access')
        with self.assertLogs('bot.services.chat_silence', level='WARNING') as captured:
            await reject_conversation(self.interaction,'i401',2)
        self.assertIn('reply 30 in channel 2',captured.output[0])
        self.assertTrue(self.service.is_blocked(1,2))
        self.assertEqual(len(self.service.events()),1)

    async def test_expired_confirmation_still_deletes_the_bot_reply(self):
        self.offer()
        self.interaction.response.send_message.side_effect = discord.NotFound(
            NS(status=404, reason='Not Found'), 'Unknown Interaction')
        with self.assertRaises(discord.NotFound):
            await reject_conversation(self.interaction,'i401',2)
        self.source.delete.assert_awaited_once_with()
        self.assertEqual(len(self.service.events()),1)

    async def test_text_only_reply_does_not_mute_a_different_voice_channel(self):
        self.source.components = []
        self.offer()
        await reject_conversation(self.interaction,'i401',2)
        self.assertTrue(self.service.is_blocked(1,2))
        self.one.set_speech_muted.assert_not_called()
        self.two.set_speech_muted.assert_not_called()


if __name__=='__main__':
    unittest.main()
