"""Delivered reply controls stay available across recipient-routing paths."""
import sqlite3
import discord
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from bot import test_twin_integration as twin_fixtures
from bot.services.channel_silence import ChannelSilence
from bot.services.chat_identity import I401, U2501
from bot.services.chat_silence import send_chat_response, reject_conversation, message_speech_control
from bot.services.chat_speech import ChatSpeechView
from bot.services.twin_routing import CallRoute


class ReplyTarget:
    def __init__(self, channel, bot_id=401):
        self.id = 10
        self.content = '你們在裝什麼東西？'
        self.channel = channel
        self.guild = channel.guild
        self.bot_id = bot_id
        self.sent_components = None

    async def reply(self, content, **kwargs):
        self.sent_components = kwargs['view'].to_components() if kwargs['view'] else []
        self.sent = NS(id=30, content=content, channel=self.channel, guild=self.guild,
                       author=NS(id=self.bot_id), delete=AsyncMock())
        return self.sent


class ResponseControlsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.service = ChannelSilence(self.db, clock=lambda: 1000.)
        self.guild = NS(id=1)
        self.text_channel = NS(id=2, guild=self.guild)
        self.voice_channel = NS(id=20, guild=self.guild)
        self.member = NS(id=8, guild=self.guild)

    def chat(self, identity=I401):
        bot = NS(user=NS(id=401 if identity.key == 'i401' else 2501),
                 chat_identity=identity, channel_silence=self.service)
        chat = NS(bot=bot, identity=identity, state=self.db,
                  set_speech_muted=Mock(), watch_batches={}, cancel_watch_batch=Mock())
        bot.get_cog = lambda _: chat
        return chat

    async def test_both_characters_send_no_buttons_and_register_source(self):
        for identity in (I401,U2501):
            with self.subTest(identity=identity.key):
                chat = self.chat(identity)
                target = ReplyTarget(self.text_channel,chat.bot.user.id)
                target.id = 10 if identity.key == 'i401' else 11
                async def reply(content, **kwargs):
                    result = await target.reply(content, **kwargs)
                    result.id = 30 if identity.key == 'i401' else 31
                    return result
                view = ChatSpeechView(self.member,self.voice_channel,identity_key=identity.key)
                sent = await send_chat_response(chat,reply,'回答',channel=self.text_channel,
                    source_message_id=target.id,view=view,trigger_kind='chat_reply',
                    context_snapshot={'prompt':target.content})
                rows = target.sent_components
                self.assertEqual(rows,[])
                offered = self.service.offered(sent.id)
                self.assertEqual(offered['context_snapshot']['speech_channel_id'],20)
                self.assertEqual(offered['source_message_id'],target.id)
                self.assertEqual(offered['channel_id'],2)
                self.assertEqual(offered['bot_identity'],identity.key)
                self.assertEqual(offered['context_snapshot']['prompt'],target.content)

    async def test_no_voice_connection_still_gets_rejection_control(self):
        chat = self.chat()
        target = ReplyTarget(self.text_channel)
        await send_chat_response(chat,target.reply,'純文字回答',channel=self.text_channel,
            source_message_id=target.id,view=None)
        self.assertEqual(target.sent_components,[])
        self.assertEqual(self.service.offered(30)['channel_id'],self.text_channel.id)

    async def test_existing_proactive_button_is_not_duplicated_and_keeps_rich_snapshot(self):
        chat = self.chat()
        target = ReplyTarget(self.text_channel)
        view = ChatSpeechView(self.member,self.voice_channel)
        snapshot = {'prompt':target.content,'source_author_id':8,'legacy_outcome':'passed'}
        await send_chat_response(chat,target.reply,'回答',channel=self.text_channel,
            source_message_id=target.id,trigger_kind='proactive',context_snapshot=snapshot,view=view)
        self.assertEqual(target.sent_components,[])
        self.assertEqual(self.service.offered(30)['context_snapshot']['legacy_outcome'],'passed')

    async def test_slash_followup_sender_uses_explicit_channel_and_source(self):
        chat = self.chat()
        target = ReplyTarget(self.text_channel)
        view = ChatSpeechView(self.member,self.voice_channel)
        # Webhook followups do not expose a Message.reply bound source.
        send = AsyncMock(side_effect=target.reply)
        await send_chat_response(chat,send,'指令回答',channel=self.text_channel,
            source_message_id=987,trigger_kind='ask',view=view,wait=True)
        offered = self.service.offered(30)
        self.assertEqual(offered['source_message_id'],987)
        self.assertEqual(offered['channel_id'],2)
        self.assertEqual(offered['trigger_kind'],'ask')
        self.assertTrue(send.call_args.kwargs['wait'])

    async def test_failed_delivery_does_not_register_a_usable_control_offer(self):
        chat = self.chat()
        send = AsyncMock(side_effect=RuntimeError('synthetic Discord delivery failure'))
        with self.assertRaisesRegex(RuntimeError,'synthetic Discord delivery failure'):
            await send_chat_response(chat,send,'回答',channel=self.text_channel,
                source_message_id=10,view=ChatSpeechView(self.member,self.voice_channel))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM chat_silence_offers').fetchone()[0],0)

    async def test_message_context_speech_controls_verify_role_and_voice_channel(self):
        chat = self.chat()
        target = ReplyTarget(self.text_channel)
        voice = Mock(spec=discord.VoiceChannel)
        voice.id = 20
        sent = await send_chat_response(chat,target.reply,'回答',channel=self.text_channel,
            view=ChatSpeechView(self.member,self.voice_channel))
        interaction = NS(guild=self.guild,channel_id=2,client=chat.bot,
            user=NS(bot=False,voice=NS(channel=voice)),response=NS(send_message=AsyncMock()))
        await message_speech_control(interaction,sent,'play')
        chat.set_speech_muted.assert_called_once_with(20,False)
        voice.id = 21
        await message_speech_control(interaction,sent,'mute')
        sent.author.id = 2501
        voice.id = 20
        await message_speech_control(interaction,sent,'mute')
        chat.set_speech_muted.assert_called_once_with(20,False)

    async def test_actual_delivered_third_button_allows_unrelated_member_to_pause_source_channel(self):
        chat = self.chat()
        target = ReplyTarget(self.text_channel)
        view = ChatSpeechView(self.member,self.voice_channel)
        sent = await send_chat_response(chat,target.reply,'回答',channel=self.text_channel,
            source_message_id=target.id,view=view)
        interaction = NS(id=40,guild=self.guild,channel_id=2,channel=self.text_channel,
            message=sent,client=chat.bot,
            user=NS(id=999,name='旁觀者',display_name='旁觀者',bot=False,
                    guild_permissions=NS(administrator=False),roles=[]),
            response=NS(send_message=AsyncMock(),defer=AsyncMock()))
        sent.components = []
        chat.bot.get_cog('GeminiChat').set_speech_muted.reset_mock()
        self.guild.get_channel = Mock(return_value=Mock(spec=discord.VoiceChannel))
        interaction.message = None
        await reject_conversation(interaction,'i401',2,message=sent)
        self.assertTrue(self.service.is_blocked(1,2))
        self.assertFalse(self.service.is_blocked(1,20))
        chat.set_speech_muted.assert_called_once_with(20,True)
        self.assertEqual(self.service.events()[0]['user_id'],999)
        sent.delete.assert_awaited_once_with()


class RoutedResponseControlsTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the screenshot's shared-recipient route through real chat Cogs."""
    asyncSetUp = twin_fixtures.TwinChatIntegrationTests.asyncSetUp
    message = twin_fixtures.TwinChatIntegrationTests.message

    async def test_classifier_both_route_pauses_without_mention_and_explicit_call_keeps_controls(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        service = ChannelSilence(db)
        self.router.route = AsyncMock(return_value=CallRoute('both',True,'local'))
        for key in ('i401','u2501'):
            cog = self.cogs[key]
            cog.bot.channel_silence = service
            guild = self.members[key].guild
            channel = self.channels[key]
            service.offer(999, guild.id, channel.id, 998, key)
            service.activate(997, 999, 7, '測試成員')
            member = self.members[key]
            view = ChatSpeechView(member,NS(id=20),identity_key=key)
            unaddressed = self.message(key,'你們在裝什麼東西？',ident=999)
            await cog.on_message(unaddressed)
            unaddressed.reply.assert_not_awaited()
            self.assertEqual(self.payloads[key], [])
            incoming = self.message(key,'<@99> <@88> 你們在裝什麼東西？',mentions=[99,88],ident=1000)
            with patch.object(cog,'speech_view',return_value=view), \
                    patch.object(cog,'start_speech',new=Mock()), \
                    patch.object(cog,'send_chat_tail',new=AsyncMock(return_value=None)):
                await cog.on_message(incoming)
            incoming.reply.assert_awaited_once()
            actual_view = incoming.reply.call_args.kwargs['view']
            self.assertIsNone(actual_view)
            offered = service.offered(incoming.reply.return_value.id)
            self.assertIsNotNone(offered)
            self.assertEqual(offered['source_message_id'],1000)
            self.assertEqual(offered['bot_identity'],key)


if __name__=='__main__':
    unittest.main()
