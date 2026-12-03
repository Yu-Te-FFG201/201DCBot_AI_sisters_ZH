from contextlib import closing
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from bot.services.bot_contacts import addressed_bot_text, automated_recipients
from bot.services.chat_identity import I401, U2501, discord_address
from bot.services.local_reply_judge import LocalReplyJudge
from bot.services.twin_routing import TwinRouter
from bot.web_routes.memory import MemoryRoutes


def bot(identity, user_id, name, global_name=None):
    return NS(chat_identity=identity, user=NS(id=user_id, name=name, global_name=global_name), guilds=[])


def guild(guild_id, nicks=None):
    nicks = nicks or {}
    return NS(id=guild_id, name='Test guild', channels=[], members=[],
              get_member=lambda user_id: NS(id=user_id, nick=nicks[user_id]) if user_id in nicks else None)


def message(text, server=None, mentions=()):
    return NS(id=11, content=text, guild=server or guild(700), channel=NS(id=800),
              author=NS(id=900, bot=False), raw_mentions=mentions, embeds=[], reference=None)


class DiscordNamesTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.voice = bot(I401, 12345, 'Star.Bridge', '星橋')
        self.music = bot(U2501, 67890, 'Echo', '回聲')
        self.bots = {'i401': self.voice, 'u2501': self.music}

    def test_live_names_are_literal_and_guild_scoped(self):
        address = discord_address(self.voice, guild(700, {12345:'小星'}))
        self.assertEqual(address.name, '小星')
        for greeting in ('小星早安', '星橋！你好', '請 star.bridge，幫我看一下'):
            self.assertIsNotNone(address.opening(greeting))
        self.assertFalse(address.named_in('StartBridge'))
        self.assertFalse(address.named_in('StarxBridge'))
        self.assertFalse(address.named_in('401'))
        self.assertFalse(discord_address(self.voice, guild(701)).named_in('小星'))
        self.assertIs(self.voice.chat_identity.state_file, I401.state_file)
        legacy = discord_address(bot(I401, 12345, 'I401'))
        self.assertIsNotNone(legacy.opening('４０１早安'))
        self.assertIsNone(legacy.opening('40123'))
        self.assertEqual(addressed_bot_text(message('星橋，早安'), 12345, address=address), ('早安', False))
        self.assertIsNone(addressed_bot_text(message('HTTP 401'), 12345, address=legacy))
        numeric = discord_address(bot(I401, 12345, '501'))
        self.assertIsNone(addressed_bot_text(message('HTTP 501'), 12345, address=numeric))

    async def test_router_selects_by_name_mention_and_current_rename(self):
        router = TwinRouter(bots=self.bots, enabled=False)
        self.addAsyncCleanup(router.close)
        server = guild(700, {12345:'小星'})
        self.assertEqual((await router.route(message('小星你好', server))).target, 'i401')
        self.assertEqual((await router.route(message('回聲你好', server))).target, 'u2501')
        self.assertEqual((await router.route(message('401你好', server))).target, 'group')
        self.assertEqual((await router.route(message('<@67890> 你好', server, (67890,)))).target, 'u2501')
        same_message = message('Star.Bridge 你好', server)
        self.assertEqual((await router.route(same_message)).target, 'i401')
        self.voice.user.name = 'Nova'
        self.assertEqual((await router.route(same_message)).target, 'group')
        self.assertEqual((await router.route(message('Nova 你好', server))).target, 'i401')

    async def test_same_name_requires_a_real_mention_and_longer_name_wins(self):
        router = TwinRouter(bots=self.bots, enabled=False)
        self.addAsyncCleanup(router.close)
        same = guild(700, {12345:'星',67890:'星'})
        self.assertEqual((await router.route(message('星你好', same))).target, 'uncertain')
        self.assertEqual((await router.route(message('星你好', same, (67890,)))).target, 'u2501')
        self.assertEqual((await router.route(message('星橋你好', same))).target, 'i401')
        addresses = {peer.user.id: discord_address(peer, same) for peer in self.bots.values()}
        self.assertEqual(automated_recipients(message('星你好', same), addresses), {})
        self.assertEqual(set(automated_recipients(message('星你好 <@67890>', same, (67890,)), addresses)), {67890})

    async def test_local_models_receive_live_names_and_stable_keys(self):
        received = []

        def respond(request):
            payload = json.loads(request.content)
            received.append(json.loads(payload['messages'][-1]['content']))
            result = {'target':'i401', 'decision':'reply', 'reason':'question'}
            if payload['response_format']['json_schema']['name'] == 'twin_recipient':
                result = {'target':'group'}
            return httpx.Response(200, json={'choices': [
                {'finish_reason':'stop', 'message':{'content':json.dumps(result)}},
            ]})

        async def history(*args, **kwargs):
            for entry in ():
                yield entry

        router = TwinRouter(bots=self.bots, client=httpx.AsyncClient(transport=httpx.MockTransport(respond)))
        self.addAsyncCleanup(router.close)
        server = guild(700, {12345:'小星'})
        with patch.object(router, '_permitted', return_value=True), patch('bot.services.twin_routing.round_history', history):
            self.assertEqual((await router.route(message('大家說小星剛剛回覆過了', server))).target, 'group')
        self.assertEqual(received[-1]['bots']['i401'], ['小星', '星橋', 'Star.Bridge'])
        with closing(sqlite3.connect(':memory:')) as db:
            client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
            judge = LocalReplyJudge(db, enabled=True, client=client, identity=I401)
            try:
                result = await judge.evaluate(guild_id=700, channel_id=800, source_id=11,
                                              profile='natural', batch_text='小星你好', recent_lines=[],
                                              legacy_outcome='direct', direct=True,
                                              bot_names={'i401': ('小星',), 'u2501': ('回聲',)})
                self.assertEqual(result.target, 'i401')
                self.assertEqual(received[-1]['current_bot'], 'i401')
                self.assertEqual(received[-1]['bots'], {'i401':['小星'], 'u2501':['回聲']})
            finally:
                await judge.close()

    async def test_memory_label_changes_without_changing_database_selection(self):
        server = guild(700, {12345:'小星'})
        self.voice.guilds = [server]
        inspector = NS(sources={'i401':(self.voice, I401.state_file), 'u2501':(self.music, U2501.state_file)},
                       read=lambda: None, shared_database=None, people_database=None)
        routes = MemoryRoutes(inspector, static_dir=Path('.'))
        query = NS(query={'bot':'i401', 'guild':'700'})
        with patch('bot.web_routes.memory.run_blocking', new_callable=AsyncMock, return_value={}) as worker:
            response = await routes.data(query)
            self.assertEqual(json.loads(response.text)['bot']['name'], '小星')
            self.assertEqual(worker.await_args.kwargs['database'], I401.state_file)
            response = await routes.data(NS(query={'bot':'u2501'}))
            self.assertEqual(json.loads(response.text)['bot']['name'], '回聲')
            self.assertEqual(worker.await_args.kwargs['database'], U2501.state_file)
        with patch('bot.web_routes.memory.run_blocking', new_callable=AsyncMock,
                   side_effect=sqlite3.OperationalError):
            response = await routes.data(query)
            self.assertEqual(response.status, 503)
            self.assertEqual(json.loads(response.text)['bot']['name'], '小星')
