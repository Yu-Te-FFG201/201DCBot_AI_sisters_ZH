from __future__ import annotations

import asyncio
import hmac
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

import discord
from aiohttp import web
from discord.ext import commands

from bot.web_routes.panel import PanelRoutes
from bot.web_routes.music import MusicRoutes
from bot.web_routes.speech import SpeechRoutes
from bot.web_routes.captions import CaptionRoutes
from bot.config import Settings
from bot.application.access import BotApplications
from bot.preset_audio import find_preset_audio


logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "web"


class WebTTSServer:
    def __init__(
        self,
        *,
        music_bot: commands.Bot,
        voice_bot: commands.Bot,
        settings: Settings,
    ) -> None:
        self.music_bot = music_bot
        self.voice_bot = voice_bot
        self.settings = settings
        self.local_profile = bool(os.getenv('DC_SOUNDER_PROFILE_DIR'))
        self.applications = BotApplications(music_bot, voice_bot)
        self.panel_routes = PanelRoutes(self, find_preset_audio=find_preset_audio)
        self.music_routes = MusicRoutes(self, logger=logger)
        self.speech_routes = SpeechRoutes(self, logger=logger, find_preset_audio=find_preset_audio)
        self.captions_routes = CaptionRoutes(self, static_dir=STATIC_DIR)
        self._generation_lock = asyncio.Lock()
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

        self.app = web.Application(client_max_size=64 * 1024)
        from bot.web_memory import MemoryInspector
        from bot.services.chat_identity import I401, U2501
        from bot.services.shared_stickers import SHARED_STICKER_FILE
        from bot.services.shared_people import SHARED_PERSON_FILE
        self.memory_inspector = MemoryInspector(voice_bot, sources={
            'i401': (voice_bot, I401.state_file), 'u2501': (music_bot, U2501.state_file),
        }, shared_database=SHARED_STICKER_FILE, people_database=SHARED_PERSON_FILE)
        self.memory_inspector.register(self.app)
        self.app.add_routes(
            [
                web.get("/", self.index),
                web.get("/app.css", self.styles),
                web.get("/app.js", self.script),
                web.get("/favicon.png", self.favicon),
                web.get("/api/status", self.status),
                web.post("/api/tts", self.speak),
                web.get("/api/music/status", self.music_status),
                web.post("/api/music/play", self.music_play),
                web.post("/api/music/control", self.music_control),
                web.post("/api/music/queue", self.music_queue_action),
                web.post("/api/music/volume", self.music_volume),
            ]
        )
        if self.local_profile:
            self.app.middlewares.append(self.local_profile_only)
            self._launcher_key = os.getenv('DC_SOUNDER_LAUNCHER_KEY', '')
            if self._launcher_key:
                self.app.router.add_get('/_launcher/dynamic-voice', self.launcher_dynamic_voice)
        self.app.middlewares.append(self.security_headers)
        prefixes = {"", urlsplit(settings.web_public_url).path.rstrip("/")}
        for prefix in prefixes:
            self.app.router.add_get(prefix + "/captions/{session_id}", self.captions_page)
            self.app.router.add_get(prefix + "/captions.css", self.captions_styles)
            self.app.router.add_get(prefix + "/captions.js", self.captions_script)
            self.app.router.add_get(prefix + "/api/captions/languages", self.caption_languages)
            self.app.router.add_get(prefix + "/api/captions/{session_id}", self.caption_status)
            if prefix:
                self.app.router.add_get(prefix + "/", self.captions_page)
                self.app.router.add_get(prefix + "/favicon.png", self.favicon)

    async def captions_page(self, request: web.Request) -> web.Response:
        return await self.captions_routes.page(request)

    async def captions_styles(self, request: web.Request) -> web.FileResponse:
        return await self.captions_routes.styles(request)

    async def captions_script(self, request: web.Request) -> web.FileResponse:
        return await self.captions_routes.script(request)

    async def caption_languages(self, request: web.Request) -> web.Response:
        return await self.captions_routes.languages(request)

    async def caption_status(self, request: web.Request) -> web.Response:
        return await self.captions_routes.status(request)

    @web.middleware
    async def local_profile_only(self, request: web.Request, handler: web.RequestHandler) -> web.StreamResponse:
        host = f'127.0.0.1:{self.settings.web_tts_port}'
        if request.host != host:
            raise web.HTTPForbidden()
        if request.method == 'POST' and (request.headers.get('Origin') != 'http://'+host
                                         or request.content_type != 'application/json'):
            raise web.HTTPForbidden()
        return await handler(request)

    async def launcher_dynamic_voice(self, request: web.Request) -> web.Response:
        supplied = request.headers.get('Authorization', '')
        if not hmac.compare_digest(supplied.encode(), ('Bearer '+self._launcher_key).encode()):
            raise web.HTTPUnauthorized()
        if not self.music_bot.is_ready():
            raise web.HTTPServiceUnavailable()

        def entries(items):
            return [{'id': str(item.id), 'name': item.name} for item in items]

        guilds = [{'id': str(guild.id), 'name': guild.name,
                   'voice_channels': entries(guild.voice_channels), 'categories': entries(guild.categories)}
                  for guild in self.music_bot.guilds if not guild.unavailable]
        return web.json_response({'guilds': guilds,
                                  'active_trigger_id': str(self.settings.dynamic_voice_trigger_channel_id or '')},
                                 headers={'Cache-Control': 'no-store'})

    @web.middleware
    async def security_headers(
        self,
        request: web.Request,
        handler: web.RequestHandler,
    ) -> web.StreamResponse:
        response = await handler(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "connect-src 'self'; frame-ancestors 'none'"
        )
        return response

    async def start(self) -> None:
        self._runner = web.AppRunner(self.app, access_log=logger)
        await self._runner.setup()
        self._site = web.TCPSite(
            self._runner,
            self.settings.web_tts_host,
            self.settings.web_tts_port,
        )
        await self._site.start()
        logger.info(
            "TTS web control panel listening on http://%s:%s",
            self.settings.web_tts_host,
            self.settings.web_tts_port,
        )

    async def stop(self) -> None:
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    @staticmethod
    def static_response(filename: str) -> web.FileResponse:
        return web.FileResponse(
            STATIC_DIR / filename,
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
        )

    async def index(self, request: web.Request) -> web.FileResponse:
        return await self.panel_routes.index(request)

    async def styles(self, request: web.Request) -> web.FileResponse:
        return await self.panel_routes.styles(request)

    async def script(self, request: web.Request) -> web.FileResponse:
        return await self.panel_routes.script(request)

    async def favicon(self, request: web.Request) -> web.FileResponse:
        return await self.panel_routes.favicon(request)

    def voice_connections(self) -> list[dict[str, object]]:
        return self.panel_routes.voice_connections()

    async def status(self, request: web.Request) -> web.Response:
        return await self.panel_routes.status(request)

    @staticmethod
    def selected_voice_client(
        bot: commands.Bot,
        guild_id: object,
        service_name: str,
    ) -> discord.VoiceClient:
        voice_clients = [
            client
            for client in bot.voice_clients
            if client.is_connected() and client.channel
        ]
        if not voice_clients:
            raise web.HTTPConflict(
                text=f"{service_name}尚未加入任何 Discord 語音頻道。"
            )

        selected = next(
            (client for client in voice_clients if str(client.guild.id) == str(guild_id)),
            None,
        )
        if selected is None:
            raise web.HTTPConflict(
                text=f"{service_name}尚未加入所選伺服器的語音頻道。"
            )
        return selected

    def selected_music_voice_client(self, guild_id: object) -> discord.VoiceClient:
        return self.selected_voice_client(self.music_bot, guild_id, "音樂機器人")

    def selected_tts_voice_client(self, guild_id: object) -> discord.VoiceClient:
        return self.selected_voice_client(self.voice_bot, guild_id, "語音機器人")

    def music_cog(self):
        music = self.music_bot.get_cog("Music")
        required = (
            "status_for_web",
            "enqueue_from_web",
            "control_from_web",
            "edit_queue_from_web",
            "set_volume_for_guild",
        )
        if music is None or any(not hasattr(music, name) for name in required):
            raise web.HTTPServiceUnavailable(text="音樂模組尚未就緒。")
        return music

    @staticmethod
    def music_payload(
        selected: discord.VoiceClient,
        music,
    ) -> dict[str, object]:
        payload = music.status_for_web(selected.guild)
        payload.update(
            guild_name=selected.guild.name,
            channel_name=selected.channel.name,
        )
        return payload

    async def music_status(self, request: web.Request) -> web.Response:
        return await self.music_routes.status(request)

    async def music_play(self, request: web.Request) -> web.Response:
        return await self.music_routes.play(request)

    async def music_control(self, request: web.Request) -> web.Response:
        return await self.music_routes.control(request)

    async def music_queue_action(self, request: web.Request) -> web.Response:
        return await self.music_routes.queue_action(request)

    async def music_volume(self, request: web.Request) -> web.Response:
        return await self.music_routes.volume(request)

    @staticmethod
    async def json_payload(request: web.Request) -> dict[str, object]:
        try:
            payload = await request.json()
        except (ValueError, TypeError) as exc:
            raise web.HTTPBadRequest(
                text="請送出有效的 JSON 資料。"
            ) from exc
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest(
                text="請送出有效的 JSON 資料。"
            )
        return payload

    async def speak(self, request: web.Request) -> web.Response:
        return await self.speech_routes.speak(request)
