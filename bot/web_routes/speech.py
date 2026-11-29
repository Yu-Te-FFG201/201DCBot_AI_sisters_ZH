"""Speech HTTP adapter; public routes remain in WebTTSServer."""
from __future__ import annotations
import asyncio
import discord
from aiohttp import web
from bot.preset_audio import PRESET_PHRASE_SET
from bot.application.access import ServiceNotReady


class SpeechRoutes:
    def __init__(self, server, *, logger, find_preset_audio):
        self.server = server
        self.find_preset_audio = find_preset_audio
        self.logger = logger

    async def speak(self, request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except (ValueError, TypeError):
            raise web.HTTPBadRequest(text="\u8acb\u9001\u51fa\u6709\u6548\u7684 JSON \u8cc7\u6599\u3002")

        text = payload.get("text") if isinstance(payload, dict) else None
        username = payload.get("username") if isinstance(payload, dict) else None
        guild_id = payload.get("guild_id") if isinstance(payload, dict) else None
        if not isinstance(username, str) or not username.strip():
            raise web.HTTPBadRequest(text="\u8acb\u8f38\u5165\u4f7f\u7528\u8005\u540d\u7a31\u3002")

        username = " ".join(username.split())
        if len(username) > 32:
            raise web.HTTPBadRequest(text="\u4f7f\u7528\u8005\u540d\u7a31\u4e0d\u53ef\u8d85\u904e 32 \u500b\u5b57\u3002")

        if not isinstance(text, str) or not text.strip():
            raise web.HTTPBadRequest(text="\u8acb\u8f38\u5165\u8981\u8b93\u6a5f\u5668\u4eba\u6717\u8b80\u7684\u6587\u5b57\u3002")

        text = text.strip()
        if len(text) > self.server.settings.web_tts_max_chars:
            raise web.HTTPBadRequest(
                text=f"\u6587\u5b57\u4e0d\u53ef\u8d85\u904e {self.server.settings.web_tts_max_chars} \u500b\u5b57\u3002"
            )

        selected = self.server.selected_tts_voice_client(guild_id)
        try:
            speech = self.server.applications.speech()
        except ServiceNotReady as exc:
            raise web.HTTPServiceUnavailable(text=str(exc)) from exc

        channel = selected.channel
        if not hasattr(channel, "send"):
            raise web.HTTPBadRequest(
                text="\u9019\u500b\u8a9e\u97f3\u983b\u9053\u4e0d\u652f\u63f4\u6587\u5b57\u8a0a\u606f\u3002"
            )

        safe_username = discord.utils.escape_markdown(
            discord.utils.escape_mentions(username)
        )
        safe_text = discord.utils.escape_mentions(text)
        message = (
            f"{safe_text}\n"
            f"**\u7531\u4f7f\u7528\u8005 {safe_username} \u9001\u51fa**"
        )

        cached_audio = self.find_preset_audio(text) if text in PRESET_PHRASE_SET else None

        try:
            async with self.server._generation_lock:
                if cached_audio:
                    await speech.play_cached(selected, cached_audio)
                else:
                    await speech.speak(selected, selected.guild, None, text)
                await channel.send(
                    message,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        except asyncio.CancelledError:
            raise
        except discord.Forbidden as exc:
            raise web.HTTPForbidden(
                text="\u6a5f\u5668\u4eba\u6c92\u6709\u5728\u8a72\u983b\u9053\u50b3\u9001\u8a0a\u606f\u7684\u6b0a\u9650\u3002"
            ) from exc
        except Exception as exc:
            self.logger.exception("Web-triggered Discord TTS failed")
            raise web.HTTPBadGateway(text=f"TTS \u751f\u6210\u6216\u64ad\u653e\u5931\u6557\uff1a{exc}") from exc

        return web.json_response(
            {
                "ok": True,
                "guild_name": selected.guild.name,
                "channel_name": selected.channel.name,
                "username": username,
                "prerecorded": cached_audio is not None,
            }
        )
