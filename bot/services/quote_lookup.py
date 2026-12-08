"""Use verified Discord messages for explicit quote and follow-up lookups."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import re
import unicodedata
from zoneinfo import ZoneInfo

import discord

from bot.services.round_runtime import round_history
from bot.services.source_visibility import can_use_sources


LOOKUP_LIMIT = 100
_TAIPEI = ZoneInfo('Asia/Taipei')
_FOUND_QUOTE = '找到同頻道原文。'
_MISSING_ANCHOR = '這輪追問所指的原句目前無法核對。請重新貼上原句或 Discord 訊息連結。'
_QUOTE_PREFIX = re.compile(
    r'^(?:請(?:幫我)?\s*)?(?:記憶庫\s*(?:裡面?|內)?\s*)?'
    r'(?:是否|能否|能不能|有沒有|可以)?\s*(?:查到|查得到|查詢到|查詢|查找|找到)\s*'
    r'(?:這|那)(?:一)?(?:句(?:話|原文)?|則(?:訊息)?)\s*(?:[：:]\s*|\n\s*)(.+)$',
    re.DOTALL,
)
_QUOTE_WRAPPED = re.compile(
    r'^(?:是|就是|我說的是)?(?:這|那)(?:一)?句(?:話|原文)?[：:。]?\s*\n\s*'
    r'(.+?)\n+\s*[^\n]{0,24}(?:記憶庫|對話紀[錄录])[^\n]{0,24}'
    r'(?:查詢到|查到|查得到|找到)[嗎呢？?。！! ]*$',
    re.DOTALL,
)
_FOLLOWUP = re.compile(
    r'^(?:(?:那|其中|這句(?:話)?(?:的)?|這則(?:訊息)?(?:的)?)\s*)?'
    r'(?:下文|下一句|後面接的)(?:是甚麼|是什麼|呢)?[？?。！! ]*$',
)
_MESSAGE_LINK = re.compile(r'^<?https://(?:www\.|canary\.|ptb\.)?discord\.com/channels/(\d{1,20})/(\d{1,20})/(\d{1,20})>?$')
_QUOTE_MARKS = {'「': '」', '『': '』', '“': '”', '‘': '’', '"': '"', '`': '`'}


@dataclass(frozen=True)
class QuoteLookupResult:
    text: str
    source_ids: tuple[int, ...] = ()


def can_read_quotes(message) -> bool:
    guild, channel = message.guild, message.channel
    return guild is not None and can_use_sources(guild, [channel.id], destination=channel, member=message.author) and all(
        getattr(channel.permissions_for(viewer), 'read_message_history', False)
        for viewer in (guild.me, message.author)
    )


def _quote_from(prompt: str) -> str | None:
    match = _QUOTE_PREFIX.fullmatch(prompt.strip()) or _QUOTE_WRAPPED.fullmatch(prompt.strip())
    return match[1].strip() if match else None


def _normalized(text: str) -> str:
    return ' '.join(unicodedata.normalize('NFC', text).split())


def _reference_id(message, channel_id: int, guild_id: int) -> int | None:
    ref = getattr(message, 'reference', None)
    ident = getattr(ref, 'message_id', None)
    if (type(ident) is int and 0 < ident < message.id
            and getattr(ref, 'channel_id', None) in (None, channel_id)
            and getattr(ref, 'guild_id', None) in (None, guild_id)
            and getattr(ref, 'type', discord.MessageReferenceType.default) == discord.MessageReferenceType.default):
        return ident
    return None


def _in_channel(entry, channel, guild_id: int) -> bool:
    return (getattr(getattr(entry, 'channel', None), 'id', None) == channel.id
            and getattr(getattr(entry, 'guild', None), 'id', guild_id) == guild_id)


async def _fetch(channel, guild_id: int, ident: int):
    try:
        entry = await channel.fetch_message(ident)
    except discord.NotFound:
        return None
    if getattr(entry, 'id', None) == ident and _in_channel(entry, channel, guild_id):
        return entry
    return None


async def _parent(message, channel, guild_id: int):
    ident = _reference_id(message, channel.id, guild_id)
    return await _fetch(channel, guild_id, ident) if ident is not None else None


async def _followed_query(message, bot_user):
    channel, guild_id = message.channel, message.guild.id
    # Replay the same user's bounded reply chain. Generated answer text cannot
    # authenticate a link or a speaker, including answers sent before this fix.
    for _ in range(3):
        bot_answer = await _parent(message, channel, guild_id)
        if bot_answer is None or bot_answer.author.id != bot_user.id or getattr(bot_answer, 'webhook_id', None) is not None:
            return None
        question = await _parent(bot_answer, channel, guild_id)
        if question is None and bot_answer.content.startswith((f'{_FOUND_QUOTE}\n', '原句\n')):
            return QuoteLookupResult(_MISSING_ANCHOR)
        if question is None or question.author.id != message.author.id:
            return None
        prompt = re.sub(rf'^\s*<@!?{bot_user.id}>\s*', '', question.content)
        quote = _quote_from(prompt)
        if quote:
            return question, quote
        if not _FOLLOWUP.fullmatch(prompt.strip()):
            return None
        message = question
    return None


async def _history(channel, guild_id: int, **kwargs) -> list:
    return [entry async for entry in round_history(channel, limit=LOOKUP_LIMIT, **kwargs)
            if _in_channel(entry, channel, guild_id) and isinstance(entry.content, str) and entry.content.strip()]


def _as_quote(entry, guild_id: int, *, size: int) -> str:
    author = str(entry.author.display_name or entry.author.name)[:40]
    author = discord.utils.escape_mentions(discord.utils.escape_markdown(' '.join(author.split())))
    original = discord.utils.escape_mentions(discord.utils.escape_markdown(entry.content.strip()))
    excerpt = '\n'.join(f'> {line}' for line in original.splitlines())
    if len(excerpt) > size:
        excerpt = excerpt[:size - 1].rstrip('\\') + '…'
    timestamp = entry.created_at.astimezone(_TAIPEI).strftime('%m-%d %H:%M:%S')
    url = f'https://discord.com/channels/{guild_id}/{entry.channel.id}/{entry.id}'
    return f'{timestamp}（台灣時間） **{author}** [Discord 原文]({url})\n{excerpt}'


async def _locate(query, quote: str, *, followup: bool) -> QuoteLookupResult:
    channel, guild_id = query.channel, query.guild.id
    link = _MESSAGE_LINK.fullmatch(quote)
    if link:
        link_guild, link_channel, ident = map(int, link.groups())
        if (link_guild, link_channel) != (guild_id, channel.id) or not 0 < ident < query.id:
            return QuoteLookupResult('請提供這個頻道內、早於查詢的 Discord 訊息連結。')
        anchor = await _fetch(channel, guild_id, ident)
        if anchor is None or not anchor.content.strip():
            return QuoteLookupResult('這個連結的原文目前無法核對。')
        entries = await _history(channel, guild_id, after=anchor, oldest_first=True) if followup else []
    else:
        entries = await _history(channel, guild_id, before=query, oldest_first=False)
        entries = [entry for entry in entries if entry.id < query.id]
        normalized = _normalized(quote)
        target = normalized
        if len(normalized) > 2 and _QUOTE_MARKS.get(normalized[0]) == normalized[-1]:
            target = normalized[1:-1].strip()
        parent_id = _reference_id(query, channel.id, guild_id)
        parent = next((entry for entry in entries if entry.id == parent_id), None)
        if parent is None and parent_id is not None:
            parent = await _fetch(channel, guild_id, parent_id)
        if parent is not None and _normalized(parent.content) in (normalized, target):
            anchor = parent
            if followup and all(entry.id != anchor.id for entry in entries):
                entries = await _history(channel, guild_id, after=anchor, oldest_first=True)
        else:
            matches = [entry for entry in entries if _normalized(entry.content) == normalized]
            if not matches and target != normalized:
                matches = [entry for entry in entries if _normalized(entry.content) == target]
            if not matches:
                return QuoteLookupResult(f'在查詢前的最近 {LOOKUP_LIMIT} 則頻道訊息裡，未找到相同的原文。可附上 Discord 訊息連結再核對。')
            if len(matches) > 1:
                return QuoteLookupResult('找到多則相同原文。請回覆指定的原訊息，或在查詢中貼上它的 Discord 訊息連結。')
            anchor = matches[0]

    if not followup:
        return QuoteLookupResult(_FOUND_QUOTE + '\n' + _as_quote(anchor, guild_id, size=550), (anchor.id,))

    anchor_quote = _as_quote(anchor, guild_id, size=200)
    later = sorted((entry for entry in entries if anchor.id < entry.id < query.id), key=lambda entry: entry.id)
    if not later:
        return QuoteLookupResult(f'原句\n{anchor_quote}\n\n在這次查閱的範圍內，沒有找到原句後的文字訊息。', (anchor.id,))
    direct = next((entry for entry in later if _reference_id(entry, channel.id, guild_id) == anchor.id), None)
    following = direct or later[0]
    label = 'Discord 直接回覆' if direct else '時間上下一則文字訊息（未找到直接回覆）'
    return QuoteLookupResult(
        f'原句\n{anchor_quote}\n\n{label}\n{_as_quote(following, guild_id, size=480)}',
        (anchor.id, following.id),
    )


async def resolve_quote_lookup(message, prompt: str, bot_user) -> QuoteLookupResult | None:
    """Return checked text for explicit lookups, or leave ordinary chat alone."""
    quote = _quote_from(prompt)
    followup = quote is None and _FOLLOWUP.fullmatch(prompt.strip()) and getattr(message, 'reference', None) is not None
    if not quote and not followup:
        return None
    if not can_read_quotes(message):
        return QuoteLookupResult('目前沒有讀取這個頻道歷史訊息的權限。')
    query = message
    try:
        async with asyncio.timeout(6):
            if followup:
                followed = await _followed_query(message, bot_user)
                if followed is None or isinstance(followed, QuoteLookupResult):
                    return followed
                query, quote = followed
            if not can_read_quotes(message):
                return QuoteLookupResult('目前沒有讀取這個頻道歷史訊息的權限。')
            result = await _locate(query, quote, followup=bool(followup))
    except (discord.HTTPException, TimeoutError):
        return QuoteLookupResult('目前無法讀取 Discord 歷史訊息，請稍後再試。')
    return result if can_read_quotes(message) else QuoteLookupResult('目前沒有讀取這個頻道歷史訊息的權限。')
