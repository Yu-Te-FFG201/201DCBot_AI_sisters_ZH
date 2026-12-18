"""Discord command facade and lifecycle wiring for the chat coordinators."""
from __future__ import annotations
from bot.services.sticker_background import StickerBackground
from bot.services.food_image_discussions import FoodImageDiscussions
from bot.services.idle_twin_discussions import IdleTwinDiscussions
from bot.services.round_runtime import round_work, stage, round_history, timed_call, timed_send
from bot.runtime.workers import run_blocking, WorkerBusyError

import asyncio
from base64 import b64encode
import json
import logging
import os
import sqlite3
from collections.abc import Callable
from math import ceil
from random import random, uniform
from time import monotonic, time
from typing import Literal
from types import SimpleNamespace

import discord
import httpx
from discord import app_commands
from discord.ext import commands

from bot.services.source_visibility import can_use_sources
from bot.services.chat_familiarity import ChatFamiliarity
from bot.services.chat_relationships import ChatRelationships
from bot.services.adaptive_persona import AdaptivePersona, TRAITS
from bot.services.chat_mood import ChatMood
from bot.services.event_cues import extract_event_cues
from bot.services.event_memory import Event as ChatEvent
from bot.services.event_memory import EventChange, EventMemory, rank_events
from bot.services.personal_memory import PersonalMemory
from bot.services.semantic_history import SemanticHistory
from bot.utils.voice_connection import ensure_voice_channel


from bot.cogs.chat_stickers import StickerCommands
from bot.cogs.chat_memory import MemoryCommands
from bot.services.conversation_store import ConversationStore
from bot.services.gemini_client import GeminiClient
from bot.services.gemini_output import GeminiEmptyResponse, GeminiInvalidResponse
from bot.services.gemini_keys import KeyPoolUnavailable, KeySpec, load_key_specs
from bot.services.chat_watch import ChatWatchScheduler
from bot.services.local_reply_judge import LocalReplyJudge, is_other_person_call, is_classifier_instruction
from bot.services.chat_speech import ChatSpeech, ChatSpeechButton, ChatSpeechView
from bot.services.chat_silence import RejectConversationButton, message_speech_control, reject_conversation
from bot.services.chat_context import ChatContext
from bot.services.chat_learning import ChatLearning
from bot.services.chat_generation import ChatGeneration
from bot.services.chat_replies import ChatReplies
from bot.services.chat_proactive import ChatProactive
from bot.services.local_chat_understanding import LocalChatUnderstanding
from bot.services.participation_window import ParticipationWindow
from bot.services.bot_contacts import BotContacts, addressed_bot_text, BOT_CONTACT_LIMIT
from bot.services.recent_bot_context import bot_history_entry, format_bot_context
from bot.services.recent_self_context import OwnReplyChain, format_self_context
from bot.services.group_working_memory import working_entry, format_group_working_memory
from bot.services.shared_experiences import SharedExperiences
from bot.services.memory_attribution import validate_candidate
from bot.services.status_reply_store import StatusReplyStore
from bot.services.sticker_catalog import StickerCatalog, asset_refs, marker
from bot.services.sticker_learning import StickerLearning
from bot.services.person_identity import PersonIdentity, introduced_name
from bot.services.reply_reference import referenced_turn
from bot.services.delivered_history import delivered_history
from bot.services.persistent_recall import PersistentRecall
from bot.services.memory_consolidation import MemoryConsolidation
from bot.services.chat_identity import get_identity
from bot.services.music_requests import MusicRequests
# Re-export shared policies and types for existing integrations importing this Cog.
from bot.services.chat_config import (
    API_URL,
    AUTO_MEMORY_INSTRUCTION,
    AUTO_MEMORY_SCHEMA,
    AUTO_MEMORY_SENSITIVE,
    AUTO_MEMORY_UNCERTAIN,
    CHAT_BUBBLE_INSTRUCTION,
    CHAT_BUBBLE_SEPARATOR,
    CHAT_CALL_PREFIX,
    CHAT_NAME_MENTION,
    CHAT_IMAGE_HIGH,
    CHAT_IMAGE_MAX_BYTES,
    CHAT_IMAGE_MIME,
    CHAT_TAIL_DELAY_SECONDS,
    CONTEXT_INSTRUCTION,
    CONTEXT_WORDS,
    EPISODE_INSTRUCTION,
    EPISODE_OUTCOMES,
    EVENT_CAPTURE_INSTRUCTION,
    EVENT_CONTEXT_INSTRUCTION,
    EVENT_RESPONSE_SCHEMA,
    EVENT_STATUS,
    HISTORY_SECONDS,
    IMAGE_WATCH_COOLDOWN,
    IMAGE_WATCH_LIMIT,
    IMAGE_WATCH_REQUEST,
    IMAGE_WATCH_WINDOW,
    INVITED_COOLDOWN,
    INVITED_INSTRUCTION,
    INVITED_REQUEST,
    INVITED_REQUEST_LIMIT,
    MAX_HISTORY_MESSAGES,
    MEMORY_LENGTH,
    MEMORY_LIMIT,
    MODEL,
    PERSONA,
    PROACTIVE_CHANCE,
    PROACTIVE_COOLDOWN,
    PROACTIVE_EXAMPLES,
    PROACTIVE_IMAGE_CHANNELS, TOPIC_REVIEW_CHANNEL_ID,
    PROACTIVE_INSTRUCTION,
    PROACTIVE_REQUEST_LIMIT,
    PROACTIVE_SKIP,
    PROACTIVE_WINDOW,
    RECENT_AUTHOR_LIMIT,
    RECENT_CHANNEL_SCAN_LIMIT,
    SEMANTIC_MODEL_DIR,
    SHARED_CHAT_AUTHOR_ID,
    SPEAKER_HEADER,
    SPEECH_MUTE_SECONDS,
    STATE_FILE,
    VOICE_HISTORY_LIMIT,
    VOICE_IDLE_CHECK_SECONDS,
    VOICE_IDLE_EVENT_SECONDS,
    VOICE_IDLE_INSTRUCTION,
    VOICE_IDLE_MAX_SECONDS,
    VOICE_IDLE_MIN_SECONDS,
    VOICE_IDLE_TOPIC_SECONDS,
    VOICE_WATCH_CHANCE,
    VOICE_WATCH_COOLDOWN,
    VOICE_WATCH_INSTRUCTION,
    VOICE_WATCH_LIMIT,
    VOICE_WATCH_REQUEST,
    VOICE_WATCH_WINDOW,
    WATCHED_REQUEST,
    WATCH_BATCH_MAX_MESSAGES,
    WATCH_BATCH_MAX_WAIT,
    WATCH_BATCH_QUIET,
    WATCH_CONTEXT_CHAR_LIMIT,
    WATCH_CONTEXT_LIMIT,
    WATCH_PROFILES,
    WATCH_PROFILE_CLAUSES,
    WATCH_PROFILE_INTENT_INSTRUCTION,
    WATCH_PROFILE_INTENT_PROPERTIES,
    WATCH_PROFILE_PHRASES,
    WATCH_PROFILE_PREFIX,
    WATCH_PROFILE_SETTING,
    WATCH_SCAN_LIMIT,
)
from bot.services.chat_types import ChatHistory, VoiceInvite, ChatWatchBatch, IdleVoiceWatch, EventRequest
from bot.services.chat_text import (
    chat_attachment_mime,
    chat_bubbles,
    compact_recent_lines,
    context_terms,
    eligible_watch_profile_text,
    event_change_line,
    requested_watch_profile,
    speaker_name,
    user_turn,
    voice_watch_occupied,
)


LOGGER = logging.getLogger(__name__)


async def bot_maintainer(interaction: discord.Interaction) -> bool:
    return await interaction.client.is_owner(interaction.user)


class GeminiChat(commands.Cog):

    def __init__(
        self, bot: commands.Bot, api_key: str | list[KeySpec], state: sqlite3.Connection, tpm_limit: int = 0,
    ) -> None:
        self.bot = bot
        self.identity = get_identity(bot)
        self.music_requests = MusicRequests(self)
        self.message_cooldown = commands.CooldownMapping.from_cooldown(4, 12, commands.BucketType.user)
        self.pending: set[tuple[int, int]] = set()
        self.server_pending: set[tuple[int, int]] = set()
        self.proactive_sources: set[int] = set()
        self.local_gate_sources: set[int] = set()
        self.history_cleanup: asyncio.Task[None] | None = None
        self.semantic_history: SemanticHistory | None = None
        self.semantic_lock = asyncio.Lock()
        self.voice_invites: dict[int, VoiceInvite] = {}
        self.state = state
        IdleTwinDiscussions.initialize(state)
        FoodImageDiscussions.initialize(state)
        self.speech = ChatSpeech(self, clock=lambda: time())
        self.speech_tasks = self.speech.tasks
        self.speech_events = self.speech.events
        self.understanding = LocalChatUnderstanding(self)
        self.shared_stickers = getattr(bot, 'shared_stickers', None)
        if self.shared_stickers is not None:
            self.shared_stickers.preload_sources()
            self.shared_stickers.migrate(self.identity.key, state)
            self.assets = self.shared_stickers.catalog
        else:
            self.assets = StickerCatalog(state)
        self.asset_learning = StickerLearning(self)
        self.sticker_background = StickerBackground(self)
        self.sticker_commands = StickerCommands(self)
        self.shared_people = getattr(bot, 'shared_people', None)
        if self.shared_people is not None:
            self.shared_people.preload_sources()
            self.shared_people.migrate(self.identity.key, state)
            self.identities = self.shared_people.person
        else:
            self.identities = PersonIdentity(state)
        self.events = EventMemory(state)
        self.experiences = SharedExperiences(state)
        self.status_replies = StatusReplyStore(state)
        self.latest_human_by_channel: dict[int,int] = {}
        self.participation = ParticipationWindow(lambda:getattr(self.bot.user,'id',None))
        self.direct_context = {}
        self.direct_parents = {}
        self.persona = AdaptivePersona(state)
        self.mood = ChatMood(state, identity=self.identity.key, clock=lambda: time())
        self.familiarity = ChatFamiliarity(state)
        self.relationships = ChatRelationships(state)
        self.tpm_limit = tpm_limit
        self.history = ConversationStore(state, clock=lambda: time())
        self.bot_contacts = BotContacts(state, clock=lambda: time())
        self.local_judge_mode = os.getenv('LOCAL_REPLY_JUDGE_MODE', 'off').strip().lower()
        if self.local_judge_mode not in {'off', 'shadow', 'active'}:
            self.local_judge_mode = 'off'
        try:
            self.local_judge = LocalReplyJudge(
                state, enabled=self.local_judge_mode != 'off',
                endpoint=os.getenv('LOCAL_REPLY_JUDGE_URL', 'http://127.0.0.1:40204/v1/chat/completions'),
                identity=self.identity,
            )
        except ValueError:
            LOGGER.warning('Invalid local reply judge configuration; shadow mode disabled')
            self.local_judge_mode = 'off'
            self.local_judge = LocalReplyJudge(state, enabled=False)
        self.watch = ChatWatchScheduler(
            self, self.history, clock=lambda: time(), monotonic_clock=lambda: monotonic(),
            jitter=lambda *args: uniform(*args),
        )
        self.gemini = GeminiClient(api_key, self.history, self.persona, self.relationships,
                                   clock=lambda: time(), identity=self.identity, mood=self.mood)
        self.personal_memory = PersonalMemory(state, limit=MEMORY_LIMIT)
        self.consolidation = MemoryConsolidation(state,self.personal_memory)
        self.memory_commands = MemoryCommands(self)
        self.recall = PersistentRecall(self,clock=lambda:time())
        self.contexts = ChatContext(self, clock=lambda: time(), logger=LOGGER)
        self.learning = ChatLearning(self, clock=lambda: time(), logger=LOGGER)
        self.generation = ChatGeneration(self, jitter=lambda *args: uniform(*args), logger=LOGGER)
        self.replies = ChatReplies(self, logger=LOGGER)
        self.proactive = ChatProactive(
            self, clock=lambda: time(), monotonic_clock=lambda: monotonic(),
            jitter=lambda *args: uniform(*args), random_source=lambda: random(), logger=LOGGER,
        )

    @property
    def client(self):
        return self.gemini.client

    @client.setter
    def client(self, client):
        self.gemini.client = client

    @property
    def proactive_channels(self):
        return self.watch.proactive_channels

    @property
    def watch_profiles(self):
        return self.watch.watch_profiles

    @property
    def watch_batches(self):
        return self.watch.watch_batches

    @property
    def watch_tasks(self):
        return self.watch.watch_tasks

    @property
    def idle_voice_rooms(self):
        return self.watch.idle_voice_rooms

    @property
    def idle_voice_task(self):
        return self.watch.idle_voice_task

    async def cog_load(self) -> None:
        self.bot.add_dynamic_items(ChatSpeechButton, RejectConversationButton)
        for name, callback in (('靜音', self.context_mute), ('恢復放送', self.context_play),
                               ('不是和你講話!', self.context_reject)):
            self.bot.tree.add_command(app_commands.ContextMenu(name=name, callback=callback))
        self.purge_chat_history()
        self.history_cleanup = asyncio.create_task(self.cleanup_chat_history())
        if SEMANTIC_MODEL_DIR.is_dir():
            try:
                self.semantic_history = await run_blocking('semantic', SemanticHistory, SEMANTIC_MODEL_DIR)
                LOGGER.info("%s local semantic history search ready (BGE-small-zh ONNX, CPU)", self.identity.name)
            except Exception:
                LOGGER.exception("Unable to load local semantic history search; using keyword ranking")
        self.recall.start()
        LOGGER.info('%s persistent semantic memory index ready (SQLite + local BGE)', self.identity.name)
        LOGGER.info('%s local reply judge: %s; database=%s', self.identity.name, self.local_judge_mode, self.identity.state_file.name)
        self.watch.start()
        self.sticker_background.start()

    async def cog_unload(self) -> None:
        self.bot.remove_dynamic_items(ChatSpeechButton, RejectConversationButton)
        for name in ('靜音', '恢復放送', '不是和你講話!'):
            self.bot.tree.remove_command(name, type=discord.AppCommandType.message)
        if self.history_cleanup:
            self.history_cleanup.cancel()
            await asyncio.gather(self.history_cleanup, return_exceptions=True)
        await self.sticker_background.close()
        self.speech.cancel()
        await self.watch.close()
        await self.local_judge.close()
        await self.speech.close()
        await self.recall.close()
        await self.gemini.close()
        self.state.close()

    @app_commands.guild_only()
    async def context_mute(self, interaction: discord.Interaction, message: discord.Message):
        await message_speech_control(interaction, message, 'mute')

    @app_commands.guild_only()
    async def context_play(self, interaction: discord.Interaction, message: discord.Message):
        await message_speech_control(interaction, message, 'play')

    @app_commands.guild_only()
    async def context_reject(self, interaction: discord.Interaction, message: discord.Message):
        await reject_conversation(interaction, self.identity.key, interaction.channel_id, message=message)

    def speech_view(self, member: discord.User | discord.Member) -> ChatSpeechView | None:
        return self.speech.view(member)

    def speech_muted(self, channel_id: int) -> bool:
        return self.speech.muted(channel_id)

    def set_speech_muted(self, channel_id: int, muted: bool) -> None:
        self.speech.set_muted(channel_id, muted)

    def start_speech(self, view: ChatSpeechView | None, channel: discord.abc.Messageable, text: str) -> None:
        self.speech.start(view, channel, text)

    async def speak(self, view: ChatSpeechView, channel: discord.abc.Messageable, text: str) -> None:
        await self.speech.speak(view, channel, text)

    def enable_sibling_consultation(self, request, member, channel, *, image=None):
        consultations = getattr(self.bot, 'twin_consultations', None)
        request.sibling_consultation_enabled = bool(
            image is None and consultations is not None and consultations.permitted(self, member, channel)
        )

    async def finish_sibling_consultation(self, request, member, channel):
        consultations = getattr(self.bot, 'twin_consultations', None)
        if consultations is not None:
            await consultations.run(self, request, member, channel)

    async def generate(
        self, messages: ChatHistory, *, request_mode: int = 0, context: str = "", first_invited: bool = False,
        event_request: EventRequest | None = None, idle_voice: bool = False,
        image: dict | None = None, high_resolution: bool = False,
    ) -> str:
        return await self.generation.generate(messages, request_mode=request_mode, context=context, first_invited=first_invited, event_request=event_request, idle_voice=idle_voice, image=image, high_resolution=high_resolution)

    async def answer(
        self, turn: dict, history: ChatHistory, context: str = "", event_request: EventRequest | None = None,
        *, image: dict | None = None, high_resolution: bool = False,
    ) -> tuple[str, ChatHistory | None]:
        return await self.generation.answer(turn, history, context, event_request, image=image, high_resolution=high_resolution)

    async def chat_image_attachment(self, message: discord.Message) -> discord.Attachment | None:
        return await self.generation.chat_image_attachment(message)

    async def read_chat_image(self, attachment: discord.Attachment) -> dict:
        return await self.generation.read_chat_image(attachment)

    def watch_image_attachment(self, message: discord.Message) -> discord.Attachment | None:
        return self.generation.watch_image_attachment(message)

    async def send_chat_tail(
        self, first: discord.Message, tail: str, *, can_send: Callable[[], bool] | None = None,
    ) -> discord.Message | None:
        return await self.generation.send_chat_tail(first, tail, can_send=can_send)

    def purge_chat_history(self) -> None:
        self.history.purge_chat_history()
        self.familiarity.purge()
        self.relationships.purge()
        self.personal_memory.purge()
        self.consolidation.purge()
        self.experiences.purge()
        self.status_replies.purge()
        self.recall.reconcile()
        self.persona.purge()
        self.mood.purge()
        self.local_judge.purge()

    async def cleanup_chat_history(self) -> None:
        while True:
            await asyncio.sleep(5 * 60)
            self.purge_chat_history()

    def bind_history_guild(self, guild: discord.Guild) -> None:
        return self.history.bind_history_guild(guild)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        for guild in self.bot.guilds:
            self.bind_history_guild(guild)

    def visible_chat_history(self, encoded: str, source_channel_id: int, member: discord.Member, destination=None) -> ChatHistory | None:
        return self.history.visible_chat_history(encoded, source_channel_id, member, destination)

    def reset_chat_history(self, guild: discord.Guild, user_id: int) -> None:
        self.recall.clear(guild.id,user_id,conversation_only=True)
        self.status_replies.reset(guild.id,user_id)
        return self.history.reset_chat_history(guild, user_id)

    def current_chat_history(self, member: discord.Member, destination=None) -> ChatHistory:
        return self.history.current_chat_history(member, destination)

    def replied_chat_history(self, message_id: int, channel_id: int, member: discord.Member) -> ChatHistory | None:
        history = self.history.replied_chat_history(message_id, channel_id, member)
        if history is not None:
            return history
        status_history = self.status_replies.lookup(message_id,member.guild.id,channel_id,member.id)
        if status_history is None:
            return None
        return self.history.visible_chat_history(json.dumps(status_history),channel_id,member,
                                                 member.guild.get_channel_or_thread(channel_id))

    def remember_reply(
        self, message_id: int, channel_id: int, user_id: int, history: ChatHistory, *, guild_id: int, make_current: bool = True,
        indexable: bool = True,
    ) -> None:
        self.history.remember_reply(
            message_id,
            channel_id,
            user_id,
            history,
            guild_id=guild_id,
            make_current=make_current,
        )
        if make_current and indexable:
            self.recall.record_reply(message_id,channel_id,user_id,history,guild_id=guild_id)

    def amend_delivered_history(self,message_id,channel_id,user_id,history,*,guild_id,require_current=True):
        changed=self.history.amend_reply_history(message_id,channel_id,user_id,history,
                                                guild_id=guild_id,require_current=require_current)
        if changed and user_id>0:
            self.recall.record_reply(message_id,channel_id,user_id,history,guild_id=guild_id)
        return changed

    def request_source_channels(self,request):
        return self.learning.request_source_channels(request)

    def event_capture_enabled(self, guild_id: int, channel_id: int) -> bool:
        return self.learning.event_capture_enabled(guild_id, channel_id)

    def shared_event_visible(
        self, event: ChatEvent, guild: discord.Guild, *, destination=None, member=None,
    ) -> bool:
        return self.learning.shared_event_visible(event, guild, destination=destination, member=member)

    def shared_event_candidates(self, guild_id: int, channel_id: int, *, limit: int = 30) -> list[ChatEvent]:
        return self.learning.shared_event_candidates(guild_id, channel_id, limit=limit)

    def event_request_still_visible(self, request: EventRequest) -> bool:
        return self.learning.event_request_still_visible(request)

    def event_mutations_still_visible(self, request: EventRequest) -> bool:
        """Revalidate event sources at write time, independently of personal learning."""
        return self.learning.event_mutations_still_visible(request)

    def capture_local_event(
        self, guild_id: int, channel_id: int, source_id: int, text: str, *, direct: bool = False,
    ) -> int | None:
        return self.learning.capture_local_event(guild_id, channel_id, source_id, text, direct=direct)

    def finish_episode_change(
        self, guild_id: int, channel_id: int, change: EventChange, outcome: str,
    ) -> None:
        return self.learning.finish_episode_change(guild_id, channel_id, change, outcome)

    def episode_progress(
        self, guild_id: int, channel_id: int, source_id: int, *, finish: str | None = None,
    ) -> list[EventChange]:
        return self.learning.episode_progress(guild_id, channel_id, source_id, finish=finish)

    async def event_request(
        self, guild_id: int, channel_id: int, source_id: int, text: str, *, can_learn: bool,
    ) -> EventRequest:
        return await self.learning.event_request(guild_id, channel_id, source_id, text, can_learn=can_learn)

    def apply_event_request(self, request: EventRequest) -> None:
        return self.learning.apply_event_request(request)

    def prepare_auto_memory(self, request: EventRequest, user_id: int, *, member=None,destination=None) -> None:
        return self.learning.prepare_auto_memory(request, user_id, member=member, destination=destination)

    def visible_personal_entries(self,guild_id,user_id,*,member=None,destination=None):
        return self.learning.visible_personal_entries(guild_id, user_id, member=member, destination=destination)

    def long_memory_snapshot(self,guild_id,user_id,entries):
        return self.learning.long_memory_snapshot(guild_id, user_id, entries)

    def bind_long_memory(self,request,member,snapshot):
        return self.learning.bind_long_memory(request, member, snapshot)

    def long_memory_still_visible(self,request):
        return self.learning.long_memory_still_visible(request)

    def consolidation_candidates_still_visible(self,request):
        return self.learning.consolidation_candidates_still_visible(request)

    async def prepare_experiences(self, request: EventRequest, member, channel, sources: dict, *, source_kind='message') -> None:
        return await self.learning.prepare_experiences(request, member, channel, sources, source_kind=source_kind)

    def experience_sources_still_visible(self, request: EventRequest) -> bool:
        return self.learning.experience_sources_still_visible(request)

    def memory_revision(self, guild_id: int, user_id: int) -> int:
        return self.learning.memory_revision(guild_id, user_id)

    def apply_auto_memories(self, request: EventRequest) -> None:
        return self.learning.apply_auto_memories(request)

    def set_channel_watch(self, channel_id: int, enabled: bool) -> None:
        return self.watch.set_channel_watch(channel_id, enabled)

    def proactive_usage(self, now: float, request_mode: int = WATCHED_REQUEST) -> tuple[int, float | None]:
        return self.watch.proactive_usage(now, request_mode)

    def proactive_budget_available(self, mode: int, limit: int, cooldown: int) -> bool:
        return self.watch.proactive_budget_available(mode, limit, cooldown)

    def image_watch_budget_status(self, now: float | None = None) -> str:
        return self.watch.image_watch_budget_status(now)

    def watch_profile(self, channel_id: int) -> str:
        return self.watch.watch_profile(channel_id)

    async def apply_watch_profile(self, message: discord.Message, profile: str) -> None:
        channel = message.channel
        self.cancel_watch_batch((channel.id, message.author.id))
        label = WATCH_PROFILES[profile][0]
        if self.watch_profile(channel.id) == profile:
            result = f"本頻道目前已是「{label}」模式。"
        else:
            self.set_watch_profile(channel, profile)
            result = f"本頻道已切到「{label}」模式。"
        await timed_send(message.reply,result, allowed_mentions=discord.AllowedMentions.none())

    def set_watch_profile(self, channel: discord.abc.GuildChannel, profile: str) -> None:
        return self.watch.set_watch_profile(channel, profile)

    def watch_idle_range(self, channel_id: int) -> tuple[int, int]:
        return self.watch.watch_idle_range(channel_id)

    def reset_idle_voice_watch(self, channel: discord.VoiceChannel) -> None:
        return self.watch.reset_idle_voice_watch(channel)

    def idle_voice_status(self, channel: discord.VoiceChannel) -> str:
        return self.watch.idle_voice_status(channel)

    def idle_voice_watch_active(self, channel: discord.VoiceChannel, room: IdleVoiceWatch) -> bool:
        return self.watch.idle_voice_watch_active(channel, room)

    async def watch_idle_voice_rooms(self) -> None:
        return await self.watch.watch_idle_voice_rooms()

    async def check_idle_voice_rooms(self) -> None:
        return await self.watch.check_idle_voice_rooms()

    async def maybe_start_idle_voice_chat(self, channel: discord.VoiceChannel, room: IdleVoiceWatch) -> None:
        return await self.watch.maybe_start_idle_voice_chat(channel, room)

    async def inspect_idle_voice_topics(self, channel: discord.VoiceChannel, room: IdleVoiceWatch) -> str:
        return await self.proactive.inspect_idle_voice_topics(channel, room)

    def has_voice_invite(self, guild_id: int, channel_id: int) -> bool:
        invite = self.voice_invites.get(guild_id)
        return invite is not None and invite.channel_id == channel_id

    def saved_memories(self, guild_id: int, user_id: int) -> list[str]:
        return self.learning.saved_memories(guild_id, user_id)

    def remember(self, guild_id: int, user_id: int, fact: str) -> str:
        return self.learning.remember(guild_id, user_id, fact)

    def chat_context(self, guild_id: int, channel_id: int, user_id: int, *, include_memories: bool = True,
                     member=None,personal_snapshot=None) -> str:
        return self.contexts.chat_context(guild_id, channel_id, user_id, include_memories=include_memories, member=member, personal_snapshot=personal_snapshot)

    @app_commands.command(name="profile", description="私下查看你與此機器人在本伺服器的近期互動。")
    @app_commands.guild_only()
    async def chatprofile(self, interaction: discord.Interaction) -> None:
        profile = self.familiarity.profile(interaction.guild_id, interaction.user.id)
        score, relationship, _ = self.relationships.profile(interaction.guild_id, interaction.user.id)
        changes = self.relationships.history(interaction.guild_id, interaction.user.id)
        positive_used,negative_used = self.relationships.budget_usage(interaction.guild_id, interaction.user.id)
        credit,required = self.relationships.growth(interaction.guild_id, interaction.user.id)
        signals=self.relationships.signal_history(interaction.guild_id,interaction.user.id)
        outcomes={"raised":"小幅加分","accepted_progress":"累積升分進度","lowered":"小幅扣分","same_event":"5分鐘內同事件合併", "positive_budget":"正向影響預算用完", "negative_budget":"負向影響預算用完", "cooldown":"1分鐘冷卻略過","daily_limit":"每日上限略過","positive_limit":"正向上限略過，保留負向名額","stale":"舊訊息／版本略過","at_bound":"已達邊界"}
        signal_lines="\n".join(f"• {delta:+d}訊號 · {outcomes.get(outcome,outcome)} · <t:{int(at)}:R>" for delta,outcome,at in signals)
        journal = "\n".join(f"• {delta:+.3f} · {reason} · <t:{int(at)}:R>" for delta, reason, at in changes)
        await interaction.response.send_message(
            f"**與 {self.identity.name} 的熟悉度**　{profile.label}\n"
            f"最近 30 天有 {profile.exchanges} 次直接聊天回覆，分布在 {profile.active_days} 天。\n"
            f"**好感度**　{score:.3f} / 100 · {relationship}\n"
            "這是角色互動指標；有效事件至少間隔1分鐘；相似原話／同類負向事件5分鐘內合併。滾動24小時加分與扣分各最多4分。\n"
            + f"24小時累計：加分 {positive_used:.3f}/4、扣分 {negative_used:.3f}/4（各自計算）。\n"
            + (f"下一分進度：{credit:g}/{required} 份正向證據；越高分越難提升。\n" if required else "目前已達滿分。\n")
            + (f"最近分數變動：\n{journal}" if journal else "目前尚無好感度分數變動。")
            + (f"\n最近評分訊號：\n{signal_lines}" if signals else ""),
            ephemeral=True,
        )

    async def explicit_chat_context(
        self, guild_id: int, channel: discord.abc.Messageable, user_id: int, before: discord.abc.Snowflake,
        *, include_recent: bool = True, selection_prompt: str | None = None,
        include_personal_memories: bool = True, evidence: dict | None = None,
        member=None,personal_snapshot=None, visual_refs=None,
    ) -> str:
        return await self.contexts.explicit_chat_context(guild_id, channel, user_id, before, include_recent=include_recent, selection_prompt=selection_prompt, include_personal_memories=include_personal_memories, evidence=evidence, member=member, personal_snapshot=personal_snapshot, visual_refs=visual_refs)

    @staticmethod
    def context_evidence(message, *, is_bot=False):
        return dict(channel_id=message.channel.id, text=getattr(message,'clean_content',message.content)[:600],
                    raw_text=getattr(message,'clean_content',message.content)[:600],
                    author_id=message.author.id, is_bot=is_bot,
                    kind='assistant_reply' if is_bot else 'message', created_at=message.created_at.timestamp())

    @app_commands.command(name="memory", description="管理個人記憶、共享事件及角色人格。")
    @app_commands.guild_only()
    @app_commands.describe(
        action="選擇記憶操作", text="長期記憶內容，搭配 save。",
        page="查詢頁碼，搭配 recent、people、experiences 或 semantic。",
        event_id="事件編號，搭配 episode 或 forget。",
        confirm="移除共享事件或重設人格時，須選擇 True 確認。")
    @app_commands.choices(action=[
        app_commands.Choice(name="長期記憶｜查看", value="list"),
        app_commands.Choice(name="長期記憶｜儲存", value="save"),
        app_commands.Choice(name="長期記憶｜清除本人記憶", value="clear"),
        app_commands.Choice(name="短期對話｜查看", value="recent"),
        app_commands.Choice(name="共享事件｜查看", value="events"),
        app_commands.Choice(name="共享事件｜待確認", value="open"),
        app_commands.Choice(name="共享事件｜時間軸", value="timeline"),
        app_commands.Choice(name="共享事件｜單一事件", value="episode"),
        app_commands.Choice(name="共享事件｜移除（需權限及確認）", value="forget"),
        app_commands.Choice(name="人格｜查看", value="persona"),
        app_commands.Choice(name="人格｜歷史", value="history"),
        app_commands.Choice(name="人格｜重設（需權限及確認）", value="reset"),
        app_commands.Choice(name="人物｜查看人物及稱呼", value="people"),
        app_commands.Choice(name="共同經歷｜查看", value="experiences"),
        app_commands.Choice(name="語意記憶｜診斷（維運者）", value="semantic"),
    ])
    async def chatmemory(
        self, interaction: discord.Interaction, action: str,
        text: app_commands.Range[str, 1, 160] | None = None,
        page: app_commands.Range[int, 1, 8] = 1, event_id: int | None = None,
        confirm: bool = False,
    ) -> None:
        if action not in {"list", "save", "clear", "recent", "events", "open", "timeline", "episode",
                          "forget", "persona", "history", "reset", "people", "experiences", "semantic"}:
            await interaction.response.send_message("請從 action 選單選擇有效功能。", ephemeral=True)
            return
        if action == "semantic" and not await bot_maintainer(interaction):
            await interaction.response.send_message("此功能限 Bot 維運者。", ephemeral=True)
            return
        if action in {"forget", "reset"} and not confirm:
            await interaction.response.send_message("這個操作會移除資料，請選擇 confirm:True 確認。", ephemeral=True)
            return
        if action == "save" and not text:
            await interaction.response.send_message("請填寫 text，指定要儲存的記憶。", ephemeral=True)
            return
        operation = {"history": "persona_history", "reset": "persona_reset"}.get(action, action)
        await self.memory_commands.dispatch(interaction, operation, text=text, page=page, event_id=event_id)

    async def read_voice_history(self, channel: discord.VoiceChannel) -> str:
        return await self.contexts.read_voice_history(channel)

    def end_voice_invite(self, guild: discord.Guild) -> None:
        self.voice_invites.pop(guild.id, None)
        tts = self.bot.get_cog("TextToSpeech")
        if tts:
            tts.schedule_idle_disconnect(guild)

    @app_commands.command(name="chatvoice", description="邀請此機器人加入語音頻道並接內建聊天室的文字。")
    @app_commands.guild_only()
    @app_commands.describe(
        action="start 邀請並開始接話，stop 結束接話，status 查看邀請狀態。",
        mode="TTS 音色，用 start 選擇或切換，留空使用預設音色。",
    )
    async def chatvoice(
        self, interaction: discord.Interaction, action: Literal["start", "stop", "status"], mode: str | None = None,
    ) -> None:
        guild = interaction.guild
        member = interaction.user
        invite = self.voice_invites.get(guild.id)
        if action == "status":
            if invite and invite.ready:
                status = (
                    f"{self.identity.name} 正在 <#{invite.channel_id}> 接邀請者的文字。"
                    f"已讀取 {len(invite.recent_messages.splitlines())} 則過往文字訊息。"
                    f"目前音色：{invite.tts_label}。"
                )
            else:
                status = f"{self.identity.name} 正在加入語音頻道。" if invite else "目前沒有啟用受邀接話。"
            await interaction.response.send_message(status, ephemeral=True)
            return
        if action == "stop":
            if invite is None or invite.owner_id != member.id:
                await interaction.response.send_message("你目前沒有開啟的語音接話。", ephemeral=True)
                return
            self.end_voice_invite(guild)
            await interaction.response.send_message("已結束這次語音接話。", ephemeral=True)
            return
        if invite is not None and (mode is None or not invite.ready or invite.owner_id != member.id):
            await interaction.response.send_message("這個伺服器已有一個語音接話邀請。", ephemeral=True)
            return
        channel = member.voice.channel if isinstance(member, discord.Member) and member.voice else None
        if not isinstance(channel, discord.VoiceChannel):
            await interaction.response.send_message("請先加入一般語音頻道。", ephemeral=True)
            return
        if invite is not None and channel.id != invite.channel_id:
            await interaction.response.send_message("請回到目前受邀的語音頻道再切換音色。", ephemeral=True)
            return
        if guild.me is None or not channel.permissions_for(guild.me).send_messages:
            await interaction.response.send_message(f"{self.identity.name} 缺少這個語音頻道聊天室的「傳送訊息」權限。", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        tts = self.bot.get_cog("TextToSpeech")
        try:
            model, label = await self.resolve_chatvoice_mode(mode, tts)
        except RuntimeError as exc:
            await timed_send(interaction.followup.send,str(exc), ephemeral=True)
            return
        if not member.voice or member.voice.channel != channel:
            await timed_send(interaction.followup.send,"你已離開原本的語音頻道，請重新使用指令。", ephemeral=True)
            return
        if invite is not None:
            if self.voice_invites.get(guild.id) is not invite:
                await timed_send(interaction.followup.send,"這次邀請已結束。", ephemeral=True)
                return
            invite.tts_model = model
            invite.tts_label = label
            await timed_send(interaction.followup.send,f"後續朗讀已切換為 {label}。", ephemeral=True)
            return
        if guild.id in self.voice_invites:
            await timed_send(interaction.followup.send,"這個伺服器已有一個語音接話邀請。", ephemeral=True)
            return
        invite = VoiceInvite(channel.id, member.id, tts_model=model, tts_label=label)
        self.voice_invites[guild.id] = invite
        try:
            await ensure_voice_channel(self.bot, channel, allow_move=False)
        except (RuntimeError, discord.DiscordException, OSError, TimeoutError):
            if self.voice_invites.get(guild.id) is invite:
                self.end_voice_invite(guild)
            await timed_send(interaction.followup.send,f"{self.identity.name} 暫時無法加入。請確認它有語音連線權限，且目前可以加入此頻道。", ephemeral=True)
            return
        if self.voice_invites.get(guild.id) is not invite or not member.voice or member.voice.channel != channel:
            if self.voice_invites.get(guild.id) is invite:
                self.end_voice_invite(guild)
            elif tts:
                tts.schedule_idle_disconnect(guild)
            await timed_send(interaction.followup.send,"這次邀請已結束。", ephemeral=True)
            return
        invite.recent_messages = await self.read_voice_history(channel)
        if self.voice_invites.get(guild.id) is not invite:
            await timed_send(interaction.followup.send,"這次邀請已結束。", ephemeral=True)
            return
        invite.ready = True
        LOGGER.info("I-401 voice chat active in channel %s with %s history lines", channel.id, len(invite.recent_messages.splitlines()))
        if tts:
            tts.cancel_idle_disconnect(guild)
        await timed_send(interaction.followup.send,
            f"{self.identity.name} 已加入 {channel.mention}。在該語音頻道的聊天室打字，我會找機會接話並朗讀。"
            f"已讀取 {len(invite.recent_messages.splitlines())} 則過往文字訊息。"
            f"目前音色：{invite.tts_label}。"
            "可以用 `/chatvoice action:stop` 結束。",
            ephemeral=True,
        )

    async def resolve_chatvoice_mode(self, mode: str | None, tts) -> tuple[str | None, str]:
        normalized = mode.strip().casefold() if mode else "default"
        if normalized in {"default", "預設音色"}:
            return None, "預設音色"
        if normalized in {"google", "google-tts", "google 小姐"}:
            return "google-tts", "Google 小姐"
        if tts is None:
            raise RuntimeError("目前無法取得 TTS 音色，請稍後再試。")
        models = await tts.tts.list_hub_models()
        matches = [model for model in models if model["id"].casefold() == normalized]
        if not matches:
            matches = [model for model in models if model["name"].casefold() == normalized]
        if len(matches) != 1:
            raise RuntimeError("找不到這個音色，請從 mode 候選清單選擇。")
        selected = matches[0]
        if not selected.get("online"):
            raise RuntimeError("這個音色目前離線，請選其他音色。")
        label = discord.utils.escape_mentions(discord.utils.escape_markdown(selected["name"][:100]))
        return selected["id"], label

    @chatvoice.autocomplete("mode")
    async def chatvoice_mode_autocomplete(
        self, interaction: discord.Interaction, current: str,
    ) -> list[app_commands.Choice[str]]:
        query = current.strip().casefold()
        choices = [
            app_commands.Choice(name=name, value=value)
            for name, value in (("預設音色", "default"), ("Google 小姐", "google-tts"))
            if query in name.casefold() or query in value
        ]
        tts = self.bot.get_cog("TextToSpeech")
        if tts:
            choices.extend(await tts.t_model_autocomplete(interaction, current.strip()))
        return choices[:25]

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before, after) -> None:
        if not member.bot and before.channel != after.channel:
            for channel in (before.channel, after.channel):
                if not isinstance(channel, discord.VoiceChannel) or channel.id not in self.proactive_channels:
                    continue
                if not voice_watch_occupied(channel):
                    self.idle_voice_rooms.pop(channel.id, None)
                elif channel.id not in self.idle_voice_rooms:
                    self.reset_idle_voice_watch(channel)
        invite = self.voice_invites.get(member.guild.id)
        bot_user = self.bot.user
        if (
            invite and bot_user
            and member.id in (invite.owner_id, bot_user.id)
            and (after.channel is None or after.channel.id != invite.channel_id)
        ):
            if before.channel is not None and before.channel.id == invite.channel_id:
                self.end_voice_invite(member.guild)

    @app_commands.command(name="ai", description="查看或管理 AI 模型、用量、貼圖語意與主動接話。")
    @app_commands.guild_only()
    @app_commands.describe(
        action="選擇要查看或執行的 AI 功能。",
        asset_id="貼圖／表情 ID，僅貼圖操作使用。",
        kind="貼圖種類，僅貼圖操作使用。",
        text="人工修正或語意文字，僅貼圖操作使用。",
        page="貼圖列表頁碼。")
    @app_commands.choices(action=[
        app_commands.Choice(name="模型｜查看目前模型", value="model"),
        app_commands.Choice(name="模型｜自動選擇", value="model_auto"),
        app_commands.Choice(name="模型｜使用 OpenAI", value="model_openai"),
        app_commands.Choice(name="模型｜使用 Gemini", value="model_gemini"),
        app_commands.Choice(name="模型｜使用 DeepSeek", value="model_deepseek"),
        app_commands.Choice(name="用量｜查詢模型額度（維運者）", value="quota"),
        app_commands.Choice(name="貼圖｜查看語意庫", value="stickers"),
        app_commands.Choice(name="貼圖｜查看待辨識", value="stickers_pending"),
        app_commands.Choice(name="貼圖｜辨識", value="stickers_learn"),
        app_commands.Choice(name="貼圖｜修正描述", value="stickers_correct"),
        app_commands.Choice(name="貼圖｜設定群內語意", value="stickers_meaning"),
        app_commands.Choice(name="貼圖｜移除語意", value="stickers_forget"),
        app_commands.Choice(name="主動接話｜查看狀態", value="watch"),
        app_commands.Choice(name="主動接話｜開始", value="watch_start"),
        app_commands.Choice(name="主動接話｜停止", value="watch_stop"),
        app_commands.Choice(name="主動接話｜正式本機判斷", value="watch_judge_active"),
        app_commands.Choice(name="主動接話｜旁觀本機判斷", value="watch_judge_shadow"),
        app_commands.Choice(name="主動接話｜關閉本機判斷", value="watch_judge_off"),
    ])
    async def ai_command(
        self, interaction: discord.Interaction, action: str, asset_id: str | None = None,
        kind: Literal["emoji", "sticker"] = "emoji",
        text: app_commands.Range[str, 1, 160] | None = None,
        page: app_commands.Range[int, 1, 512] = 1,
    ) -> None:
        if action == "quota":
            if not await bot_maintainer(interaction):
                await interaction.response.send_message("此功能限 Bot 維運者。", ephemeral=True)
                return
            await self.geminiquota(interaction)
        elif action in {"model", "model_auto", "model_openai", "model_gemini", "model_deepseek"}:
            await self.chatmodel(interaction, action.removeprefix("model_") if action != "model" else "status")
        elif action in {"stickers", "stickers_pending", "stickers_learn", "stickers_correct",
                        "stickers_meaning", "stickers_forget"}:
            operation = action.removeprefix("stickers_") if action != "stickers" else "list"
            await self.chatstickers(interaction, operation, asset_id, kind, text, page)
        elif action in {"watch", "watch_start", "watch_stop"}:
            await self.chatwatch(interaction, action.removeprefix("watch_") if action != "watch" else "status")
        elif action in {"watch_judge_active", "watch_judge_shadow", "watch_judge_off"}:
            await self.chatwatch(interaction, "judge", action.removeprefix("watch_judge_"))
        else:
            await interaction.response.send_message("請從 action 選單選擇有效功能。", ephemeral=True)

    async def chatwatch(
        self, interaction: discord.Interaction, action: Literal["start", "stop", "status", "judge"],
        judge_mode: Literal["active", "shadow", "off"] | None = None,
    ) -> None:
        if action != "status" and not interaction.permissions.manage_channels:
            await interaction.response.send_message("修改主動接話需要「管理頻道」權限。", ephemeral=True)
            return
        if not isinstance(interaction.channel, (discord.TextChannel, discord.VoiceChannel)):
            await interaction.response.send_message("請在文字頻道或語音頻道的內建聊天室使用。", ephemeral=True)
            return
        if action == 'judge':
            if judge_mode is None:
                await interaction.response.send_message('請選 watch_judge_active、watch_judge_shadow 或 watch_judge_off。', ephemeral=True)
                return
            self.watch.set_judge_mode(interaction.channel.id, judge_mode)
            status = self.watch.observation_status(interaction.channel.id)
            if self.local_judge_mode == 'off' and judge_mode != 'off':
                status = '已保存設定；全域本機功能目前停用，需先在主機啟用並重啟。\n' + status
            await interaction.response.send_message(status, ephemeral=True)
            return
        if action == "status":
            enabled = interaction.channel.id in self.proactive_channels
            result = "已開啟" if enabled else "未開啟"
            label = WATCH_PROFILES[self.watch_profile(interaction.channel.id)][0]
            status = f"本頻道的 {self.identity.name} 主動接話{result}。\n目前模式：{label}。"
            if interaction.channel.id in PROACTIVE_IMAGE_CHANNELS:
                topic = PROACTIVE_IMAGE_CHANNELS[interaction.channel.id].split("頻道：", 1)[0]
                image_status = f"中解析度（{topic}）" if enabled else f"已停止（{topic}）"
                status += f"\n本頻道自動看圖：{image_status}；受下列冷卻與額度限制，可用 `/ai action:quota`（維運者） 查詢。"
                status += "\n" + self.image_watch_budget_status()
            if enabled and isinstance(interaction.channel, discord.VoiceChannel):
                if voice_watch_occupied(interaction.channel):
                    status += "\n" + self.idle_voice_status(interaction.channel)
                else:
                    status += "目前語音頻道沒有真人，會等有人加入後再接話。"
            status += '\n\n' + self.watch.observation_status(interaction.channel.id)
            await interaction.response.send_message(status, ephemeral=True)
            return
        enabled = action == "start"
        self.set_channel_watch(interaction.channel.id, enabled)
        if (
            enabled and isinstance(interaction.channel, discord.VoiceChannel)
            and voice_watch_occupied(interaction.channel) and interaction.channel.id not in self.idle_voice_rooms
        ):
            self.reset_idle_voice_watch(interaction.channel)
        result = "已開始在這個頻道偶爾接話。" if enabled else "已停止在這個頻道主動接話。"
        await interaction.response.send_message(f"{self.identity.name} {result}", ephemeral=True)

    async def chatstickers(self, interaction: discord.Interaction,
                           action: Literal["list", "pending", "learn", "correct", "meaning", "forget"] = "list",
                           asset_id: str | None = None, kind: Literal["emoji", "sticker"] = "emoji",
                           text: app_commands.Range[str,1,160] | None = None,
                           page: app_commands.Range[int,1,512] = 1) -> None:
        ident=int(asset_id) if asset_id and asset_id.isascii() and asset_id.isdigit() and len(asset_id)<=22 else None
        if asset_id is not None and ident is None:
            await interaction.response.send_message('asset_id 請填數字 ID。',ephemeral=True);return
        await self.sticker_commands.dispatch(interaction,action,asset_id=ident,kind=kind,text=text,page=page)

    async def chatmodel(self, interaction: discord.Interaction,
                        mode: Literal["status", "auto", "openai", "gemini", "deepseek"] = "status") -> None:
        if mode!='status':
            if not interaction.permissions.manage_channels:
                await interaction.response.send_message('切換需要「管理頻道」權限。',ephemeral=True)
                return
            configured = {'openai': self.gemini.openai.enabled,
                          'gemini': bool(self.gemini.keys.specs), 'deepseek': self.gemini.deepseek.enabled}
            if mode in configured and not configured[mode]:
                name = {'openai': 'OpenAI', 'gemini': 'Gemini', 'deepseek': 'DeepSeek'}[mode]
                await interaction.response.send_message(
                    f'{name} 尚未設定或已停用，沒有更改本頻道設定。', ephemeral=True)
                return
            self.gemini.routing.set(interaction.guild_id,interaction.channel_id,mode,interaction.user.id)
        current=self.gemini.routing.get(interaction.guild_id,interaction.channel_id)
        label = self.gemini.route_label(current)
        await interaction.response.send_message(f'{self.identity.name} 本頻道模型：{label}。\n'+self.gemini.openai.status(),
                                               ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def geminiquota(self, interaction: discord.Interaction) -> None:
        now = time()
        input_tokens, unknown_requests, total_tokens, request_count = self.history.quota_totals(now)
        proactive_count, _ = self.proactive_usage(now)
        invited_count, _ = self.proactive_usage(now, INVITED_REQUEST)
        voice_watch_count, _ = self.proactive_usage(now, VOICE_WATCH_REQUEST)
        lines = [
            f"**{self.identity.name} Gemini 用量** · `{MODEL}`",
            f"其他 Bot／Webhook 呼叫還可用 {max(0, BOT_CONTACT_LIMIT - self.bot_contacts.usage(getattr(interaction, 'guild_id', None)))} / {BOT_CONTACT_LIMIT} 次（本伺服器滾動 1 小時）",
            f"最近 60 秒已知輸入量：{input_tokens:,} token",
            f"最近 24 小時已知總用量：{total_tokens:,} token，已發送 {request_count} 次請求",
            f"其他文字頻道主動接話還可用 {max(0, PROACTIVE_REQUEST_LIMIT - proactive_count)} / {PROACTIVE_REQUEST_LIMIT} 次（滾動 1 小時，冷卻 1 分鐘）",
            self.image_watch_budget_status(now),
            f"受邀語音接話還可用 {max(0, INVITED_REQUEST_LIMIT - invited_count)} / {INVITED_REQUEST_LIMIT} 次（滾動 24 小時）",
            f"語音聊天室監看還可用 {max(0, VOICE_WATCH_LIMIT - voice_watch_count)} / {VOICE_WATCH_LIMIT} 次（滾動 1 小時）",
        ]
        if self.tpm_limit and not unknown_requests:
            remaining = max(0, self.tpm_limit - input_tokens)
            lines.append(f"依本機紀錄估算，剩餘每分鐘輸入額度約 {remaining:,} token。")
        elif self.tpm_limit:
            lines.append("最近 60 秒有請求尚無 token 用量，暫時無法估算剩餘額度。")
        lines.append(f"專案正式用量與上限請看 [Google AI Studio](https://aistudio.google.com/rate-limit)。這裡只統計 {self.identity.name} 發出的請求。")
        lines.append(self.gemini.outputs.summary())
        lines.append("**OpenAI**")
        lines.append(self.gemini.openai.status())
        lines.append("**DeepSeek**")
        lines.append(self.gemini.deepseek.status())
        lines.append(f"靜態貼圖建庫還可用 {self.asset_learning.remaining()}/2 次API嘗試（滾動24小時；最多4張／批）")
        route=self.gemini.routing.get(getattr(interaction,'guild_id',None),getattr(interaction,'channel_id',None))
        lines.append('本頻道路由：'+self.gemini.route_label(route))
        key_lines = self.gemini.keys.status_lines()
        key_lines.append("同群組共用專案額度。失敗自動換可用金鑰，每把每輪最多一次、Gemini 最多等候 60 秒，DeepSeek 備援另最多 25 秒；每次嘗試計入原額度。")
        await interaction.response.send_message("\n".join(lines), ephemeral=True,
                                               embed=discord.Embed(title="Gemini 金鑰狀態", description="\n".join(key_lines)))

    def cancel_watch_batch(self, session: tuple[int, int]) -> None:
        return self.watch.cancel_watch_batch(session)

    def queue_watch_message(self, message: discord.Message) -> None:
        return self.watch.queue_watch_message(message)

    async def flush_watch_batch(self, session: tuple[int, int], batch: ChatWatchBatch) -> None:
        return await self.watch.flush_watch_batch(session, batch)

    async def maybe_reply_proactively(self, message: discord.Message) -> None:
        return await self.watch.maybe_reply_proactively(message)

    async def observe_watch_batch(
        self, message: discord.Message, prompt: str, *, before: discord.Message, legacy_outcome: str,
    ) -> None:
        await self.evaluate_watch_batch(message, prompt, before=before, legacy_outcome=legacy_outcome, run_mode='shadow')

    async def replied_401_message(self, message):
        return await self.understanding.replied_401_message(message)

    def direct_reference_context(self, message):
        return self.understanding.direct_reference_context(message)

    def local_watch_permitted(self, message, *, direct=False) -> bool:
        return self.understanding.local_watch_permitted(message, direct=direct)

    async def evaluate_watch_batch(
        self, message, prompt: str, *, before, legacy_outcome: str, run_mode: str = 'active',
        context_only: bool = False, direct: bool = False, fresh: bool = False,
    ):
        return await self.understanding.evaluate_watch_batch(
            message, prompt, before=before, legacy_outcome=legacy_outcome, run_mode=run_mode,
            context_only=context_only, direct=direct, fresh=fresh,
        )

    async def understand_direct_chat(self, message, prompt: str, *, fresh=False) -> bool:
        return await self.understanding.understand_direct_chat(message, prompt, fresh=fresh)

    async def reply_proactively(
        self, message: discord.Message, prompt: str, *, before: discord.Message, invite: VoiceInvite | None = None,
        image_attachment: discord.Attachment | None = None, batch_asset_refs=None,
    ) -> None:
        return await self.proactive.reply_proactively(message, prompt, before=before, invite=invite, image_attachment=image_attachment, batch_asset_refs=batch_asset_refs)

    async def reply_to_bot(self, message: discord.Message) -> None:
        return await self.replies.reply_to_bot(message)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        return await self.replies.on_message(message)

    @app_commands.command(name="ask", description="跟此機器人聊天，在本伺服器內換頻道也能接著問。")
    @app_commands.guild_only()
    @app_commands.describe(message="要對此機器人說的話。", fresh="開啟新對話，清除自己的前文。")
    @app_commands.checks.cooldown(1, 8, key=lambda interaction: interaction.user.id)
    async def ask(
        self, interaction: discord.Interaction, message: app_commands.Range[str, 1, 1000],
        fresh: bool = False,
    ) -> None:
        return await self.replies.ask(interaction, message, fresh)

    @ask.error
    async def ask_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        if isinstance(error, app_commands.CommandOnCooldown):
            await interaction.response.send_message(f"等幾秒再跟 {self.identity.name} 說話。", ephemeral=True)
            return
        raise error


async def setup(bot: commands.Bot) -> None:
    raw_limit = os.getenv("GEMINI_INPUT_TOKENS_PER_MINUTE", "").strip()
    tpm_limit = int(raw_limit) if raw_limit.isascii() and raw_limit.isdecimal() else 0
    identity = get_identity(bot)
    identity.state_file.parent.mkdir(parents=True, exist_ok=True)
    state = sqlite3.connect(identity.state_file)
    await bot.add_cog(GeminiChat(bot, load_key_specs(), state, tpm_limit))
