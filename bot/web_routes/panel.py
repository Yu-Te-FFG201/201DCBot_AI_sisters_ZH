"""Panel HTTP adapter; public routes remain in WebTTSServer."""
from __future__ import annotations
from aiohttp import web
from bot.preset_audio import PRESET_PHRASES


class PanelRoutes:
    def __init__(self, server, *, find_preset_audio):
        self.server = server
        self.find_preset_audio = find_preset_audio

    async def index(self, request: web.Request) -> web.FileResponse:
        return self.server.static_response("index.html")

    async def styles(self, request: web.Request) -> web.FileResponse:
        return self.server.static_response("app.css")

    async def script(self, request: web.Request) -> web.FileResponse:
        return self.server.static_response("app.js")

    async def favicon(self, request: web.Request) -> web.FileResponse:
        return self.server.static_response("favicon.png")

    def voice_connections(self) -> list[dict[str, object]]:
        by_guild: dict[int, dict[str, object]] = {}
        for role, bot in (("music", self.server.music_bot), ("voice", self.server.voice_bot)):
            for voice_client in bot.voice_clients:
                if not voice_client.is_connected() or not voice_client.channel:
                    continue
                guild_id = voice_client.guild.id
                connection = by_guild.setdefault(
                    guild_id,
                    {
                        "guild_id": str(guild_id),
                        "guild_name": voice_client.guild.name,
                        "channel_id": str(voice_client.channel.id),
                        "channel_name": voice_client.channel.name,
                        "music_connected": False,
                        "voice_connected": False,
                    },
                )
                connection[f"{role}_connected"] = True
                connection[f"{role}_channel_id"] = str(voice_client.channel.id)
                connection[f"{role}_channel_name"] = voice_client.channel.name

        for connection in by_guild.values():
            music_channel = connection.get("music_channel_name")
            voice_channel = connection.get("voice_channel_name")
            if music_channel and voice_channel and music_channel != voice_channel:
                connection["channel_name"] = f"音樂：{music_channel} / 語音：{voice_channel}"
            elif voice_channel:
                connection["channel_id"] = connection.get("voice_channel_id", "")
                connection["channel_name"] = voice_channel
        return list(by_guild.values())

    async def status(self, request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ready": self.server.music_bot.is_ready() and self.server.voice_bot.is_ready(),
                "music_bot_ready": self.server.music_bot.is_ready(),
                "voice_bot_ready": self.server.voice_bot.is_ready(),
                "backend": self.server.settings.tts_backend,
                "max_chars": self.server.settings.web_tts_max_chars,
                "local_memory_inspector": (
                    self.server.local_profile and self.server.settings.web_tts_host == "127.0.0.1"
                ),
                "voice_connections": self.server.voice_connections(),
                "preset_audio_ready": sum(
                    1 for phrase in PRESET_PHRASES if self.find_preset_audio(phrase)
                ),
                "preset_audio_total": len(PRESET_PHRASES),
            }
        )
