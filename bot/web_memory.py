"""Read-only inspection of the chatbot's SQLite state on the trusted LAN."""
from __future__ import annotations

from pathlib import Path

from aiohttp import web

from bot.services.chat_config import STATE_FILE

from bot.application.memory import MemoryInspection
from bot.web_routes.memory import MemoryRoutes
from bot.application.memory_catalog import TABLES, CATEGORIES, TABLE_CATEGORIES
STATIC = Path(__file__).parent / 'web'


class MemoryInspector:
    def __init__(self, bot, database=STATE_FILE, *, sources=None, shared_database=None, people_database=None):
        self.bot = bot
        self.inspection = MemoryInspection(self)
        self.routes = MemoryRoutes(self, static_dir=STATIC)
        self.database = Path(database)
        self.sources = sources if sources is not None else {'i401': (bot, self.database)}
        self.shared_database = Path(shared_database) if shared_database is not None else None
        self.people_database = Path(people_database) if people_database is not None else None

    def register(self, app):
        app.router.add_get('/memory', self.page)
        app.router.add_get('/memory.js', self.script)
        app.router.add_get('/memory.css', self.styles)
        app.router.add_get('/api/memory', self.data)
        app.router.add_post('/api/memory/review', self.routes.review)
        app.router.add_get('/api/memory/mood', self.routes.mood)
        app.router.add_get('/memory-mood.js', self.mood_script)

    async def page(self, request):
        return await self.routes.page(request)

    async def script(self, request):
        return await self.routes.script(request)

    async def styles(self, request):
        return await self.routes.styles(request)

    async def mood_script(self, request):
        return web.FileResponse(STATIC / 'memory-mood.js', headers={'Cache-Control':'no-store'})

    async def data(self, request):
        return await self.routes.data(request)

    def read(self, table, page, search, guild, user, *, database=None):
        # A separate OS-enforced read-only connection: never use the live writer.
        return self.inspection.read(table, page, search, guild, user, database=database)
