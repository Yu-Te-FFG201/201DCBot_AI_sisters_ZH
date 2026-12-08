import sqlite3
from types import SimpleNamespace
import unittest

from bot.services.channel_silence import ChannelSilence
from bot.services.conversation_store import ConversationStore
from bot.services.persistent_memory_index import CONVERSATION_DAYS, MemorySource
from bot.services.persistent_recall import BACKFILL_MARKER, PersistentRecall


class PersistentIndexOverflowTests(unittest.TestCase):
    def setUp(self):
        self.state = sqlite3.connect(':memory:')
        self.addCleanup(self.state.close)
        self.now = 1_900_000_000.0
        self.history_store = ConversationStore(self.state, clock=lambda: self.now)
        self.state.execute('INSERT INTO chat_feature_seeds VALUES (?)', (BACKFILL_MARKER,))
        self.silence = ChannelSilence(self.state, clock=lambda: self.now)
        bot = SimpleNamespace(user=SimpleNamespace(id=999), channel_silence=self.silence)
        chat = SimpleNamespace(state=self.state, bot=bot)
        self.recall = PersistentRecall(chat, clock=lambda: self.now)
        self.channels = set(range(1, 11))

    def history(self, source=90, *, dependencies=range(1, 10)):
        return [
            dict(role='user', parts=[dict(text='麥克風有收到聲音嗎？')],
                 source_channel_id=10, source_message_id=source, source_kind='message'),
            dict(role='model', parts=[dict(text='現在已恢復正常收音。')],
                 source_channel_id=10, source_channel_ids=list(dependencies), memory_scope_epoch=0),
        ]

    def documents(self):
        return self.recall.index.candidates(1, 7, allowed_source_ids=self.channels)

    def test_more_than_eight_channels_preserves_both_quotes_and_every_permission_dependency(self):
        self.recall.record_reply(100, 10, 7, self.history(), guild_id=1)
        documents = self.documents()
        self.assertTrue(documents)
        for document in documents:
            self.assertEqual(set(document.source_channel_ids), self.channels)
            self.assertEqual([(source.role, source.message_id) for source in document.sources if source.message_id],
                             [('user', 90), ('model', 100)])
        self.assertEqual(self.recall.index.candidates(1, 7, allowed_source_ids=self.channels - {1}), [])
        context = self.recall.context(SimpleNamespace(recall_documents=documents))
        self.assertIn('"message_id": 90', context)
        self.assertIn('"message_id": 100', context)
        self.assertNotIn('"message_id": 0', context)

    def test_permission_dependencies_do_not_count_against_message_evidence_limit(self):
        evidence = [MemorySource(10, message, '收音測試', 7) for message in range(100, 108)]
        dependencies = [MemorySource(channel, 0, '依賴頻道可見性', 0, 'context') for channel in range(1, 10)]
        document = self.recall.index.upsert(1, 7, 'conversation', '100:0', '收音測試',
                                            sources=[*dependencies, *evidence])
        self.assertEqual(len(document.sources), 17)
        self.assertEqual(document.source_channel_ids, tuple(range(1, 11)))
        self.assertIsNone(self.recall.index.upsert(1, 7, 'conversation', 'overflow', '收音測試',
                                                  sources=[*evidence, MemorySource(10, 108, '原話', 7)]))

    def test_backfill_recovers_overflowed_primary_even_after_a_newer_round(self):
        original_time = self.now
        history = self.history()
        self.history_store.remember_reply(100, 10, 7, history, guild_id=1)
        self.silence.offer(100, 1, 10, 90, 'i401', 'chat_reply')
        self.now += 1
        self.history_store.remember_reply(101, 10, 7, history, guild_id=1, make_current=False)
        self.history_store.remember_reply(200, 10, 7, self.history(190, dependencies=()), guild_id=1)
        self.now += 3600
        self.recall.backfill()
        documents = self.documents()
        self.assertEqual({document.source_key for document in documents}, {'100:0'})
        self.assertEqual(documents[0].observed_at, original_time)
        self.assertEqual(documents[0].expires_at, original_time + CONVERSATION_DAYS * 86400)
        self.recall.backfill()
        self.assertEqual(self.documents(), documents)

    def test_backfill_skips_orphaned_greeting_and_tail_and_mismatched_provenance(self):
        history = self.history()
        self.history_store.remember_reply(100, 10, 7, history, guild_id=1)
        self.silence.offer(100, 1, 10, 90, 'i401', 'chat_reply')
        self.now += 10
        self.history_store.remember_reply(101, 10, 7, history, guild_id=1, make_current=False)
        self.silence.offer(101, 1, 10, 90, 'i401', 'direct_greeting')
        self.history_store.remember_reply(102, 10, 7, history, guild_id=1, make_current=False)
        self.history_store.remember_reply(103, 10, 7, history, guild_id=1, make_current=False)
        self.silence.offer(103, 1, 10, 91, 'i401', 'proactive')
        self.now += 86395
        self.assertEqual(self.state.execute('SELECT COUNT(*) FROM chat_turns WHERE expires_at>?',
                                           (self.now,)).fetchone()[0], 3)
        self.recall.backfill()
        self.assertEqual(self.documents(), [])

    def test_backfill_allows_current_snapshot_without_delivery_offer(self):
        self.history_store.remember_reply(100, 10, 7, self.history(), guild_id=1)
        self.recall.backfill()
        self.assertEqual({document.source_key for document in self.documents()}, {'100:0'})

    def test_backfill_leaves_old_epochs_and_expired_overflowed_rounds_out(self):
        self.history_store.remember_reply(100, 10, 7, self.history(), guild_id=1)
        self.now += 86401
        self.history_store.remember_reply(200, 10, 7, self.history(190), guild_id=1)
        self.now += 1
        self.recall.clear(1, 7)
        self.recall.backfill()
        self.assertEqual(self.documents(), [])
