import sqlite3
import tempfile
import unittest
from pathlib import Path

from bot.services.personal_memory import PersonalMemory


class MemoryConfidenceTests(unittest.TestCase):
    def test_manual_review_is_shared_and_survives_clear(self):
        with tempfile.TemporaryDirectory() as directory:
            a = sqlite3.connect(Path(directory) / 'a.sqlite3')
            b = sqlite3.connect(Path(directory) / 'b.sqlite3')
            try:
                first, second = PersonalMemory(a), PersonalMemory(b)
                self.assertTrue(first.save_manual(1, 2, '我喜歡咖啡'))
                self.assertTrue(second.save_manual(1, 2, '我喜歡咖啡'))
                self.assertEqual(first.confidence.details(1, 2, '我喜歡咖啡')['status'], 'pending')
                first.review(1, 2, '我喜歡咖啡', 'rejected', '測試裁決')
                self.assertEqual(second.confidence.details(1, 2, '我喜歡咖啡')['status'], 'rejected')
                self.assertFalse(second.save_manual(1, 2, '我喜歡咖啡！'))
                self.assertTrue(second.save_manual(9, 2, '我喜歡咖啡'))
                first.clear(1, 2)
                self.assertFalse(first.save_manual(1, 2, '我喜歡咖啡'))
                second.review(1, 2, '我喜歡咖啡', 'automatic', '')
                self.assertTrue(first.save_manual(1, 2, '我喜歡咖啡'))
            finally:
                a.close(); b.close()

    def test_evidence_scores_and_revision(self):
        with sqlite3.connect(':memory:') as db:
            memory = PersonalMemory(db)
            fact = '我喜歡喝無糖茶'
            change = {'action': 'save', 'fact': fact, 'evidence': fact,
                      'priority': 2, 'reason': '本人自述'}
            self.assertEqual(memory.apply(1, 2, [change], revision=0, snapshot_facts=(), source_text=fact), 1)
            self.assertEqual(memory.confidence.details(1, 2, fact)['score'], 75)
            revision = memory.revision(1, 2)
            memory.review(1, 2, fact, 'rejected', '玩笑')
            self.assertEqual(memory.apply(1, 2, [change], revision=revision, snapshot_facts=(fact,), source_text=fact), 0)
            self.assertEqual(memory.confidence.details(1, 2, fact)['status'], 'rejected')


class ReviewRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_lan_review_requires_same_origin_and_json(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from types import SimpleNamespace
        from bot.web_routes.memory import MemoryRoutes
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        memory = PersonalMemory(db)
        memory.save_manual(1, 2, '喜歡咖啡')
        bot = SimpleNamespace(get_cog=lambda _: SimpleNamespace(personal_memory=memory))
        inspector = SimpleNamespace(sources={'i401': (bot, None)})
        app = web.Application()
        app.router.add_post('/review', MemoryRoutes(inspector, static_dir=None).review)
        async with TestClient(TestServer(app)) as client:
            payload = dict(bot='i401', guild_id='1', user_id='2', fact='喜歡咖啡', status='rejected', note='玩笑')
            origin = str(client.make_url('/').origin())
            self.assertEqual((await client.post('/review', json=payload)).status, 403)
            self.assertEqual((await client.post('/review', json=payload, headers={'Origin':'https://example.com'})).status, 403)
            self.assertEqual((await client.post('/review', json=payload, headers={'Origin':origin,'X-Forwarded-For':'192.168.1.2'})).status, 403)
            self.assertEqual((await client.post('/review', data=payload, headers={'Origin':origin})).status, 403)
            self.assertEqual(memory.confidence.details(1,2,'喜歡咖啡')['status'], 'pending')
            self.assertEqual((await client.post('/review', json=payload, headers={'Origin':origin})).status, 200)
            self.assertEqual(memory.confidence.details(1,2,'喜歡咖啡')['status'], 'rejected')

    def test_lan_origin_checks_actual_peer_and_host(self):
        from types import SimpleNamespace
        from bot.web_routes.memory import is_direct_lan
        for remote, host, expected in [("192.168.5.3", "192.168.5.9:40201", True),
                                       ("10.6.0.3", "10.6.0.9:40201", True),
                                       ("::1", "[::1]:40201", True),
                                       ("127.0.0.1", "localhost:40201", True),
                                       ("8.8.8.8", "192.168.5.9:40201", False),
                                       ("127.0.0.1", "example.com", False)]:
            with self.subTest(remote=remote, host=host):
                self.assertEqual(is_direct_lan(SimpleNamespace(remote=remote, host=host, headers={})), expected)
