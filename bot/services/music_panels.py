"""Keep one live player control row per guild and retire completed panels."""
import asyncio
import logging

import discord

LOGGER = logging.getLogger(__name__)


class MusicPanels:
    def __init__(self, music, *, delay=60):
        self.music = music
        self.delay = delay
        self.messages = {}
        self.views = {}
        self.locks = {}
        self.tasks = {}
        self.cleaning = set()

    def lock(self, guild_id):
        return self.locks.setdefault(guild_id, asyncio.Lock())

    def is_latest(self, guild_id, message_id):
        items = self.messages.get(guild_id, ())
        return bool(items and items[-1].id == message_id)

    async def show(self, guild, send, view, **kwargs):
        async with self.lock(guild.id):
            items = self.messages.setdefault(guild.id, [])
            previous = items[-1] if items else None
            message = await send(view=view, **kwargs)
            if message is None:
                return
            old_view = self.views.get(guild.id)
            if old_view is not None:
                old_view.stop()
            items.append(message)
            self.views[guild.id] = view
            if previous is not None and previous.id != message.id:
                try:
                    await previous.edit(view=None)
                except discord.HTTPException:
                    LOGGER.debug('Cannot remove previous music controls', exc_info=True)
            state = self.music.get_state(guild)
            if not state.queue and state.current is None:
                self.finish(guild)

    def finish(self, guild):
        if not self.messages.get(guild.id) or guild.id in self.tasks:
            return
        self.tasks[guild.id] = asyncio.create_task(self.cleanup(guild))

    def resume(self, guild):
        if guild.id in self.cleaning:
            return
        task = self.tasks.pop(guild.id, None)
        if task:
            task.cancel()

    async def cleanup(self, guild):
        try:
            await asyncio.sleep(self.delay)
            async with self.music.get_play_lock(guild), self.lock(guild.id):
                state = self.music.get_state(guild)
                if state.current is not None or state.queue:
                    return
                self.cleaning.add(guild.id)
                items = self.messages.pop(guild.id, [])
                view = self.views.pop(guild.id, None)
                if view:
                    view.stop()
                for item in items:
                    try:
                        await item.delete()
                    except discord.HTTPException:
                        LOGGER.debug('Cannot delete completed music panel', exc_info=True)
        finally:
            self.cleaning.discard(guild.id)
            if self.tasks.get(guild.id) is asyncio.current_task():
                self.tasks.pop(guild.id, None)

    async def close(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for view in self.views.values():
            view.stop()
        self.tasks.clear()
