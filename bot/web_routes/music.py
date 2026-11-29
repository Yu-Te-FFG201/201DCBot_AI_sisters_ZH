"""Music HTTP adapter; public routes remain in WebTTSServer."""
from __future__ import annotations
from aiohttp import web
from bot.application.access import ServiceNotReady


class MusicRoutes:
    def __init__(self, server, *, logger):
        self.server = server
        self.logger = logger

    def service(self):
        try:
            return self.server.applications.music()
        except ServiceNotReady as exc:
            raise web.HTTPServiceUnavailable(text=str(exc)) from exc

    @staticmethod
    def payload(selected, music):
        result = music.snapshot(selected.guild)
        result.update(guild_name=selected.guild.name, channel_name=selected.channel.name)
        return result

    async def status(self, request: web.Request) -> web.Response:
        selected = self.server.selected_music_voice_client(request.query.get("guild_id"))
        try:
            payload = self.payload(selected, self.service())
        except web.HTTPException:
            raise
        except Exception as exc:
            self.logger.exception("Web music status failed")
            raise web.HTTPBadGateway(
                text=f"\u7121\u6cd5\u53d6\u5f97\u97f3\u6a02\u64ad\u653e\u72c0\u614b\uff1a{exc}"
            ) from exc
        return web.json_response(payload)

    async def play(self, request: web.Request) -> web.Response:
        payload = await self.server.json_payload(request)
        query = payload.get("query")
        username = payload.get("username")
        if not isinstance(query, str) or not query.strip():
            raise web.HTTPBadRequest(
                text="請輸入 YouTube/Bilibili 網址或搜尋文字。"
            )
        if len(query.strip()) > 2000:
            raise web.HTTPBadRequest(text="網址或搜尋文字過長。")
        if not isinstance(username, str) or not username.strip():
            raise web.HTTPBadRequest(text="請輸入使用者名稱。")

        selected = self.server.selected_music_voice_client(payload.get("guild_id"))
        music = self.service()
        try:
            await music.enqueue(
                selected.guild,
                selected.channel,
                query.strip(),
                " ".join(username.split())[:32],
            )
        except Exception as exc:
            self.logger.exception("Web-triggered music enqueue failed")
            raise web.HTTPBadGateway(text=f"無法加入音樂：{exc}") from exc
        return web.json_response(self.payload(selected, music))

    async def control(self, request: web.Request) -> web.Response:
        payload = await self.server.json_payload(request)
        action = payload.get("action")
        if action not in {"toggle", "repeat", "skip", "stop"}:
            raise web.HTTPBadRequest(text="不支援的播放控制。")

        selected = self.server.selected_music_voice_client(payload.get("guild_id"))
        music = self.service()
        try:
            await music.control(selected.guild, selected.channel, action)
        except Exception as exc:
            self.logger.exception("Web-triggered music control failed")
            raise web.HTTPBadGateway(text=f"音樂控制失敗：{exc}") from exc
        return web.json_response(self.payload(selected, music))

    async def queue_action(self, request: web.Request) -> web.Response:
        payload = await self.server.json_payload(request)
        action = payload.get("action")
        item_id = payload.get("item_id")
        if action not in {"remove", "play_now"}:
            raise web.HTTPBadRequest(
                text="\u4e0d\u652f\u63f4\u7684\u64ad\u653e\u6e05\u55ae\u64cd\u4f5c\u3002"
            )
        if not isinstance(item_id, str) or not item_id:
            raise web.HTTPBadRequest(
                text="\u64ad\u653e\u6e05\u55ae\u9805\u76ee\u8b58\u5225\u78bc\u4e0d\u6b63\u78ba\u3002"
            )

        selected = self.server.selected_music_voice_client(payload.get("guild_id"))
        music = self.service()
        try:
            await music.edit_queue(
                selected.guild,
                selected.channel,
                item_id,
                action,
            )
        except IndexError as exc:
            raise web.HTTPConflict(
                text="\u9019\u9996\u66f2\u76ee\u5df2\u4e0d\u5728\u64ad\u653e\u6e05\u55ae\u4e2d\uff0c\u8acb\u5148\u66f4\u65b0\u6e05\u55ae\u3002"
            ) from exc
        except Exception as exc:
            self.logger.exception("Web queue action failed")
            raise web.HTTPBadGateway(
                text=f"\u64ad\u653e\u6e05\u55ae\u64cd\u4f5c\u5931\u6557\uff1a{exc}"
            ) from exc
        return web.json_response(self.payload(selected, music))

    async def volume(self, request: web.Request) -> web.Response:
        payload = await self.server.json_payload(request)
        percent = payload.get("percent")
        if (
            isinstance(percent, bool)
            or not isinstance(percent, int)
            or not 0 <= percent <= 100
        ):
            raise web.HTTPBadRequest(
                text="音量必須是 0 到 100 的整數。"
            )

        selected = self.server.selected_music_voice_client(payload.get("guild_id"))
        music = self.service()
        music.set_volume(selected.guild, percent)
        return web.json_response(self.payload(selected, music))
