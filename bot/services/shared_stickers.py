"""Shared sourced image descriptions, isolated from both characters' memories."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sqlite3
from time import time

from bot.config import PROJECT_ROOT
from bot.services.sticker_catalog import StickerCatalog


SHARED_STICKER_FILE = PROJECT_ROOT / 'data' / 'shared_stickers.sqlite3'
CATALOG_LIMIT = 2
CATALOG_WINDOW = 86400
_IDENTITIES = {'i401', 'u2501'}
_KEYS = ('guild_id', 'kind', 'asset_id')


class SharedStickerStore:
    def __init__(self, path=SHARED_STICKER_FILE, *, clock=time, legacy_sources=None):
        self.path = Path(path)
        self.clock = clock
        self.legacy_sources = {owner: Path(source) for owner, source in (legacy_sources or {}).items()}
        if set(self.legacy_sources) - _IDENTITIES:
            raise ValueError('Unknown sticker source identity')
        self._preload_complete = False
        self._preloading = False
        self.learning_lock = asyncio.Lock()
        self.auto_next_check = 0.0
        self._connection = None
        self._catalog = None
        self._closed = False

    @property
    def connection(self):
        if self._closed:
            raise RuntimeError('Shared sticker store is closed')
        if self._connection is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            existed = self.path.exists()
            self._connection = sqlite3.connect(self.path, timeout=3)
            if not existed and self.path.is_file():
                os.chmod(self.path, 0o600)
            self._catalog = StickerCatalog(self._connection, clock=self.clock)
            self._connection.executescript('''
                CREATE TABLE IF NOT EXISTS shared_sticker_imports (
                    owner_key TEXT PRIMARY KEY, imported_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS shared_sticker_import_archive (
                    owner_key TEXT NOT NULL, table_name TEXT NOT NULL,
                    guild_id INTEGER NOT NULL, kind TEXT NOT NULL, asset_id INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    PRIMARY KEY(owner_key,table_name,guild_id,kind,asset_id));
                CREATE TABLE IF NOT EXISTS shared_sticker_attempts (
                    owner_key TEXT NOT NULL, local_request_id TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    PRIMARY KEY(owner_key,local_request_id));
                CREATE INDEX IF NOT EXISTS shared_sticker_attempts_started
                    ON shared_sticker_attempts(started_at);
            ''')
        return self._connection

    @property
    def db(self):
        return self.connection

    @property
    def catalog(self):
        self.connection
        self.preload_sources()
        return self._catalog

    def preload_sources(self):
        """Load every existing legacy source before exposing shared operations.

        Paths are supplied by trusted application wiring, never by API users.
        Missing sources are not marked imported: their own Cog can migrate its
        newly initialized database later. A failure blocks catalogue access and
        attempt reservations until a later successful preload.
        """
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

    def close(self):
        if self._connection is not None:
            self._connection.close()
            self._connection = None
            self._catalog = None
        self._closed = True

    @staticmethod
    def _rows(connection, table):
        cursor = connection.execute('SELECT * FROM "' + table + '"')
        columns = [item[0] for item in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    @staticmethod
    def _asset_priority(row):
        # A forgotten image cannot be revived by an older automatic or manual
        # caption from its sister. Later explicit correct() remains available.
        return (row.get('state') == 'ignored', bool(row.get('manual')),
                row.get('state') == 'ready',
                row.get('learned_at', 0) or row.get('created_at', 0), row.get('revision', 0))

    def _replace(self, table, row):
        columns = [item[1] for item in self.connection.execute('PRAGMA table_info("'+table+'")')]
        columns = [column for column in columns if column in row]
        quoted = ','.join('"'+column+'"' for column in columns)
        self.connection.execute('INSERT OR REPLACE INTO "'+table+'" ('+quoted+') VALUES ('+
                                ','.join('?' for _ in columns)+')', [row[column] for column in columns])

    def migrate(self, identity_key, source_connection, *, now=None):
        """Import each legacy source once without writing to that source.

        Every original image/meaning row is archived, including conflicting
        alternatives. Existing tables in the character databases remain intact.
        Legacy union may exceed the normal admission cap: retain those sourced
        rows (especially ignored/manual tombstones), while StickerCatalog's
        existing cap prevents admitting further new assets until space exists.
        """
        if identity_key not in _IDENTITIES:
            raise ValueError('Unknown sticker source identity')
        db = self.connection
        if db.execute('SELECT 1 FROM shared_sticker_imports WHERE owner_key=?', (identity_key,)).fetchone():
            return False
        now = self.clock() if now is None else now
        available = {row[0] for row in source_connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assets = self._rows(source_connection, 'chat_assets') if 'chat_assets' in available else []
        meanings = self._rows(source_connection, 'chat_asset_meanings') if 'chat_asset_meanings' in available else []
        attempts = source_connection.execute('SELECT id,started_at FROM requests WHERE proactive=5 AND started_at>?',
                    (now-CATALOG_WINDOW,)).fetchall() if 'requests' in available else []
        with db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM shared_sticker_imports WHERE owner_key=?', (identity_key,)).fetchone():
                return False
            for table, rows in (('chat_assets', assets), ('chat_asset_meanings', meanings)):
                for row in rows:
                    key = tuple(row[column] for column in _KEYS)
                    db.execute('INSERT INTO shared_sticker_import_archive VALUES (?,?,?,?,?,?)',
                               (identity_key, table, *key, json.dumps(row, ensure_ascii=False)))
                    if table == 'chat_assets':
                        current = self._catalog.get(*key)
                        if current is None or self._asset_priority(row) > self._asset_priority(current):
                            self._replace(table, row)
                        active = self._catalog.get(*key)
                        if active['state'] == 'ignored':
                            db.execute('DELETE FROM chat_asset_meanings WHERE guild_id=? AND kind=? AND asset_id=?',key)
                    else:
                        asset = self._catalog.get(*key)
                        if asset is None or asset['state'] == 'ignored':
                            continue
                        cursor = db.execute('SELECT updated_at,revision FROM chat_asset_meanings '
                                            'WHERE guild_id=? AND kind=? AND asset_id=?', key)
                        current = cursor.fetchone()
                        if current is None or (row.get('updated_at',0), row.get('revision',0)) > tuple(current):
                            self._replace(table, row)
            # Startup must not reset the previous two-attempt global allowance.
            db.execute('DELETE FROM shared_sticker_attempts WHERE started_at<=?', (now-CATALOG_WINDOW,))
            db.executemany('INSERT OR IGNORE INTO shared_sticker_attempts VALUES (?,?,?)',
                           [(identity_key, str(ident), at) for ident, at in attempts])
            db.execute('INSERT INTO shared_sticker_imports VALUES (?,?)', (identity_key,now))
        return True

    def remaining(self, now=None):
        self.preload_sources()
        now = self.clock() if now is None else now
        count = self.connection.execute('SELECT COUNT(*) FROM shared_sticker_attempts WHERE started_at>?',
                                         (now-CATALOG_WINDOW,)).fetchone()[0]
        return max(0, CATALOG_LIMIT-count)

    def reserve_attempt(self, now=None, owner_key='', local_request_id=None):
        """Atomically consume one shared HTTP attempt, never refund failures."""
        if owner_key not in _IDENTITIES or local_request_id is None:
            raise ValueError('A character and local request ID are required')
        self.preload_sources()
        now = self.clock() if now is None else now
        db = self.connection
        with db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM shared_sticker_attempts WHERE started_at<=?', (now-CATALOG_WINDOW,))
            if not self.remaining(now):
                return False
            return bool(db.execute('INSERT OR IGNORE INTO shared_sticker_attempts VALUES (?,?,?)',
                                   (owner_key,str(local_request_id),now)).rowcount)
