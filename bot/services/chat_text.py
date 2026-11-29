"""Pure formatting, image metadata and context-selection helpers."""
from __future__ import annotations
from mimetypes import guess_type
import discord
from bot.services.event_memory import EventChange
from bot.services.chat_config import (
    CHAT_BUBBLE_SEPARATOR,
    CONTEXT_WORDS,
    EPISODE_OUTCOMES,
    EVENT_STATUS,
    WATCH_CONTEXT_CHAR_LIMIT,
    WATCH_CONTEXT_LIMIT,
    WATCH_PROFILE_CLAUSES,
    WATCH_PROFILE_PHRASES,
    WATCH_PROFILE_PREFIX,
    WATCH_PROFILE_SETTING,
)


def speaker_name(user: discord.User | discord.Member) -> str:
    display_name = " ".join(user.display_name.split())[:40]
    return f"{display_name} (@{user.name})"


def event_change_line(
    change: EventChange, guild_id: int, channel_id: int, *, source_message_id: int | None = None,
) -> str:
    labels = {"title": "活動", "event_date": "日期", "time": "時間", "place": "地點", "status": "狀態", "notes": "補充"}
    details = "、".join(
        f"{labels[key]} {EVENT_STATUS.get(value, value) if key == 'status' else value}"
        for key, value in change.changes.items() if key in labels
    )
    text = f"• #{change.event_id} {change.title} · {details[:180]} · <t:{int(change.updated_at)}:R>"
    outcome = EPISODE_OUTCOMES.get(change.episode_outcome or "")
    if outcome:
        text += f" · {outcome}"
    source = change.source_channel_id or channel_id
    message_id = source_message_id or change.source_message_id
    text += f" · <#{source}> [原訊息](https://discord.com/channels/{guild_id}/{source}/{message_id})"
    if change.episode_reply_id:
        text += f" · [跳到回覆](https://discord.com/channels/{guild_id}/{source}/{change.episode_reply_id})"
    return text


def user_turn(user: discord.User | discord.Member, message: str) -> dict:
    return {"role": "user", "parts": [
        {"text": f"發話者：{speaker_name(user)}"},
        {"text": message},
    ]}


def voice_watch_occupied(channel: discord.VoiceChannel) -> bool:
    return any(not member.bot for member in channel.members)


def eligible_watch_profile_text(prompt: str) -> bool:
    return bool(prompt.strip()) and not any(mark in prompt for mark in (
        '「', '」', '『', '』', '"', '`', '>', '不要改', '不用改', '別說', '別改',
        '有人說', '他說', '她說', '轉述', '翻譯', '什麼意思', '假設', '不是要你',
    ))


def requested_watch_profile(prompt: str) -> str | None:
    if not eligible_watch_profile_text(prompt):
        return None
    text = "".join(prompt.split()).strip("，,。！!？?、：:～~")
    text = WATCH_PROFILE_CLAUSES.split(text)[-1]
    text = WATCH_PROFILE_SETTING.sub("", WATCH_PROFILE_PREFIX.sub("", text))
    text = text.removesuffix("嗎").removesuffix("吧")
    return next((key for key, phrase in WATCH_PROFILE_PHRASES.items() if phrase.fullmatch(text)), None)


def chat_bubbles(answer: str) -> tuple[str, str]:
    first, separator, tail = answer.partition(CHAT_BUBBLE_SEPARATOR)
    if (
        separator and 1 <= len(first.strip()) <= 180 and 1 <= len(tail.strip()) <= 180
        and CHAT_BUBBLE_SEPARATOR not in tail and "```" not in answer
    ):
        return first.strip(), tail.strip()
    return answer.replace(CHAT_BUBBLE_SEPARATOR, "\n").strip(), ""


def chat_attachment_mime(attachment: discord.Attachment) -> str:
    mime = (attachment.content_type or "").split(";", 1)[0].strip().lower()
    if not mime or mime == "application/octet-stream":
        return guess_type(attachment.filename)[0] or ""
    return mime


def context_terms(text: str) -> set[str]:
    terms = set()
    for word in CONTEXT_WORDS.findall(text.casefold()):
        if word.isascii():
            terms.add(word)
        else:
            terms.update(word[index:index + 2] for index in range(len(word) - 1))
    return terms


def compact_recent_lines(
    lines: list[str], prompt: str, semantic_scores: dict[str, float] | None = None,
) -> list[str]:
    unique = list(dict.fromkeys(line[:160] for line in lines))
    terms = context_terms(prompt)
    lexical = sorted(range(5, len(unique)), key=lambda index: (
        -len(terms & context_terms(unique[index])), index,
    ))
    older = lexical
    if semantic_scores and lexical:
        semantic = sorted(lexical, key=lambda index: -semantic_scores.get(unique[index], -1.0))
        older = list(dict.fromkeys([semantic[0], lexical[0], *semantic]))
    selected = []
    remaining = WATCH_CONTEXT_CHAR_LIMIT
    for index in [*range(min(5, len(unique))), *older]:
        cost = len(unique[index]) + 1
        if cost <= remaining:
            selected.append(index)
            remaining -= cost
            if len(selected) == WATCH_CONTEXT_LIMIT:
                break
    return [unique[index] for index in sorted(selected)]

