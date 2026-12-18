"""Read-only SQLite inspection, independent of HTTP or live writers."""
import json
from pathlib import Path
import sqlite3
from contextlib import closing
from time import time
from bot.application.memory_catalog import TABLES, CATEGORIES, TABLE_CATEGORIES
from bot.services.chat_mood import (
    EMOTIONS, CAUSES, TARGETS, PROFILES, EMOTION_HALF_LIFE, HISTORY_LIMIT, snapshot,
)

class MemoryInspection:
    def __init__(self, inspector):
        self.inspector = inspector

    def read_mood(self, role, guild, hours, guild_ids, *, database=None):
        """Lightweight read-only endpoint for the live affect charts."""
        profile = PROFILES[role]
        now = time()
        start = now - hours*3600
        path = Path(database or self.inspector.database).resolve()
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=3)) as c:
            c.row_factory = sqlite3.Row
            c.execute('PRAGMA query_only=ON')
            c.execute('BEGIN')
            available = {row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            guilds = set(guild_ids)
            for table in ('chat_mood', 'chat_turns', 'chat_familiarity', 'adaptive_persona'):
                if table in available:
                    guilds.update(row[0] for row in c.execute(
                        f'SELECT DISTINCT guild_id FROM "{table}" WHERE guild_id IS NOT NULL AND guild_id>0'))
            if guild and guild not in guilds:
                raise ValueError('未知伺服器')
            selected = guild or (min(guilds) if guilds else None)
            row = None
            history = []
            truncated = False
            anchor = None
            if selected is not None and 'chat_mood' in available:
                row = c.execute('SELECT valence,arousal,emotion,intensity,cause,updated_at '
                                'FROM chat_mood WHERE guild_id=?', (selected,)).fetchone()
            if selected is not None and 'chat_mood_history' in available:
                recent = c.execute(
                    'SELECT * FROM chat_mood_history WHERE guild_id=? AND recorded_at>=? '
                    'ORDER BY recorded_at DESC,id DESC LIMIT ?',
                    (selected,start,HISTORY_LIMIT+1),
                ).fetchall()
                truncated = len(recent)>HISTORY_LIMIT
                history = [dict(event) for event in reversed(recent[:HISTORY_LIMIT])]
                if not truncated:
                    previous = c.execute('SELECT valence,arousal,recorded_at FROM chat_mood_history '
                                         'WHERE guild_id=? AND recorded_at<? ORDER BY recorded_at DESC,id DESC LIMIT 1',
                                         (selected,start)).fetchone()
                    if previous:
                        anchor = dict(previous)
                for event in history:
                    for key in ('guild_id','source_channel_id','source_message_id','reply_id','user_id'):
                        event[key] = str(event[key])
                    event['emotion_label'] = EMOTIONS[event['emotion']][0]
                    event['cause_label'] = CAUSES[event['cause']]
                    event['target_label'] = TARGETS[event['target']]
            if not history and anchor is None and row is not None:
                anchor = dict(valence=row[0], arousal=row[1], recorded_at=row[5])
            return dict(
                guild_id=str(selected) if selected is not None else None,
                guild_ids=[str(value) for value in sorted(guilds)],
                state=snapshot(row,profile,now),
                saved=dict(valence=row[0],arousal=row[1],emotion=row[2],intensity=row[3],
                           cause=row[4],updated_at=row[5]) if row is not None else None,
                history=history, anchor=anchor, truncated=truncated, start=start, now=now,
                valence_half_life=profile.valence_half_life, arousal_half_life=profile.arousal_half_life,
                emotion_half_life=EMOTION_HALF_LIFE, emotions={key: value[0] for key,value in EMOTIONS.items()},
                causes=CAUSES,
            )

    def read(self, table, page, search, guild, user, *, database=None):
        # A separate OS-enforced read-only connection: never use the live writer.
        c = sqlite3.connect(Path(database or self.inspector.database).resolve().as_uri() + '?mode=ro', uri=True, timeout=3)
        c.row_factory = sqlite3.Row
        try:
            if self.inspector.shared_database is not None:
                # The attached file is read-only too. Temporary views shadow
                # legacy copies without changing either character's database.
                c.execute('ATTACH DATABASE ? AS stickers',
                          (self.inspector.shared_database.resolve().as_uri() + '?mode=ro',))
                for shared_table in ('chat_assets', 'chat_asset_meanings'):
                    c.execute(f'CREATE TEMP VIEW "{shared_table}" AS '
                              f'SELECT rowid AS __inspection_rowid,* FROM stickers."{shared_table}"')
            if self.inspector.people_database is not None:
                c.execute('ATTACH DATABASE ? AS people',
                          (self.inspector.people_database.resolve().as_uri() + '?mode=ro',))
                c.execute('CREATE TEMP VIEW chat_person_identities AS '
                          'SELECT rowid AS __inspection_rowid,* FROM people.chat_person_identities')
            c.execute('PRAGMA query_only=ON')
            c.execute('BEGIN')
            available = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                               "UNION SELECT name FROM sqlite_temp_master WHERE type='view'")}
            catalog = [{'table': t, 'label': label, 'category': TABLE_CATEGORIES[t], 'count': c.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]}
                       for t, label in TABLES.items() if t in available]
            members = [dict(r) for r in c.execute('''
                SELECT f.guild_id,f.user_id,COALESCE(r.score,50) AS score,
                    COUNT(*) AS exchanges,MAX(f.recorded_at) AS last_contact
                FROM chat_familiarity f LEFT JOIN chat_relationships r
                ON r.guild_id=f.guild_id AND r.user_id=f.user_id
                GROUP BY f.guild_id,f.user_id
                UNION ALL SELECT r.guild_id,r.user_id,r.score,0,r.updated_at FROM chat_relationships r
                WHERE NOT EXISTS(SELECT 1 FROM chat_familiarity f WHERE f.guild_id=r.guild_id AND f.user_id=r.user_id)
                ORDER BY score DESC
            ''')]
            known = {(r['guild_id'], r['user_id']) for r in members}
            for r in c.execute('''SELECT guild_id,user_id FROM chat_memories
                                  UNION SELECT guild_id,user_id FROM chat_turns WHERE user_id>0 AND guild_id IS NOT NULL
                                  UNION SELECT guild_id,user_id FROM adaptive_persona_tones'''):
                if tuple(r) not in known:
                    members.append(dict(guild_id=r[0], user_id=r[1], score=50, exchanges=0, last_contact=None))
                    known.add(tuple(r))
            names = {}
            for r in c.execute('SELECT user_id,history FROM chat_turns ORDER BY message_id DESC'):
                uid = str(r['user_id'])
                if uid in names:
                    continue
                try:
                    for turn in reversed(json.loads(r['history'])):
                        if turn.get('role') != 'user': continue
                        for part in turn.get('parts', []):
                            text = part.get('text', '')
                            if text.startswith('發話者：'):
                                names[uid] = text.splitlines()[0].removeprefix('發話者：')[:140]
                                break
                        if uid in names: break
                except (ValueError, TypeError, AttributeError):
                    continue
            categories = [dict(key=category['key'], label=category['label'], description=category['description'],
                               tables=[t for t in category['tables'] if t in available])
                          for category in CATEGORIES if any(t in available for t in category['tables'])]
            result = {'catalog': catalog, 'categories': categories, 'members': members, 'names': names}
            # Preserve snowflake precision through the browser's JSON parser.
            for member in members:
                member['guild_id'], member['user_id'] = str(member['guild_id']), str(member['user_id'])
            if not table:
                return result
            if table not in TABLES or table not in available:
                raise ValueError('未知資料分類')
            columns = [r[1] for r in c.execute(f'PRAGMA table_info("{table}")') if r[1] != '__inspection_rowid']
            clauses, args = [], []
            for column, value in [('guild_id', guild), ('user_id', user)]:
                if value and column in columns:
                    if not value.isdecimal(): raise ValueError('ID 必須是數字')
                    clauses.append(f'"{column}"=?'); args.append(value)
            if search:
                clauses.append('(' + ' OR '.join(f'CAST("{col}" AS TEXT) LIKE ?' for col in columns) + ')')
                args.extend(['%' + search + '%'] * len(columns))
            where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
            count = c.execute(f'SELECT COUNT(*) FROM "{table}"{where}', args).fetchone()[0]
            page = min(page, max(1, (count + 24)//25))
            shared_table = ((self.inspector.shared_database is not None and table in {'chat_assets','chat_asset_meanings'})
                            or (self.inspector.people_database is not None and table == 'chat_person_identities'))
            order = '__inspection_rowid' if shared_table else 'rowid'
            rows = c.execute(f'SELECT * FROM "{table}"{where} ORDER BY "{order}" DESC LIMIT 25 OFFSET ?',
                             [*args, (page-1)*25]).fetchall()
            result.update(table=table, columns=columns, count=count, page=page, page_size=25,
                          unsupported_filters=[col for col,val in [('guild_id',guild),('user_id',user)] if val and col not in columns],
                          rows=[{k: f'[本機 float32 向量：{len(r[k])} bytes]' if isinstance(r[k],bytes)
                                 else str(r[k]) if isinstance(r[k], int) and (k.endswith('_id') or abs(r[k])>2**53) else r[k]
                                 for k in columns} for r in rows])
            return result
        finally:
            c.close()
