"""Explicit automated callers with durable limits against bot-to-bot loops."""
from time import time

from bot.services.chat_identity import discord_address

BOT_CONTACT_COOLDOWN = 60
BOT_CONTACT_WINDOW = 3600
BOT_CONTACT_LIMIT = 12


def automated_message_text(message):
    """Extract text only, without downloading images, attachments or linked pages."""
    pieces = [message.content]
    for embed in getattr(message, "embeds", ())[:2]:
        pieces.extend([embed.title or "", embed.description or ""])
        for field in embed.fields[:5]:
            pieces.extend([field.name or "", field.value or ""])
    return "\n".join(piece for piece in pieces if piece).strip()


def addressed_bot_text(message, bot_id, *, identity=None, address=None):
    """Read text embeds too, but require an explicit name/mention in this message."""
    text = automated_message_text(message)
    mentioned = bot_id in message.raw_mentions or any(mark in text for mark in (f"<@{bot_id}>", f"<@!{bot_id}>"))
    prompt = text.replace(f"<@{bot_id}>", "").replace(f"<@!{bot_id}>", "").strip()
    address = address or discord_address(identity=identity)
    # Automated notices often contain HTTP 401 or other numeric identifiers.
    # Keep bare numbers as opening calls only; a mid-message call needs I/U.
    alias = address.opening(prompt) if not mentioned else None
    if not mentioned and alias is None and not any(name.search(prompt) for name in address.automated_patterns):
        return None
    return (prompt[alias.end():] if alias else prompt), mentioned


def automated_recipients(message, addresses):
    """Only genuine Discord mentions can unambiguously invite multiple bots."""
    candidates = {}
    for bot_id, address in addresses.items():
        if result := addressed_bot_text(message, bot_id, address=address):
            candidates[bot_id] = result
    mentions = {bot_id: result for bot_id, result in candidates.items() if result[1]}
    return mentions or (candidates if len(candidates) == 1 else {})


class BotContacts:
    def __init__(self, connection, *, clock=time):
        self.connection = connection
        self.clock = clock
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS chat_bot_contacts (
                source_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
                started_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS chat_bot_contacts_time ON chat_bot_contacts(guild_id,started_at);
        """)

    def usage(self, guild_id):
        return self.connection.execute(
            "SELECT COUNT(*) FROM chat_bot_contacts WHERE guild_id=? AND started_at>?",
            (guild_id, self.clock() - BOT_CONTACT_WINDOW),
        ).fetchone()[0]

    def reserve(self, guild_id, channel_id, source_id):
        now = self.clock()
        with self.connection:
            self.connection.execute("DELETE FROM chat_bot_contacts WHERE started_at<=?", (now-BOT_CONTACT_WINDOW,))
            last = self.connection.execute(
                "SELECT source_id,started_at FROM chat_bot_contacts WHERE guild_id=? AND channel_id=? "
                "ORDER BY source_id DESC LIMIT 1", (guild_id,channel_id),
            ).fetchone()
            if last and (source_id <= last[0] or now-last[1] < BOT_CONTACT_COOLDOWN):
                return False
            if self.usage(guild_id) >= BOT_CONTACT_LIMIT:
                return False
            return bool(self.connection.execute(
                "INSERT OR IGNORE INTO chat_bot_contacts VALUES (?,?,?,?)",
                (source_id,guild_id,channel_id,now),
            ).rowcount)
