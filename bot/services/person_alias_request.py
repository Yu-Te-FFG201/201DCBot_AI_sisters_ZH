"""Resolve explicit person-alias claims against Discord identities and visible sources."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import re
import unicodedata

import discord

from bot.services.round_runtime import round_history
from bot.services.source_visibility import can_use_sources


_NAME = r'[\w-]{1,32}'
_MENTION = r'<@!?(?P<id>[1-9][0-9]{0,19})>'
_ALIAS_REQUEST = re.compile(
    rf'(?P<remember>記住[：:][ \t]*)?'
    r'(?P<directive>(?:綁定)?稱呼[：:][ \t]*)?'
    rf'(?P<alias>{_NAME}?)[ \t]*(?P<relation>就是|是|[=＝])[ \t]*'
    rf'(?:{_MENTION}|(?P<label>{_NAME}))'
    r'(?P<save>[ \t，,。！!]+(?:你笨笨[ \t，,]+)?(?:請幫我|請|幫我|給我)?[ \t]*'
    r'(?:寫進(?:長期)?記憶(?:庫)?|記進(?:長期)?記憶(?:庫)?|記住|記下來))?[。！!]*',
)
_UNRELIABLE_ALIAS = re.compile(
    r'假如|假設|如果|也許|可能|應該|我猜|我以為|其實|是不是|不是|聽說|有人說|'
    r'他說|她說|你說|我說|例如|引用|轉述|這句|原話|原句|你覺得|不確定',
)
_UNNAMED = {'我', '你', '妳', '他', '她', '它', '大家', '這個人', '那個人', '401', 'i401', 'i-401', '2501', 'u2501', 'u-2501'}
_ROLE_TITLES = {
    '學姐', '学姐', '學姊', '学姊', '學長', '学长', '學妹', '学妹', '學弟', '学弟',
    '前輩', '前辈', '老師', '老师', '隊長', '队长', '會長', '会长',
}
_HISTORY_LIMIT = 100
ALIAS_REQUIRES_MESSAGE = '請在 Discord 頻道用文字向 Bot 提出稱呼綁定，並標註成員或提供可核對的暱稱。'


@dataclass(frozen=True)
class AliasClaim:
    alias: str
    target_label: str | None
    target_id: int | None


@dataclass(frozen=True)
class AliasTarget:
    user_id: int
    label: str
    source_message_id: int


def _normalized(text: str) -> str:
    return ' '.join(unicodedata.normalize('NFKC', text).casefold().split())


def parse_alias_request(prompt: str) -> AliasClaim | None:
    """Accept a standalone mapping or a mapping with an explicit save request."""
    matched = _ALIAS_REQUEST.fullmatch(prompt.strip())
    if not matched:
        return None
    alias, label, raw_id = matched['alias'], matched['label'], matched['id']
    alias_key = _normalized(alias)
    directive = matched['directive']
    explicit = bool(raw_id or directive or matched['remember'] or matched['save'])
    if (alias_key in _UNNAMED or _UNRELIABLE_ALIAS.search(alias)
            or (label and (_normalized(label) in _UNNAMED or _normalized(label) == alias_key))
            or (label and alias_key not in _ROLE_TITLES and not directive)
            or (not explicit and matched['relation'] != '就是')):
        return None
    target_id = int(raw_id) if raw_id else None
    if target_id is not None and target_id >= 1 << 63:
        return None
    return AliasClaim(alias, label, target_id)


def _read_allowed(message) -> bool:
    guild = message.guild
    channel = message.channel
    return guild is not None and can_use_sources(
        guild, [channel.id], destination=channel, member=message.author,
    ) and all(
        getattr(channel.permissions_for(viewer), 'read_message_history', False)
        for viewer in (guild.me, message.author)
    )


def _human_in_guild(user, guild_id: int) -> bool:
    user_id = getattr(user, 'id', None)
    return (type(user_id) is int and 0 < user_id < 1 << 63
            and getattr(user, 'bot', None) is False
            and getattr(getattr(user, 'guild', None), 'id', guild_id) == guild_id)


def _same_name(user, exact: str) -> bool:
    names = (getattr(user, field, None) for field in ('name', 'global_name', 'nick', 'display_name'))
    return any(isinstance(name, str) and _normalized(name) == exact for name in names)


def _visible_source(entry, message) -> bool:
    entry_id = getattr(entry, 'id', None)
    return (type(entry_id) is int and 0 < entry_id < message.id
            and getattr(getattr(entry, 'channel', None), 'id', None) == message.channel.id
            and getattr(getattr(entry, 'guild', None), 'id', None) == message.guild.id
            and not getattr(entry, 'webhook_id', None))


async def _reply_source(message):
    ref = getattr(message, 'reference', None)
    source_id = getattr(ref, 'message_id', None)
    if (type(source_id) is not int or not 0 < source_id < message.id
            or getattr(ref, 'channel_id', message.channel.id) != message.channel.id
            or getattr(ref, 'guild_id', None) not in (None, message.guild.id)
            or getattr(ref, 'type', discord.MessageReferenceType.default) != discord.MessageReferenceType.default):
        return None
    for source in (getattr(ref, 'resolved', None), getattr(ref, 'cached_message', None)):
        if getattr(source, 'id', None) == source_id and _visible_source(source, message):
            return source
    source = await message.channel.fetch_message(source_id)
    return source if getattr(source, 'id', None) == source_id and _visible_source(source, message) else None


async def _guild_member(guild, user_id: int, *, evidence=None):
    fetch_member = getattr(guild, 'fetch_member', None)
    member = await fetch_member(user_id) if callable(fetch_member) else evidence
    if _human_in_guild(member, guild.id) and member.id == user_id:
        return member
    return None


async def _from_name(message, claim: AliasClaim) -> AliasTarget | None:
    exact = _normalized(claim.target_label)
    parent = await _reply_source(message)
    if parent is not None and _human_in_guild(parent.author, message.guild.id):
        member = await _guild_member(message.guild, parent.author.id, evidence=parent.author)
        if member is not None and _same_name(member, exact):
            return AliasTarget(member.id, claim.target_label, parent.id)
        return None

    sources = {}
    async for entry in round_history(message.channel, limit=_HISTORY_LIMIT, before=message, oldest_first=False):
        if (_visible_source(entry, message) and _human_in_guild(entry.author, message.guild.id)
                and _same_name(entry.author, exact)):
            sources.setdefault(entry.author.id, entry)
            if len(sources) > 1:
                return None
    if not sources:
        return None
    user_id, entry = next(iter(sources.items()))
    # Cache entries can disprove uniqueness. Only a visible source can establish it.
    if any(member.id != user_id and _human_in_guild(member, message.guild.id) and _same_name(member, exact)
           for member in getattr(message.guild, 'members', ())):
        return None
    member = await _guild_member(message.guild, user_id, evidence=entry.author)
    return (AliasTarget(user_id, claim.target_label, entry.id)
            if member is not None and _same_name(member, exact) else None)


async def resolve_alias_target(message, claim: AliasClaim) -> AliasTarget | None:
    """Resolve names via message authors and confirm the same ID as a guild member."""
    if not _read_allowed(message):
        return None
    try:
        async with asyncio.timeout(6):
            if claim.target_id is not None:
                if claim.target_id not in message.raw_mentions:
                    return None
                mention = next((user for user in message.mentions if user.id == claim.target_id), None)
                member = await _guild_member(message.guild, claim.target_id, evidence=mention)
                if member is None:
                    return None
                label = (getattr(member, 'global_name', None) or getattr(member, 'display_name', None)
                         or member.name)
                target = AliasTarget(member.id, label, message.id)
            else:
                target = await _from_name(message, claim)
    except (discord.HTTPException, TimeoutError):
        return None
    return target if _read_allowed(message) else None
