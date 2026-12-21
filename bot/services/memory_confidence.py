"""Evidence scores and shared, administrator-only memory decisions."""
from __future__ import annotations

import re
import sqlite3
import unicodedata
from pathlib import Path
from time import time


LABELS = {"pending": "待審核", "doubtful": "存疑", "trusted": "可信", "rejected": "不可信"}


def normalize(text: str) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).casefold())


def status_for(score: int) -> str:
    return "trusted" if score >= 75 else "pending" if score >= 40 else "doubtful"


class MemoryConfidence:
    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection
        filename = connection.execute("PRAGMA database_list").fetchone()[2]
        shared = str(Path(filename).parent / "shared_memory_reviews.sqlite3") if filename else ":memory:"
        if not any(row[1] == "memory_reviews" for row in connection.execute("PRAGMA database_list")):
            connection.execute("ATTACH DATABASE ? AS memory_reviews", (shared,))
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS memory_confidence (
                guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, fact TEXT NOT NULL,
                score INTEGER NOT NULL, basis TEXT NOT NULL, updated_at REAL NOT NULL,
                PRIMARY KEY (guild_id,user_id,fact));
            CREATE TABLE IF NOT EXISTS memory_reviews.decisions (
                guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, fact_key TEXT NOT NULL,
                status TEXT NOT NULL, note TEXT NOT NULL, updated_at REAL NOT NULL,
                PRIMARY KEY (guild_id,user_id,fact_key));
            CREATE TABLE IF NOT EXISTS memory_reviews.history (
                id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL, fact_key TEXT NOT NULL, status TEXT NOT NULL,
                note TEXT NOT NULL, updated_at REAL NOT NULL);
        """)

    def assess(self, guild_id, user_id, fact, score, basis):
        self.connection.execute("INSERT INTO memory_confidence VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(guild_id,user_id,fact) DO UPDATE SET score=excluded.score,basis=excluded.basis,updated_at=excluded.updated_at",
            (guild_id, user_id, fact, score, basis, time()))

    def decisions(self, guild_id, user_id):
        return self.connection.execute("SELECT fact_key,status,note,updated_at FROM memory_reviews.decisions "
                                       "WHERE guild_id=? AND user_id=?", (guild_id, user_id)).fetchall()

    def blocked(self, guild_id, user_id, text):
        key = normalize(text)
        return any(status == "rejected" and fact and (key == fact or (len(fact) >= 5 and fact in key))
                   for fact, status, _, _ in self.decisions(guild_id, user_id))

    def details(self, guild_id, user_id, fact):
        row = self.connection.execute("SELECT score,basis FROM memory_confidence WHERE guild_id=? AND user_id=? AND fact=?",
                                      (guild_id, user_id, fact)).fetchone()
        score, basis = row or (40, "舊有記憶，等待來源審核")
        status = status_for(score)
        note = ""
        for key, decision, comment, _ in self.decisions(guild_id, user_id):
            if key == normalize(fact):
                status, note = decision, comment
                break
        if self.blocked(guild_id, user_id, fact):
            status = "rejected"
        return dict(score=score, status=status, basis=basis, note=note)

    def review(self, guild_id, user_id, fact, status, note):
        if status not in {*LABELS, "automatic"} or not normalize(fact) or len(note) > 500:
            raise ValueError("無效的裁決或註解")
        key = normalize(fact)
        now = time()
        if status == "automatic":
            self.connection.execute("DELETE FROM memory_reviews.decisions WHERE guild_id=? AND user_id=? AND fact_key=?",
                                    (guild_id, user_id, key))
        else:
            self.connection.execute("INSERT INTO memory_reviews.decisions VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(guild_id,user_id,fact_key) DO UPDATE SET status=excluded.status,note=excluded.note,updated_at=excluded.updated_at",
                (guild_id, user_id, key, status, note, now))
        self.connection.execute("INSERT INTO memory_reviews.history(guild_id,user_id,fact_key,status,note,updated_at) VALUES (?,?,?,?,?,?)",
                                (guild_id, user_id, key, status, note, now))
