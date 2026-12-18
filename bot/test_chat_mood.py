"""State, provider contract, real reply routes and read-only inspection."""
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import httpx

from bot.services.chat_mood import ChatMood, delivered_mood, apply_speech_style
from bot.services.chat_types import EventRequest
from bot.services.gemini_request import GeminiRequestBuilder
from bot.services.gemini_response import GeminiResponseDecoder
from bot.services.openai_chat import strict_schema
from bot.services.deepseek_contract import compact_schema, expand_schema
from bot.web_memory import MemoryInspector
from bot import test_twin_integration as fixtures
from bot import test_wake_chat as wake_fixtures
from bot import test_chat_speech_rejection as speech_fixtures


TEXT = '剛才那段配音太好笑了！'
JOY = dict(emotion='joy',cause='humor',target='group',intensity='high',evidence='太好笑了')


class MoodStateTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.now = 1000.
        self.mood = ChatMood(self.db,clock=lambda:self.now)

    def apply(self, source=100, channel=10, user=7, guild=1, proposal=JOY):
        return self.mood.apply(guild,channel,source,source+500,user,TEXT,proposal)

    def test_independent_guild_and_role_and_cross_channel(self):
        other = sqlite3.connect(':memory:')
        self.addCleanup(other.close)
        with other:
            sister = ChatMood(other,identity='u2501',clock=lambda:self.now)
            self.assertTrue(self.apply())
            self.assertEqual(sister.current(1)['valence'],0)
            self.assertEqual(self.mood.current(2)['valence'],0)
            old = self.mood.current(1)['valence']
            self.assertTrue(self.apply(source=101,channel=20,user=8))
            self.assertGreater(self.mood.current(1)['valence'],old)
            self.assertEqual(self.db.execute('SELECT DISTINCT guild_id FROM chat_mood').fetchall(),[(1,)])
            self.assertEqual(self.db.execute('SELECT source_channel_id FROM chat_mood_history ORDER BY id').fetchall(),
                             [(10,),(20,)])

    def test_decay_and_restart_preserve_both_axes_and_instant_emotion(self):
        self.apply()
        before = self.mood.current(1)
        self.now+=600
        reopened=ChatMood(self.db,clock=lambda:self.now)
        after=reopened.current(1)
        self.assertAlmostEqual(after['arousal'],before['arousal']/2)
        self.assertAlmostEqual(after['valence'],before['valence']*2**(-1/3))
        self.assertLess(after['intensity'],before['intensity'])
        self.now+=18000
        self.assertEqual(reopened.current(1)['label'],'平常')
        self.assertIsNone(reopened.current(1)['emotion'])

    def test_repeated_events_deduplicate_and_bound(self):
        self.assertTrue(self.apply())
        self.assertFalse(self.apply(channel=20))
        self.assertFalse(self.apply(source=101,channel=20))
        for source in range(102,122):
            self.now+=61
            self.assertTrue(self.apply(source=source))
        self.assertLessEqual(self.mood.current(1)['valence'],1)
        self.assertLessEqual(self.mood.current(1)['arousal'],1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM chat_mood_history').fetchone()[0],21)
        self.assertNotIn('太好笑了',str(self.db.execute('SELECT * FROM chat_mood_history').fetchall()))

    def test_invalid_evidence_enum_and_null_cannot_change_state(self):
        for proposal in (None,{},dict(JOY,evidence='別人的話'),dict(JOY,emotion='reprogram'),
                         dict(JOY,intensity=1),dict(JOY,target=[])):
            self.assertFalse(self.apply(proposal=proposal))
        self.assertIsNone(self.mood.current(1)['updated_at'])

    def test_only_delivered_valid_request_is_committed_once(self):
        chat=NS(mood=self.mood,event_request_still_visible=Mock(return_value=False))
        request=EventRequest(1,10,100,TEXT,[],True,memory_user_id=7,mood_update=JOY)
        self.assertFalse(delivered_mood(chat,request,101))
        self.assertIsNone(request.mood_update)
        chat.event_request_still_visible.return_value=True
        request.mood_update=JOY
        self.assertTrue(delivered_mood(chat,request,101))
        self.assertFalse(delivered_mood(chat,request,101))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM chat_mood_history').fetchone()[0],1)

    def test_proactive_source_cannot_use_batch_past_message_as_evidence(self):
        chat=NS(mood=self.mood,event_request_still_visible=Mock(return_value=True))
        request=EventRequest(1,10,100,TEXT+'\n嗯',[],True,memory_user_id=7,
                             mood_source_text='嗯',mood_update=JOY)
        self.assertFalse(delivered_mood(chat,request,101))

    def test_retention_and_read_never_refresh(self):
        self.apply()
        self.now+=31*86400
        self.mood.purge()
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM chat_mood_history').fetchone()[0],0)
        self.assertEqual(self.mood.current(1)['updated_at'],1000.)
        self.assertEqual(self.mood.current(1)['label'],'平常')

    def test_role_profiles_are_subtly_different(self):
        other=sqlite3.connect(':memory:')
        self.addCleanup(other.close)
        sister=ChatMood(other,identity='u2501',clock=lambda:self.now)
        self.apply()
        sister.apply(1,10,100,600,7,TEXT,JOY)
        self.assertLess(sister.current(1)['arousal'],self.mood.current(1)['arousal'])
        self.now+=600
        self.assertGreater(sister.current(1)['valence'],self.mood.current(1)['valence'])


class MoodReplyTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.TwinChatIntegrationTests.asyncSetUp
    message=fixtures.TwinChatIntegrationTests.message

    async def install_reply(self,key,*,proposal=JOY,style='lively',reply='真的太好笑了！'):
        cog=self.cogs[key]
        await cog.client.aclose()
        def respond(req):
            self.payloads[key].append(json.loads(req.content))
            payload=fixtures.generation(cog.identity)
            part=payload['candidates'][0]['content']['parts'][0]
            value=json.loads(part['text'])
            value.update(reply=reply,mood_update=proposal,speech_style=style,mood_sticker_id='123')
            part['text']=json.dumps(value,ensure_ascii=False)
            return httpx.Response(200,json=payload)
        cog.client=httpx.AsyncClient(transport=httpx.MockTransport(respond))

    async def test_real_direct_reply_commits_role_state_and_next_channel_uses_it(self):
        await self.install_reply('i401')
        cog=self.cogs['i401']
        first=self.message('i401','<@99> '+TEXT,mentions=[99])
        await cog.on_message(first)
        first.reply.assert_awaited_once()
        self.assertGreater(cog.mood.current(1)['valence'],0)
        self.assertEqual(self.cogs['u2501'].mood.current(1)['valence'],0)
        self.assertEqual(cog.relationships.profile(1,7)[0],50)
        self.assertEqual(cog.state.execute('SELECT COUNT(*) FROM chat_mood_history').fetchone()[0],1)
        guild=first.guild
        another=fixtures.Channel(20)
        another.guild=guild
        guild.get_channel_or_thread=lambda ident: {10:first.channel,20:another}.get(ident)
        self.channels['i401']=another
        self.members['i401']=NS(id=8,bot=False,guild=guild,display_name='乙',name='second')
        await self.install_reply('i401',proposal=None,style='normal')
        second=self.message('i401','<@99> 你在嗎？',mentions=[99],ident=2000)
        await cog.on_message(second)
        prompt=self.payloads['i401'][-1]['systemInstruction']['parts'][0]['text']
        self.assertIn('自身心情',prompt)
        self.assertIn('興奮',prompt)
        self.assertEqual(cog.state.execute('SELECT COUNT(*) FROM chat_mood_history').fetchone()[0],1)

    async def test_two_real_roles_can_react_to_same_event_independently(self):
        await self.install_reply('i401')
        await self.install_reply('u2501',proposal=dict(JOY,emotion='amusement',intensity='low'))
        for key in ('i401','u2501'):
            message=self.message(key,'<@99> <@88> '+TEXT,mentions=[99,88])
            await self.cogs[key].on_message(message)
            self.assertEqual(self.cogs[key].state.execute('SELECT COUNT(*) FROM chat_mood_history').fetchone()[0],1)
        self.assertGreater(self.cogs['i401'].mood.current(1)['valence'],self.cogs['u2501'].mood.current(1)['valence'])

    async def test_model_skip_never_updates_after_status_notice(self):
        await self.install_reply('i401',reply='SKIP')
        message=self.message('i401','<@99> '+TEXT,mentions=[99])
        await self.cogs['i401'].on_message(message)
        self.assertIsNone(self.cogs['i401'].mood.current(1)['updated_at'])

    async def test_proactive_reply_commits_only_when_sent(self):
        cog=self.cogs['i401']
        cog.proactive_channels.add(10)
        cog.proactive.random_source=lambda:0.0
        cog.proactive_budget_available=Mock(return_value=True)
        await self.install_reply('i401',reply='SKIP')
        first=self.message('i401',TEXT,ident=1000)
        await cog.reply_proactively(first,TEXT,before=first)
        first.reply.assert_not_awaited()
        self.assertIsNone(cog.mood.current(1)['updated_at'])
        await self.install_reply('i401')
        second=self.message('i401',TEXT,ident=2000)
        await cog.reply_proactively(second,TEXT,before=second)
        second.reply.assert_awaited_once()
        self.assertGreater(cog.mood.current(1)['valence'],0)

    async def test_unsent_answer_does_not_apply_mood(self):
        await self.install_reply('i401')
        message=self.message('i401','<@99> '+TEXT,mentions=[99])
        message.reply.side_effect=RuntimeError('synthetic delivery failure')
        with self.assertRaises(RuntimeError):
            await self.cogs['i401'].on_message(message)
        self.assertIsNone(self.cogs['i401'].mood.current(1)['updated_at'])

    async def test_available_sticker_selection_and_media_read_only(self):
        await self.install_reply('i401')
        cog=self.cogs['i401']
        message=self.message('i401','<@99> '+TEXT,mentions=[99])
        sticker=NS(id=123,name='笑',description='開心',emoji='😆',available=True)
        message.guild.stickers=[sticker,NS(id=124,name='停用',available=False)]
        await cog.on_message(message)
        self.assertEqual(message.reply.await_args.kwargs['stickers'],[sticker])
        schema=self.payloads['i401'][-1]['generationConfig']['responseJsonSchema']
        self.assertEqual(schema['properties']['mood_sticker_id']['enum'],['none','123'])
        builder=GeminiRequestBuilder(cog.persona,cog.relationships,identity=cog.identity,mood=cog.mood)
        request=EventRequest(1,10,200,TEXT,[],False)
        prepared=builder.build([{'role':'user','parts':[{'text':TEXT}]}],event_request=request)
        self.assertFalse(prepared.learn_mood)
        self.assertIn('自身心情',prepared.payload['systemInstruction']['parts'][0]['text'])

    async def test_provider_schema_and_speech_style(self):
        cog=self.cogs['i401']
        req=EventRequest(1,10,100,TEXT,[],True,memory_user_id=7)
        prepared=GeminiRequestBuilder(cog.persona,cog.relationships,mood=cog.mood).build(
            [{'role':'user','parts':[{'text':TEXT}]}],event_request=req)
        schema=prepared.payload['generationConfig']['responseJsonSchema']
        self.assertTrue(prepared.learn_mood)
        self.assertIn('mood_update',strict_schema(schema)['required'])
        self.assertEqual(expand_schema(compact_schema(schema)),schema)
        value=dict(reply='很開心！',mood_update=JOY,speech_style='lively')
        payload={'candidates':[{'content':{'parts':[{'text':json.dumps(value)}]}}]}
        GeminiResponseDecoder(Mock()).decode(payload,1,prepared,req)
        view=NS(tempo=1.0)
        apply_speech_style(view,req)
        self.assertEqual(view.tempo,1.05)
        self.assertIsNone(cog.mood.current(1)['updated_at'])


class MoodVoiceTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=wake_fixtures.WakeChatTests.asyncSetUp
    reply=wake_fixtures.WakeChatTests.reply

    async def test_wake_reply_writes_mood_after_delivery_and_uses_voice_tempo(self):
        db=sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        self.chat.mood=ChatMood(db)
        async def generate(*args,**kwargs):
            request=kwargs['event_request']
            request.memory_user_id=7
            request.mood_update=JOY
            request.speech_style='lively'
            return '剛剛好開心！'
        self.chat.generate.side_effect=generate
        async def send(*args,**kwargs):
            self.assertIsNone(self.chat.mood.current(1)['updated_at'])
            return self.message
        self.channel.send.side_effect=send
        result=await self.reply(TEXT)
        self.assertEqual(result.outcome,'completed')
        self.assertGreater(self.chat.mood.current(1)['valence'],0)
        self.assertEqual(self.tts.speak_from_chat.await_args.kwargs['tempo'],1.05)


class MoodSpeechPlaybackTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=speech_fixtures.SpeechRejectionTests.asyncSetUp
    audio=speech_fixtures.SpeechRejectionTests.audio

    async def test_tempo_is_local_to_chat_audio_and_manual_tts_keeps_default(self):
        self.speech.tts.synthesize.side_effect=[self.audio('chat.wav'),self.audio('manual.wav')]
        with patch('bot.application.speech.discord.FFmpegPCMAudio',side_effect=[
                speech_fixtures.Frames(1000),speech_fixtures.Frames(1000)]) as decoder:
            for tempo in (1.05,1.0):
                await self.application.speak(self.voice,self.guild,self.channel,'測試朗讀',tempo=tempo)
                self.voice.source.read()
                self.voice.source.cleanup()
                del self.voice.source
            self.assertEqual(decoder.call_args_list[0].kwargs['options'],'-af atempo=1.05')
            self.assertNotIn('options',decoder.call_args_list[1].kwargs)


class MoodInspectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_readonly_endpoint_selects_role_and_guild_and_reports_history(self):
        with tempfile.TemporaryDirectory() as folder:
            paths={key:Path(folder)/f'{key}.sqlite3' for key in ('i401','u2501')}
            for key,path in paths.items():
                conn=sqlite3.connect(path)
                mood=ChatMood(conn,identity=key)
                if key=='i401':
                    mood.apply(1,10,100,900,7,TEXT,JOY)
                    mood.apply(2,20,200,901,8,TEXT,dict(JOY,emotion='sadness'))
                conn.close()
            before={key:path.read_bytes() for key,path in paths.items()}
            bot=NS(guilds=[NS(id=1,name='甲',channels=[],threads=[]),NS(id=2,name='乙',channels=[],threads=[])])
            inspector=MemoryInspector(bot,paths['i401'],sources={key:(bot,path) for key,path in paths.items()})
            app=web.Application()
            inspector.register(app)
            async with TestClient(TestServer(app)) as client:
                for role,guild,expected in [('i401',1,1),('i401',2,-1),('u2501',1,0)]:
                    response=await client.get('/api/memory/mood',params={'bot':role,'guild':guild,'hours':1})
                    self.assertEqual(response.status,200)
                    body=await response.json()
                    self.assertEqual(body['guild_id'],str(guild))
                    self.assertEqual(body['bot']['key'],role)
                    self.assertEqual((body['state']['valence']>0)-(body['state']['valence']<0),expected)
                    self.assertEqual(len(body['history']),int(expected!=0))
                    if expected:
                        self.assertIsInstance(body['history'][0]['source_message_id'],str)
                for route in ['/memory','/memory-mood.js']:
                    response=await client.get(route)
                    self.assertEqual(response.status,200)
                response=await client.get('/api/memory/mood?bot=i401&guild=invalid')
                self.assertEqual(response.status,400)
            self.assertEqual({key:path.read_bytes() for key,path in paths.items()},before)
