"""SQLite conversation persistence and request accounting, preserving existing tables."""
from __future__ import annotations
import json
import sqlite3
from time import time
import discord
from bot.services.chat_types import ChatHistory
from bot.services.chat_config import HISTORY_SECONDS, MAX_HISTORY_MESSAGES, REQUEST_HISTORY_SECONDS, SHARED_CHAT_AUTHOR_ID
from bot.services.source_visibility import can_use_sources


class ConversationStore:
    def __init__(self, connection: sqlite3.Connection, *, clock=time):
        self.connection = connection
        self.clock = clock
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS watched_channels (id INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS chat_feature_seeds (name TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS speech_mutes (channel_id INTEGER PRIMARY KEY, expires_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS chat_turns (
                message_id INTEGER PRIMARY KEY,
                channel_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                expires_at REAL NOT NULL,
                history TEXT NOT NULL,
                is_current INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS chat_turns_expiry ON chat_turns(expires_at);
            CREATE UNIQUE INDEX IF NOT EXISTS chat_turns_current
                ON chat_turns(channel_id, user_id) WHERE is_current = 1;
            CREATE TABLE IF NOT EXISTS chat_memories (
                guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, fact TEXT NOT NULL,
                saved_at REAL NOT NULL, PRIMARY KEY (guild_id, user_id, fact)
            );
            CREATE TABLE IF NOT EXISTS requests (
                id INTEGER PRIMARY KEY,
                started_at REAL NOT NULL,
                proactive INTEGER NOT NULL,
                input_tokens INTEGER,
                total_tokens INTEGER
            );
            CREATE INDEX IF NOT EXISTS requests_started_at ON requests(started_at);
            CREATE TABLE IF NOT EXISTS llm_provider_requests (
                request_id INTEGER PRIMARY KEY, provider TEXT NOT NULL, model TEXT NOT NULL,
                outcome TEXT NOT NULL DEFAULT 'pending'
            );
            CREATE TABLE IF NOT EXISTS watch_profiles (
                channel_id INTEGER PRIMARY KEY, profile TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS chat_memory_versions (
                guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, revision INTEGER NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            );
        """)
        columns = {row[1] for row in self.connection.execute("PRAGMA table_info(chat_turns)")}
        if "guild_id" not in columns:
            with self.connection:
                self.connection.execute("ALTER TABLE chat_turns ADD COLUMN guild_id INTEGER")
        self.connection.execute("CREATE INDEX IF NOT EXISTS chat_turns_member ON chat_turns(guild_id, user_id, is_current, message_id)")

    def bind_history_guild(self, guild: discord.Guild) -> None:
        channels = [row[0] for row in self.connection.execute(
            "SELECT DISTINCT channel_id FROM chat_turns WHERE guild_id IS NULL",
        )]
        with self.connection:
            for channel_id in channels:
                if guild.get_channel_or_thread(channel_id) is not None:
                    self.connection.execute("UPDATE chat_turns SET guild_id = ? WHERE channel_id = ? AND guild_id IS NULL",
                                       (guild.id, channel_id))

    def visible_chat_history(self, encoded: str, source_channel_id: int, member: discord.Member, destination=None) -> ChatHistory | None:
        history = json.loads(encoded)
        source_ids = {source_channel_id, *(turn.get("source_channel_id", source_channel_id) for turn in history)}
        for turn in history:
            source_ids.update(turn.get('source_channel_ids',[]))
        if not can_use_sources(member.guild, source_ids, destination=destination, member=member):
            return None
        return [
            {**turn, "source_channel_id": turn.get("source_channel_id", source_channel_id)} for turn in history
        ]

    def reset_chat_history(self, guild: discord.Guild, user_id: int) -> None:
        self.bind_history_guild(guild)
        with self.connection:
            self.connection.execute(
                "UPDATE chat_turns SET is_current = 0 WHERE guild_id = ? AND user_id = ? AND is_current = 1",
                (guild.id, user_id),
            )

    def current_chat_history(self, member: discord.Member, destination=None) -> ChatHistory:
        self.bind_history_guild(member.guild)
        rows = self.connection.execute(
            "SELECT history, channel_id FROM chat_turns WHERE guild_id = ? AND user_id = ? "
            "AND is_current = 1 AND expires_at > ? ORDER BY message_id DESC", (member.guild.id, member.id, self.clock()),
        )
        for encoded, source in rows:
            history = self.visible_chat_history(encoded, source, member, destination)
            if history is not None:
                return history
        return []

    def replied_chat_history(self, message_id: int, channel_id: int, member: discord.Member) -> ChatHistory | None:
        self.bind_history_guild(member.guild)
        row = self.connection.execute(
            "SELECT user_id, history FROM chat_turns WHERE message_id = ? AND channel_id = ? AND guild_id = ? AND expires_at > ?",
            (message_id, channel_id, member.guild.id, self.clock()),
        ).fetchone()
        if row is None:
            return None
        return self.visible_chat_history(row[1], channel_id, member, member.guild.get_channel_or_thread(channel_id)) if row[0] in {member.id, SHARED_CHAT_AUTHOR_ID} else []

    def remember_reply(
        self, message_id: int, channel_id: int, user_id: int, history: ChatHistory, *, guild_id: int, make_current: bool = True,
    ) -> None:
        with self.connection:
            if make_current:
                self.connection.execute(
                    "UPDATE chat_turns SET is_current = 0 WHERE guild_id = ? AND user_id = ? AND is_current = 1",
                    (guild_id, user_id),
                )
            self.connection.execute(
                "INSERT INTO chat_turns (message_id, channel_id, user_id, expires_at, history, is_current, guild_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (message_id, channel_id, user_id, self.clock() + HISTORY_SECONDS,
                 json.dumps([
                     {**turn, "source_channel_id": turn.get("source_channel_id", channel_id)}
                     for turn in history[-MAX_HISTORY_MESSAGES:]
                 ], ensure_ascii=False), make_current, guild_id),
            )

    def amend_reply_history(self, message_id, channel_id, user_id, history, *, guild_id, require_current=True):
        """Update delivered text without refreshing expiry or reviving a reset session."""
        with self.connection:
            return bool(self.connection.execute(
                'UPDATE chat_turns SET history=? WHERE message_id=? AND channel_id=? AND user_id=? '
                'AND guild_id=? AND expires_at>?' + (' AND is_current=1' if require_current else ''),
                (json.dumps([{**turn,'source_channel_id':turn.get('source_channel_id',channel_id)}
                             for turn in history[-MAX_HISTORY_MESSAGES:]],ensure_ascii=False),
                 message_id,channel_id,user_id,guild_id,self.clock()),
            ).rowcount)

    def purge_chat_history(self):
        with self.connection:
            self.connection.execute("DELETE FROM chat_turns WHERE expires_at <= ?", (self.clock(),))

    def recent_history(self, member, *, now=None):
        now = self.clock() if now is None else now
        self.bind_history_guild(member.guild)
        rows = self.connection.execute(
            "SELECT message_id, history, expires_at, is_current, channel_id FROM chat_turns "
            "WHERE guild_id = ? AND user_id = ? AND expires_at > ? ORDER BY is_current DESC, message_id DESC",
            (member.guild.id, member.id, now),
        )
        visible = []
        for row in rows:
            history = self.visible_chat_history(row[1], row[4], member)
            if history is not None:
                visible.append((*row, history))
                if len(visible) == 5:
                    break
        return visible

    def reserve_request(self, now, request_mode, *, provider=None, model=""):
        # This transaction runs before the HTTP await, including across watch pools.
        with self.connection:
            self.connection.execute("DELETE FROM requests WHERE started_at <= ?", (now - REQUEST_HISTORY_SECONDS,))
            self.connection.execute("DELETE FROM llm_provider_requests WHERE request_id NOT IN (SELECT id FROM requests)")
            # SQLite may reuse an INTEGER PRIMARY KEY after all rows expire.
            # Remove old receipts before insertion, not after that ID is reused.
            existing = {row[0] for row in self.connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('gemini_key_requests','gemini_response_outcomes')")}
            for table in existing:
                self.connection.execute('DELETE FROM '+table+' WHERE request_id NOT IN (SELECT id FROM requests)')
            ident = self.connection.execute(
                "INSERT INTO requests(started_at, proactive) VALUES (?, ?)", (now, request_mode),
            ).lastrowid
            if provider:
                self.connection.execute("INSERT INTO llm_provider_requests(request_id,provider,model) VALUES (?,?,?)",
                                        (ident,provider,model))
            return ident

    def record_request_usage(self, request_id, usage):
        with self.connection:
            self.connection.execute(
                "UPDATE requests SET input_tokens = ?, total_tokens = ? WHERE id = ?",
                (usage.get("promptTokenCount"), usage.get("totalTokenCount"), request_id),
            )

    def request_usage(self, now, mode, window):
        return self.connection.execute(
            "SELECT COUNT(*), MAX(started_at) FROM requests WHERE proactive = ? AND started_at > ?",
            (mode, now - window),
        ).fetchone()

    def request_cutoff(self, now, mode, window, limit):
        row = self.connection.execute(
            "SELECT started_at FROM requests WHERE proactive = ? AND started_at > ? "
            "ORDER BY started_at DESC LIMIT 1 OFFSET ?", (mode, now - window, limit - 1),
        ).fetchone()
        return row[0] if row else None

    def quota_totals(self, now):
        minute = self.connection.execute(
            "SELECT COALESCE(SUM(input_tokens), 0), COUNT(*) - COUNT(input_tokens) "
            "FROM requests WHERE started_at > ? AND id NOT IN (SELECT request_id FROM llm_provider_requests)", (now - 60,),
        ).fetchone()
        daily = self.connection.execute(
            "SELECT COALESCE(SUM(total_tokens), 0), COUNT(*) FROM requests WHERE started_at > ? "
            "AND id NOT IN (SELECT request_id FROM llm_provider_requests)",
            (now - REQUEST_HISTORY_SECONDS,),
        ).fetchone()
        return (*minute, *daily)
