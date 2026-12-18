"""Exact catalog matching for conversational requests, separate from /play."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit


YOUTUBE_ID = re.compile(r'[A-Za-z0-9_-]{11}\Z')
BILIBILI_ID = re.compile(r'(?:BV[A-Za-z0-9]{10}|av[0-9]{1,18})\Z')
_DECORATION = re.compile(
    r'(?i)[\[(【][^\])】]{0,40}(?:official|music video|lyrics?|官方|歌詞|字幕|完整版|4k|mv)[^\])】]{0,20}[\])】]'
    r'|\b(?:official(?:\s+(?:hd|4k|music|lyric))?\s+(?:audio|video)|official mv)\s*$'
)
_VARIANT = re.compile(r'(?i)\b(?:trailer|teaser|live|remix|cover|karaoke|reaction|sped up|slowed)\b'
                      r'|預告|预告|翻唱|現場版|现场版|伴奏|混音|カバー|歌ってみた|弾いてみた')
_SPLIT = re.compile(r'\s+[-–—|]\s+|\s+by\s+|\s*[｜／]\s*', re.I)
_FEATURE = re.compile(r'\s+(?:feat\.?|ft\.?|featuring)\s*', re.I)
_AMANOJAKU_NAMES = ('天之弱', '天ノ弱', '天の弱', '天ノ弱(ama no jaku)', 'Amanojaku')


@dataclass(frozen=True)
class MusicCandidate:
    title: str
    url: str
    uploader: str = ''
    artist: str = ''
    track: str = ''
    view_count: int | None = None


def video_url(platform: str, ident: str) -> str | None:
    if platform == 'youtube' and YOUTUBE_ID.fullmatch(ident):
        return f'https://www.youtube.com/watch?v={ident}'
    if platform == 'bilibili':
        if re.fullmatch(r'[0-9]{1,18}', ident):
            ident = 'av' + ident
        if BILIBILI_ID.fullmatch(ident):
            return f'https://www.bilibili.com/video/{ident}'
    return None


def submitted_video_url(text: str) -> str | None:
    """Accept only an explicitly pasted video on a supported platform."""
    try:
        parsed = urlsplit(text)
        if (parsed.scheme not in ('http', 'https') or parsed.username or parsed.password
                or parsed.port is not None or any(c.isspace() for c in text)):
            return None
    except ValueError:
        return None
    host, path = parsed.hostname, parsed.path.rstrip('/')
    if host in {'youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com'}:
        if path == '/watch':
            try:
                values = parse_qs(parsed.query, max_num_fields=24).get('v', [])
            except ValueError:
                return None
            return video_url('youtube', values[0]) if len(values) == 1 else None
        if match := re.fullmatch(r'/(?:shorts|live)/([^/]+)', path):
            return video_url('youtube', match[1])
    if host == 'youtu.be' and path.startswith('/'):
        return video_url('youtube', path[1:])
    if host in {'bilibili.com', 'www.bilibili.com', 'm.bilibili.com'}:
        if match := re.fullmatch(r'/video/([^/]+)', path):
            url = video_url('bilibili', match[1])
            try:
                pages = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=24).get('p', [])
            except ValueError:
                return None
            if not pages or not url:
                return url
            if len(pages) == 1 and re.fullmatch(r'[1-9][0-9]{0,4}', pages[0]):
                return url + '?p=' + pages[0]
    if host == 'b23.tv' and re.fullmatch(r'/[a-zA-Z0-9]{3,20}', path):
        return 'https://b23.tv' + path
    return None


def _key(text: str) -> str:
    return ''.join(c for c in unicodedata.normalize('NFKC', text).casefold() if c.isalnum())


def _artist_key(text: str) -> str:
    return _key(re.sub(r'(?i)(?:\s*[-–—]?\s*(?:official(?:\s+channel)?|vevo|topic))$', '', text))


def _title_key(text: str) -> str:
    key = _key(text)
    return _key('天ノ弱') if key in _AMANOJAKU_KEYS else key


_AMANOJAKU_KEYS = frozenset(map(_key, _AMANOJAKU_NAMES))


def canonical_song(title: str, artist: str) -> tuple[str, str]:
    # Verified localized title, not a general substitution of Chinese or Japanese characters.
    if _key(title) in _AMANOJAKU_KEYS:
        return '天ノ弱', artist or '164'
    return title, artist


def ranked_track(candidates: tuple[MusicCandidate, ...], title: str) -> MusicCandidate | None:
    """Use the catalog order for a play request when literal matching was too strict."""
    requested = {_key(match[0]) for match in _VARIANT.finditer(title)}
    return next((candidate for candidate in candidates if submitted_video_url(candidate.url) == candidate.url
                 and not ({_key(match[0]) for match in _VARIANT.finditer(candidate.title)} - requested)), None)


def match_tracks(candidates: tuple[MusicCandidate, ...], title: str, artist: str = '', *,
                 keep_versions: bool = False) -> tuple[MusicCandidate, ...]:
    """Do not let the search engine's rank substitute for a song/artist match."""
    requested_title, requested_artist = _title_key(title), _artist_key(artist)
    if not requested_title:
        return ()
    requested_variants = {_key(match[0]) for match in _VARIANT.finditer(title)}
    distinct = {}
    for candidate in candidates:
        candidate_variants = {_key(match[0]) for match in _VARIANT.finditer(candidate.title)}
        if candidate_variants - requested_variants:
            continue
        display = _DECORATION.sub('', candidate.title).strip()
        parts = [part.strip() for part in _SPLIT.split(display) if part.strip()]
        artists = [candidate.artist, candidate.uploader]
        names = {_title_key(display), _title_key(candidate.track)}
        names.update(_title_key(part) for part in parts)
        if len(parts) == 2:
            if requested_title == _title_key(parts[0]):
                artists.insert(0, parts[1])
            elif requested_title == _title_key(parts[1]):
                artists.insert(0, parts[0])
        artist_keys = [key for value in artists for credit in (value, _FEATURE.split(value, maxsplit=1)[0])
                       if (key := _artist_key(credit))]
        if requested_title not in names:
            continue
        if requested_artist and requested_artist not in artist_keys:
            continue
        # Keep different performers distinct; duplicate uploads of the same work are one option.
        identity = candidate.url if keep_versions else (
            requested_title, requested_artist or (artist_keys[0] if artist_keys else candidate.url),
        )
        distinct.setdefault(identity, candidate)
    return tuple(distinct.values())
