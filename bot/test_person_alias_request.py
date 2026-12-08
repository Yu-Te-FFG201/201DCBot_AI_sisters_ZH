"""Explicit alias syntax and Discord identity verification."""

from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock

import discord

from bot.services.person_alias_request import AliasClaim, AliasTarget, parse_alias_request, resolve_alias_target


class AliasRequestTests(unittest.TestCase):
    def test_literal_role_and_explicit_memory_syntax(self):
        for text in ('學姐就是 Rei', '學姐就是 Rei，請幫我寫進長期記憶庫！',
                     '記住：學姐是Rei', '學姐就是 Rei，請幫我記下來！'):
            with self.subTest(text=text):
                self.assertEqual(parse_alias_request(text), AliasClaim('學姐', 'Rei', None))
        self.assertEqual(parse_alias_request('綁定稱呼：小藍 = 佩可'), AliasClaim('小藍', '佩可', None))
        self.assertEqual(parse_alias_request('記住：稱呼：小藍就是佩可'), AliasClaim('小藍', '佩可', None))
        self.assertEqual(parse_alias_request('學姐就是<@!450>'), AliasClaim('學姐', None, 450))
        self.assertEqual(parse_alias_request('小藍就是<@450>'), AliasClaim('小藍', None, 450))

    def test_ordinary_equality_and_quoted_examples_are_not_alias_commands(self):
        for text in ('我就是工程師', '明天就是星期五', '題目就是SQL', '明天就是 Friday',
                     '記住：今天是星期五', '記住：密碼提示是黃色', '記住: 小藍 = 佩可',
                     '學姐就是誰？', '「學姐就是 Rei」', '如果學姐就是Rei',
                     '聽說學姐就是Rei，幫我記住', '學姐就是她',
                     '學姐就是 Rei，祝你們好運', 'Rei就是Rei'):
            with self.subTest(text=text):
                self.assertIsNone(parse_alias_request(text))


class AliasResolutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.permissions = NS(view_channel=True, read_message_history=True)
        self.guild = NS(id=77, me=NS(id=90, bot=True), members=[], fetch_member=AsyncMock())
        self.channel = NS(id=33, guild=self.guild, permissions_for=lambda _: self.permissions,
                          fetch_message=AsyncMock())
        self.guild.get_channel_or_thread = lambda channel_id: self.channel if channel_id == self.channel.id else None
        self.author = self.member(101, 'speaker', '某位群友')
        self.target = self.member(202, 'user202', 'Rei', nick='Mori')
        self.channel.history = self.history
        self.rows = []
        self.history_calls = []
        self.guild.fetch_member.side_effect = lambda user_id: self.target if user_id == self.target.id else None
        self.message = self.entry(500, self.author)
        self.claim = parse_alias_request('學姐就是 Rei')

    def member(self, user_id, username, name, *, nick=None, bot=False, guild=None):
        return NS(id=user_id, name=username, global_name=name, nick=nick,
                  display_name=nick or name, bot=bot, guild=guild or self.guild)

    def entry(self, ident, author, *, channel=None, guild=None, content='', webhook_id=None):
        return NS(id=ident, author=author, channel=channel or self.channel, guild=guild or self.guild,
                  reference=None, raw_mentions=(), mentions=(), content=content, webhook_id=webhook_id)

    async def history(self, **kwargs):
        self.history_calls.append(kwargs)
        for row in self.rows:
            yield row

    def reply_to(self, parent, *, reference_type=discord.MessageReferenceType.default):
        self.message.reference = NS(message_id=parent.id, channel_id=parent.channel.id,
                                    guild_id=parent.guild.id, type=reference_type,
                                    resolved=parent)

    async def test_history_and_current_guild_metadata_bind_both_labels_to_one_id(self):
        self.reply_to(self.entry(490, self.member(90, 'bot', 'Bot', bot=True)))
        self.rows = [self.entry(432, self.target), self.entry(429, self.target)]
        rei = await resolve_alias_target(self.message, self.claim)
        mori = await resolve_alias_target(self.message, parse_alias_request('學姐就是 Mori'))
        self.assertEqual(rei, AliasTarget(202, 'Rei', 432))
        self.assertEqual(mori, AliasTarget(202, 'Mori', 432))
        self.assertEqual(self.history_calls[0], {'before': self.message, 'oldest_first': False, 'limit': 100})
        self.assertEqual([call.args for call in self.guild.fetch_member.await_args_list], [(202,), (202,)])

    async def test_collisions_in_history_or_known_server_members_require_explicit_evidence(self):
        duplicate = self.member(303, 'user303', 'Ｒｅｉ')
        self.rows = [self.entry(443, self.target), self.entry(438, duplicate)]
        self.assertIsNone(await resolve_alias_target(self.message, self.claim))
        self.rows = [self.entry(443, self.target)]
        self.guild.members = [duplicate]
        self.assertIsNone(await resolve_alias_target(self.message, self.claim))
        self.guild.fetch_member.assert_not_awaited()

    async def test_authentic_mention_does_not_depend_on_nickname_or_history(self):
        mention_claim = parse_alias_request('記住：學姐就是<@202>')
        self.assertIsNone(await resolve_alias_target(self.message, mention_claim))
        self.message.raw_mentions = (202,)
        self.message.mentions = (self.target,)
        self.assertEqual(await resolve_alias_target(self.message, mention_claim), AliasTarget(202, 'Rei', 500))
        self.assertEqual(self.history_calls, [])
        self.guild.fetch_member.assert_awaited_once_with(202)

    async def test_human_reply_checks_exact_member_and_ignores_forwarded_references(self):
        target_post = self.entry(414, self.target)
        self.reply_to(target_post)
        self.assertEqual(await resolve_alias_target(self.message, self.claim), AliasTarget(202, 'Rei', 414))
        self.assertEqual(self.history_calls, [])
        self.reply_to(target_post, reference_type=discord.MessageReferenceType.forward)
        self.assertIsNone(await resolve_alias_target(self.message, self.claim))
        self.assertEqual(len(self.history_calls), 1)
        self.channel.fetch_message.assert_not_awaited()

    async def test_cross_channel_webhook_and_text_assertions_cannot_supply_identity(self):
        bot = self.member(90, 'bot', 'Rei', bot=True)
        self.rows = [
            self.entry(456, self.target, channel=NS(id=34)),
            self.entry(453, self.target, guild=NS(id=78)),
            self.entry(452, self.target, webhook_id=7),
            self.entry(451, bot),
            self.entry(450, self.author, content='我是Rei'),
        ]
        self.assertIsNone(await resolve_alias_target(self.message, self.claim))
        self.guild.fetch_member.assert_not_awaited()

    async def test_permissions_revoked_during_fetch_or_stale_member_name_do_not_confirm(self):
        self.rows = [self.entry(423, self.target)]
        renamed = self.member(202, 'user202', '新名字', nick='另一位')
        self.guild.fetch_member.side_effect = None
        self.guild.fetch_member.return_value = renamed
        self.assertIsNone(await resolve_alias_target(self.message, self.claim))

        async def fetch(_):
            self.permissions.read_message_history = False
            return self.target

        self.guild.fetch_member.side_effect = fetch
        self.assertIsNone(await resolve_alias_target(self.message, self.claim))
        self.assertIsNone(await resolve_alias_target(self.message, self.claim))
        self.assertEqual(len(self.history_calls), 2)
