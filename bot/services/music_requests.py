"""Natural-language music requests, scoped to the user and the current chat."""
import asyncio
import json
import re
from collections import OrderedDict
from dataclasses import dataclass
from time import monotonic

import discord
import httpx
from yt_dlp.utils import DownloadError

from bot.services.music_candidates import MusicCandidate, canonical_song, match_tracks, ranked_track, submitted_video_url
from bot.services.music_intent import TrackIntent, parse_plan


_REFERENCE = re.compile(r'(?:它|他|她|這一?首(?:歌)?|那一?首(?:歌)?|(?:剛剛|剛才|上一首|你剛剛|你剛才)(?:推薦)?(?:的)?(?:那首|這首|歌)?)\Z')
_ACK = re.compile(r'^(?:(?:對|對啊|好|好的|可以|嗯|沒錯|就是)[，,、。\s]+)+')
_MOST_VIEWED = re.compile(r'(?:播放|觀看|观看|點閱|点阅|瀏覽|浏览)(?:次[數数]|量|[數数])\s*最(?:高|多)')
_NUMBER = re.compile(r'第\s*([1-3一二三])\s*(?:首|個|個版本)\Z')
_REFERENCE_VERB = re.compile(r'^(?:(?:請|幫我|麻煩|可以|就)\s*)*(?:播放|播一下|播|放一下|放|我想聽)\s*')
_UNAUTHORIZED = re.compile(r'[\n`]|^(?:如果|假如|例如|他說|她說|有人說|[「『“"《])'
                           r'|(?:播放清單|播放列表|播放設定|怎麼播放|如何播放)')
_NO_PLAY = re.compile(r'(?:先不要|不用|不要|不必|別|先別|不想|暫時不|暫不|不要再)'
                      r'(?:\s|現在|立刻|馬上|直接|自動|幫我|真的|急著)*(?:播放|播|放歌|點歌|放一首)'
                      r'|只(?:想|要)?(?:聽你)?推薦|(?:先|稍後|等一下)再(?:播|播放)')
_MUSIC_HINT = re.compile(r'音樂|音乐|歌曲|歌|曲|一首|幾首|搖滾|摇滚|爵士|嘻哈|古典|配樂|BGM', re.I)
_OPEN_CHOICE = re.compile(r'隨便|随便|任一|任意|適合|适合|的歌(?:曲)?$|的音[樂乐]$|^(?:首|推薦|搖滾[樂乐]?|爵士[樂乐]?|音[樂乐]|歌曲|BGM)', re.I)
_COMBINED = re.compile(r'(?:並|然後|直接|順便|接著)\s*(?:幫我)?\s*(?:播放|播一首|播出來|播它|播\s*$)')
_SEARCH = re.compile(r'^(?:(?:那|你|請|麻煩|能不能|可不可以|可以|幫我|給我|替我)\s*)*'
                     r'(?:在\s*(?:YouTube|YT|Bilibili|B站)\s*(?:上)?\s*)?(?:搜尋|搜索|搜一下|找一首|找找|找)', re.I)
_PLAY_CHOICE = re.compile(r'^(?:(?:那|你|請|麻煩|能不能|可不可以|可以|幫我|給我|替我|我想|我要|現在|隨便|随便)\s*)*'
                          r'(?:選|挑)?\s*(?:播放|播|放|來|來點|聽)\s*(?:一首|首|幾首|點)')
_LATE_PLAY = re.compile(r'^(?:(?:請|可以|麻煩)\s*)?(?:幫我|替我)?\s*把\s*(.+?)\s*(?:播一下|播放(?:一下)?|播出來)(?:好嗎|嗎|吧)?[。！!？?]*$')
_MAX_RECENT = 256
_OFFER_TTL = 300
_PLAY_FOLLOWUP = re.compile(r'播放(?!次[數数]|量)|播(?:一下|看看|這|那|它|他|她|第|出來)|放(?:一下|看看|這|那|它|他|她|第)')
_CONTEXT_CUE = re.compile(r'第\s*[一二三123]\s*(?:首|個)|這首|那首|就是(?:它|他|她)|沒錯')
_BARE_PLAY = re.compile(r'^(?:請|可以|幫我|就|\s)*(?:播放|播|放)(?:一下|看看)?[。！!？?嗎吧\s]*$')
_REFERRED_PLAY = re.compile(r'(?:播放|播一下|播|放一下|放)\s*(?:這[一]?首|那[一]?首|它|他|她)')
_USER_URL = re.compile(r'https?://[^\s<>，。！？「」]+', re.I)
_MUSIC_DETAIL = re.compile(r'(?:主題曲|主题曲|片頭曲|片尾曲|插曲|配樂|配乐|原聲帶|原声带|\bOST\b)\s*[。！!~～]*$', re.I)


@dataclass(frozen=True)
class MusicLookup:
    title: str
    artist: str
    platform: str


@dataclass(frozen=True)
class MusicReply:
    text: str
    choices: tuple[MusicCandidate, ...] | None = None
    lookup: MusicLookup | None = None
    context: str = ''
    pending_play: bool = False


@dataclass(frozen=True)
class MusicOffer:
    reply_id: int
    expires: float
    choices: tuple[MusicCandidate, ...]
    lookup: MusicLookup | None = None
    context: str = ''
    pending_play: bool = False


def song_query(text):
    text = text.strip()
    if re.search(r'[\n`]|(?:先不要|不用播|不要播|不是真的要|但先|怎麼播放|如何播放)', text):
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
    query = re.sub(r'^(?:youtube|yt|油管|bilibili|b站)(?:\s*上)?\s*(?:的)?\s*', '', query, flags=re.I)
    query = re.sub(r'^(?:一首|一下|歌曲|歌)\s*', '', query)
    query = re.sub(r'(?:可以嗎|好嗎|嗎|吧)?[。！!？?～~]*$', '', query).strip()
    query = query.strip('「」『』“”"《》 ')
    return query if len(query) <= 300 else ''


class MusicRequests:
    def __init__(self, chat, *, clock=monotonic):
        self.chat = chat
        self.clock = clock
        self.seen = OrderedDict()
        self.offers = OrderedDict()

    @staticmethod
    def scope(member, channel):
        ids = (getattr(getattr(member, 'guild', None), 'id', None), getattr(channel, 'id', None),
               getattr(member, 'id', None))
        return ids if all(type(ident) is int for ident in ids) else None

    def delivered(self, member, channel, sent, reply: MusicReply) -> None:
        scope = self.scope(member, channel)
        reply_id = getattr(sent, 'id', None)
        if scope is None or (reply.choices is None and reply.lookup is None) or type(reply_id) is not int:
            return
        if not reply.choices and reply.lookup is None:
            self.offers.pop(scope, None)
            return
        self.offers[scope] = MusicOffer(reply_id, self.clock() + _OFFER_TTL, reply.choices or (), reply.lookup,
                                       reply.context, reply.pending_play)
        self.offers.move_to_end(scope)
        while len(self.offers) > _MAX_RECENT:
            self.offers.popitem(last=False)

    def offer(self, member, channel, reference_id=None):
        scope = self.scope(member, channel)
        offer = self.offers.get(scope)
        if offer and offer.expires <= self.clock():
            self.offers.pop(scope, None)
            return None
        if offer and (reference_id is None or reference_id == offer.reply_id):
            return offer
        return None

    def is_followup(self, member, channel, text) -> bool:
        if self.chat.identity.key != 'u2501':
            return False
        offer = self.offer(member, channel)
        return bool(offer and (self.reference(text) is not None or (offer.lookup and self.most_viewed_action(text))
                              or (offer.choices and _CONTEXT_CUE.search(text))))

    @staticmethod
    def most_viewed_action(text):
        text = _ACK.sub('', text.strip())
        metric = _MOST_VIEWED.search(text)
        if not metric:
            return None
        # 播放 in 播放次數 is a noun, not authorization to enqueue.
        without_metric = (text[:metric.start()] + text[metric.end():]).strip()
        trailing_play = re.fullmatch(r'\s*的?\s*(?:播放|播一下|播出來)(?:一下|它|他)?(?:可以嗎|好嗎|嗎|吧)?[。！!？?]*',
                                     text[metric.end():])
        play = _REFERENCE_VERB.match(without_metric) or _COMBINED.search(without_metric) or trailing_play
        if play and not _NO_PLAY.search(text):
            return 'play'
        if (play or re.search(r'(?:找|查|搜尋|搜索|挑|選)(?:一下)?\s*$', text[:metric.start()])
                or re.fullmatch(r'(?:的)?(?:版本|那首|歌曲)?[。！!？?]*', without_metric)):
            return 'search'
        return None

    @staticmethod
    def reference(text):
        text = _ACK.sub('', text.strip().replace('撥放', '播放'))
        verb = _REFERENCE_VERB.match(text)
        if not verb:
            return None
        what = re.sub(r'(?:可以嗎|好嗎|嗎|吧)?[。！!？?～~]*$', '', text[verb.end():]).strip()
        if _REFERENCE.fullmatch(what):
            return 0
        if number := _NUMBER.fullmatch(what):
            return '一二三123'.index(number[1]) % 3 + 1
        return None

    @staticmethod
    def options(matches, lookup=None, *, prompt='找到幾個可能的版本，你想要哪一首？'):
        matches = matches[:3]
        lines = [prompt]
        for index, candidate in enumerate(matches, 1):
            lines.append(f'{index}. {discord.utils.escape_markdown(candidate.title)}'
                         + (f' · {discord.utils.escape_markdown(candidate.uploader)}' if candidate.uploader else ''))
        lines.append('請回覆「播放第 1 首」之類的文字，或貼指定版本的連結。')
        return MusicReply('\n'.join(lines), matches, lookup)

    async def find(self, music, lookup: MusicLookup, action: str, *, most_viewed: bool = False):
        title, artist = lookup.title, lookup.artist
        search = ' '.join(part for part in (artist, title) if part)
        async with asyncio.timeout(20):
            found = await music.resolver.search_music(search, lookup.platform)
        matches = match_tracks(found, title, artist, keep_versions=most_viewed)
        if not matches and action == 'play' and not most_viewed:
            if candidate := ranked_track(found, search):
                return candidate
        pretty_title = discord.utils.escape_markdown(title)
        if not matches:
            return MusicReply(f'找不到能核對的〈{pretty_title}〉。可以補上藝人、版本，或貼你想要的連結嗎？',
                              (), lookup, pending_play=action == 'play')
        if most_viewed:
            if any(candidate.view_count is None for candidate in matches):
                return self.options(matches, lookup, prompt='有相符的版本沒有播放次數，無法確定哪個最高。你想要哪一個？')
            highest = max(candidate.view_count for candidate in matches)
            matches = tuple(candidate for candidate in matches if candidate.view_count == highest)
            if len(matches) > 1:
                return self.options(matches, lookup, prompt='有多個相符版本並列最高播放次數。你想要哪一個？')
        candidate = matches[0]
        if action == 'play':
            return candidate
        if len(matches) > 1:
            return self.options(matches, lookup)
        label = '推薦' if action == 'recommend' else '找到'
        credit = f' · {discord.utils.escape_markdown(artist)}' if artist else ''
        views = f'\n相符候選中播放次數最高：{candidate.view_count:,} 次。' if most_viewed else ''
        return MusicReply(f'{label}：**〈{pretty_title}〉**{credit}\n<{candidate.url}>{views}\n想聽再說「播放它」。',
                          matches, lookup)

    async def choose(self, channel, text, action, *, quoted_reply=None):
        mode = self.chat.gemini.routing.get(channel.guild.id, channel.id)
        data = {'request': text}
        if quoted_reply:
            data['quoted_reply'] = quoted_reply[:1800]
        message = {'role': 'user', 'parts': [{'text': json.dumps(data, ensure_ascii=False)}]}
        async with asyncio.timeout(18):
            plan = await self.chat.gemini.generate([message], provider_mode=mode, music_plan=action)
        intent = parse_plan(plan, action)
        if quoted_reply and intent and intent.title.casefold() not in quoted_reply[:1800].casefold():
            return None
        return intent

    async def followup_url(self, channel, text, offer, pasted):
        choices = [{'title': c.title, 'uploader': c.uploader, 'url': c.url} for c in offer.choices] if offer else []
        allowed_urls = {choice['url'] for choice in choices}
        if pasted:
            allowed_urls.add(pasted)
        data = {'request': text, 'previous': offer.context if offer else '', 'candidates': choices, 'pasted_url': pasted}
        turn = {'role': 'user', 'parts': [{'text': json.dumps(data, ensure_ascii=False)}]}
        async with asyncio.timeout(18):
            raw = await self.chat.gemini.generate([turn], provider_mode=self.chat.gemini.routing.get(channel.guild.id, channel.id),
                                                  music_plan='followup')
        result = json.loads(raw)
        if not isinstance(result, dict) or result.keys() != {'reply', 'play_url'} or not isinstance(result['reply'], str):
            raise ValueError('Invalid music follow-up response')
        url = result['play_url']
        if url is not None and (not isinstance(url, str) or url not in allowed_urls or submitted_video_url(url) != url):
            raise ValueError('Unverified play URL')
        return result['reply'].strip()[:500], url

    async def execute(self, member, channel, source_id, text, *, reference_id=None, quoted_reply=None) -> MusicReply | None:
        if self.chat.identity.key != 'u2501' or getattr(member, 'bot', True):
            return None
        text = _ACK.sub('', text.strip().replace('撥放', '播放'))
        if not text or _UNAUTHORIZED.search(text):
            return None
        action = 'play'
        selection = self.reference(text)
        query = song_query(text)
        ranked_action = self.most_viewed_action(text)
        most_viewed = ranked_action is not None
        offer = self.offer(member, channel, reference_id)
        correction = bool(reference_id is not None and offer and offer.pending_play and offer.lookup
                          and len(text) <= 160 and _MUSIC_DETAIL.search(text)
                          and not re.search(r'[？?]|不要|不用|先別|先不|不必|推薦|搜尋|搜索|幫我找|只查', text))
        bare_play = bool(_BARE_PLAY.fullmatch(text))
        use_quote = bool(quoted_reply and offer is None and not most_viewed and
                         (bare_play or selection == 0 or _REFERRED_PLAY.search(text)))
        links = _USER_URL.findall(text)
        pasted = submitted_video_url(links[0].rstrip(').。')) if len(links) == 1 else None
        asks_to_play = bool((bare_play or _PLAY_FOLLOWUP.search(text)) and not _NO_PLAY.search(text))
        contextual = (not most_viewed and selection is None and
                      ((offer is not None and offer.choices and (bare_play or query is None or _CONTEXT_CUE.search(text))
                        and (bare_play or _PLAY_FOLLOWUP.search(text) or _CONTEXT_CUE.search(text)))
                       or (pasted and asks_to_play and submitted_video_url(query or '') is None)))
        lookup = None
        if most_viewed:
            action = ranked_action
            if offer is None or offer.lookup is None:
                return MusicReply('你想比較哪一首歌的播放次數？請給我曲名和藝人。')
            lookup = offer.lookup
        elif correction:
            selection, query = None, text
        elif use_quote:
            selection, query = None, None
        elif contextual:
            action = 'play' if asks_to_play else 'search'
        elif bare_play:
            return MusicReply('你想播哪一首？可以回覆我提到曲名的那則訊息，或貼影片連結。')
        elif selection is None:
            music_hint = _MUSIC_HINT.search(text)
            combined = _COMBINED.search(text) and not _NO_PLAY.search(text)
            if music_hint and re.search(r'推薦|推一首|推幾首', text):
                action, query = ('play' if combined else 'recommend'), None
            elif _SEARCH.match(text) and (music_hint or re.search(r'YouTube|Bilibili|B站', text, re.I)
                                          or re.search(r'[A-Za-z0-9]\s*的\s*[A-Za-z0-9]|《[^》]+》|\s[-–—]\s', text)):
                action, query = ('play' if combined else 'search'), None
            elif query is None and (late := _LATE_PLAY.fullmatch(text)):
                query = late[1].strip('「」『』“”"《》 ')
            elif query is None and (_PLAY_CHOICE.match(text) or (_REFERENCE_VERB.match(text) and music_hint)):
                action, query = 'play', None
            elif query is None:
                return None
        if action == 'play' and _NO_PLAY.search(text):
            return None
        if not most_viewed and selection is None and query == '' and not _OPEN_CHOICE.search(text):
            return MusicReply('想聽哪首？請回覆「播放＋歌名」，例如「播放 雨愛」，或貼 YouTube／Bilibili 連結。')
        key = (getattr(getattr(member, 'guild', None), 'id', None), source_id)
        if key in self.seen:
            return MusicReply('這則音樂請求已處理，不會重複加入。')
        self.seen[key] = None
        while len(self.seen) > _MAX_RECENT:
            self.seen.popitem(last=False)
        music = self.chat.bot.get_cog('Music')
        if music is None:
            return MusicReply('點歌功能目前未啟用。')
        try:
            original_voice = music.chat_voice_channel(member, channel) if action == 'play' else None
            if most_viewed:
                result = await self.find(music, lookup, action, most_viewed=True)
                if isinstance(result, MusicReply):
                    return result
                url = result.url
            elif contextual:
                reply, url = await self.followup_url(channel, text, offer, pasted)
                if not asks_to_play or not url:
                    return MusicReply(reply or '還沒確定要播哪一首，你想播哪個版本？',
                                      offer.choices if offer else None, offer.lookup if offer else None,
                                      f'{text[:250]}\n{reply[:250]}')
                if offer is not None and self.offer(member, channel, reference_id) is not offer:
                    return MusicReply('這批點歌候選已失效，請重新指定歌曲。')
            elif selection is not None:
                if offer is None or not offer.choices:
                    return MusicReply('找不到這段對話中剛推薦的歌曲。你想播哪一首？')
                if selection == 0 and len(offer.choices) > 1:
                    return self.options(offer.choices, offer.lookup)
                if selection > len(offer.choices):
                    return self.options(offer.choices, offer.lookup)
                url = offer.choices[max(selection - 1, 0)].url
            else:
                url = submitted_video_url(query) if query else None
                if not url:
                    if query and ('://' in query or re.search(r'(?i)\b(?:youtu\.be|b23\.tv)/', query)):
                        return MusicReply('請提供單首 YouTube 或 Bilibili 影片連結。')
                    intent = (TrackIntent(query) if query and not _OPEN_CHOICE.search(query)
                              else await self.choose(channel, text, action,
                                                     quoted_reply=quoted_reply if use_quote else None))
                    if intent is None:
                        return MusicReply('還沒確定是哪一首歌。可以給我曲名和藝人，或指定一個連結嗎？', ())
                    if split := re.fullmatch(r'([A-Za-z][A-Za-z0-9 &.]{0,60})\s*的\s*(.+)', intent.title):
                        if not intent.artist:
                            intent = TrackIntent(split[2].strip(), split[1].strip())
                    title, artist = canonical_song(intent.title, intent.artist)
                    platform = ('bilibili' if re.search(r'bilibili|b站', text, re.I) else
                                offer.lookup.platform if correction else 'youtube')
                    lookup = MusicLookup(title, artist, platform)
                    result = await self.find(music, lookup, action)
                    if isinstance(result, MusicReply):
                        return result
                    url = result.url
            if not submitted_video_url(url):
                return MusicReply('無法確認這個播放來源。請貼單首 YouTube 或 Bilibili 影片連結。', ())
            info = await music.enqueue_from_chat(member, channel, url, expected_voice_channel=original_voice)
            return MusicReply(f'已加入播放清單：{discord.utils.escape_markdown(info.title)}\n'
                              '空閒時會開始播放；已有歌曲時依序播放。')
        except (RuntimeError, DownloadError) as exc:
            if isinstance(exc, DownloadError):
                return MusicReply('這次沒能找到或載入相符的歌曲。可以補上版本，或貼指定連結嗎？', (), lookup,
                                  pending_play=action == 'play' and lookup is not None)
            return MusicReply(str(exc)[:500])
        except (httpx.HTTPError, ValueError):
            return MusicReply('這次無法確認曲目。可以直接給我曲名和藝人，或貼指定連結嗎？', (), lookup)
        except (discord.DiscordException, OSError, TimeoutError):
            return MusicReply('這次未能完成搜尋或連線，沒有猜播其他曲目。請稍後重試或貼指定連結。', ())
