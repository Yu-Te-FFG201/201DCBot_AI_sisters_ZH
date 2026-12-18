"""Watch preferences, independent quota pools, batch timers and idle scheduling.

The coordinator supplies Discord reply/context callbacks. This service owns watch
state and tasks, and never creates a second Gemini request for a batch.
"""
from __future__ import annotations
import asyncio
from bot.services.sticker_catalog import asset_refs
import logging
from math import ceil
from time import time, monotonic
from random import uniform
from typing import Protocol
import discord
import httpx
from bot.services.chat_types import ChatWatchBatch, IdleVoiceWatch, VoiceInvite
from bot.services.conversation_store import ConversationStore
from bot.services.chat_text import voice_watch_occupied
from bot.services.chat_silence import responses_allowed, silence_token
from bot.services.chat_config import (
    IMAGE_WATCH_COOLDOWN,
    IMAGE_WATCH_LIMIT,
    IMAGE_WATCH_REQUEST,
    IMAGE_WATCH_WINDOW,
    PROACTIVE_IMAGE_CHANNELS, TOPIC_REVIEW_CHANNEL_ID,
    PROACTIVE_WINDOW,
    INVITED_REQUEST, INVITED_WINDOW,
    VOICE_IDLE_CHECK_SECONDS,
    VOICE_WATCH_COOLDOWN,
    VOICE_WATCH_LIMIT,
    VOICE_WATCH_REQUEST,
    VOICE_WATCH_WINDOW,
    WATCHED_REQUEST,
    WATCH_BATCH_MAX_MESSAGES,
    WATCH_BATCH_MAX_WAIT,
    WATCH_BATCH_QUIET,
    WATCH_PROFILES,
)

LOGGER = logging.getLogger(__name__)


class WatchCallbacks(Protocol):
    bot: discord.Client
    voice_invites: dict[int, VoiceInvite]

    def watch_image_attachment(self, message: discord.Message) -> discord.Attachment | None: ...

    async def inspect_idle_voice_topics(self, channel: discord.VoiceChannel, room: IdleVoiceWatch) -> str: ...

    async def reply_proactively(
        self, message: discord.Message, prompt: str, *, before: discord.Message,
        invite: VoiceInvite | None = None, image_attachment: discord.Attachment | None = None,
    ) -> None: ...


class ChatWatchScheduler:
    def __init__(
        self, chat: WatchCallbacks, store: ConversationStore, *,
        clock=time, monotonic_clock=monotonic, jitter=uniform,
    ):
        self.chat = chat
        self.store = store
        self.bot = chat.bot
        self.state = store.connection
        self.clock = clock
        self.monotonic = monotonic_clock
        self.uniform = jitter
        self.watch_batches: dict[tuple[int, int], ChatWatchBatch] = {}
        self.watch_tasks: set[asyncio.Task[None]] = set()
        self.idle_voice_rooms: dict[int, IdleVoiceWatch] = {}
        self.idle_voice_task: asyncio.Task[None] | None = None
        # Shadow inference has no queue and never delays the original reply path.
        self.observation_task: asyncio.Task[None] | None = None
        self.observation_channel: int | None = None
        self.observation_started: float | None = None
        self.observation_skips: dict[int, int] = {}
        self.observation_notes: dict[int, str] = {}
        self.active_judging = False
        self.active_judgment_channel: int | None = None
        self.judge_epochs: dict[int, int] = {}
        self.state.execute('CREATE TABLE IF NOT EXISTS watch_judge_modes '
                           '(channel_id INTEGER PRIMARY KEY, mode TEXT NOT NULL)')
        self.state.commit()
        self.judge_modes = dict(self.state.execute('SELECT channel_id,mode FROM watch_judge_modes'))
        with self.state:
            seeded = self.state.execute(
                "INSERT OR IGNORE INTO chat_feature_seeds(name) VALUES ('proactive_image_channels_v1')",
            ).rowcount
            if seeded:
                self.state.executemany("INSERT OR IGNORE INTO watched_channels(id) VALUES (?)",
                                       ((channel_id,) for channel_id in PROACTIVE_IMAGE_CHANNELS))
        # Enable the requested topic channel once; a later /ai action:watch_stop persists.
        with self.state:
            seeded = self.state.execute(
                "INSERT OR IGNORE INTO chat_feature_seeds(name) VALUES ('topic_review_channel_v1')",
            ).rowcount
            if seeded:
                self.state.execute("INSERT OR IGNORE INTO watched_channels(id) VALUES (?)",
                                   (TOPIC_REVIEW_CHANNEL_ID,))
        self.proactive_channels = {row[0] for row in self.state.execute("SELECT id FROM watched_channels")}
        self.watch_profiles = {
            channel: profile for channel, profile in self.state.execute("SELECT channel_id, profile FROM watch_profiles")
            if profile in WATCH_PROFILES
        }

    def start(self):
        if self.idle_voice_task is None or self.idle_voice_task.done():
            self.idle_voice_task = asyncio.create_task(self.watch_idle_voice_rooms())

    async def close(self):
        tasks = set(self.watch_tasks)
        if self.idle_voice_task is not None:
            tasks.add(self.idle_voice_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.watch_batches.clear()
        self.watch_tasks.clear()
        self.idle_voice_rooms.clear()
        self.idle_voice_task = None
        self.observation_task = None
        self.observation_channel = None

    def set_channel_watch(self, channel_id: int, enabled: bool) -> None:
        self.judge_epochs[channel_id] = self.judge_epochs.get(channel_id, 0) + 1
        with self.state:
            if enabled:
                self.state.execute('INSERT OR IGNORE INTO watched_channels VALUES (?)', (channel_id,))
            else:
                self.state.execute('DELETE FROM watched_channels WHERE id = ?', (channel_id,))
        if enabled:
            self.proactive_channels.add(channel_id)
        else:
            self.proactive_channels.discard(channel_id)
            if self.observation_channel == channel_id and self.observation_task is not None:
                self.observation_task.cancel()
            self.idle_voice_rooms.pop(channel_id, None)
            for session in list(self.watch_batches):
                if session[0] == channel_id:
                    self.cancel_watch_batch(session)

    def judge_mode(self, channel_id: int) -> str:
        default = getattr(self.chat, 'local_judge_mode', 'shadow')
        # The environment's off setting is a global emergency stop.
        if default == 'off':
            return 'off'
        mode = self.judge_modes.get(channel_id, default)
        return mode if mode in {'off', 'shadow', 'active'} else 'off'

    def set_judge_mode(self, channel_id: int, mode: str) -> None:
        if mode not in {'off', 'shadow', 'active'}:
            raise ValueError('Unknown local judge mode')
        with self.state:
            self.state.execute('INSERT INTO watch_judge_modes VALUES (?,?) '
                               'ON CONFLICT(channel_id) DO UPDATE SET mode=excluded.mode', (channel_id, mode))
        self.judge_modes[channel_id] = mode
        self.judge_epochs[channel_id] = self.judge_epochs.get(channel_id, 0) + 1
        if self.observation_channel == channel_id and self.observation_task is not None:
            self.observation_task.cancel()

    def begin_active_judgment(self, channel_id: int, *, priority: bool = False) -> bool:
        now = self.monotonic()
        if (
            self.active_judging
            or (self.observation_task is not None and not self.observation_task.done())
            or (not priority and self.observation_started is not None and now - self.observation_started < 10)
        ):
            return False
        self.observation_started = now
        self.active_judging = True
        self.active_judgment_channel = channel_id
        return True

    def observe_batch(self, message, prompt: str, *, before, legacy_outcome: str) -> None:
        """Compare a local judgment with admission by the unchanged legacy rules."""
        judge = getattr(self.chat, 'local_judge', None)
        if judge is None or not judge.enabled or self.judge_mode(message.channel.id) != 'shadow':
            return
        now = self.monotonic()
        if (
            self.active_judging or (self.observation_task is not None and not self.observation_task.done())
            or (self.observation_started is not None and now - self.observation_started < 10)
        ):
            channel_id = message.channel.id
            self.observation_skips[channel_id] = self.observation_skips.get(channel_id, 0) + 1
            return
        self.observation_started = now
        self.observation_channel = message.channel.id
        task = asyncio.create_task(self.chat.observe_watch_batch(
            message, prompt, before=before, legacy_outcome=legacy_outcome,
        ))
        self.observation_task = task
        self.watch_tasks.add(task)
        task.add_done_callback(self.watch_tasks.discard)
        task.add_done_callback(self._observation_finished)

    def _observation_finished(self, task: asyncio.Task) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            LOGGER.warning('Local reply shadow observer failed: %s', type(error).__name__)

    def observation_status(self, channel_id: int) -> str:
        judge = getattr(self.chat, 'local_judge', None)
        if judge is None:
            return '本機接話判斷未啟用。'
        mode = self.judge_mode(channel_id)
        label = {'active': '本機正式判斷', 'shadow': '旁觀（原規則控制）', 'off': '原規則（本機停用）'}[mode]
        status = f'本頻道接話判斷：{label}。\n' + judge.status(channel_id)
        participation=getattr(self.chat,'participation',None)
        if participation is not None:
            window=participation.snapshot(channel_id)
            status += ('\n參與視窗：已開啟，401上次發話後 '+str(window.human_count)+'/8 則真人訊息；Bot通知不占名額。'
                       if window.active else '\n參與視窗：目前未開啟或已超過8則真人訊息。')
        if mode == 'active':
            status += '\n模型未確認可接話、逾時、忙碌或讀前文失敗時保持安靜。'
        status += '\n可用 `/ai action:watch_judge_shadow` 或 `/ai action:watch_judge_off` 回退。'
        if judge.enabled:
            if channel_id in self.observation_notes:
                status += '\n' + self.observation_notes[channel_id]
            if (
                self.observation_channel == channel_id and self.observation_task is not None
                and not self.observation_task.done()
            ):
                status += '\n本頻道正在進行旁觀判斷。'
            if self.active_judging and self.active_judgment_channel == channel_id:
                status += '\n本頻道有本機理解工作進行中。'
            status += '\n群聊本機判斷至少間隔 10 秒；明確呼叫優先、略過此間隔，忙碌時回退回答。'
            skipped = self.observation_skips.get(channel_id, 0)
            if skipped:
                status += f'本次啟動因忙碌或取樣間隔略過 {skipped} 批。'
        return status

    def proactive_usage(self, now: float, request_mode: int=WATCHED_REQUEST) -> tuple[int, float | None]:
        window = {INVITED_REQUEST: INVITED_WINDOW, VOICE_WATCH_REQUEST: VOICE_WATCH_WINDOW, IMAGE_WATCH_REQUEST: IMAGE_WATCH_WINDOW}.get(request_mode, PROACTIVE_WINDOW)
        return self.store.request_usage(now, request_mode, window)

    def proactive_budget_available(self, mode: int, limit: int, cooldown: int) -> bool:
        now = self.clock()
        count, last = self.proactive_usage(now, mode)
        return count < limit and (last is None or now - last >= cooldown)

    def image_watch_budget_status(self, now: float | None=None) -> str:
        now = self.clock() if now is None else now
        count, last = self.proactive_usage(now, IMAGE_WATCH_REQUEST)
        cooldown = ceil(max(0, last + IMAGE_WATCH_COOLDOWN - now)) if last is not None else 0
        status = f'美食／照片／梗與主題共用還可用 {max(0, IMAGE_WATCH_LIMIT - count)} / {IMAGE_WATCH_LIMIT} 次（滾動 1 小時）；冷卻 1 分鐘。'
        status += f'\n冷卻尚需 {cooldown} 秒。' if cooldown else '\n冷卻已結束。'
        if count >= IMAGE_WATCH_LIMIT:
            unlock_at = self.store.request_cutoff(now, IMAGE_WATCH_REQUEST, IMAGE_WATCH_WINDOW, IMAGE_WATCH_LIMIT) + IMAGE_WATCH_WINDOW
            status += f'\n下一次額度恢復尚需 {ceil(max(0, unlock_at - now))} 秒。'
        return status

    def watch_profile(self, channel_id: int) -> str:
        return self.watch_profiles.get(channel_id, 'natural')

    def set_watch_profile(self, channel: discord.abc.GuildChannel, profile: str) -> None:
        self.judge_epochs[channel.id] = self.judge_epochs.get(channel.id, 0) + 1
        with self.state:
            self.state.execute(
                'INSERT INTO watch_profiles VALUES (?, ?) '
                'ON CONFLICT(channel_id) DO UPDATE SET profile = excluded.profile', (channel.id, profile),
            )
        self.watch_profiles[channel.id] = profile
        if channel.id in self.idle_voice_rooms:
            self.reset_idle_voice_watch(channel)

    def watch_idle_range(self, channel_id: int) -> tuple[int, int]:
        _, _, _, minimum, maximum = WATCH_PROFILES[self.watch_profile(channel_id)]
        return (minimum, maximum)

    def reset_idle_voice_watch(self, channel: discord.VoiceChannel) -> None:
        previous = self.idle_voice_rooms.get(channel.id)
        now = self.monotonic()
        self.idle_voice_rooms[channel.id] = IdleVoiceWatch(
            next_attempt=now + self.uniform(*self.watch_idle_range(channel.id)),
            quiet_since=now,
            last_context=previous.last_context if previous else None,
            last_context_result=previous.last_context_result if previous else None,
            last_result=previous.last_result if previous else None,
            last_checked_at=previous.last_checked_at if previous else None,
        )

    def idle_voice_status(self, channel: discord.VoiceChannel) -> str:
        room = self.idle_voice_rooms.get(channel.id)
        if room is None:
            return '監看計時尚未初始化，背景檢查時會開始計時。'
        now = self.monotonic()
        quiet = max(0, int(now - room.quiet_since))
        lines = [f'聊天室已安靜 {quiet // 60} 分 {quiet % 60} 秒（依本次監看計時）。']
        if room.checking:
            lines.append('正在查看近期話題或請 Gemini 判斷是否搭話。')
        else:
            wall_now = self.clock()
            count, last_used = self.proactive_usage(wall_now, VOICE_WATCH_REQUEST)
            budget_wait = max(0.0, last_used + VOICE_WATCH_COOLDOWN - wall_now) if last_used is not None else 0.0
            reason = '共用冷卻中' if budget_wait else ''
            if count >= VOICE_WATCH_LIMIT:
                cutoff = self.store.request_cutoff(wall_now, VOICE_WATCH_REQUEST, VOICE_WATCH_WINDOW, VOICE_WATCH_LIMIT)
                if cutoff is not None:
                    budget_wait = max(budget_wait, cutoff + VOICE_WATCH_WINDOW - wall_now)
                    reason = '共用每小時額度已滿'
            remaining = max(0, room.next_attempt - now, budget_wait)
            if remaining > 0:
                seconds = ceil(remaining)
                lines.append(f'距離下次可檢查約 {seconds // 60} 分 {seconds % 60} 秒。')
            else:
                lines.append('已到可檢查時間，等待背景檢查。')
            if reason:
                lines.append(f'語音聊天室監看{reason}。')
        if room.last_result is not None and room.last_checked_at is not None:
            age = max(0, int(now - room.last_checked_at))
            lines.append(f'上次檢查（{age // 60} 分 {age % 60} 秒前）：{room.last_result}')
        else:
            lines.append('本次監看還沒有完成過檢查。')
        return '\n'.join(lines)

    def idle_voice_watch_active(self, channel: discord.VoiceChannel, room: IdleVoiceWatch) -> bool:
        return (responses_allowed(self.chat, channel.guild.id, channel.id)
                and channel.id in self.proactive_channels and self.idle_voice_rooms.get(channel.id) is room
                and voice_watch_occupied(channel))

    async def watch_idle_voice_rooms(self) -> None:
        await self.bot.wait_until_ready()
        while True:
            if self.bot.is_ready():
                await self.check_idle_voice_rooms()
            await asyncio.sleep(VOICE_IDLE_CHECK_SECONDS)

    async def check_idle_voice_rooms(self) -> None:
        due = []
        now = self.monotonic()
        for channel_id in tuple(self.proactive_channels):
            channel = self.bot.get_channel(channel_id)
            if not isinstance(channel, discord.VoiceChannel) or not voice_watch_occupied(channel):
                self.idle_voice_rooms.pop(channel_id, None)
                continue
            if not responses_allowed(self.chat, channel.guild.id, channel.id):
                continue
            room = self.idle_voice_rooms.get(channel_id)
            if room is None:
                self.reset_idle_voice_watch(channel)
            elif room.next_attempt <= now:
                due.append((channel, room))
        for channel, room in sorted(due, key=lambda pair: pair[1].next_attempt):
            if not self.proactive_budget_available(VOICE_WATCH_REQUEST, VOICE_WATCH_LIMIT, VOICE_WATCH_COOLDOWN):
                break
            await self.maybe_start_idle_voice_chat(channel, room)

    async def maybe_start_idle_voice_chat(self, channel: discord.VoiceChannel, room: IdleVoiceWatch) -> None:
        if not self.idle_voice_watch_active(channel, room):
            return
        room.next_attempt = self.monotonic() + self.uniform(*self.watch_idle_range(channel.id))
        room.checking = True
        try:
            result = await self.chat.inspect_idle_voice_topics(channel, room)
        except (discord.HTTPException, httpx.HTTPError, ValueError) as exc:
            LOGGER.warning('Idle voice chat failed in %s: %s', channel.id, type(exc).__name__)
            result = '檢查或發送失敗，稍後再試。'
        finally:
            room.checking = False
        if self.idle_voice_watch_active(channel, room):
            room.last_result = result
            room.last_checked_at = self.monotonic()

    def cancel_watch_batch(self, session: tuple[int, int]) -> None:
        batch = self.watch_batches.pop(session, None)
        if batch and batch.task:
            batch.task.cancel()

    def queue_watch_message(self, message: discord.Message) -> None:
        guild_id = getattr(getattr(message, 'guild', None), 'id', None)
        if not responses_allowed(self.chat, guild_id, message.channel.id):
            return
        session = (message.channel.id, message.author.id)
        now = self.monotonic()
        batch = self.watch_batches.get(session)
        if batch is not None:
            batch.messages.append(message)
            if len(batch.messages) > WATCH_BATCH_MAX_MESSAGES:
                batch.messages.pop(0)
            batch.updated = now
            return
        batch = ChatWatchBatch(message, [message], now + WATCH_BATCH_MAX_WAIT, now)
        batch.silence_token = silence_token(self.chat, guild_id, message.channel.id)
        self.watch_batches[session] = batch
        task = asyncio.create_task(self.flush_watch_batch(session, batch))
        batch.task = task
        self.watch_tasks.add(task)
        task.add_done_callback(self.watch_tasks.discard)

    async def flush_watch_batch(self, session: tuple[int, int], batch: ChatWatchBatch) -> None:
        guild_id = getattr(getattr(batch.first, 'guild', None), 'id', None)
        response_token = getattr(batch, 'silence_token', silence_token(self.chat, guild_id, session[0]))
        try:
            if not responses_allowed(self.chat, guild_id, session[0], response_token):
                return
            while True:
                delay = min(batch.updated + WATCH_BATCH_QUIET, batch.deadline) - self.monotonic()
                if delay <= 0:
                    break
                await asyncio.sleep(delay)
            self.watch_batches.pop(session, None)
            if (session[0] not in self.proactive_channels
                    or not responses_allowed(self.chat, guild_id, session[0], response_token)):
                return
            message = batch.messages[-1]
            prompt = '\n'.join((entry.content.strip() for entry in batch.messages)).strip()[-1000:]
            attachment = next((image for entry in reversed(batch.messages) if (image := self.chat.watch_image_attachment(entry)) is not None), None)
            refs=[ref for entry in batch.messages for ref in asset_refs(entry)]
            options={'batch_asset_refs':refs[:32]} if refs else {}
            await self.chat.reply_proactively(message, prompt, before=batch.first, image_attachment=attachment, **options)
        except discord.HTTPException as exc:
            LOGGER.warning('I-401 unable to send a chatwatch reply in channel %s: HTTP %s', session[0], exc.status)
        finally:
            if self.watch_batches.get(session) is batch:
                self.watch_batches.pop(session)

    async def maybe_reply_proactively(self, message: discord.Message) -> None:
        if getattr(message.author, "bot", False) or getattr(message, "webhook_id", None):
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        channel_id = message.channel.id
        invite = self.chat.voice_invites.get(message.guild.id)
        if invite and (not invite.ready or invite.channel_id != channel_id or invite.owner_id != message.author.id):
            invite = None
        if invite is None and not responses_allowed(self.chat, message.guild.id, channel_id):
            return
        if invite is None and channel_id not in self.proactive_channels:
            return
        prompt = message.content.strip()
        attachment = self.chat.watch_image_attachment(message)
        if (
            len(prompt) > 1000 or (not prompt and attachment is None and not asset_refs(message))
            or prompt.startswith(('/', '!', 'https://', 'http://'))
            or message.mentions or message.role_mentions or message.mention_everyone
        ):
            return
        if invite is None:
            self.queue_watch_message(message)
            return
        self.cancel_watch_batch((channel_id, message.author.id))
        await self.chat.reply_proactively(message, prompt, before=message, invite=invite, image_attachment=attachment)
