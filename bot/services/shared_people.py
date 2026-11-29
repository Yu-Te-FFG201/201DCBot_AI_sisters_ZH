"""A sourced guild person directory, separate from both characters' memories."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
from time import time

from bot.config import PROJECT_ROOT
from bot.services.person_identity import PersonIdentity


SHARED_PERSON_FILE = PROJECT_ROOT / 'data' / 'shared_people.sqlite3'
_OWNERS = {'i401', 'u2501'}
_COLUMNS = ('guild_id', 'target_id', 'name', 'introducer_id', 'channel_id',
            'source_message_id', 'reference_message_id', 'evidence', 'updated_at')
_SEMANTIC_COLUMNS = _COLUMNS[:-1]


class _SharedPersonIdentity(PersonIdentity):
    def visible(self, guild, *, destination=None, member=None):
        rows = super().visible(guild, destination=destination, member=member)
        if guild is None:
            return rows
        # An ambiguous imported event shadows earlier names for either possible
        # target. Only a newer explicit introduction can establish the name again.
        blocked = dict(self.db.execute(
            'SELECT target_id,MAX(source_message_id) FROM shared_person_conflicts '
            'WHERE guild_id=? GROUP BY target_id', (guild.id,)))
        return [row for row in rows if row[4] > blocked.get(row[0], -1)]


class SharedPersonStore:
    def __init__(self, path=SHARED_PERSON_FILE, *, legacy_sources=None, clock=time):
        self.path = Path(path)
        self.clock = clock
        self.legacy_sources = {owner: Path(source) for owner, source in (legacy_sources or {}).items()}
        if set(self.legacy_sources) - _OWNERS:
            raise ValueError('Unknown person source identity')
        self._connection = None
        self._person = None
        self._closed = False
        self._preloading = False
        self._preload_complete = False

    @property
    def connection(self):
        if self._closed:
            raise RuntimeError('Shared person store is closed')
        if self._connection is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            existed = self.path.exists()
            self._connection = sqlite3.connect(self.path, timeout=3)
            if not existed:
                os.chmod(self.path, 0o600)
            self._person = _SharedPersonIdentity(self._connection)
            self._connection.executescript('''
                CREATE TABLE IF NOT EXISTS shared_person_imports (
                    owner_key TEXT PRIMARY KEY, imported_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS shared_person_import_archive (
                    owner_key TEXT NOT NULL, guild_id INTEGER NOT NULL,
                    source_message_id INTEGER NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY(owner_key,guild_id,source_message_id));
                CREATE TABLE IF NOT EXISTS shared_person_conflicts (
                    guild_id INTEGER NOT NULL, source_message_id INTEGER NOT NULL,
                    target_id INTEGER NOT NULL,
                    PRIMARY KEY(guild_id,source_message_id,target_id));
            ''')
        return self._connection

    @property
    def db(self):
        return self.connection

    @property
    def person(self):
        self.connection
        self.preload_sources()
        return self._person

    def preload_sources(self):
        if self._preload_complete or self._preloading:
            return
        self._preloading = True
        try:
            for owner, path in self.legacy_sources.items():
                if not path.exists():
                    continue
                source = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=3)
                try:
                    self.migrate(owner, source)
                finally:
                    source.close()
            self._preload_complete = True
        finally:
            self._preloading = False

    def migrate(self, owner, source):
        """Archive and import each old directory once, without writing its DB."""
        if owner not in _OWNERS:
            raise ValueError('Unknown person source identity')
        db = self.connection
        if db.execute('SELECT 1 FROM shared_person_imports WHERE owner_key=?', (owner,)).fetchone():
            return False
        available = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'chat_person_identities' in available:
            cursor = source.execute('SELECT * FROM chat_person_identities')
            columns = [column[0] for column in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
            if not set(_COLUMNS) <= set(columns):
                raise ValueError('Unsupported legacy person schema')
        else:
            rows = []
        with db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM shared_person_imports WHERE owner_key=?', (owner,)).fetchone():
                return False
            for row in rows:
                key = (row['guild_id'], row['source_message_id'])
                db.execute('INSERT INTO shared_person_import_archive VALUES (?,?,?,?)',
                           (owner, *key, json.dumps(row, ensure_ascii=False)))
                cursor = db.execute('SELECT * FROM chat_person_identities WHERE guild_id=? AND source_message_id=?', key)
                current = cursor.fetchone()
                if current is None:
                    db.execute('INSERT INTO chat_person_identities VALUES (?,?,?,?,?,?,?,?,?)',
                               [row[column] for column in _COLUMNS])
                    continue
                current = dict(zip((column[0] for column in cursor.description), current))
                if any(current[column] != row[column] for column in _SEMANTIC_COLUMNS):
                    # Keep both archived originals and withhold both possible
                    # identities; never choose the last-imported interpretation.
                    db.executemany('INSERT OR IGNORE INTO shared_person_conflicts VALUES (?,?,?)',
                                   [(*key, target) for target in {current['target_id'], row['target_id']}])
            db.execute('INSERT INTO shared_person_imports VALUES (?,?)', (owner, self.clock()))
        return True

    def close(self):
        if self._connection is not None:
            self._connection.close()
            self._connection = None
            self._person = None
        self._closed = True
