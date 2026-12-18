"""Shared request and watch state types; no dependency on the Discord Cog."""
from __future__ import annotations
import asyncio
from dataclasses import dataclass, field
import discord
from bot.services.event_memory import Event as ChatEvent, EventChange

ChatHistory = list[dict]


@dataclass
class VoiceInvite:
    channel_id: int
    owner_id: int
    has_replied: bool = False
    recent_messages: str = ""
    ready: bool = False
    tts_model: str | None = None
    tts_label: str = "預設音色"


@dataclass
class ChatWatchBatch:
    first: discord.Message
    messages: list[discord.Message]
    deadline: float
    updated: float
    task: asyncio.Task[None] | None = None


@dataclass
class IdleVoiceWatch:
    next_attempt: float
    quiet_since: float
    last_context: tuple[int, int] | None = None
    last_context_result: str | None = None
    last_result: str | None = None
    last_checked_at: float | None = None
    checking: bool = False


@dataclass
class EventRequest:
    guild_id: int
    channel_id: int
    source_id: int
    source_text: str
    candidates: list[ChatEvent]
    can_learn: bool
    mutations: list[dict] | None = None
    progress: list[EventChange] | None = None
    episode_event_id: int | None = None
    classify_watch_profile: bool = False
    requested_profile: str | None = None
    food_image_dialogue: bool = False
    food_image_observation: str | None = None
    memory_user_id: int | None = None
    memory_snapshot: tuple[str, ...] = ()
    memory_updates: list[dict] | None = None
    memory_revision: int = 0
    memory_context: tuple[dict, ...] = ()
    persona_revision: int = 0
    persona_update: dict | None = None
    relationship_revision: int = 0
    relationship_update: dict | None = None
    tone_update: list[dict] | None = None
    persona_user_id: int | None = None
    persona_learning: bool = False
    experience_revision: int = 0
    experience_candidates: list = field(default_factory=list)
    experience_sources: dict = field(default_factory=dict)
    experience_update: dict | None = None
    experience_bot_user_id: int | None = None
    experience_enabled: bool = False
    experience_member: object | None = None
    recall_enabled: bool = False
    recall_epoch: int = 0
    recall_documents: list = field(default_factory=list)
    recall_member: object | None = None
    long_memory_bound: bool = False
    long_memory_revision: int = 0
    long_memory_facts: tuple = ()
    long_memory_channels: tuple = ()
    long_memory_member: object | None = None
    long_memory_user_id: int | None = None
    consolidation_candidates: list = field(default_factory=list)
    consolidation_update: dict | None = None
    consolidation_epoch: int = 0
    identity_snapshot: list = field(default_factory=list)
    identity_channels: list = field(default_factory=list)
    visual_refs: list = field(default_factory=list)
    visual_snapshot: tuple = ()
    visual_channels: tuple = ()
    sibling_consultation_enabled: bool = False
    sibling_consultation: dict | None = None
    mood_source_text: str | None = None
    mood_update: dict | None = None
    speech_style: str = 'normal'
    mood_stickers: list[dict] = field(default_factory=list)
    mood_sticker_id: str | None = None

