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
    async def test_admin_token_required_and_review_saved(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from types import SimpleNamespace
        from unittest.mock import patch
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
            with patch.dict('os.environ', {'MEMORY_ADMIN_TOKEN': 'test-only'}):
                self.assertEqual((await client.post('/review', json=payload)).status, 403)
                self.assertEqual((await client.post('/review', json=payload,headers={'X-Memory-Admin':'test-only'})).status, 200)
                self.assertEqual(memory.confidence.details(1,2,'喜歡咖啡')['status'], 'rejected')
