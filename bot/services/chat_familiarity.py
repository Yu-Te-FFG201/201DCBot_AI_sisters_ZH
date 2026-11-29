from dataclasses import dataclass
import sqlite3
from time import time


FAMILIARITY_WINDOW_SECONDS = 30 * 24 * 60 * 60


@dataclass(frozen=True)
class FamiliarityProfile:
    exchanges: int
    active_days: int
    label: str


class ChatFamiliarity:
    """Count a member's recent direct exchanges without storing message text."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS chat_familiarity (
                reply_id INTEGER PRIMARY KEY,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                recorded_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS chat_familiarity_member ON chat_familiarity(guild_id, user_id, recorded_at);
            CREATE INDEX IF NOT EXISTS chat_familiarity_time ON chat_familiarity(recorded_at);
        """)

    def record(self, guild_id: int, user_id: int, reply_id: int) -> bool:
        with self.connection:
            result = self.connection.execute(
                "INSERT INTO chat_familiarity VALUES (?, ?, ?, ?) ON CONFLICT(reply_id) DO NOTHING",
                (reply_id, guild_id, user_id, time()),
            )
        return bool(result.rowcount)

    def profile(self, guild_id: int, user_id: int) -> FamiliarityProfile:
        exchanges, active_days = self.connection.execute(
            "SELECT COUNT(*), COUNT(DISTINCT date(recorded_at, 'unixepoch', '+08:00')) "
            "FROM chat_familiarity WHERE guild_id = ? AND user_id = ? AND recorded_at > ?",
            (guild_id, user_id, time() - FAMILIARITY_WINDOW_SECONDS),
        ).fetchone()
        if exchanges >= 12 and active_days >= 4:
            label = "常聊天"
        elif exchanges >= 5 and active_days >= 2:
            label = "熟面孔"
        elif exchanges:
            label = "聊過幾次"
        else:
            label = "尚未聊過"
        return FamiliarityProfile(exchanges, active_days, label)

    def purge(self) -> None:
        with self.connection:
            self.connection.execute(
                "DELETE FROM chat_familiarity WHERE recorded_at <= ?", (time() - FAMILIARITY_WINDOW_SECONDS,),
            )
