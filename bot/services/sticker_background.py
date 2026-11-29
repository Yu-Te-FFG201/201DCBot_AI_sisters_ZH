"""Quiet pending-only catalog worker; all attempts use the existing shared cap."""
import asyncio
import logging

LOGGER=logging.getLogger(__name__)
POLL_SECONDS=60
BATCH_INTERVAL=600

class StickerBackground:
    def __init__(self,chat):
        self.chat=chat
        self.task=None

    def start(self):
        if self.chat.shared_stickers is not None and self.task is None:
            self.task=asyncio.create_task(self.run(),name='sticker-background-'+self.chat.identity.key)

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task,return_exceptions=True)
            self.task=None

    async def run(self):
        await self.chat.bot.wait_until_ready()
        await asyncio.sleep(30)
        while True:
            try:
                await self.tick()
            except Exception:
                LOGGER.exception('Background sticker catalog check failed')
            await asyncio.sleep(POLL_SECONDS)

    async def tick(self):
        chat=self.chat;shared=chat.shared_stickers
        if shared is None or shared.learning_lock.locked():return
        now=chat.history.clock()
        if now<shared.auto_next_check:return
        if not chat.asset_learning.remaining():return
        rows=chat.assets.db.execute("SELECT guild_id,source_channel_id,kind,asset_id FROM chat_assets "
            "WHERE manual=0 AND (state='pending' OR (state='building' AND lease_until<?)) "
            "ORDER BY created_at,asset_id",(now,)).fetchall()
        refresh=chat.assets.refresh_candidates()
        rows=[(r['guild_id'],r['source_channel_id'],r['kind'],r['asset_id']) for r in refresh]+rows
        for guild_id,channel_id,kind,ident in rows:
            guild=chat.bot.get_guild(guild_id)
            if guild is None or guild.me is None:continue
            channel=guild.get_channel_or_thread(channel_id)
            if channel is None:continue
            row=chat.assets.get(guild_id,kind,ident)
            if not chat.assets.visible(row,guild,destination=channel,member=guild.me):continue
            # Reserve before the first await; an inaccessible client must not starve its sister.
            shared.auto_next_check=now+BATCH_INTERVAL
            result=await chat.asset_learning.learn(guild,channel,guild.me,automatic=True)
            LOGGER.info('%s background sticker catalog: %s',chat.identity.name,result)
            return result
