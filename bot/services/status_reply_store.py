"""Persist a failed reply's source without pretending the notice was an answer."""
from __future__ import annotations

import json
from time import time

from bot.services.chat_config import HISTORY_SECONDS, MAX_HISTORY_MESSAGES


class StatusReplyStore:
    def __init__(self, connection, *, clock=time):
        self.connection = connection
        self.clock = clock
        connection.executescript('''
            CREATE TABLE IF NOT EXISTS chat_status_replies (
                reply_id INTEGER PRIMARY KEY,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                question_id INTEGER NOT NULL,
                notice TEXT NOT NULL,
                history TEXT NOT NULL,
                recorded_at REAL NOT NULL,
                expires_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS chat_status_reply_expiry ON chat_status_replies(expires_at);
            CREATE INDEX IF NOT EXISTS chat_status_reply_member
                ON chat_status_replies(guild_id,channel_id,user_id,expires_at);
        ''')

    def record(self, reply_id, guild_id, channel_id, user_id, question_id, notice, history):
        """Store only the supplied real history plus the still-unanswered user turn.

        The notice is metadata in its own column, never appended as a model turn.
        Duplicate records neither change ownership nor extend their lifetime.
        """
        if (any(type(value) is not int or value <= 0
                for value in (reply_id,guild_id,channel_id,user_id,question_id))
                or not isinstance(notice,str) or not notice.strip()
                or not isinstance(history,list)):
            return False
        cleaned = []
        for turn in history[-MAX_HISTORY_MESSAGES:]:
            if (not isinstance(turn,dict) or turn.get('role') not in {'user','model'}
                    or not isinstance(turn.get('parts'),list)):
                return False
            # Status continuations preserve text, not image bytes or API metadata.
            parts = [{'text':part['text']} for part in turn['parts']
                     if isinstance(part,dict) and isinstance(part.get('text'),str)]
            if not parts:
                return False
            source = turn.get('source_channel_id',channel_id)
            if type(source) is not int or source <= 0:
                return False
            cleaned.append({'role':turn['role'],'parts':parts,'source_channel_id':source})
        if not cleaned or cleaned[-1]['role'] != 'user':
            return False
        now = self.clock()
        with self.connection:
            result = self.connection.execute(
                'INSERT INTO chat_status_replies VALUES (?,?,?,?,?,?,?,?,?) '
                'ON CONFLICT(reply_id) DO NOTHING',
                (reply_id,guild_id,channel_id,user_id,question_id,notice.strip()[:1900],
                 json.dumps(cleaned,ensure_ascii=False),now,now+HISTORY_SECONDS),
            )
        return bool(result.rowcount)

    def is_notice(self, reply_id, guild_id, channel_id):
        """Identify a public notice without retrieving another person's history."""
        return self.connection.execute(
            'SELECT 1 FROM chat_status_replies WHERE reply_id=? AND guild_id=? '
            'AND channel_id=? AND expires_at>?',
            (reply_id,guild_id,channel_id,self.clock())).fetchone() is not None

    def lookup(self, reply_id, guild_id, channel_id, user_id):
        row = self.connection.execute(
            'SELECT history FROM chat_status_replies WHERE reply_id=? AND guild_id=? '
            'AND channel_id=? AND user_id=? AND expires_at>?',
            (reply_id,guild_id,channel_id,user_id,self.clock()),
        ).fetchone()
        if row is None:
            return None
        try:
            history = json.loads(row[0])
        except (ValueError,TypeError):
            return None
        return history if isinstance(history,list) else None

    def owned_ids(self, guild_id, channel_id, user_id, reply_ids):
        ids = sorted({value for value in reply_ids if type(value) is int and value > 0})
        result = set()
        now = self.clock()
        for offset in range(0,len(ids),100):
            chunk = ids[offset:offset+100]
            result.update(row[0] for row in self.connection.execute(
                'SELECT reply_id FROM chat_status_replies WHERE guild_id=? AND channel_id=? '
                'AND user_id=? AND expires_at>? AND reply_id IN ('+','.join('?' for _ in chunk)+')',
                (guild_id,channel_id,user_id,now,*chunk),
            ))
        return result

    def purge(self):
        with self.connection:
            self.connection.execute('DELETE FROM chat_status_replies WHERE expires_at<=?',(self.clock(),))

    def reset(self, guild_id, user_id):
        """Forget this person's status continuations across that guild's channels."""
        with self.connection:
            self.connection.execute('DELETE FROM chat_status_replies WHERE guild_id=? AND user_id=?',
                                    (guild_id,user_id))
