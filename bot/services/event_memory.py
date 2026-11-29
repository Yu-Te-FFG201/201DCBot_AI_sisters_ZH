from __future__ import annotations

import json
import re
import sqlite3
import time
import unicodedata
from dataclasses import dataclass
from typing import TYPE_CHECKING

from bot.services.event_cues import (merge_event_time, event_date_from_text, event_date_reference, explicit_new_session, extract_event_cues)

if TYPE_CHECKING:
    from bot.services.semantic_history import SemanticHistory


EVENT_FIELDS = {"title": 80, "time": 100, "place": 100, "status": 40, "notes": 180}
EVENT_STATUSES = {"planned", "pending", "cancelled", "completed"}
MAX_MUTATIONS = 4
MAX_TIMELINE = 100
EPISODE_OUTCOMES = {
    "initial", "direct", "replied", "quiet", "closed", "rate_limited",
    "skipped", "failed", "superseded", "no_audience", "same_batch",
}
_TERMS = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]+")
_CURRENT_EPISODE = """
    event_id = ? AND source_message_id = ?
    AND EXISTS (
        SELECT 1 FROM chat_events
        WHERE id = chat_event_changes.event_id AND guild_id = ?
    )
    AND NOT EXISTS (
        SELECT 1 FROM chat_event_changes AS newer
        WHERE newer.event_id = chat_event_changes.event_id
        AND newer.source_message_id > chat_event_changes.source_message_id
    )
"""


def _text(value: object, maximum: int) -> str:
    return " ".join(value.split())[:maximum] if isinstance(value, str) else ""


def _key(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()


def _terms(value: str) -> set[str]:
    terms = set()
    for word in _TERMS.findall(_key(value)):
        if word.isascii():
            terms.add(word)
        else:
            terms.update(word[index:index + 2] for index in range(len(word) - 1))
    return terms


@dataclass(frozen=True)
class Event:
    id: int
    title: str
    time: str
    place: str
    status: str
    notes: str
    source_message_id: int
    updated_at: float
    source_channel_id: int = 0
    event_date: str = ""

    def as_context(self) -> dict:
        return {
            "event_id": self.id,
            "source_channel_id": self.source_channel_id,
            "event_date": self.event_date,
            **{field: getattr(self, field) for field in EVENT_FIELDS if getattr(self, field)},
        }


@dataclass(frozen=True)
class EventChange:
    event_id: int
    title: str
    source_message_id: int
    updated_at: float
    changes: dict[str, str]
    is_initial: bool = False
    episode_outcome: str | None = None
    episode_reply_id: int | None = None
    source_channel_id: int = 0


def rank_events(
    events: list[Event], query: str, semantic_history: SemanticHistory | None = None, limit: int = 5,
) -> list[Event]:
    if len(events) <= 1:
        return events[:limit]
    passages = {
        event.id: "。".join([*(getattr(event, field) for field in EVENT_FIELDS if getattr(event, field)),
                            *([event.event_date] if event.event_date else [])])
        for event in events
    }
    scores = semantic_history.scores(query, list(passages.values())) if semantic_history else {}
    terms = _terms(query)
    query_key = _key(query)

    def rank(event: Event) -> tuple[bool, float, int, float]:
        title_key = _key(event.title)
        return (
            len(title_key) >= 2 and title_key in query_key,
            scores.get(passages[event.id], 0.0),
            len(terms & _terms(passages[event.id])),
            event.updated_at,
        )

    return sorted(events, key=rank, reverse=True)[:limit]


class EventMemory:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS chat_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                title_key TEXT NOT NULL,
                event_time TEXT NOT NULL DEFAULT '',
                place TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                source_message_id INTEGER NOT NULL,
                updated_at REAL NOT NULL,
                event_date TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS chat_events_recent
                ON chat_events(guild_id, source_message_id DESC);
            CREATE TABLE IF NOT EXISTS chat_event_changes (
                event_id INTEGER NOT NULL REFERENCES chat_events(id),
                source_message_id INTEGER NOT NULL,
                updated_at REAL NOT NULL,
                changes TEXT NOT NULL,
                is_initial INTEGER NOT NULL DEFAULT 0,
                episode_outcome TEXT,
                episode_reply_id INTEGER,
                source_channel_id INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (event_id, source_message_id)
            );
        """)
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in connection.execute("PRAGMA table_info(chat_event_changes)")}
            if "is_initial" not in columns:
                connection.execute("ALTER TABLE chat_event_changes ADD COLUMN is_initial INTEGER NOT NULL DEFAULT 0")
            if "episode_outcome" not in columns:
                connection.execute("ALTER TABLE chat_event_changes ADD COLUMN episode_outcome TEXT")
            if "episode_reply_id" not in columns:
                connection.execute("ALTER TABLE chat_event_changes ADD COLUMN episode_reply_id INTEGER")
            if "source_channel_id" not in columns:
                connection.execute(
                    "ALTER TABLE chat_event_changes ADD COLUMN source_channel_id INTEGER NOT NULL DEFAULT 0"
                )
            connection.execute(
                "UPDATE chat_event_changes SET source_channel_id = ("
                "SELECT channel_id FROM chat_events WHERE id = chat_event_changes.event_id) "
                "WHERE source_channel_id = 0"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS chat_event_aliases ("
                "guild_id INTEGER NOT NULL, alias_id INTEGER NOT NULL, event_id INTEGER NOT NULL, "
                "PRIMARY KEY (guild_id, alias_id))"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS chat_event_sources ("
                "event_id INTEGER NOT NULL, channel_id INTEGER NOT NULL, PRIMARY KEY (event_id, channel_id))"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS chat_event_message_links ("
                "guild_id INTEGER NOT NULL, source_id INTEGER NOT NULL, message_id INTEGER NOT NULL, "
                "PRIMARY KEY (guild_id, source_id))"
            )
            event_columns = {row[1] for row in connection.execute("PRAGMA table_info(chat_events)")}
            if "event_date" not in event_columns:
                connection.execute("ALTER TABLE chat_events ADD COLUMN event_date TEXT NOT NULL DEFAULT ''")
            indexes = connection.execute("PRAGMA index_list(chat_events)").fetchall()
            title_unique = any(
                bool(index[2]) and "title_key" in [row[2] for row in connection.execute(
                    'PRAGMA index_info("' + index[1].replace('"', '""') + '")'
                )] for index in indexes
            )
            if title_unique:
                self._migrate_instance_ids()
            connection.execute("CREATE INDEX IF NOT EXISTS chat_events_title ON chat_events(guild_id,title_key,event_date)")
            connection.execute("DROP INDEX IF EXISTS chat_events_recent")
            connection.execute(
                "CREATE INDEX chat_events_recent ON chat_events(guild_id, source_message_id DESC)"
            )
            connection.execute(
                "INSERT OR IGNORE INTO chat_event_sources (event_id, channel_id) "
                "SELECT id, channel_id FROM chat_events"
            )
            connection.execute(
                "INSERT OR IGNORE INTO chat_event_sources (event_id, channel_id) "
                "SELECT event_id, source_channel_id FROM chat_event_changes WHERE source_channel_id > 0"
            )

    def _migrate_instance_ids(self) -> None:
        """Drop title uniqueness atomically without merging or reassigning any legacy ID.

        Timeline receipts, source links, aliases and AUTOINCREMENT high-water mark survive.
        Both old guild/title and even older channel/title schemas are copied literally.
        """
        connection = self.connection
        sequence = connection.execute("SELECT seq FROM sqlite_sequence WHERE name='chat_events'").fetchone()
        connection.execute("""
            CREATE TABLE chat_events_instances (
                id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
                title TEXT NOT NULL, title_key TEXT NOT NULL, event_time TEXT NOT NULL DEFAULT '',
                place TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
                source_message_id INTEGER NOT NULL, updated_at REAL NOT NULL, event_date TEXT NOT NULL DEFAULT ''
            )
        """)
        connection.execute(
            "INSERT INTO chat_events_instances (id,guild_id,channel_id,title,title_key,event_time,place,status,notes,"
            "source_message_id,updated_at,event_date) SELECT id,guild_id,channel_id,title,title_key,event_time,place,"
            "status,notes,source_message_id,updated_at,event_date FROM chat_events"
        )
        connection.execute("""
            CREATE TABLE chat_event_changes_instances (
                event_id INTEGER NOT NULL REFERENCES chat_events_instances(id), source_message_id INTEGER NOT NULL,
                updated_at REAL NOT NULL, changes TEXT NOT NULL,
                is_initial INTEGER NOT NULL DEFAULT 0, episode_outcome TEXT, episode_reply_id INTEGER,
                source_channel_id INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(event_id,source_message_id)
            )
        """)
        columns = "event_id,source_message_id,updated_at,changes,is_initial,episode_outcome,episode_reply_id,source_channel_id"
        connection.execute("INSERT INTO chat_event_changes_instances ("+columns+") SELECT "+columns+" FROM chat_event_changes")
        connection.execute("DROP TABLE chat_event_changes")
        connection.execute("DROP TABLE chat_events")
        connection.execute("ALTER TABLE chat_events_instances RENAME TO chat_events")
        connection.execute("ALTER TABLE chat_event_changes_instances RENAME TO chat_event_changes")
        if sequence:
            connection.execute("UPDATE sqlite_sequence SET seq=MAX(seq,?) WHERE name='chat_events'",(sequence[0],))

    @staticmethod
    def _source_timestamp(source_id: int) -> float:
        stamp = ((source_id >> 22) + 1420070400000) / 1000
        return stamp if 1577836800 <= stamp <= time.time()+86400 else time.time()

    def _date(self, value: str, source_id: int) -> str:
        return event_date_from_text(value, self._source_timestamp(source_id))

    def local_mutation(self, cues: dict, candidates: list[Event], *, channel_id: int,
                       source_id: int, text: str) -> dict | None:
        """Conservative local routing; ambiguous same-title plans await clarification."""
        if not cues:
            return None
        fields = {key:value for key,value in cues.items() if key not in {'correction','new_session'}}
        title = fields.get('title','')
        correction = bool(cues.get('correction'))
        new_session = bool(cues.get('new_session')) and explicit_new_session(text)
        selected, create = self._resolve_instance(
            candidates, title=title, date=(self._date(fields.get('time',''),source_id)
                or event_date_reference(text,self._source_timestamp(source_id))),
            new_session=new_session, correction=correction, channel_id=channel_id,
        )
        if selected is not None:
            fields['event_id'] = selected.id
            fields.pop('title',None)
        elif not create or not title:
            return None
        if new_session:
            fields['new_session']=True
        fields['evidence']=text
        return fields

    def _resolve_instance(self, candidates: list[Event], *, title: str, date: str,
                          new_session: bool, correction: bool, channel_id: int) -> tuple[Event | None,bool]:
        if new_session and title:
            return None,True
        matching = [e for e in candidates if _key(e.title)==_key(title)] if title else [
            e for e in candidates if e.status not in {'completed','cancelled'}
            and channel_id in self.source_channels_from_event(e)]
        if not matching:
            return None,bool(title and not correction)
        if date:
            dated=[e for e in matching if e.event_date==date]
            if len(dated)==1:
                return (dated[0],False) if dated[0].status not in {'completed','cancelled'} else (None,False)
            if dated:
                return None,False
            # A correction may move an existing plan to a different day. A new
            # definite date without correction distinguishes a separate session.
            if all(e.event_date for e in matching) and not correction:
                return None,True
        if len(matching)==1 and matching[0].status not in {'completed','cancelled'}:
            if title and not correction and channel_id not in self.source_channels_from_event(matching[0]):
                return None,False
            return matching[0],False
        return None,False

    def source_channels_from_event(self,event: Event) -> list[int]:
        return [row[0] for row in self.connection.execute(
            "SELECT channel_id FROM chat_event_sources WHERE event_id=?",(event.id,))]

    def _canonical_id(self, guild_id: int, event_id: int) -> int | None:
        row = self.connection.execute(
            "SELECT id FROM chat_events WHERE guild_id = ? AND id = ? UNION ALL "
            "SELECT events.id FROM chat_event_aliases AS aliases JOIN chat_events AS events "
            "ON events.id = aliases.event_id AND events.guild_id = aliases.guild_id "
            "WHERE aliases.guild_id = ? AND aliases.alias_id = ? LIMIT 1",
            (guild_id, event_id, guild_id, event_id),
        ).fetchone()
        return row[0] if row else None

    def source_channels(self, guild_id: int, event_id: int) -> list[int]:
        event_id = self._canonical_id(guild_id, event_id)
        if event_id is None:
            return []
        return [row[0] for row in self.connection.execute(
            "SELECT channel_id FROM chat_event_sources WHERE event_id = ? AND channel_id > 0 ORDER BY channel_id",
            (event_id,),
        )]

    def register_source_message(self, guild_id: int, source_id: int, message_id: int) -> bool:
        """Resolve a slash interaction's ordering ID to its actual Discord reply message."""
        if any(type(value) is not int or value <= 0 for value in (guild_id, source_id, message_id)):
            return False
        with self.connection:
            return bool(self.connection.execute(
                "INSERT INTO chat_event_message_links (guild_id, source_id, message_id) SELECT ?, ?, ? "
                "WHERE EXISTS (SELECT 1 FROM chat_events WHERE guild_id = ? AND source_message_id = ?) "
                "OR EXISTS (SELECT 1 FROM chat_event_changes AS changes "
                "JOIN chat_events AS events ON events.id = changes.event_id "
                "WHERE events.guild_id = ? AND changes.source_message_id = ?) "
                "ON CONFLICT(guild_id, source_id) DO UPDATE SET message_id = excluded.message_id",
                (guild_id, source_id, message_id, guild_id, source_id, guild_id, source_id),
            ).rowcount)

    def source_message_id(self, guild_id: int, source_id: int) -> int:
        row = self.connection.execute(
            "SELECT message_id FROM chat_event_message_links WHERE guild_id = ? AND source_id = ?",
            (guild_id, source_id),
        ).fetchone()
        return row[0] if row else source_id

    def _prune_message_links(self, guild_id: int) -> None:
        self.connection.execute(
            "DELETE FROM chat_event_message_links WHERE guild_id = ? "
            "AND NOT EXISTS (SELECT 1 FROM chat_events WHERE guild_id = chat_event_message_links.guild_id "
            "AND source_message_id = chat_event_message_links.source_id) "
            "AND NOT EXISTS (SELECT 1 FROM chat_event_changes AS changes "
            "JOIN chat_events AS events ON events.id = changes.event_id "
            "WHERE events.guild_id = chat_event_message_links.guild_id "
            "AND changes.source_message_id = chat_event_message_links.source_id)",
            (guild_id,),
        )

    def recent(self, guild_id: int, channel_id: int, limit: int = 30) -> list[Event]:
        return [Event(*row) for row in self.connection.execute(
            "SELECT id, title, event_time, place, status, notes, source_message_id, updated_at, channel_id, event_date "
            "FROM chat_events WHERE guild_id = ? "
            "ORDER BY source_message_id DESC, id DESC LIMIT ?",
            (guild_id, limit),
        )]

    def get(self, guild_id: int, channel_id: int, event_id: int) -> Event | None:
        event_id = self._canonical_id(guild_id, event_id)
        row = self.connection.execute(
            "SELECT id, title, event_time, place, status, notes, source_message_id, updated_at, channel_id, event_date "
            "FROM chat_events WHERE guild_id = ? AND id = ?",
            (guild_id, event_id),
        ).fetchone()
        return Event(*row) if row else None

    def open_events(self, guild_id: int, channel_id: int, limit: int = 5) -> list[Event]:
        return [Event(*row) for row in self.connection.execute(
            "SELECT id, title, event_time, place, status, notes, source_message_id, updated_at, channel_id, event_date "
            "FROM chat_events WHERE guild_id = ? "
            "AND status NOT IN ('cancelled', 'completed') AND (status = 'pending' OR event_time = '' OR place = '') "
            "ORDER BY source_message_id DESC LIMIT ?", (guild_id, limit),
        )]

    def timeline(
        self, guild_id: int, channel_id: int, limit: int = 10, *, event_id: int | None = None,
    ) -> list[EventChange]:
        if event_id is not None:
            event_id = self._canonical_id(guild_id, event_id)
            if event_id is None:
                return []
        return self._read_changes(
            "AND (? IS NULL OR events.id = ?) ORDER BY changes.source_message_id DESC, changes.event_id DESC LIMIT ?",
            (guild_id, event_id, event_id, limit),
        )

    def changes_at(self, guild_id: int, channel_id: int, source_message_id: int) -> list[EventChange]:
        return self._read_changes(
            "AND changes.source_message_id = ? ORDER BY changes.event_id",
            (guild_id, source_message_id),
        )

    def _read_changes(self, selection: str, parameters: tuple) -> list[EventChange]:
        rows = self.connection.execute(
            "SELECT changes.event_id, events.title, changes.source_message_id, changes.updated_at, changes.changes, "
            "changes.is_initial, changes.episode_outcome, changes.episode_reply_id, changes.source_channel_id "
            "FROM chat_event_changes AS changes JOIN chat_events AS events ON events.id = changes.event_id "
            "WHERE events.guild_id = ? " + selection,
            parameters,
        )
        return [
            EventChange(event_id, title, source, updated, json.loads(data), bool(initial), outcome, reply_id, channel)
            for event_id, title, source, updated, data, initial, outcome, reply_id, channel in rows
        ]

    def episode_is_current(self, guild_id: int, channel_id: int, event_id: int, source_message_id: int) -> bool:
        event_id = self._canonical_id(guild_id, event_id)
        return self.connection.execute(
            "SELECT 1 FROM chat_event_changes WHERE " + _CURRENT_EPISODE,
            (event_id, source_message_id, guild_id),
        ).fetchone() is not None

    def claim_episode(self, guild_id: int, channel_id: int, event_id: int, source_message_id: int) -> bool:
        event_id = self._canonical_id(guild_id, event_id)
        with self.connection:
            return bool(self.connection.execute(
                "UPDATE chat_event_changes SET episode_outcome = 'claimed' "
                "WHERE episode_outcome = 'pending' AND " + _CURRENT_EPISODE,
                (event_id, source_message_id, guild_id),
            ).rowcount)

    def finish_episode(
        self, guild_id: int, channel_id: int, event_id: int, source_message_id: int,
        outcome: str, *, reply_id: int | None = None,
    ) -> bool:
        if outcome not in EPISODE_OUTCOMES:
            raise ValueError(f"Unsupported episode outcome: {outcome}")
        if outcome == "replied" and (type(reply_id) is not int or reply_id <= 0):
            raise ValueError("A replied episode requires the sent Discord message ID.")
        if outcome != "replied" and reply_id is not None:
            raise ValueError("Only a replied episode can have a Discord message ID.")
        event_id = self._canonical_id(guild_id, event_id)
        with self.connection:
            return bool(self.connection.execute(
                "UPDATE chat_event_changes SET episode_outcome = ?, episode_reply_id = ? "
                "WHERE event_id = ? AND source_message_id = ? AND episode_outcome = 'claimed' "
                "AND EXISTS (SELECT 1 FROM chat_events "
                "WHERE id = chat_event_changes.event_id AND guild_id = ?)",
                (outcome, reply_id, event_id, source_message_id, guild_id),
            ).rowcount)

    def forget(self, guild_id: int, channel_id: int, event_id: int) -> bool:
        event_id = self._canonical_id(guild_id, event_id)
        if event_id is None:
            return False
        scope = (event_id, guild_id)
        with self.connection:
            self.connection.execute(
                "DELETE FROM chat_event_changes WHERE event_id IN ("
                "SELECT id FROM chat_events WHERE id = ? AND guild_id = ?)", scope,
            )
            self.connection.execute("DELETE FROM chat_event_sources WHERE event_id = ?", (event_id,))
            self.connection.execute(
                "DELETE FROM chat_event_aliases WHERE guild_id = ? AND event_id = ?", (guild_id, event_id),
            )
            removed = bool(self.connection.execute(
                "DELETE FROM chat_events WHERE id = ? AND guild_id = ?", scope,
            ).rowcount)
            self._prune_message_links(guild_id)
            return removed

    def apply(
        self, guild_id: int, channel_id: int, mutations: object, candidates: list[Event], *,
        source_message_id: int, source_text: str,
    ) -> int:
        if not isinstance(mutations, list) or type(source_message_id) is not int or source_message_id <= 0:
            return 0
        allowed_ids = {canonical for event in candidates
                       if (canonical := self._canonical_id(guild_id, event.id)) is not None}
        candidates = [event for event in candidates if event.id in allowed_ids]
        source_text = " ".join(source_text.split())
        source_key = _key(source_text)
        updated_at = time.time()
        changed = 0
        with self.connection:
            for item in mutations[:MAX_MUTATIONS]:
                if not isinstance(item, dict):
                    continue
                evidence = _text(item.get("evidence"), 240)
                if not evidence or evidence not in source_text:
                    continue
                fields = {field: value for field, length in EVENT_FIELDS.items()
                          if (value := _text(item.get(field), length))}
                if fields.get("status") not in EVENT_STATUSES:
                    fields.pop("status", None)
                for field in ("time", "place"):
                    if field in fields and _key(fields[field]) not in source_key:
                        del fields[field]
                event_id = item.get("event_id")
                # A generic romantic invitation to the bot is not a concrete
                # shared schedule. Never invent an event from a pronoun question.
                existing = next((event for event in candidates if event.id == event_id), None)
                romantic = fields.get('title') or (existing.title if existing else '')
                if (romantic in {'約會', '约会'} and not fields.get('time') and not fields.get('place')
                        and not (existing and (existing.time or existing.place))):
                    if fields.get('status') not in {'cancelled', 'completed'}:
                        continue
                new_session = explicit_new_session(source_text) and explicit_new_session(evidence)
                date = (self._date(fields.get('time',''),source_message_id)
                        or event_date_reference(source_text,self._source_timestamp(source_message_id)))
                # A model-supplied normalized date is never an independent fact.
                if item.get('event_date') and item['event_date'] != date:
                    continue
                if new_session:
                    if not fields.get('title') and existing is not None and _key(existing.title) in source_key:
                        fields['title']=existing.title
                    event_id = None
                is_initial = event_id is None
                if is_initial:
                    if self.connection.execute(
                        "SELECT 1 FROM chat_events WHERE guild_id=? AND title_key=? AND source_message_id=?",
                        (guild_id,_key(fields.get('title','')),source_message_id),
                    ).fetchone():
                        continue
                    cues = extract_event_cues(source_text) or {}
                    selected, create = self._resolve_instance(
                        candidates,title=fields.get('title',''),date=date,new_session=new_session,
                        correction=bool(cues.get('correction')),channel_id=channel_id,
                    )
                    if selected is not None:
                        event_id,is_initial=selected.id,False
                        fields=self._update(guild_id,channel_id,event_id,fields,source_message_id,updated_at)
                    elif create:
                        # Semantic context may contain only four visible events.
                        # Never treat an omitted/private same-title plan as absent,
                        # or resolve its ID without source authorization.
                        omitted = self.connection.execute(
                            "SELECT id,event_date FROM chat_events WHERE guild_id=? AND title_key=?",
                            (guild_id,_key(fields.get('title',''))),
                        ).fetchall()
                        if not new_session and any(
                            ident not in allowed_ids and (not date or not old_date or old_date==date)
                            for ident,old_date in omitted
                        ):
                            continue
                        event_id = self._create(guild_id,channel_id,fields,source_message_id,updated_at,event_date=date)
                    else:
                        continue
                elif (type(event_id) is int
                      and (event_id := self._canonical_id(guild_id, event_id)) in allowed_ids):
                    current = self.get(guild_id,channel_id,event_id)
                    cues = extract_event_cues(source_text) or {}
                    if (date and current is not None and current.event_date and date != current.event_date
                            and not cues.get('correction')):
                        # A generated ID is not explicit user intent. A different
                        # date without a correction must not move the old session.
                        continue
                    fields = self._update(
                        guild_id, channel_id, event_id, fields, source_message_id, updated_at,
                    )
                else:
                    continue
                if event_id is None or not fields:
                    continue
                self.connection.execute(
                    "UPDATE chat_event_changes SET episode_outcome = 'superseded' "
                    "WHERE event_id = ? AND episode_outcome = 'pending' AND source_message_id < ?",
                    (event_id, source_message_id),
                )
                self.connection.execute(
                    "INSERT INTO chat_event_changes "
                    "(event_id, source_message_id, updated_at, changes, is_initial, episode_outcome, source_channel_id) "
                    "VALUES (?, ?, ?, ?, ?, 'pending', ?)",
                    (event_id, source_message_id, updated_at, json.dumps(fields, ensure_ascii=False), is_initial, channel_id),
                )
                self.connection.execute(
                    "INSERT OR IGNORE INTO chat_event_sources (event_id, channel_id) VALUES (?, ?)",
                    (event_id, channel_id),
                )
                changed += 1
            if changed:
                self.connection.execute(
                    "DELETE FROM chat_event_changes WHERE rowid IN ("
                    "SELECT changes.rowid FROM chat_event_changes AS changes "
                    "JOIN chat_events AS events ON events.id = changes.event_id "
                    "WHERE events.guild_id = ? "
                    "ORDER BY changes.source_message_id DESC, changes.event_id DESC LIMIT -1 OFFSET ?)",
                    (guild_id, MAX_TIMELINE),
                )
                self._prune_message_links(guild_id)
        return changed

    def _create(
        self, guild_id: int, channel_id: int, fields: dict[str, str], source: int, updated_at: float,
        *, event_date: str = "",
    ) -> int | None:
        title = fields.get("title")
        if not title or not any(fields.get(field) for field in ("time", "place", "status", "notes")):
            return None
        result = self.connection.execute(
            "INSERT INTO chat_events (guild_id, channel_id, title, title_key, event_time, place, status, notes, "
            "source_message_id, updated_at, event_date) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (guild_id, channel_id, title, _key(title), *(fields.get(field, "") for field in
                                                      ("time", "place", "status", "notes")), source, updated_at, event_date or self._date(fields.get("time",""),source)),
        )
        return result.lastrowid if result.rowcount else None

    def _update(
        self, guild_id: int, channel_id: int, event_id: int, fields: dict[str, str], source: int, updated_at: float,
    ) -> dict[str, str]:
        row = self.connection.execute(
            "SELECT id, title, event_time, place, status, notes, source_message_id, updated_at, channel_id, event_date "
            "FROM chat_events WHERE id = ? AND guild_id = ? AND source_message_id < ? "
            "AND status NOT IN ('cancelled', 'completed')",
            (event_id, guild_id, source),
        ).fetchone()
        if row is None:
            return {}
        old = Event(*row)
        next_date = self._date(fields.get("time", ""),source) or old.event_date
        if fields.get("time") and old.time:
            fields["time"] = merge_event_time(old.time, fields["time"])
        changes = {field: value for field, value in fields.items() if value != getattr(old, field)}
        if not changes:
            if fields:
                self.connection.execute(
                    "UPDATE chat_events SET source_message_id = ?, channel_id = ? "
                    "WHERE id = ? AND guild_id = ? AND source_message_id < ? "
                    "AND status NOT IN ('cancelled', 'completed')",
                    (source, channel_id, event_id, guild_id, source),
                )
                self.connection.execute(
                    "INSERT OR IGNORE INTO chat_event_sources (event_id, channel_id) VALUES (?, ?)",
                    (event_id, channel_id),
                )
            return {}
        merged = {field: changes.get(field, getattr(old, field)) for field in EVENT_FIELDS}
        try:
            result = self.connection.execute(
                "UPDATE chat_events SET title = ?, title_key = ?, event_time = ?, place = ?, status = ?, "
                "notes = ?, source_message_id = ?, updated_at = ?, channel_id = ?, event_date = ? "
                "WHERE id = ? AND guild_id = ? AND source_message_id < ? "
                "AND status NOT IN ('cancelled', 'completed')",
                (merged["title"], _key(merged["title"]), merged["time"], merged["place"], merged["status"],
                 merged["notes"], source, updated_at, channel_id,
                 next_date if "time" in changes else old.event_date, event_id, guild_id, source),
            )
        except sqlite3.IntegrityError:
            return {}
        return changes if result.rowcount else {}
