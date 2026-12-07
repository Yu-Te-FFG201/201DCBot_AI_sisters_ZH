"""Persistent, channel-scoped rejection feedback without personal learning."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from bot.services.channel_silence import ChannelSilence, SILENCE_SECONDS, SNAPSHOT_MAX_CHARS


class ChannelSilenceTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(':memory:')
        self.addCleanup(self.connection.close)
        self.now = 1_000.0
        self.store = ChannelSilence(self.connection, clock=lambda: self.now)
        self.store.offer(101, 1, 2, 99, 'i401', 'watch',
                         {'judge': {'decision': 'reply'}, 'prompt': '請問有人知道嗎？'})

    def test_exact_five_minutes_scope_and_expiry(self):
        event = self.store.activate(201, 101, 7, '測試者')
        self.assertEqual(event.until, self.now + SILENCE_SECONDS)
        self.assertEqual(event.version, 1)
        self.assertTrue(self.store.is_blocked(1, 2))
        self.assertFalse(self.store.is_blocked(1, 3))
        self.assertFalse(self.store.is_blocked(2, 2))
        self.now += 299.999
        self.assertTrue(self.store.is_blocked(1, 2))
        self.now += .001
        self.assertFalse(self.store.is_blocked(1, 2))
        self.assertEqual(self.store.remaining(1, 2), 0)

    def test_duplicate_delivery_does_not_extend_or_train_twice(self):
        first = self.store.activate(201, 101, 7, '甲')
        self.now += 50
        repeated = self.store.activate(201, 101, 7, '甲')
        self.assertTrue(repeated.duplicate)
        self.assertEqual(repeated.until, first.until)
        self.assertEqual(repeated.version, first.version)
        self.assertEqual(len(self.store.events()), 1)
        fresh = self.store.activate(202, 101, 8, '乙')
        self.assertEqual(fresh.until, self.now + 300)
        self.assertEqual(fresh.version, 2)
        self.assertEqual(len(self.store.events(1, 2)), 2)

    def test_concurrent_duplicate_rolls_back_deadline_and_version_increment(self):
        first = self.store.activate(201, 101, 7, '甲')
        self.now += 50
        lookup = self.store._existing
        # A peer can insert between the initial duplicate check and our write.
        # Force that observation order while exercising the real SQLite unique
        # constraint and rollback rather than mocking the transaction itself.
        with patch.object(self.store, '_existing', side_effect=[None, first]):
            repeated = self.store.activate(201, 101, 7, '甲')
        self.assertTrue(repeated.duplicate)
        self.assertEqual(self.store.version(1, 2), first.version)
        self.assertEqual(self.store.remaining(1, 2), 250)
        self.assertEqual(lookup(201).until, first.until)

    def test_pre_pause_generation_stays_invalid_after_expiry(self):
        before = self.store.version(1, 2)
        self.assertTrue(self.store.allows(1, 2, before))
        self.store.activate(201, 101, 7, '甲')
        self.assertFalse(self.store.allows(1, 2, before))
        self.now += 300
        self.assertFalse(self.store.allows(1, 2, before))
        self.assertTrue(self.store.allows(1, 2, self.store.version(1, 2)))

    def test_rejected_source_remains_a_scoped_hard_negative_after_pause(self):
        self.assertFalse(self.store.source_rejected(1, 2, 99))
        self.store.activate(201, 101, 7, '甲')
        self.now += 300
        self.assertTrue(self.store.source_rejected(1, 2, 99))
        self.assertFalse(self.store.source_rejected(1, 3, 99))
        self.assertFalse(self.store.source_rejected(2, 2, 99))
        self.assertFalse(self.store.source_rejected(1, 2, 100))

    def test_unregistered_reply_cannot_pause_and_offer_is_immutable(self):
        self.assertIsNone(self.store.activate(201, 999, 7, '甲'))
        self.assertFalse(self.store.is_blocked(1, 2))
        self.store.offer(101, 11, 12, 13, 'u2501', 'fake')
        offered = self.store.offered(101)
        self.assertEqual((offered['guild_id'], offered['channel_id'], offered['source_message_id']), (1, 2, 99))
        self.assertEqual(offered['bot_identity'], 'i401')

    def test_event_retains_source_verdict_identity_and_feedback_author(self):
        self.store.activate(201, 101, 7, '測試者')
        row = self.store.events()[0]
        self.assertEqual(row['source_message_id'], 99)
        self.assertEqual(row['reply_message_id'], 101)
        self.assertEqual(row['bot_identity'], 'i401')
        self.assertEqual(row['trigger_kind'], 'watch')
        self.assertEqual(row['user_id'], 7)
        self.assertEqual(row['context_snapshot']['judge']['decision'], 'reply')
        self.assertEqual(self.store.events(9, 2), [])

    def test_bounded_valid_json_drops_credentials_and_arbitrary_objects(self):
        snapshot = {'authorization': 'Bearer test', 'api_key': 'test', 'ok': object(),
                    'lines': ['文字' * 2_000] * 32, 'nan': float('nan')}
        self.store.offer(102, 1, 2, context_snapshot=snapshot)
        offered = self.store.offered(102)['context_snapshot']
        encoded = self.connection.execute(
            'SELECT context_snapshot FROM chat_silence_offers WHERE reply_message_id=102').fetchone()[0]
        self.assertIsInstance(json.loads(encoded), dict)
        self.assertLessEqual(len(encoded), SNAPSHOT_MAX_CHARS)
        self.assertNotIn('Bearer test', encoded)
        self.assertNotIn('"api_key"', encoded)
        self.store.activate(201, 102, 7, '甲')
        # A snapshot is cleaned once; recording feedback must preserve the offer.
        self.assertEqual(self.store.events()[0]['context_snapshot'], offered)

    def test_restart_preserves_pause_version_and_evidence_without_touching_other_tables(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / 'feedback.sqlite3'
            with sqlite3.connect(database) as connection:
                connection.execute('CREATE TABLE personal_memories(fact TEXT)')
                connection.execute('INSERT INTO personal_memories VALUES (?)', ('原記憶',))
                store = ChannelSilence(connection, clock=lambda: self.now)
                store.offer(301, 1, 2, 300, 'u2501', 'idle', {'context': '測試'})
                store.activate(401, 301, 7, '甲')
            with sqlite3.connect(database) as connection:
                restarted = ChannelSilence(connection, clock=lambda: self.now)
                self.assertTrue(restarted.is_blocked(1, 2))
                self.assertEqual(restarted.version(1, 2), 1)
                self.assertEqual(restarted.events()[0]['context_snapshot'], {'context': '測試'})
                self.assertEqual(connection.execute('SELECT fact FROM personal_memories').fetchall(), [('原記憶',)])

    def test_invalid_ids_fail_before_writing(self):
        for invalid in (0, -1, True, '101'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.store.offer(invalid, 1, 2)
        self.assertEqual(self.store.events(), [])


if __name__ == '__main__':
    unittest.main()
