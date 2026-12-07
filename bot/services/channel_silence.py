"""Durable channel-wide reply pauses and explicit misparticipation feedback.

The feedback ledger is deliberately separate from personal memories and affinity.
Version tokens also invalidate a reply that finishes after a pause has expired.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import json
import math
import sqlite3
from time import time


SILENCE_SECONDS = 300
SNAPSHOT_MAX_CHARS = 12_000


def _positive_id(value):
    if type(value) is not int or value <= 0:
        raise ValueError('Discord identifiers must be positive integers')
    return value


def _snapshot(value):
    """Keep bounded JSON evidence without serializing arbitrary Python objects."""
    def clean(item, depth=0):
        if item is None or isinstance(item, bool):
            return item
        if isinstance(item, (int, float)):
            return item if not isinstance(item, float) or math.isfinite(item) else None
        if isinstance(item, str):
            return item[:1_000]
        if depth >= 4:
            return '[depth limit]'
        if isinstance(item, dict):
            result = {}
            for key, child in list(item.items())[:32]:
                if not isinstance(key, str):
                    continue
                lowered = key.lower().replace('-', '_')
                if any(secret in lowered for secret in ('api_key', 'authorization', 'password', 'secret', 'access_token')):
                    continue
                result[key[:100]] = clean(child, depth + 1)
            return result
        if isinstance(item, (list, tuple)):
            return [clean(child, depth + 1) for child in item[:32]]
        return None

    encoded = json.dumps(clean(value), ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    if len(encoded) <= SNAPSHOT_MAX_CHARS:
        return encoded
    # Preserve valid JSON and make partial evidence explicit rather than silently
    # cutting through a multibyte string or an object boundary.
    return json.dumps({'truncated': True, 'preview': encoded[:(SNAPSHOT_MAX_CHARS - 100) // 2]},
                      ensure_ascii=False, separators=(',', ':'))


@dataclass(frozen=True)
class SilenceEvent:
    interaction_id: int
    reply_message_id: int
    guild_id: int
    channel_id: int
    source_message_id: int | None
    bot_identity: str
    trigger_kind: str
    user_id: int
    user_name: str
    created_at: float
    until: float
    version: int
    context_snapshot: object
    duplicate: bool = False

    def as_dict(self):
        return asdict(self)


class ChannelSilence:
    def __init__(self, connection: sqlite3.Connection, *, clock=time):
        self.connection = connection
        self.clock = clock
        self.connection.executescript('''
            CREATE TABLE IF NOT EXISTS chat_silence_offers (
                reply_message_id INTEGER PRIMARY KEY,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                source_message_id INTEGER,
                bot_identity TEXT NOT NULL,
                trigger_kind TEXT NOT NULL,
                offered_at REAL NOT NULL,
                context_snapshot TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS chat_channel_silences (
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                until REAL NOT NULL,
                version INTEGER NOT NULL,
                PRIMARY KEY(guild_id, channel_id)
            );
            CREATE TABLE IF NOT EXISTS chat_silence_feedback (
                interaction_id INTEGER PRIMARY KEY,
                reply_message_id INTEGER NOT NULL,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                source_message_id INTEGER,
                bot_identity TEXT NOT NULL,
                trigger_kind TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                user_name TEXT NOT NULL,
                created_at REAL NOT NULL,
                until REAL NOT NULL,
                version INTEGER NOT NULL,
                context_snapshot TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS chat_silence_feedback_channel
                ON chat_silence_feedback(guild_id, channel_id, created_at);
        ''')

    def offer(self, reply_message_id, guild_id, channel_id, source_message_id=None,
              bot_identity='', trigger_kind='proactive', context_snapshot=None):
        """Register only an actual delivered proactive message as a button source."""
        for identifier in (reply_message_id, guild_id, channel_id):
            _positive_id(identifier)
        if source_message_id is not None:
            _positive_id(source_message_id)
        with self.connection:
            self.connection.execute(
                'INSERT INTO chat_silence_offers VALUES (?,?,?,?,?,?,?,?) '
                'ON CONFLICT(reply_message_id) DO NOTHING',
                (reply_message_id, guild_id, channel_id, source_message_id,
                 str(bot_identity)[:40], str(trigger_kind)[:60], self.clock(), _snapshot(context_snapshot)),
            )

    def offered(self, reply_message_id):
        cursor = self.connection.execute(
            'SELECT * FROM chat_silence_offers WHERE reply_message_id=?', (reply_message_id,))
        row = cursor.fetchone()
        if row is None:
            return None
        result = dict(zip((column[0] for column in cursor.description), row))
        result['context_snapshot'] = json.loads(result['context_snapshot'])
        return result

    def version(self, guild_id, channel_id):
        row = self.connection.execute(
            'SELECT version FROM chat_channel_silences WHERE guild_id=? AND channel_id=?',
            (guild_id, channel_id),
        ).fetchone()
        return row[0] if row else 0

    generation = version

    def source_rejected(self, guild_id, channel_id, source_message_id):
        return self.connection.execute(
            'SELECT 1 FROM chat_silence_feedback WHERE guild_id=? AND channel_id=? '
            'AND source_message_id=? LIMIT 1',
            (guild_id, channel_id, source_message_id),
        ).fetchone() is not None

    def remaining(self, guild_id, channel_id):
        row = self.connection.execute(
            'SELECT until FROM chat_channel_silences WHERE guild_id=? AND channel_id=?',
            (guild_id, channel_id),
        ).fetchone()
        return max(0.0, row[0] - self.clock()) if row else 0.0

    def is_blocked(self, guild_id, channel_id):
        return self.remaining(guild_id, channel_id) > 0

    def allows(self, guild_id, channel_id, version=None):
        """A pre-pause operation never becomes deliverable again on expiry."""
        return (not self.is_blocked(guild_id, channel_id)
                and (version is None or self.version(guild_id, channel_id) == version))

    @staticmethod
    def _event(cursor, row):
        if row is None:
            return None
        result = dict(zip((column[0] for column in cursor.description), row))
        result['context_snapshot'] = json.loads(result['context_snapshot'])
        return SilenceEvent(**result)

    def _existing(self, interaction_id):
        cursor = self.connection.execute(
            'SELECT * FROM chat_silence_feedback WHERE interaction_id=?', (interaction_id,))
        return self._event(cursor, cursor.fetchone())

    def activate(self, interaction_id, reply_message_id, user_id, user_name):
        """Atomically pause this offer's channel and record the explicit feedback.

        Retransmitted Discord interactions are idempotent: they never extend a
        deadline or create a second training example.
        """
        for identifier in (interaction_id, reply_message_id, user_id):
            _positive_id(identifier)
        existing = self._existing(interaction_id)
        if existing is not None:
            return replace(existing, duplicate=True)
        offer = self.offered(reply_message_id)
        if offer is None:
            return None
        now = self.clock()
        until = now + SILENCE_SECONDS
        try:
            with self.connection:
                cursor = self.connection.execute(
                    'INSERT INTO chat_channel_silences VALUES (?,?,?,1) '
                    'ON CONFLICT(guild_id,channel_id) DO UPDATE SET '
                    'until=excluded.until, version=chat_channel_silences.version+1 RETURNING version',
                    (offer['guild_id'], offer['channel_id'], until),
                )
                version = cursor.fetchone()[0]
                self.connection.execute(
                    'INSERT INTO chat_silence_feedback VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (interaction_id, reply_message_id, offer['guild_id'], offer['channel_id'],
                     offer['source_message_id'], offer['bot_identity'], offer['trigger_kind'],
                     user_id, str(user_name)[:100], now, until, version,
                     json.dumps(offer['context_snapshot'], ensure_ascii=False, separators=(',', ':'), allow_nan=False)),
                )
        except sqlite3.IntegrityError:
            # Another connection may have accepted the same interaction after
            # the first lookup. The failed transaction rolls back its increment.
            existing = self._existing(interaction_id)
            if existing is None:
                raise
            return replace(existing, duplicate=True)
        return self._existing(interaction_id)

    reject = activate

    def events(self, guild_id=None, channel_id=None, *, limit=100):
        clauses, params = [], []
        for name, value in (('guild_id', guild_id), ('channel_id', channel_id)):
            if value is not None:
                clauses.append(name + '=?')
                params.append(value)
        query = 'SELECT * FROM chat_silence_feedback'
        if clauses:
            query += ' WHERE ' + ' AND '.join(clauses)
        query += ' ORDER BY created_at DESC, interaction_id DESC LIMIT ?'
        params.append(max(1, min(1_000, int(limit))))
        cursor = self.connection.execute(query, params)
        return [self._event(cursor, row).as_dict() for row in cursor.fetchall()]
