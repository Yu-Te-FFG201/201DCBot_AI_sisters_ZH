from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from time import time
from bot.services.memory_confidence import MemoryConfidence


MEMORY_LENGTH = 160
REASON_LENGTH = 80
PRIORITY_DAYS = {1: 30, 2: 90, 3: 180}


@dataclass(frozen=True)
class MemoryEntry:
    fact: str
    priority: int
    reason: str
    pinned: bool
    reviewed_at: float
    expires_at: float | None


def clean_text(value: object, maximum: int) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    return text if 0 < len(text) <= maximum else ""


class PersonalMemory:
    """Keep scoped personal facts with explicit priority and review-based expiry."""

    def __init__(self, connection: sqlite3.Connection, limit: int = 12) -> None:
        self.connection = connection
        self.limit = limit
        self.confidence = MemoryConfidence(connection)
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS chat_memories (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                fact TEXT NOT NULL,
                saved_at REAL NOT NULL,
                PRIMARY KEY (guild_id, user_id, fact)
            );
            CREATE TABLE IF NOT EXISTS chat_memory_versions (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                revision INTEGER NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            );
            CREATE TABLE IF NOT EXISTS chat_memory_metadata (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                fact TEXT NOT NULL,
                priority INTEGER NOT NULL CHECK (priority BETWEEN 1 AND 3),
                reason TEXT NOT NULL,
                pinned INTEGER NOT NULL,
                reviewed_at REAL NOT NULL,
                expires_at REAL,
                PRIMARY KEY (guild_id, user_id, fact)
            );
            CREATE INDEX IF NOT EXISTS chat_memory_expiry
                ON chat_memory_metadata(expires_at);
        """)
        with connection:
            connection.execute(
                "INSERT OR IGNORE INTO chat_memory_metadata "
                "SELECT guild_id, user_id, fact, 2, '舊版記憶，等待評估', 0, saved_at, saved_at + ? "
                "FROM chat_memories", (PRIORITY_DAYS[2] * 86400,),
            )

    def revision(self, guild_id: int, user_id: int) -> int:
        row = self.connection.execute(
            "SELECT revision FROM chat_memory_versions WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        ).fetchone()
        return row[0] if row else 0

    def _bump(self, guild_id: int, user_id: int) -> None:
        self.connection.execute(
            "INSERT INTO chat_memory_versions VALUES (?, ?, 1) "
            "ON CONFLICT(guild_id, user_id) DO UPDATE SET revision = revision + 1",
            (guild_id, user_id),
        )

    def entries(self, guild_id: int, user_id: int) -> list[MemoryEntry]:
        rows = self.connection.execute(
            "SELECT memory.fact, COALESCE(meta.priority, 2), "
            "COALESCE(meta.reason, '舊版記憶，等待評估'), COALESCE(meta.pinned, 0), "
            "COALESCE(meta.reviewed_at, memory.saved_at), "
            "CASE WHEN meta.fact IS NULL THEN memory.saved_at + ? ELSE meta.expires_at END AS expiry "
            "FROM chat_memories AS memory LEFT JOIN chat_memory_metadata AS meta "
            "USING (guild_id, user_id, fact) "
            "WHERE memory.guild_id = ? AND memory.user_id = ? "
            "AND (expiry IS NULL OR expiry > ?) "
            "ORDER BY COALESCE(meta.pinned, 0) DESC, COALESCE(meta.priority, 2) DESC, "
            "COALESCE(meta.reviewed_at, memory.saved_at) DESC, memory.rowid DESC",
            (PRIORITY_DAYS[2] * 86400, guild_id, user_id, time()),
        )
        return [MemoryEntry(fact, priority, reason, bool(pinned), reviewed, expiry)
                for fact, priority, reason, pinned, reviewed, expiry in rows]

    def _delete(self, guild_id: int, user_id: int, fact: str) -> None:
        scope = (guild_id, user_id, fact)
        self.connection.execute("DELETE FROM memory_confidence WHERE guild_id=? AND user_id=? AND fact=?", scope)
        self.connection.execute(
            "DELETE FROM chat_memory_metadata WHERE guild_id = ? AND user_id = ? AND fact = ?", scope,
        )
        self.connection.execute(
            "DELETE FROM chat_memories WHERE guild_id = ? AND user_id = ? AND fact = ?", scope,
        )

    def _write(
        self, guild_id: int, user_id: int, fact: str, priority: int, reason: str, pinned: bool,
    ) -> None:
        now = time()
        expiry = None if pinned else now + PRIORITY_DAYS[priority] * 86400
        self.connection.execute(
            "INSERT INTO chat_memories VALUES (?, ?, ?, ?) "
            "ON CONFLICT(guild_id, user_id, fact) DO UPDATE SET saved_at = excluded.saved_at",
            (guild_id, user_id, fact, now),
        )
        self.connection.execute(
            "INSERT INTO chat_memory_metadata VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(guild_id, user_id, fact) DO UPDATE SET "
            "priority = excluded.priority, reason = excluded.reason, pinned = excluded.pinned, "
            "reviewed_at = excluded.reviewed_at, expires_at = excluded.expires_at",
            (guild_id, user_id, fact, priority, reason, pinned, now, expiry),
        )

    def _prune(self, guild_id: int, user_id: int) -> int:
        entries = self.entries(guild_id, user_id)
        removed = 0
        for entry in entries[self.limit:]:
            if not entry.pinned:
                self._delete(guild_id, user_id, entry.fact)
                removed += 1
        return removed

    def save_manual(self, guild_id: int, user_id: int, fact: str) -> bool:
        fact = clean_text(fact, MEMORY_LENGTH)
        if not fact or self.confidence.blocked(guild_id, user_id, fact):
            return False
        with self.connection:
            existing = self.entries(guild_id, user_id)
            pinned = [entry for entry in existing if entry.pinned]
            if len(pinned) >= self.limit and fact not in {entry.fact for entry in pinned}:
                return False
            self._write(guild_id, user_id, fact, 3, "使用者要求保留", True)
            if fact not in {entry.fact for entry in existing}:
                self.confidence.assess(guild_id, user_id, fact, 40, "使用者手動要求保留，等待證據")
            self._prune(guild_id, user_id)
            self._bump(guild_id, user_id)
        return True

    def apply(
        self, guild_id: int, user_id: int, updates: object, *,
        revision: int, snapshot_facts: tuple[str, ...], source_text: str,
    ) -> int:
        if not isinstance(updates, list):
            return 0
        with self.connection:
            self.connection.execute(
                "INSERT OR IGNORE INTO chat_memory_versions VALUES (?, ?, 0)", (guild_id, user_id),
            )
            if self.revision(guild_id, user_id) != revision:
                return 0
            current = {entry.fact: entry for entry in self.entries(guild_id, user_id)}
            allowed = set(snapshot_facts) & current.keys()
            changed = 0
            for item in updates[:4]:
                if not isinstance(item, dict):
                    continue
                action = item.get("action")
                fact = clean_text(item.get("fact"), MEMORY_LENGTH)
                reason = clean_text(item.get("reason"), REASON_LENGTH)
                if not fact or not reason or self.confidence.blocked(guild_id, user_id, fact):
                    continue
                if action in {"rank", "delete"}:
                    entry = current.get(fact)
                    evidence = item.get("evidence")
                    if (action == "rank" and fact in allowed and entry is not None
                            and isinstance(evidence, str) and evidence.strip() and evidence.strip() in source_text
                            and item.get("confidence") in {"medium", "low"}):
                        score = 30 if item["confidence"] == "low" else 40
                        self.confidence.assess(guild_id, user_id, fact, score, "AI 發現新原文疑點：" + reason)
                        changed += 1
                        continue
                    if (action == "rank" and fact in allowed and entry is not None and item.get("confidence") == "high"
                            and item.get("subject") == "self" and item.get("speech_act") == "statement"
                            and isinstance(evidence, str) and evidence.strip() and evidence.strip() in source_text):
                        from bot.services.memory_attribution import validate_candidate
                        if validate_candidate({**item, "action": "save"}, source_text):
                            self.confidence.assess(guild_id, user_id, fact, 75, "本人自述重新確認")
                            changed += 1
                            continue
                    if fact not in allowed or entry is None or entry.pinned:
                        continue
                    if action == "delete":
                        self._delete(guild_id, user_id, fact)
                        del current[fact]
                        allowed.discard(fact)
                        changed += 1
                        continue
                elif action == "save":
                    evidence = item.get("evidence")
                    old = item.get("replace", "")
                    if (
                        not isinstance(evidence, str) or not evidence.strip()
                        or evidence.strip() not in source_text or not isinstance(old, str)
                        or (old and old not in allowed)
                        or (old and current[old].pinned)
                        or (fact in current and current[fact].pinned)
                    ):
                        continue
                else:
                    continue
                priority = item.get("priority")
                if type(priority) is not int or priority not in PRIORITY_DAYS:
                    continue
                old = item.get("replace", "") if action == "save" else ""
                entry = current.get(fact)
                if (
                    entry is not None and entry.priority == priority and entry.reason == reason
                    and (not old or old == fact)
                ):
                    continue
                if old and old != fact:
                    self._delete(guild_id, user_id, old)
                    current.pop(old, None)
                    allowed.discard(old)
                self._write(guild_id, user_id, fact, priority, reason, False)
                if action == "save":
                    self.confidence.assess(guild_id, user_id, fact, 75, "本人明確自述與逐字來源（40+25+10）")
                current[fact] = MemoryEntry(fact, priority, reason, False, time(), None)
                changed += 1
            if changed:
                self._prune(guild_id, user_id)
                self._bump(guild_id, user_id)
        return changed

    def review(self, guild_id, user_id, fact, status, note):
        with self.connection:
            if not self.connection.execute("SELECT 1 FROM chat_memories WHERE guild_id=? AND user_id=? AND fact=?",
                                           (guild_id, user_id, fact)).fetchone():
                raise ValueError("找不到記憶")
            self.confidence.review(guild_id, user_id, fact, status, note)
            self._bump(guild_id, user_id)

    def clear(self, guild_id: int, user_id: int) -> None:
        with self.connection:
            self.connection.execute("DELETE FROM memory_confidence WHERE guild_id=? AND user_id=?", (guild_id, user_id))
            self.connection.execute(
                "DELETE FROM chat_memory_metadata WHERE guild_id = ? AND user_id = ?", (guild_id, user_id),
            )
            self.connection.execute(
                "DELETE FROM chat_memories WHERE guild_id = ? AND user_id = ?", (guild_id, user_id),
            )
            self._bump(guild_id, user_id)

    def purge(self) -> None:
        with self.connection:
            expired = self.connection.execute(
                "SELECT guild_id, user_id, fact FROM chat_memory_metadata "
                "WHERE pinned = 0 AND expires_at <= ?", (time(),),
            ).fetchall()
            scopes = set()
            for guild_id, user_id, fact in expired:
                self._delete(guild_id, user_id, fact)
                scopes.add((guild_id, user_id))
            for guild_id, user_id in scopes:
                self._bump(guild_id, user_id)
