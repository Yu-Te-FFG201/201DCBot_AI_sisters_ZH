import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

from bot.services.music_panels import MusicPanels


class MusicPanelsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.guild = NS(id=1)
        self.state = NS(current=object(), queue=[])
        lock = asyncio.Lock()
        self.panels = MusicPanels(NS(get_state=lambda _: self.state, get_play_lock=lambda _: lock), delay=.01)
        self.addAsyncCleanup(self.panels.close)

    async def show(self, ident):
        message = NS(id=ident, edit=AsyncMock(), delete=AsyncMock())
        view = Mock()
        await self.panels.show(self.guild, AsyncMock(return_value=message), view)
        return message, view

    async def test_latest_controls_only_and_all_panels_deleted_after_finish(self):
        first, old_view = await self.show(1)
        second, current_view = await self.show(2)
        first.edit.assert_awaited_once_with(view=None)
        old_view.stop.assert_called_once()
        self.assertFalse(self.panels.is_latest(1, 1))
        self.assertTrue(self.panels.is_latest(1, 2))
        self.state.current = None
        self.panels.finish(self.guild)
        first.delete.assert_not_awaited()
        await self.panels.tasks[1]
        first.delete.assert_awaited_once()
        second.delete.assert_awaited_once()
        current_view.stop.assert_called_once()

    async def test_new_song_cancels_finish_timer(self):
        first, _ = await self.show(1)
        self.state.current = None
        self.panels.finish(self.guild)
        task = self.panels.tasks[1]
        self.panels.resume(self.guild)
        self.state.queue.append(object())
        await asyncio.gather(task, return_exceptions=True)
        first.delete.assert_not_awaited()
        self.assertTrue(self.panels.is_latest(1, 1))

    async def test_cleanup_does_not_delete_while_playing(self):
        first, _ = await self.show(1)
        self.panels.finish(self.guild)
        await self.panels.tasks[1]
        first.delete.assert_not_awaited()
