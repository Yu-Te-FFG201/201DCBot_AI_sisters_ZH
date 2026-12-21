"""Verify that a Discord alias acknowledgement follows a committed, shared write."""

from datetime import datetime, timezone
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from bot.services.chat_identity import I401, U2501
from bot.services.chat_learning import ChatLearning
from bot.services.chat_replies import ChatReplies
from bot.services.shared_people import SharedPersonStore
from bot.services.twin_routing import CallRoute


class PersonAliasDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'shared_people.sqlite3'
        self.own = SharedPersonStore(self.path)
        self.peer = SharedPersonStore(self.path)
        self.addCleanup(self.own.close)
        self.addCleanup(self.peer.close)
        self.guild = NS(id=1, me=NS(id=401))
        permissions = NS(view_channel=True, read_message_history=True)
        self.channel = NS(id=10, guild=self.guild, permissions_for=lambda _: permissions)
        self.guild.get_channel_or_thread = lambda ident: self.channel if ident == 10 else None
        self.author = NS(id=7, name='發話者', display_name='發話者', bot=False)
        self.target = NS(id=8, name='rei_account', global_name='Rei', nick='小蕾', bot=False, guild=self.guild)
        self.guild.members = [self.target]
        self.guild.fetch_member = AsyncMock(return_value=self.target)
        self.source = self.message('我先把書讀完。', ident=90, author=self.target)

        async def history(**kwargs):
            yield self.source

        self.channel.history = history

    def message(self, content, *, ident=100, author=None, parent=None, mentions=()):
        reference = NS(message_id=parent.id, channel_id=10, resolved=parent) if parent is not None else None
        return NS(id=ident, channel=self.channel, guild=self.guild, author=author or self.author,
                  content=content, webhook_id=None, created_at=datetime.now(timezone.utc),
                  type=discord.MessageType.reply if parent is not None else discord.MessageType.default,
                  reference=reference, raw_mentions=list(mentions), mentions=[],
                  reply=AsyncMock())

    def chat(self, identity, store, *, route='reference'):
        user = NS(id=401 if identity.key == 'i401' else 2501, bot=True)
        return NS(
            bot=NS(user=user, twin_router=NS(route=AsyncMock(return_value=CallRoute(identity.key, True, route)))),
            identity=identity, identities=store.person, shared_people=store, latest_human_by_channel={}, voice_invites={}, pending=set(),
            server_pending=set(), assets=NS(observe=Mock()), participation=NS(observe=Mock()),
            replied_chat_history=Mock(return_value=None), replied_401_message=AsyncMock(return_value=None),
            cancel_watch_batch=Mock(), maybe_reply_proactively=AsyncMock(), answer=AsyncMock(), remember=Mock(),
        )

    def binding(self):
        with closing(sqlite3.connect(self.path)) as connection:
            return connection.execute('SELECT alias,target_id,target_name FROM chat_person_aliases').fetchall()

    async def test_both_bots_confirm_only_after_a_separate_connection_can_read_the_binding(self):
        for identity, store in ((I401, self.own), (U2501, self.peer)):
            chat = self.chat(identity, store)
            parent = self.message('請說。', ident=95, author=chat.bot.user)
            chat.replied_401_message.return_value = parent
            message = self.message('學姐就是 Rei，請幫我記下來！', parent=parent)

            async def reply(content, *, allowed_mentions):
                self.assertEqual(self.binding(), [('學姐', 8, 'Rei')])
                self.assertEqual(allowed_mentions.to_dict()['parse'], [])
                self.assertIn('已記住', content)
                self.assertIn('Discord ID `8`', content)

            message.reply.side_effect = reply
            await ChatReplies(chat).on_message(message)
            message.reply.assert_awaited_once()
            chat.answer.assert_not_awaited()
            chat.remember.assert_not_called()

    async def test_inferred_address_does_not_write_or_confirm(self):
        chat = self.chat(I401, self.own, route='local')
        message = self.message('學姐就是Rei')
        await ChatReplies(chat).on_message(message)
        message.reply.assert_not_awaited()
        self.assertEqual(self.binding(), [])
        self.guild.fetch_member.assert_not_awaited()
        chat.answer.assert_not_awaited()

    async def test_both_discord_mentions_share_one_request(self):
        chats = (self.chat(I401, self.own), self.chat(U2501, self.peer))
        bots = {chat.identity.key: chat.bot for chat in chats}
        for chat in chats:
            chat.bot.twin_router.bots = bots
            chat.bot.twin_router.route.return_value = CallRoute('both', True, 'mention')
            message = self.message('<@401> <@2501> 學姐就是Rei', mentions=(401, 2501))
            await ChatReplies(chat).on_message(message)
            self.assertIn('已記住', message.reply.await_args.args[0])
        self.assertEqual(self.binding(), [('學姐', 8, 'Rei')])

    async def test_failed_storage_has_no_success_acknowledgement(self):
        chat = self.chat(U2501, self.peer, route='mention')
        message = self.message('<@2501> 學姐就是Rei', mentions=(2501,))
        with patch.object(chat.identities, 'remember_alias', return_value='unavailable'):
            await ChatReplies(chat).on_message(message)
        self.assertNotIn('已記住', message.reply.await_args.args[0])
        self.assertEqual(self.binding(), [])

    async def test_slash_and_general_personal_store_do_not_claim_an_alias_has_been_saved(self):
        chat = self.chat(I401, self.own)
        interaction = NS(id=100, channel_id=10, channel=self.channel, guild=self.guild, user=self.author,
                         response=NS(send_message=AsyncMock()))
        await ChatReplies(chat).ask(interaction, '記住：學姐就是Rei')
        self.assertIn('Discord 頻道', interaction.response.send_message.await_args.args[0])
        chat.remember.assert_not_called()
        chat.personal_memory = NS(save_manual=Mock(return_value=True),
                                  confidence=NS(blocked=Mock(return_value=False)))
        learning = ChatLearning(chat)
        self.assertIn('Discord 頻道', learning.remember(1, 7, '學姐就是Rei'))
        chat.personal_memory.save_manual.assert_not_called()
        self.assertIn('已儲存', learning.remember(1, 7, '我喜歡無糖茶'))
        chat.personal_memory.save_manual.assert_called_once_with(1, 7, '我喜歡無糖茶')
