"""Two real chat Cogs, isolated state and synthetic Discord/HTTP boundaries."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord
import httpx

from bot.cogs import gemini_chat
from bot.cogs.gemini_chat import GeminiChat
from bot import main as entrypoint
from bot.services.chat_identity import I401, U2501, get_identity
from bot.services.personal_memory import PersonalMemory
from bot.services.twin_routing import TwinRouter


class Channel:
    overwrites = {}

    def __init__(self, ident):
        self.id = ident
        self.messages = []

    def permissions_for(self, member):
        return NS(view_channel=True, read_message_history=True, send_messages=True)

    async def history(self, **kwargs):
        for message in self.messages[:kwargs['limit']]:
            yield message

    @asynccontextmanager
    async def typing(self):
        yield


async def close_cog(cog):
    await cog.gemini.close()
    await cog.local_judge.close()
    await cog.recall.close()
    cog.state.close()


def generation(identity):
    # The provider determines text, while real decode/storage code handles it.
    value = dict(reply=f'{identity.name} 的獨立回答', events=[], episode_event_id=None,
                 memories=[], persona_update=None, tone_update=[],
                 relationship_update=None, experience_update=None)
    return {'candidates': [{'content': {'parts': [{'text': json.dumps(value, ensure_ascii=False)}]}}],
            'usageMetadata': {'promptTokenCount': 20, 'totalTokenCount': 30}}


class TwinChatIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        env = patch.dict(os.environ, {'DEEPSEEK_FALLBACK_ENABLED': 'false', 'LOCAL_REPLY_JUDGE_MODE': 'off'})
        env.start()
        self.addCleanup(env.stop)
        self.cogs, self.channels, self.members, self.payloads = {}, {}, {}, {}
        bots = {}
        for identity, bot_id in ((I401, 99), (U2501, 88)):
            channel = Channel(10)
            guild = NS(id=1, me=NS(id=bot_id), default_role=NS(id=0))
            guild.get_channel_or_thread = lambda ident, channel=channel: channel if ident == 10 else None
            channel.guild = guild
            member = NS(id=7, bot=False, guild=guild, display_name='同一位真人', name='human')
            bot = NS(user=NS(id=bot_id, bot=True, display_name=identity.name, name=identity.key),
                     chat_identity=identity, get_guild=lambda ident, guild=guild: guild if ident == 1 else None)
            db = sqlite3.connect(':memory:')
            cog = GeminiChat(bot, 'synthetic-key', db)
            await cog.client.aclose()
            calls = []

            def respond(http_request, identity=identity, calls=calls):
                calls.append(json.loads(http_request.content))
                return httpx.Response(200, json=generation(identity))

            cog.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
            self.addAsyncCleanup(close_cog, cog)
            self.cogs[identity.key], self.channels[identity.key] = cog, channel
            self.members[identity.key], self.payloads[identity.key] = member, calls
            bots[identity.key] = bot
        self.router = TwinRouter(bots=bots, enabled=False)
        self.addAsyncCleanup(self.router.close)
        for bot in bots.values():
            bot.twin_router = self.router

    def message(self, identity_key, text, *, mentions=(), ident=1000):
        channel, member = self.channels[identity_key], self.members[identity_key]
        reply = NS(id=ident + (100 if identity_key == 'i401' else 200), channel=channel, reply=AsyncMock())
        return NS(id=ident, content=text, clean_content=text, channel=channel, guild=channel.guild,
                  author=member, raw_mentions=list(mentions), webhook_id=None, stickers=[],
                  attachments=[], embeds=[], reference=None, type=discord.MessageType.default,
                  created_at=datetime.now(timezone.utc), reply=AsyncMock(return_value=reply))

    async def test_crosswell_reply_comparison_answers_as_u2501_only(self):
        self.router.enabled=True
        self.router.client=NS(post=AsyncMock(side_effect=AssertionError('No CPU classification needed')),aclose=AsyncMock())
        messages=[]
        for key in ('i401','u2501'):
            msg=self.message(key,'我覺得你比401更酷')
            parent=NS(id=90,channel=msg.channel,author=NS(id=88,bot=True),content='直接說重點就好')
            msg.reference=NS(channel_id=10,message_id=90,resolved=parent)
            messages.append((key,msg))
        await asyncio.gather(*(self.cogs[key].on_message(msg) for key,msg in messages))
        self.assertEqual(len(self.payloads['i401']),0)
        self.assertEqual(len(self.payloads['u2501']),1)
        self.router.client.post.assert_not_awaited()

    async def test_wrong_recipient_returns_before_assets_memory_and_cloud(self):
        for identity_key, recipient_id in (('i401', 88), ('u2501', 99)):
            cog = self.cogs[identity_key]
            message = self.message(identity_key, f'<@{recipient_id}> 我平常喝無糖茶', mentions=[recipient_id])
            with patch.object(cog.assets, 'observe', wraps=cog.assets.observe) as assets, \
                    patch.object(cog, 'prepare_auto_memory', wraps=cog.prepare_auto_memory) as learning, \
                    patch.object(cog, 'capture_local_event', wraps=cog.capture_local_event) as events:
                await cog.on_message(message)
            assets.assert_not_called()
            learning.assert_not_called()
            events.assert_not_called()
            message.reply.assert_not_awaited()
            self.assertEqual(self.payloads[identity_key], [])
            self.assertEqual(cog.state.execute('SELECT COUNT(*) FROM requests').fetchone()[0], 0)

    async def test_same_source_both_get_two_real_independent_reply_flows(self):
        for cog in self.cogs.values():
            cog.understand_direct_chat = AsyncMock(side_effect=AssertionError('duplicate CPU inference'))
        messages = [self.message(key, '<@99> <@88> 你們都說說看', mentions=[99, 88])
                    for key in ('i401', 'u2501')]
        await asyncio.gather(*(self.cogs[key].on_message(message)
                               for key, message in zip(('i401', 'u2501'), messages)))
        for identity, message in zip((I401, U2501), messages):
            message.reply.assert_awaited_once()
            self.assertEqual(message.reply.await_args.args[0], f'{identity.name} 的獨立回答')
            payloads = self.payloads[identity.key]
            self.assertEqual(len(payloads), 1)
            self.assertTrue(payloads[0]['systemInstruction']['parts'][0]['text'].startswith(identity.persona))
            self.assertEqual(self.cogs[identity.key].state.execute('SELECT COUNT(*) FROM requests').fetchone()[0], 1)
            history = self.cogs[identity.key].current_chat_history(self.members[identity.key], self.channels[identity.key])
            self.assertIn(f'{identity.name} 的獨立回答', json.dumps(history, ensure_ascii=False))
        self.assertIsNot(self.cogs['i401'].state, self.cogs['u2501'].state)
        for cog in self.cogs.values():
            cog.understand_direct_chat.assert_not_awaited()

    async def test_401_existing_memory_does_not_reach_2501_generation_or_clear(self):
        fact = '習慣使用靜音紅軸鍵盤'
        i401, u2501 = self.cogs['i401'], self.cogs['u2501']
        i401.personal_memory.save_manual(1, 7, fact)
        message = self.message('u2501', '<@88> 你記得我平常用什麼鍵盤嗎？', mentions=[88])
        await u2501.on_message(message)
        sent = json.dumps(self.payloads['u2501'][0]['contents'], ensure_ascii=False)
        self.assertNotIn(fact, sent)
        self.assertEqual(u2501.personal_memory.entries(1, 7), [])
        u2501.personal_memory.clear(1, 7)
        self.assertEqual([entry.fact for entry in i401.personal_memory.entries(1, 7)], [fact])

    async def test_2501_named_song_request_invokes_music_without_cloud_answer(self):
        from bot.test_music_requests import RAIN, music_fixture
        cog=self.cogs['u2501']
        music=music_fixture(RAIN)
        cog.bot.get_cog=lambda name: music if name=='Music' else None
        from bot.services.chat_speech import ChatSpeechView
        view = ChatSpeechView(NS(), NS(id=10), identity_key='u2501')
        cog.speech_view=Mock(return_value=view)
        message=self.message('u2501','2501，我想點youtube的雨愛')
        await cog.on_message(message)
        music.enqueue_from_chat.assert_awaited_once_with(message.author, message.channel, RAIN.url,
                                                        expected_voice_channel=music.chat_voice_channel.return_value)
        message.reply.assert_awaited_once()
        self.assertIn('已加入播放清單',message.reply.await_args.args[0])
        self.assertIsNone(message.reply.await_args.kwargs['view'])
        self.assertEqual(view.children, [])
        self.assertEqual(self.payloads['u2501'],[])

    async def test_2501_recommends_without_playback_then_resolves_bare_followup(self):
        from bot.test_music_requests import MUSE, TRAILER, music_fixture
        cog = self.cogs['u2501']
        music = music_fixture(TRAILER, MUSE)
        cog.bot.get_cog = lambda name: music if name == 'Music' else None
        cog.speech_view = Mock(return_value=None)
        await cog.client.aclose()
        plans = []

        def respond(request):
            plans.append(json.loads(request.content))
            text = json.dumps({'action': 'recommend', 'title': 'Hysteria', 'artist': 'Muse'})
            return httpx.Response(200, json={'candidates': [{'content': {'parts': [{'text': text}]}}]})

        cog.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        recommendation = self.message('u2501', '2501 那你給我推薦一首搖滾樂吧 咖啡先放一放')
        await cog.on_message(recommendation)
        self.assertIn('Hysteria', recommendation.reply.await_args.args[0])
        music.enqueue_from_chat.assert_not_awaited()
        followup = self.message('u2501', '播放它', ident=2000)
        await cog.on_message(followup)
        self.assertIn('已加入播放清單', followup.reply.await_args.args[0])
        music.enqueue_from_chat.assert_awaited_once_with(followup.author, followup.channel, MUSE.url,
                                                        expected_voice_channel=music.chat_voice_channel.return_value)
        self.assertEqual(len(plans), 1)
        self.assertEqual(set(plans[0]['generationConfig']['responseJsonSchema']['required']), {'action', 'title', 'artist'})
        self.assertEqual(len(plans[0]['contents']), 1)

    async def test_2501_reply_to_unresolved_song_can_find_and_enqueue_highest_viewed_version(self):
        from bot.test_music_requests import AMANO, AMANO_ALBUM, music_fixture
        cog = self.cogs['u2501']
        music = music_fixture()
        cog.bot.get_cog = lambda name: music if name == 'Music' else None
        cog.speech_view = Mock(return_value=None)
        initial = self.message('u2501', '2501我想聽天之弱~~~')
        await cog.on_message(initial)
        self.assertIn('找不到能核對', initial.reply.await_args.args[0])
        parent = initial.reply.return_value
        parent.author = cog.bot.user
        parent.content = initial.reply.await_args.args[0]
        music.resolver.search_music.return_value = (AMANO_ALBUM, AMANO)
        followup = self.message('u2501', '我也不確定，可以幫我找播放次數最高的播放嗎？', ident=2000)
        followup.type = discord.MessageType.reply
        followup.reference = NS(channel_id=10, message_id=parent.id, resolved=parent)
        await cog.on_message(followup)
        self.assertIn('已加入播放清單', followup.reply.await_args.args[0])
        music.enqueue_from_chat.assert_awaited_once_with(followup.author, followup.channel, AMANO.url,
                                                        expected_voice_channel=music.chat_voice_channel.return_value)
        self.assertEqual(self.payloads['u2501'], [])

    async def test_both_roles_share_sticker_learning_and_budget_but_not_personal_state(self):
        from bot.services.shared_stickers import SharedStickerStore
        from bot.services.sticker_learning import StickerLearning
        from bot.test_sticker_learning import png
        with tempfile.TemporaryDirectory() as folder:
            store=SharedStickerStore(Path(folder)/'stickers.sqlite3')
            self.addCleanup(store.close)
            calls=[]
            for key,cog in self.cogs.items():
                store.migrate(key,cog.state)
                cog.shared_stickers=store
                cog.assets=store.catalog
                cog.asset_learning=StickerLearning(cog)
                cog.asset_learning.download=AsyncMock(return_value=png())
                self.channels[key].permissions_for=lambda member:NS(view_channel=True,read_message_history=True,manage_channels=True)
                await cog.client.aclose()
                def respond(request):
                    calls.append(request)
                    contents=json.loads(request.content)['contents']
                    ident=contents[0]['parts'][0]['text'].split('=')[1]
                    value={'assets':[{'asset_id':ident,'description':'共用描述','ocr':''}]}
                    return httpx.Response(200,json={'candidates':[{'finishReason':'STOP','content':{'parts':[{'text':json.dumps(value)}]}}]})
                cog.client=httpx.AsyncClient(transport=httpx.MockTransport(respond))
            for index,key in enumerate(('i401','u2501','i401')):
                cog=self.cogs[key]
                message=self.message(key,f'<:shared:{500+index}>',ident=2000+index)
                cog.assets.observe(message)
                await cog.asset_learning.learn(message.guild,message.channel,message.author,kind='emoji',ident=500+index)
            self.assertEqual(len(calls),2)
            self.assertEqual(self.cogs['i401'].asset_learning.remaining(),0)
            self.assertEqual(self.cogs['u2501'].asset_learning.remaining(),0)
            self.assertEqual(self.cogs['u2501'].assets.get(1,'emoji',500)['description'],'共用描述')
            self.assertEqual(self.cogs['i401'].assets.get(1,'emoji',501)['description'],'共用描述')
            self.assertIsNot(self.cogs['i401'].state,self.cogs['u2501'].state)


class TwinStartupIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_main_startup_wires_both_real_clients_without_discord_login(self):
        settings = NS(command_prefix='/', music_bot_token='synthetic-music-token', voice_bot_token='synthetic-voice-token',
                      music_bot_activity_type='playing', music_bot_activity_name='',
                      voice_bot_activity_type='listening', voice_bot_activity_name='', web_tts_enabled=False)
        for enabled in ('true', 'false'):
            started = {}

            async def start(bot, token, display_name, *, role):
                self.assertEqual(role, 'music' if bot.service_role == 'music-management' else 'voice')
                with patch.object(bot, 'load_extension', new=AsyncMock()) as load, \
                        patch.object(bot.tree, 'sync', new=AsyncMock(return_value=[])):
                    await bot.setup_hook()
                    started[bot.service_role] = (bot, [call.args[0] for call in load.await_args_list])

            with self.subTest(enabled=enabled), patch.dict(os.environ, {
                'U2501_AI_ENABLED': enabled, 'LOCAL_REPLY_JUDGE_MODE': 'off',
            }), patch.object(entrypoint, 'load_settings', return_value=settings), \
                    patch.object(entrypoint, 'load_key_specs', return_value=['synthetic-key']), \
                    patch.object(entrypoint, 'start_bot', new=start), \
                    patch.object(entrypoint, 'WebTTSServer', return_value=NS(start=AsyncMock(), stop=AsyncMock())):
                await entrypoint.main()
            music, music_loaded = started['music-management']
            voice, voice_loaded = started['voice-service']
            self.assertIsInstance(music.channel_silence, entrypoint.ChannelSilence)
            self.assertIs(music.channel_silence, voice.channel_silence)
            with self.assertRaises(sqlite3.ProgrammingError):
                music.channel_silence.connection.execute('SELECT 1')
            self.assertEqual(get_identity(music), U2501)
            self.assertEqual(get_identity(voice), I401)
            self.assertNotEqual(get_identity(music).state_file, get_identity(voice).state_file)
            self.assertEqual(I401.state_file.name, 'gemini_chat.sqlite3')
            self.assertEqual(U2501.state_file.name, 'u2501_chat.sqlite3')
            self.assertIn('bot.cogs.music', music_loaded)
            self.assertIn('bot.cogs.tts', voice_loaded)
            self.assertIn('bot.cogs.gemini_chat', voice_loaded)
            self.assertEqual('bot.cogs.gemini_chat' in music_loaded, enabled == 'true')
            self.assertEqual('bot.cogs.tts' in music_loaded, enabled == 'true')
            self.assertEqual(music.intents.message_content, enabled == 'true')
            self.assertTrue(voice.intents.message_content)
            self.assertIs(music.twin_router, voice.twin_router)
            self.assertIs(music.twin_consultations, voice.twin_consultations)

    async def test_extension_setup_preserves_old_401_database_and_initializes_new_2501_separately(self):
        with tempfile.TemporaryDirectory() as directory:
            identities = [replace(identity, state_file=Path(directory) / identity.state_file.name)
                          for identity in (I401, U2501)]
            old_db = sqlite3.connect(identities[0].state_file)
            PersonalMemory(old_db).save_manual(1, 7, '平常喜歡無糖紅茶')
            old_db.close()
            cogs = []
            try:
                for identity in identities:
                    bot = NS(chat_identity=identity, user=NS(id=99 if identity.key == 'i401' else 88),
                             add_cog=AsyncMock(side_effect=cogs.append))
                    with patch.dict(os.environ, {'DEEPSEEK_FALLBACK_ENABLED': 'false', 'LOCAL_REPLY_JUDGE_MODE': 'off'}), \
                            patch.object(gemini_chat, 'load_key_specs', return_value='synthetic-key'):
                        await gemini_chat.setup(bot)
                self.assertEqual([entry.fact for entry in cogs[0].personal_memory.entries(1, 7)], ['平常喜歡無糖紅茶'])
                self.assertEqual(cogs[1].personal_memory.entries(1, 7), [])
                cogs[1].personal_memory.save_manual(1, 7, '習慣喝無糖烏龍茶')
                self.assertEqual([entry.fact for entry in cogs[0].personal_memory.entries(1, 7)], ['平常喜歡無糖紅茶'])
                self.assertEqual([entry.fact for entry in cogs[1].personal_memory.entries(1, 7)], ['習慣喝無糖烏龍茶'])
                for cog, identity in zip(cogs, identities):
                    database = cog.state.execute('PRAGMA database_list').fetchone()[2]
                    self.assertEqual(Path(database), identity.state_file)
            finally:
                for cog in cogs:
                    await close_cog(cog)


if __name__ == '__main__':
    unittest.main()
