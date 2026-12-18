import asyncio
import io
import json
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import httpx
from PIL import Image
from bot import test_local_judge_integration as fixtures
from bot.services.sticker_learning import normalize_image,CATALOG_REQUEST
from bot.cogs.gemini_chat import GeminiChat


def png():
    image=Image.new('RGB',(32,32),'red');stream=io.BytesIO();image.save(stream,format='PNG');return stream.getvalue()

class StaticDecodeTests(unittest.TestCase):
    def test_static_decode_and_animation_rejection(self):
        self.assertTrue(normalize_image(png()).startswith(b'\x89PNG'))
        frames=[Image.new('RGB',(10,10),c) for c in ('red','blue')]
        stream=io.BytesIO();frames[0].save(stream,format='GIF',save_all=True,append_images=frames[1:])
        with self.assertRaises(ValueError):normalize_image(stream.getvalue())
    def test_invalid_and_large_input_rejected(self):
        for data in (b'not image',b'x'*(1024*1024+1)):
            with self.assertRaises((ValueError,OSError)):normalize_image(data)

class StickerLearningTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixtures.LocalJudgeIntegrationTests.asyncSetUp
    asyncTearDown=fixtures.LocalJudgeIntegrationTests.asyncTearDown
    history=fixtures.LocalJudgeIntegrationTests.history
    message=fixtures.LocalJudgeIntegrationTests.message
    async def prepare(self):
        self.permissions.manage_channels=True
        msg=self.message('<:face:123>');msg.author.guild=self.guild;self.cog.assets.observe(msg)
        self.cog.asset_learning.download=AsyncMock(return_value=png())
        self.calls=[];self.result={'assets':[{'asset_id':'emoji:123','description':'紅色方塊','ocr':''}]}
        async def respond(req):
            self.calls.append(req)
            text=json.dumps(self.result)
            if req.url.host=='api.deepseek.com':
                return httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':text}}],
                    'usage':{'prompt_tokens':10,'total_tokens':30}})
            return httpx.Response(200,json={'candidates':[{'finishReason':'STOP','content':{'parts':[{'text':text}]}}],
                'usageMetadata':{'promptTokenCount':10,'totalTokenCount':30}})
        self.cog.client=httpx.AsyncClient(transport=httpx.MockTransport(respond))
        return msg
    async def learn(self,msg):return await self.cog.asset_learning.learn(self.guild,self.channel,msg.author)
    async def test_explicit_learn_one_caption_then_reuse_no_new_request(self):
        msg=await self.prepare();await self.learn(msg)
        self.assertEqual(self.cog.assets.get(1,'emoji',123)['state'],'ready')
        self.assertEqual(self.cog.asset_learning.remaining(),1)
        await self.learn(msg);self.assertEqual(len(self.calls),1)
        self.assertEqual(self.cog.proactive_usage(self.cog.history.clock(),4)[0],0)
    async def test_unknown_observation_does_not_invoke_network(self):
        msg=await self.prepare();self.cog.assets.observe(msg);self.assertFalse(self.calls)
        self.cog.asset_learning.download.assert_not_awaited()
    async def test_two_actual_attempts_cap_prevents_third(self):
        msg=await self.prepare();self.result={'assets':[]}
        await self.learn(msg);await self.learn(msg);result=await self.learn(msg)
        self.assertEqual(len(self.calls),2);self.assertIn('已用完',result)
        self.assertEqual(self.cog.assets.get(1,'emoji',123)['state'],'failed')
    async def test_download_failure_never_spends_api_budget(self):
        msg=await self.prepare();self.cog.asset_learning.download.side_effect=ValueError('not_static')
        await self.learn(msg);self.assertFalse(self.calls);self.assertEqual(self.cog.asset_learning.remaining(),2)
    async def test_model_cannot_assign_a_different_asset_id(self):
        msg=await self.prepare();self.result['assets'][0]['asset_id']='emoji:999'
        await self.learn(msg);self.assertEqual(self.cog.assets.get(1,'emoji',123)['state'],'failed')
    async def test_forced_deepseek_uses_same_global_daily_cap(self):
        msg=await self.prepare();self.cog.gemini.routing.set(1,10,'deepseek',7)
        self.cog.gemini.deepseek.enabled=True;self.cog.gemini.deepseek.key='synthetic-key';self.cog.gemini.deepseek.daily_limit=0
        await self.learn(msg);self.assertFalse(self.calls)
    async def test_deepseek_build_accounted_in_daily_pool(self):
        msg=await self.prepare();self.cog.gemini.routing.set(1,10,'deepseek',7)
        self.cog.gemini.deepseek.enabled=True;self.cog.gemini.deepseek.key='synthetic-key'
        await self.learn(msg);self.assertEqual(self.cog.gemini.deepseek.usage()[0],1)
        self.assertEqual(self.cog.assets.get(1,'emoji',123)['description'],'紅色方塊')
    async def test_late_model_result_never_overwrites_admin(self):
        msg=await self.prepare();entered=asyncio.Event();release=asyncio.Event()
        async def respond(req):
            entered.set();await release.wait()
            return httpx.Response(200,json={'candidates':[{'content':{'parts':[{'text':json.dumps(self.result)}]}}]})
        await self.cog.client.aclose();self.cog.client=httpx.AsyncClient(transport=httpx.MockTransport(respond))
        task=asyncio.create_task(self.learn(msg));await asyncio.wait_for(entered.wait(),2)
        self.cog.assets.correct(self.guild,'emoji',123,'人工修正',destination=self.channel,member=msg.author)
        duplicate=await self.learn(msg);self.assertIn('進行中',duplicate)
        release.set();await task
        self.assertEqual(self.cog.assets.get(1,'emoji',123)['description'],'人工修正')
    async def test_revoked_permission_during_http_blocks_write(self):
        msg=await self.prepare()
        async def respond(req):
            self.permissions.view_channel=False
            return httpx.Response(200,json={'candidates':[{'content':{'parts':[{'text':json.dumps(self.result)}]}}]})
        await self.cog.client.aclose();self.cog.client=httpx.AsyncClient(transport=httpx.MockTransport(respond))
        await self.learn(msg)
        self.assertNotEqual(self.cog.assets.get(1,'emoji',123)['state'],'ready')
    async def test_command_changes_require_management(self):
        msg=await self.prepare()
        interaction=NS(permissions=NS(manage_channels=True, manage_guild=False),response=NS(send_message=AsyncMock()))
        await self.cog.sticker_commands.dispatch(interaction,'learn')
        self.assertIn('管理伺服器',interaction.response.send_message.await_args.args[0]);self.assertFalse(self.calls)

    async def assert_invalid_provider_envelopes(self, payloads, *, deepseek=False):
        msg=await self.prepare()
        if deepseek:
            self.cog.gemini.routing.set(1,10,'deepseek',7)
            self.cog.gemini.deepseek.enabled=True
            self.cog.gemini.deepseek.key='synthetic-key'
        for payload in payloads:
            with self.subTest(payload=payload):
                # Isolated fixture only: each malformed attempt gets its own
                # fresh local budget, while the assertion verifies it costs one.
                with self.cog.state:
                    self.cog.state.execute('DELETE FROM requests')
                await self.cog.client.aclose()
                calls=[]
                async def respond(request):
                    calls.append(request)
                    return httpx.Response(200,content=json.dumps(payload).encode(),headers={'Content-Type':'application/json'})
                self.cog.client=httpx.AsyncClient(transport=httpx.MockTransport(respond))
                result=await self.learn(msg)
                self.assertIn('沒有取得完整可靠的描述',result)
                self.assertEqual(len(calls),1)
                self.assertEqual(self.cog.history.request_usage(self.cog.history.clock(),CATALOG_REQUEST,86400)[0],1)
                row=self.cog.assets.get(1,'emoji',123)
                self.assertEqual(row['state'],'failed')
                self.assertEqual(row['description'],'')

    async def test_invalid_gemini_http200_envelopes_fail_once_without_partial_caption(self):
        await self.assert_invalid_provider_envelopes([
            None, [], 0,
            {'usageMetadata':[]}, {'usageMetadata':{'promptTokenCount':{}}},
            {'usageMetadata':{'totalTokenCount':True}},
            {'promptFeedback':[]}, {'promptFeedback':'wrong'},
            {'candidates':{}}, {'candidates':[[]]},
            {'candidates':[{'finishReason':[]}]},
            {'candidates':[{'content':None}]},
            {'candidates':[{'content':{'parts':None}}]},
            {'candidates':[{'content':{'parts':[None]}}]},
            {'candidates':[{'content':{'parts':[{'text':[]} ]}}]},
            {'candidates':[{'content':{'parts':[{'text':'{}','thought':'false'}]}}]},
        ])

    async def test_invalid_deepseek_http200_envelopes_fail_once_without_partial_caption(self):
        await self.assert_invalid_provider_envelopes([
            None, [], {'usage':[]}, {'usage':{'prompt_tokens':{}}},
            {'usage':{'total_tokens':-1}}, {'choices':{}}, {'choices':[[]]},
            {'choices':[{'finish_reason':'stop','message':None}]},
            {'choices':[{'finish_reason':'stop','message':[]}]},
            {'choices':[{'finish_reason':'stop','message':{'content':[]}}]},
            {'choices':[{'finish_reason':'stop','message':{'content':''}}]},
        ],deepseek=True)
