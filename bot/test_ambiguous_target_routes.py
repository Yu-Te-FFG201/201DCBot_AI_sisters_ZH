"""Keep uncertain personal remarks out of autonomous chat and preserve explicit requests."""

from datetime import datetime, timezone
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from bot.services.chat_identity import I401
from bot.services.chat_proactive import ChatProactive
from bot.services.chat_replies import ChatReplies
from bot.services.twin_routing import CallRoute, TwinRouter


class AmbiguousTargetRoutesTests(unittest.IsolatedAsyncioTestCase):
    remark = '到底是哪位笨蛋教她這樣用標點的'

    def setUp(self):
        permissions = NS(view_channel=True, send_messages=True, read_message_history=True)
        self.user = NS(id=7, bot=False, display_name='使用者', name='使用者')
        self.bot_user = NS(id=40, bot=True)
        self.channel = NS(id=10, permissions_for=lambda _: permissions, fetch_message=AsyncMock())
        self.guild = NS(id=1, me=self.bot_user,
                        get_channel_or_thread=lambda ident: self.channel if ident == self.channel.id else None)
        self.channel.guild = self.guild
        self.chat = NS(
            identity=I401,
            bot=NS(user=self.bot_user, twin_router=NS(route=AsyncMock(return_value=CallRoute()))),
            voice_invites={}, proactive_channels={10}, proactive_sources=set(), local_gate_sources=set(),
            latest_human_by_channel={}, direct_context={}, direct_parents={}, pending=set(), server_pending=set(),
            participation=NS(observe=Mock()), identities=NS(observe=Mock()), assets=NS(observe=Mock()),
            events=NS(timeline=Mock(return_value=[])), shared_event_candidates=Mock(return_value=[]),
            watch_idle_range=Mock(return_value=(10, 15)), proactive_budget_available=Mock(return_value=True),
            replied_chat_history=Mock(return_value=None), replied_401_message=AsyncMock(return_value=None),
            message_cooldown=NS(update_rate_limit=Mock(return_value=None)), cancel_watch_batch=Mock(),
            maybe_reply_proactively=AsyncMock(), evaluate_watch_batch=AsyncMock(), generate=AsyncMock(),
            capture_local_event=Mock(), event_request=AsyncMock(), answer=AsyncMock(),
            music_requests=NS(execute=AsyncMock(return_value=None)),
            speech_view=Mock(return_value=None), start_speech=Mock(),
        )

    def message(self, text, *, ident=100, mentions=(), reference=None, when=100):
        return NS(id=ident, content=text, clean_content=text, guild=self.guild, channel=self.channel,
                  author=self.user, type=discord.MessageType.default, raw_mentions=mentions, reference=reference,
                  created_at=datetime.fromtimestamp(when, timezone.utc), webhook_id=None, reply=AsyncMock())

    async def test_group_and_inferred_direct_routes_remain_quiet(self):
        for route in (CallRoute(), CallRoute('i401', True, 'local'), CallRoute('both', True, 'mention+local')):
            with self.subTest(route=route):
                self.chat.bot.twin_router.route.return_value = route
                message = self.message(self.remark)
                await ChatReplies(self.chat).on_message(message)
                message.reply.assert_not_awaited()
        self.chat.cancel_watch_batch.assert_called_with((10, 7))
        self.chat.answer.assert_not_awaited()
        self.chat.maybe_reply_proactively.assert_not_awaited()
        self.chat.event_request.assert_not_awaited()

    async def test_direct_mention_stays_quiet_when_the_target_is_unclear(self):
        self.chat.bot.twin_router.route.return_value = CallRoute('i401', True, 'mention')
        message = self.message(f'<@40> {self.remark}', mentions=(40,))
        await ChatReplies(self.chat).on_message(message)
        message.reply.assert_not_awaited()
        self.chat.start_speech.assert_not_called()
        self.chat.event_request.assert_not_awaited()
        self.chat.answer.assert_not_awaited()
        self.assertFalse(self.chat.pending or self.chat.server_pending)

    async def test_explicit_quote_lookup_resolves_the_citable_original(self):
        self.chat.bot.twin_router.route.return_value = CallRoute('i401', True, 'mention')
        original = self.message(self.remark, ident=90)

        async def history(**kwargs):
            yield original

        self.channel.history = history
        message = self.message(f'<@40> 記憶庫是否查到這句話：\n\n{self.remark}', mentions=(40,))
        await ChatReplies(self.chat).on_message(message)
        message.reply.assert_awaited_once()
        self.assertIn('https://discord.com/channels/1/10/90', message.reply.await_args.args[0])
        self.chat.answer.assert_not_awaited()
        self.chat.start_speech.assert_not_called()

    async def test_ambiguous_remark_cannot_be_saved_as_a_persons_name(self):
        self.chat.bot.twin_router.route.return_value = CallRoute('other', True, 'reference')
        parent = self.message('正準備睡覺。', ident=90)
        message = self.message('他是笨蛋', reference=NS(channel_id=10, message_id=90, resolved=parent))
        await ChatReplies(self.chat).on_message(message)
        self.chat.identities.observe.assert_not_called()
        message.reply.assert_not_awaited()

    async def test_watch_cannot_reintroduce_the_remark_through_a_batch_or_latest_message(self):
        for text, prompt in (
                ('這是另一句普通的群聊。', self.remark + '\n這是另一句普通的群聊。'),
                (self.remark, '只保留了這一句中性的合批摘要。')):
            with self.subTest(text=text):
                message = self.message(text)
                await ChatProactive(self.chat).reply_proactively(message, prompt, before=message)
                message.reply.assert_not_awaited()
        self.chat.evaluate_watch_batch.assert_not_awaited()
        self.chat.capture_local_event.assert_not_called()
        self.chat.generate.assert_not_awaited()

    async def test_idle_watch_leaves_the_remark_out_of_topics(self):
        async def history(**kwargs):
            yield self.message(self.remark, when=80)

        self.channel.history = history
        result = await ChatProactive(self.chat, clock=lambda: 100).inspect_idle_voice_topics(self.channel, NS())
        self.assertIn('沒有近期話題', result)
        self.chat.proactive_budget_available.assert_not_called()

    async def test_twin_router_requires_explicit_address_and_ignores_forwards(self):
        router = TwinRouter(bots={
            'i401': NS(user=self.bot_user),
            'u2501': NS(user=NS(id=41)),
        })
        self.addAsyncCleanup(router.close)
        forwarded = NS(channel_id=10, message_id=90, type=discord.MessageReferenceType.forward,
                       resolved=NS(id=90, channel=self.channel, author=self.bot_user))
        local = AsyncMock()
        with patch('bot.services.twin_routing.local_post', local):
            group = await router.route(self.message('你們說' + self.remark, reference=forwarded))
            one = await router.route(self.message('<@40> 我是問你而已，' + self.remark,
                                                  ident=101, mentions=(40,)))
        self.assertEqual(group.recipients, frozenset())
        self.assertEqual(one.recipients, frozenset({'i401'}))
        local.assert_not_awaited()
        self.channel.fetch_message.assert_not_awaited()
