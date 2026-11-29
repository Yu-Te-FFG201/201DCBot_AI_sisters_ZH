"""Explicit human song requests; no cloud classification or background playback."""
import re
from collections import OrderedDict

import discord
from yt_dlp.utils import DownloadError


def song_query(text):
    text = text.strip()
    if re.search(r'[\n`]|(?:先不要|不用播|不要播|不是真的要|但先|怎麼|如何)', text):
        return None
    match = re.fullmatch(
        r'(?:(?:請|麻煩|可以|能不能|可不可以)\s*)?'
        r'(?:(?P<beneficiary>幫我|替我|給我)\s*)?'
        r'(?:(?P<desire>我想|我要|我想要)\s*)?'
        r'(?P<verb>點播|點歌|點|播放|播一下|播|放一首|放一下|放|聽一下|聽)\s*(?P<query>.*)', text, re.I)
    if not match:
        return None
    verb = match['verb']
    # Everyday imperatives such as "listen to me" or "relax" are not music
    # commands. Short verbs need an explicit personal request as well.
    if verb in {'點', '播一下', '播', '放一下', '放', '聽一下', '聽'}:
        if not (match['beneficiary'] or match['desire']):
            return None
        remainder = match['query'].strip()
        non_music = (
            verb in {'放', '放一下'}
            and re.fullmatch(r'(?:輕鬆(?:一下)?|假(?:了)?|心|下)(?:吧|嗎)?[。！!？?～~]*', remainder)
        ) or (
            verb in {'聽', '聽一下'}
            and re.fullmatch(r'(?:我說|你說|妳說|他說|她說|大家說)(?:話|一下|說看|說話)?(?:吧|嗎)?[。！!？?～~]*', remainder)
        )
        if non_music:
            return None
    query = match['query'].strip()
    query = re.sub(r'^(?:youtube|yt|油管)(?:\s*上)?\s*(?:的)?\s*', '', query, flags=re.I)
    query = re.sub(r'^(?:一首|一下|歌曲|歌)\s*', '', query)
    query = re.sub(r'(?:可以嗎|好嗎|嗎|吧)?[。！!？?～~]*$', '', query).strip()
    query = query.strip('「」『』“”"《》 ')
    return query if len(query) <= 300 else ''


class MusicRequests:
    def __init__(self, chat):
        self.chat = chat
        self.seen = OrderedDict()

    async def execute(self, member, channel, source_id, text):
        if self.chat.identity.key != 'u2501' or getattr(member, 'bot', True):
            return None
        query = song_query(text)
        if query is None:
            return None
        if not query:
            return '想聽哪首？請回覆「播放＋歌名」，例如「播放 雨愛」，或「播放＋YouTube 連結」。'
        key = (getattr(getattr(member, 'guild', None), 'id', None), source_id)
        if key in self.seen:
            return '這則點歌已處理，不會重複加入。'
        self.seen[key] = None
        while len(self.seen) > 256:
            self.seen.popitem(last=False)
        music = self.chat.bot.get_cog('Music')
        if music is None:
            return '點歌功能目前未啟用。'
        try:
            info = await music.enqueue_from_chat(member, channel, query)
            return f'已加入播放清單：{info.title}\n空閒時會開始播放；已有歌曲時依序播放。'
        except (RuntimeError, DownloadError) as exc:
            if isinstance(exc, DownloadError):
                return '這次沒能載入歌曲，請換個歌名或貼 YouTube 連結再試。'
            return str(exc)[:500]
        except (discord.DiscordException, OSError, TimeoutError):
            return '這次未能連線語音或播放歌曲，請稍後再試。'
