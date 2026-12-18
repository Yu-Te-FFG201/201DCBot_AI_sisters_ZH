from base64 import b64encode
import json
import os
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from bot.cogs.gemini_chat import GeminiChat
from bot.services.adaptive_persona import AdaptivePersona
from bot.services.chat_identity import I401, U2501
from bot.services.chat_relationships import ChatRelationships
from bot.services.chat_types import EventRequest
from bot.services.conversation_store import ConversationStore
from bot.services.gemini_client import GeminiClient, REQUEST_BUDGETS, WatchQuotaExhausted
from bot.services.gemini_keys import KeyPoolUnavailable
from bot.services.openai_chat import API_URL, DEFAULT_MODEL, OpenAIUnavailable


TURN = {'role': 'user', 'parts': [{'text': '工作坊延到星期三'}]}
NOW = 1_800_000_000.0


def completed(text, *, kind='output_text'):
    return {
        'status': 'completed',
        'output': [
            {'type': 'reasoning', 'summary': []},
            {'type': 'message', 'role': 'assistant', 'status': 'completed',
             'content': [{'type': kind, 'text': text}]},
        ],
        'usage': {'input_tokens': 15, 'total_tokens': 23},
    }


class OpenAIChatTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        env = patch.dict(os.environ, {'OPENAI_API_KEY':'fixture-openai', 'OPENAI_MODEL':'',
                                      'CHAT_PROVIDER':'auto', 'DEEPSEEK_API_KEY':''})
        env.start()
        self.addCleanup(env.stop)
        self.requests = []
        self.openai_status = 200
        self.openai_body = completed('知道了')

    def respond(self, request):
        self.requests.append(request)
        if request.url.host == 'api.deepseek.com':
            self.assertEqual(request.headers['Authorization'], 'Bearer fixture-deepseek')
            self.assertNotIn('x-goog-api-key', request.headers)
            return httpx.Response(200, json={'choices': [
                {'finish_reason':'stop', 'message':{'content':'DeepSeek 回覆'}}
            ]})
        if str(request.url) == API_URL:
            self.assertEqual(request.headers['Authorization'], 'Bearer fixture-openai')
            self.assertNotIn('x-goog-api-key', request.headers)
            return httpx.Response(self.openai_status, json=self.openai_body)
        self.assertEqual(request.headers['x-goog-api-key'], 'fixture-gemini')
        self.assertNotIn('Authorization', request.headers)
        return httpx.Response(200, json={
            'candidates': [{'content': {'parts': [{'text': 'Gemini 回覆'}]}}],
        })

    async def make_client(self, identity=I401, *, gemini=True):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        store = ConversationStore(db)
        chat = GeminiClient('fixture-gemini' if gemini else [], store, AdaptivePersona(db),
                            ChatRelationships(db), identity=identity, clock=lambda: NOW)
        await chat.client.aclose()
        chat.client = httpx.AsyncClient(transport=httpx.MockTransport(self.respond))
        self.addAsyncCleanup(chat.close)
        return chat, db

    async def test_default_openai_without_gemini_preserves_each_identity_and_image(self):
        for identity in (I401, U2501):
            chat, db = await self.make_client(identity, gemini=False)
            history = [{'role':'model', 'parts':[{'text':'先前的回答'}]}, TURN]
            image = {'inlineData': {'mimeType':'image/png', 'data':b64encode(b'fixture').decode()}}
            self.assertEqual(await chat.generate(history, context='仍可引用的上下文',
                                                 image=image, high_resolution=True), '知道了')
            body = json.loads(self.requests[-1].content)
            self.assertEqual(body['model'], DEFAULT_MODEL)
            self.assertTrue(body['instructions'].startswith(identity.persona))
            self.assertIs(body['store'], False)
            self.assertEqual(body['reasoning'], {'effort':'none'})
            self.assertEqual(body['input'][0], {'role':'assistant', 'content':'先前的回答'})
            self.assertIn('仍可引用的上下文', body['input'][1]['content'][0]['text'])
            self.assertEqual(body['input'][1]['content'][-1]['detail'], 'high')
            self.assertEqual(db.execute(
                'SELECT provider,model,outcome FROM llm_provider_requests'
            ).fetchall(), [('openai', DEFAULT_MODEL, 'answer')])
            self.assertEqual(db.execute('SELECT input_tokens,total_tokens FROM requests').fetchone(), (15, 23))

    async def test_auto_uses_gemini_when_openai_unavailable_but_explicit_choice_does_not(self):
        chat, _ = await self.make_client()
        self.openai_status = 429
        self.assertEqual(await chat.generate([TURN]), 'Gemini 回覆')
        self.assertEqual([request.url.host for request in self.requests], ['api.openai.com', 'generativelanguage.googleapis.com'])
        self.requests.clear()
        with self.assertRaises(OpenAIUnavailable):
            await chat.generate([TURN], provider_mode='openai')
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(await chat.generate([TURN], provider_mode='gemini'), 'Gemini 回覆')

    async def test_music_plan_is_structured_without_persona_or_memory(self):
        chat, _ = await self.make_client(U2501)
        proposal = {'action': 'recommend', 'title': 'Hysteria', 'artist': 'Muse'}
        self.openai_body = completed(json.dumps(proposal))
        answer = await chat.generate([TURN], context='private history', music_plan='recommend', provider_mode='openai')
        self.assertEqual(json.loads(answer), proposal)
        body = json.loads(self.requests[-1].content)
        self.assertFalse(body['instructions'].startswith(U2501.persona))
        self.assertNotIn('private history', json.dumps(body))
        self.assertEqual(set(body['text']['format']['schema']['required']), set(proposal))

    async def test_env_default_uses_gemini_and_channel_can_override(self):
        with patch.dict(os.environ, {'CHAT_PROVIDER':'gemini'}):
            chat, _ = await self.make_client()
        self.assertEqual(await chat.generate([TURN]), 'Gemini 回覆')
        self.assertIn('Gemini', chat.route_label('auto'))
        self.assertEqual(await chat.generate([TURN], provider_mode='openai'), '知道了')

    async def test_deepseek_only_auto_and_explicit_routes(self):
        with patch.dict(os.environ, {'OPENAI_API_KEY':'', 'DEEPSEEK_API_KEY':'fixture-deepseek',
                                      'DEEPSEEK_FALLBACK_ENABLED':'true', 'DEEPSEEK_MODEL':'deepseek-flash',
                                      'DEEPSEEK_DAILY_LIMIT':'24'}):
            chat, db = await self.make_client(gemini=False)
        self.assertEqual(chat.keys.specs, [])
        self.assertIn('DeepSeek', chat.route_label('auto'))
        for mode in ('auto', 'deepseek'):
            answer = await chat.generate([TURN], provider_mode=mode)
            self.assertTrue(answer.startswith('DeepSeek 回覆'))
        self.assertEqual([request.url.host for request in self.requests], ['api.deepseek.com'] * 2)
        self.assertEqual(db.execute('SELECT provider FROM llm_provider_requests').fetchall(),
                         [('deepseek',), ('deepseek',)])

    async def test_chatmodel_switch_is_local_and_rejects_missing_keys(self):
        with patch.dict(os.environ, {'DEEPSEEK_API_KEY':'fixture-deepseek',
                                      'DEEPSEEK_FALLBACK_ENABLED':'true', 'DEEPSEEK_MODEL':'deepseek-flash'}):
            chat, _ = await self.make_client(gemini=False)
        cog = SimpleNamespace(gemini=chat, identity=I401)
        interaction = SimpleNamespace(guild_id=1, channel_id=10, user=SimpleNamespace(id=20),
                                      permissions=SimpleNamespace(manage_channels=True),
                                      response=SimpleNamespace(send_message=AsyncMock()))
        select = GeminiChat.chatmodel.callback
        for mode in ('deepseek', 'openai', 'auto'):
            await select(cog, interaction, mode)
            self.assertEqual(chat.routing.get(1, 10), mode)
            self.assertEqual(chat.routing.get(1, 11), 'auto')
        await select(cog, interaction, 'gemini')
        self.assertEqual(chat.routing.get(1, 10), 'auto')
        self.assertIn('Gemini 尚未設定', interaction.response.send_message.call_args.args[0])
        self.assertFalse(self.requests)

    async def test_same_structured_pipeline_and_optional_event_fields(self):
        chat, db = await self.make_client()
        request = EventRequest(1, 10, 100, TURN['parts'][0]['text'], [], True)
        request.memory_user_id = 8
        request.memory_context = ({'fact':'群友週三有空'},)
        self.openai_body = completed(json.dumps({
            'reply': '搬到星期三了', 'events': [{'evidence':'工作坊延到星期三', 'title':None}],
            'episode_event_id': None, 'memories': [], 'persona_update': None,
            'tone_update': [], 'relationship_update': None,
        }))
        self.assertEqual(await chat.generate([TURN], event_request=request), '搬到星期三了')
        body = json.loads(self.requests[0].content)
        schema = body['text']['format']['schema']
        self.assertTrue(body['text']['format']['strict'])
        self.assertFalse(schema['additionalProperties'])
        event_schema = schema['properties']['events']['items']
        self.assertEqual(set(event_schema['required']), set(event_schema['properties']))
        self.assertEqual(event_schema['properties']['title']['anyOf'][1], {'type':'null'})
        self.assertIn('群友週三有空', body['input'][0]['content'][0]['text'])
        self.assertEqual(request.mutations, [{'evidence':'工作坊延到星期三'}])
        self.assertTrue(request.persona_learning)
        self.assertEqual(db.execute('SELECT COUNT(*) FROM requests').fetchone(), (1,))

    async def test_refusal_or_malformed_response_does_not_fall_back_or_apply_memory(self):
        chat, db = await self.make_client()
        request = EventRequest(1, 10, 100, '問題', [], True)
        request.memory_user_id = 8
        for payload in (completed('', kind='refusal'), completed('不是 JSON')):
            self.openai_body = payload
            with self.assertRaises(KeyPoolUnavailable):
                await chat.generate([TURN], event_request=request)
            self.assertFalse(request.persona_learning)
            self.assertIsNone(request.mutations)
            self.assertIsNone(request.memory_updates)
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(db.execute('SELECT outcome FROM llm_provider_requests').fetchall(),
                         [('invalid',), ('invalid',)])

    async def test_openai_uses_existing_request_budget(self):
        chat, _ = await self.make_client()
        mode = 6
        for _ in range(REQUEST_BUDGETS[mode][0]):
            chat.store.reserve_request(NOW, mode)
        with self.assertRaises(WatchQuotaExhausted):
            await chat.generate([TURN], request_mode=mode)
        self.assertEqual(self.requests, [])
