"""Persistent channel-only provider selection; auto remains the default."""
from time import time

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
        return row[0] if row and row[0] in {'auto','deepseek'} else 'auto'

    def set(self,guild_id,channel_id,mode,actor_id):
        if mode not in {'auto','deepseek'}:raise ValueError('Invalid provider mode')
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO chat_provider_modes VALUES (?,?,?,?,?)',
                            (guild_id,channel_id,mode,actor_id,time()))
