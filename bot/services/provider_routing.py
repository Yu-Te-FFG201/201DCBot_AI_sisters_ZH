"""Persistent channel-only provider selection; auto remains the default."""
import os
from time import time
from bot.runtime.configuration import ConfigurationError

PROVIDER_MODES = {'auto', 'openai', 'gemini', 'deepseek'}


def default_chat_provider() -> str:
    mode = os.getenv('CHAT_PROVIDER', 'auto').strip().lower() or 'auto'
    if mode not in {'auto', 'openai', 'gemini'}:
        raise ConfigurationError('CHAT_PROVIDER 必須是 auto、openai 或 gemini。')
    return mode

class ProviderRouting:
    def __init__(self,db):
        self.db=db
        db.execute('CREATE TABLE IF NOT EXISTS chat_provider_modes ('
                   'guild_id INTEGER NOT NULL,channel_id INTEGER NOT NULL,mode TEXT NOT NULL,'
                   'updated_by INTEGER NOT NULL,updated_at REAL NOT NULL,PRIMARY KEY(guild_id,channel_id))')
        db.commit()

    def get(self,guild_id,channel_id):
        row=self.db.execute('SELECT mode FROM chat_provider_modes WHERE guild_id=? AND channel_id=?',
                            (guild_id,channel_id)).fetchone()
        return row[0] if row and row[0] in PROVIDER_MODES else 'auto'

    def set(self,guild_id,channel_id,mode,actor_id):
        if mode not in PROVIDER_MODES:raise ValueError('Invalid provider mode')
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO chat_provider_modes VALUES (?,?,?,?,?)',
                            (guild_id,channel_id,mode,actor_id,time()))
