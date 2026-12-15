import sqlite3
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord

from bot.services.channel_silence import ChannelSilence
from bot.services.chat_silence import RejectConversationButton
from bot.services.chat_speech import ChatSpeechView
from bot.services.idle_twin_discussions import IdleTwinDiscussions
from bot.services.participation_window import ParticipationWindow


class SilentNotificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_idle_discussion_sends_text_without_queuing_speech(self):
        member = NS(id=7, bot=False)
        guild = NS(id=1, get_member=lambda _: member)
        channel = NS(id=10, guild=guild, members=[member], send=AsyncMock())
        guild.get_channel_or_thread = lambda _: channel
        guild.voice_client = NS(channel=channel)

        def bot_chat(key):
            state = sqlite3.connect(':memory:')
            self.addCleanup(state.close)
            return NS(
                state=state, identity=NS(key=key, name=key),
                bot=NS(get_guild=lambda _: guild, channel_silence=ChannelSilence(state)),
                proactive_budget_available=Mock(return_value=True),
                gemini=NS(generate=AsyncMock(return_value='A quiet reply.'), routing=NS(get=Mock())),
                speech_view=Mock(return_value=ChatSpeechView(member, channel, identity_key=key)),
                start_speech=Mock(),
            )

        i401, u2501 = bot_chat('i401'), bot_chat('u2501')
        channel.send.side_effect = [NS(id=ident, channel=channel) for ident in (101, 102)]
        controller = NS(peer=lambda _: u2501, active=set(), permitted=Mock(return_value=True))
        with patch('bot.services.idle_twin_discussions.can_use_sources', return_value=True):
            await IdleTwinDiscussions(controller).run(i401, channel, NS(), {}, (100,), lambda: True, {10})

        self.assertEqual(channel.send.await_count, 2)
        for chat, call in zip((i401, u2501), channel.send.await_args_list):
            chat.start_speech.assert_not_called()
            chat.speech_view.assert_not_called()
            self.assertTrue(call.kwargs['silent'])
            self.assertEqual([type(item) for item in call.kwargs['view'].children], [RejectConversationButton])

    def test_live_and_reconstructed_windows_ignore_silent_notifications(self):
        def message(ident, *, bot=False, silent=False):
            return NS(id=ident, channel=NS(id=10), author=NS(id=99 if bot else 7, bot=bot),
                      content='A message.', flags=discord.MessageFlags(suppress_notifications=silent))

        notice = message(9, bot=True, silent=True)
        for update in ('observe', 'seed'):
            with self.subTest(update=update):
                window = ParticipationWindow(lambda: 99)
                if update == 'observe':
                    window.observe(notice)
                else:
                    window.seed([notice])
                self.assertFalse(window.snapshot(10).active)

                window.seed([message(1, bot=True), *(message(i) for i in range(2, 9))])
                if update == 'observe':
                    window.observe(notice)
                else:
                    window.seed([notice])
                self.assertEqual(window.snapshot(10).anchor_id, 1)
                self.assertEqual(window.snapshot(10).human_count, 7)
                window.seed([message(10), message(11), message(12, bot=True, silent=True)])
                self.assertFalse(window.snapshot(10).active)
