"""Captions HTTP adapter; public routes remain in WebTTSServer."""
from __future__ import annotations
from aiohttp import web
from bot.application.access import ServiceNotReady


class CaptionRoutes:
    def __init__(self, server, *, static_dir):
        self.server = server
        self.static_dir = static_dir

    async def page(self, request: web.Request) -> web.Response:
        import html

        path = request.path
        prefix = path.split("/captions/")[0] if "/captions/" in path else path.rstrip("/")
        markup = (self.static_dir / "captions.html").read_text(encoding="utf-8")
        return web.Response(text=markup.replace("__BASE__", html.escape(prefix, quote=True)),
                            content_type="text/html", headers={"Cache-Control": "no-store"})

    async def styles(self, request: web.Request) -> web.FileResponse:
        return self.server.static_response("captions.css")

    async def script(self, request: web.Request) -> web.FileResponse:
        return self.server.static_response("captions.js")

    async def languages(self, request: web.Request) -> web.Response:
        from bot.services.translation_service import TranslationService

        languages = TranslationService.available_languages(self.server.settings.translate_backend)
        return web.json_response({"languages": languages}, headers={"Cache-Control": "no-store"})

    async def status(self, request: web.Request) -> web.Response:
        try:
            pipeline = self.server.applications.captions()
        except ServiceNotReady as exc:
            return web.json_response({"error": str(exc)}, status=503)
        session_id = request.match_info["session_id"]
        if session_id not in pipeline.sessions and session_id not in pipeline.groups:
            return web.json_response({"error": "字幕工作不存在或已過期，請重新使用 /caption action:start 或 /caption action:group。"}, status=404)
        session = pipeline.sessions.get(session_id)
        group = pipeline.groups.get(session_id)
        if (session is not None and not session.active) or (group is not None and group.stopped_at):
            return web.json_response({"error": "字幕工作已結束，連結已失效。"}, status=410)
        target = request.query.get("target") or None
        try:
            result = pipeline.snapshot(session_id, target)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        return web.json_response(result, headers={"Cache-Control": "no-store"})
