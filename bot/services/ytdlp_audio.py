from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yt_dlp
from yt_dlp.utils import DownloadError
from bot.runtime.workers import run_blocking
from bot.services.music_candidates import MusicCandidate, video_url


DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
}

FORMAT_FALLBACKS = (
    "bestaudio[acodec!=none]/best[acodec!=none]/best",
    "bestaudio/best",
    "best",
)


@dataclass(frozen=True)
class AudioInfo:
    title: str
    webpage_url: str
    stream_url: str
    duration: int | None
    uploader: str | None
    http_headers: dict[str, str]


class YtdlpAudioResolver:
    def __init__(
        self,
        cookies_file: str | None = None,
        youtube_player_clients: tuple[str, ...] = ("default", "web"),
    ) -> None:
        self._base_options: dict[str, object] = {
            "quiet": True,
            "noplaylist": True,
            "default_search": "ytsearch",
            "source_address": "0.0.0.0",
            "http_headers": DEFAULT_HEADERS,
            "extractor_args": {
                "youtube": {
                    "player_client": list(youtube_player_clients),
                },
                "bilibili": {
                    "prefer_multi_flv": ["false"],
                },
            },
        }
        if cookies_file:
            self._base_options["cookiefile"] = str(Path(cookies_file).expanduser())

    async def resolve(self, query: str) -> AudioInfo:
        return await run_blocking('media', self._resolve_sync, query)

    async def search_music(self, query: str, platform: str = 'youtube') -> tuple[MusicCandidate, ...]:
        return await run_blocking('media', self._search_music_sync, query, platform)

    def _search_music_sync(self, query: str, platform: str) -> tuple[MusicCandidate, ...]:
        prefix = {'youtube': 'ytsearch', 'bilibili': 'bilisearch'}[platform]
        options = {**self._base_options, 'extract_flat': 'in_playlist', 'skip_download': True,
                   'socket_timeout': 8, 'extractor_retries': 0}
        with yt_dlp.YoutubeDL(options) as ydl:
            listing = ydl.extract_info(f'{prefix}8:{query}', download=False)
        candidates = {}
        for entry in (listing or {}).get('entries') or ():
            if not isinstance(entry, dict) or entry.get('live_status') in {'is_live', 'is_upcoming'}:
                continue
            url = video_url(platform, str(entry.get('id') or ''))
            title = entry.get('title')
            if not url or not isinstance(title, str) or not title.strip():
                continue
            views = entry.get('view_count')
            candidates.setdefault(url, MusicCandidate(
                title[:200], url, str(entry.get('uploader') or entry.get('channel') or '')[:100],
                str(entry.get('artist') or '')[:100], str(entry.get('track') or '')[:160],
                views if type(views) is int and views >= 0 else None,
            ))
        return tuple(candidates.values())

    def _resolve_sync(self, query: str) -> AudioInfo:
        last_error: DownloadError | None = None
        for format_selector in FORMAT_FALLBACKS:
            options = {**self._base_options, "format": format_selector}
            try:
                with yt_dlp.YoutubeDL(options) as ydl:
                    info = ydl.extract_info(query, download=False)
                return self._audio_info_from_ytdlp_info(info, query)
            except DownloadError as exc:
                last_error = exc
                if "Requested format is not available" not in str(exc):
                    raise

        try:
            return self._resolve_from_raw_formats(query)
        except DownloadError as exc:
            last_error = exc

        if last_error:
            raise last_error
        raise RuntimeError("yt-dlp did not return media information.")

    def _resolve_from_raw_formats(self, query: str) -> AudioInfo:
        options = {
            **self._base_options,
            "format": None,
            "ignore_no_formats_error": True,
        }
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(query, download=False, process=False)
        return self._audio_info_from_ytdlp_info(info, query)

    def _audio_info_from_ytdlp_info(self, info: dict[str, object] | None, query: str) -> AudioInfo:
        if info is None:
            raise RuntimeError("yt-dlp did not return media information.")
        if "entries" in info:
            entries = [entry for entry in info["entries"] if entry]
            if not entries:
                raise RuntimeError("No playable result found.")
            info = entries[0]

        stream_url = info.get("url")
        if stream_url and not self._is_playable_audio_info(info):
            stream_url = None
        if not stream_url:
            stream_url = self._pick_stream_url_from_formats(info)
        if not stream_url:
            raise RuntimeError(
                "找不到可播放的音訊格式。YouTube 可能需要 JavaScript runtime/EJS solver "
                "才能解出音訊 URL，請安裝 Deno 並更新 yt-dlp[default]。"
            )

        return AudioInfo(
            title=str(info.get("title") or "Untitled"),
            webpage_url=str(info.get("webpage_url") or query),
            stream_url=str(stream_url),
            duration=info.get("duration"),
            uploader=info.get("uploader"),
            http_headers={str(key): str(value) for key, value in info.get("http_headers", {}).items()},
        )

    def _pick_stream_url_from_formats(self, info: dict[str, object]) -> str | None:
        formats = info.get("formats")
        if not isinstance(formats, list):
            return None

        playable_formats = [
            item
            for item in formats
            if isinstance(item, dict)
            and item.get("url")
            and self._is_playable_audio_info(item)
        ]
        if not playable_formats:
            return None

        best_format = max(
            playable_formats,
            key=lambda item: (
                item.get("abr") or 0,
                item.get("tbr") or 0,
                item.get("filesize") or item.get("filesize_approx") or 0,
            ),
        )
        return str(best_format.get("url"))

    def _is_playable_audio_info(self, info: dict[str, object]) -> bool:
        acodec = info.get("acodec")
        if acodec in {None, "none"}:
            return False

        ext = str(info.get("ext") or "").lower()
        if ext in {"jpg", "jpeg", "png", "webp", "gif", "mhtml"}:
            return False

        protocol = str(info.get("protocol") or "").lower()
        if "storyboard" in protocol or protocol == "mhtml":
            return False

        format_note = str(info.get("format_note") or "").lower()
        format_id = str(info.get("format_id") or "").lower()
        if "storyboard" in format_note or "storyboard" in format_id:
            return False

        return True

