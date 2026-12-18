from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from typing import Deque
from uuid import uuid4

import discord
from discord import app_commands
from discord.ext import commands
from yt_dlp.utils import DownloadError

from bot.application.music import MusicApplication
from bot.services.music_panels import MusicPanels
from bot.services.ytdlp_audio import AudioInfo, YtdlpAudioResolver
from bot.utils.audio_mixer import MixingAudioSource
from bot.utils.voice_connection import ensure_voice_channel


FFMPEG_BEFORE_OPTIONS = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
FFMPEG_OPTIONS = "-vn"
DEFAULT_VOLUME = 0.1
IDLE_DISCONNECT_SECONDS = 300


@dataclass
class QueuedTrack:
    info: AudioInfo
    requested_by: str
    id: str = field(default_factory=lambda: uuid4().hex)
    requester_id: int | None = None


@dataclass
class GuildMusicState:
    queue: Deque[QueuedTrack] = field(default_factory=deque)
    current: QueuedTrack | None = None
    repeat_current: bool = False
    skip_repeat_once: bool = False


def build_ffmpeg_before_options(headers: dict[str, str]) -> str:
    if not headers:
        return FFMPEG_BEFORE_OPTIONS

    header_lines = "".join(f"{key}: {value}\r\n" for key, value in headers.items())
    escaped_header_lines = header_lines.replace('"', r"\"")
    return f'{FFMPEG_BEFORE_OPTIONS} -headers "{escaped_header_lines}"'


async def ensure_voice(ctx: commands.Context) -> discord.VoiceClient:
    if not ctx.guild:
        raise commands.NoPrivateMessage("語音指令只能在伺服器內使用。")

    if not isinstance(ctx.author, discord.Member):
        raise RuntimeError("這個指令只能由伺服器成員使用。")

    if not ctx.author.voice or not ctx.author.voice.channel:
        raise RuntimeError("請先加入語音頻道。")

    return await ensure_voice_channel(ctx.bot, ctx.author.voice.channel, allow_move=False)


class MusicControls(discord.ui.View):
    def __init__(self, cog: Music) -> None:
        super().__init__(timeout=None)
        self.cog = cog

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild and interaction.message and self.cog.panels.is_latest(interaction.guild.id, interaction.message.id):
            return True
        await interaction.response.send_message('請使用最新的音樂控制面板。', ephemeral=True)
        return False

    @discord.ui.button(label="停止", style=discord.ButtonStyle.danger)
    async def stop_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog.stop_from_interaction(interaction)

    @discord.ui.button(label="播放/暫停", style=discord.ButtonStyle.primary)
    async def play_pause_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await self.cog.play_pause_from_interaction(interaction)

    @discord.ui.button(label="下一首", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog.next_from_interaction(interaction)

    @discord.ui.button(label="播放清單", style=discord.ButtonStyle.secondary)
    async def queue_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog.queue_from_interaction(interaction)


class Music(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.application = MusicApplication(self, default_volume=DEFAULT_VOLUME, track_factory=QueuedTrack)
        self.resolver = YtdlpAudioResolver(  # type: ignore[attr-defined]
            bot.settings.ytdlp_cookies_file,
            bot.settings.ytdlp_youtube_player_clients,
        )
        self.guild_volumes: dict[int, float] = {}
        self.states: dict[int, GuildMusicState] = {}
        self.idle_tasks: dict[int, asyncio.Task[None]] = {}
        self.play_locks: dict[int, asyncio.Lock] = {}
        self.start_retry_tasks: dict[int, asyncio.Task[None]] = {}
        self.panels = MusicPanels(self)

    async def cog_unload(self) -> None:
        await self.panels.close()
        tasks = set(self.idle_tasks.values()) | set(self.start_retry_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.idle_tasks.clear()
        self.start_retry_tasks.clear()

    def get_state(self, guild: discord.Guild) -> GuildMusicState:
        return self.states.setdefault(guild.id, GuildMusicState())

    def get_play_lock(self, guild: discord.Guild) -> asyncio.Lock:
        lock = self.play_locks.get(guild.id)
        if lock is None:
            lock = asyncio.Lock()
            self.play_locks[guild.id] = lock
        return lock

    def find_download_error(self, error: BaseException) -> DownloadError | None:
        visited: set[int] = set()
        stack: list[BaseException] = [error]
        while stack:
            current = stack.pop()
            if id(current) in visited:
                continue
            visited.add(id(current))

            if isinstance(current, DownloadError):
                return current

            for attr in ("original", "__cause__", "__context__"):
                nested = getattr(current, attr, None)
                if isinstance(nested, BaseException):
                    stack.append(nested)

        return None

    def get_volume(self, guild: discord.Guild | None) -> float:
        return self.application.get_volume(guild)

    def queue_count(self, guild: discord.Guild) -> int:
        return self.application.queue_count(guild)

    def format_queue(self, guild: discord.Guild) -> str:
        state = self.get_state(guild)
        if not state.current and not state.queue:
            return "目前播放清單是空的。"

        lines: list[str] = []
        if state.current:
            lines.append(f"正在播放：{state.current.info.title}")
            lines.append(f"點歌者：{state.current.requested_by}")
        else:
            lines.append("目前沒有正在播放的歌曲。")

        if state.queue:
            lines.append("")
            lines.append("等待播放：")
            for index, track in enumerate(state.queue, start=1):
                lines.append(f"{index}. {track.info.title} - {track.requested_by}")
        else:
            lines.append("")
            lines.append("等待播放：無")

        message = "\n".join(lines)
        if len(message) <= 1900:
            return message
        return message[:1890] + "\n..."

    def make_source(self, track: QueuedTrack, guild: discord.Guild) -> MixingAudioSource:
        ffmpeg_source = discord.FFmpegPCMAudio(
            track.info.stream_url,
            executable=self.bot.settings.ffmpeg_executable,  # type: ignore[attr-defined]
            before_options=build_ffmpeg_before_options(track.info.http_headers),
            options=FFMPEG_OPTIONS,
        )
        primary = discord.PCMVolumeTransformer(ffmpeg_source, volume=self.get_volume(guild))
        return MixingAudioSource(primary)

    def status_for_web(self, guild: discord.Guild) -> dict[str, object]:
        return self.application.snapshot(guild)

    def set_volume_for_guild(self, guild: discord.Guild, percent: int) -> None:
        return self.application.set_volume(guild, percent)

    async def enqueue_from_web(
        self,
        guild: discord.Guild,
        channel: discord.abc.Messageable,
        query: str,
        requested_by: str,
    ) -> dict[str, object]:
        return await self.application.enqueue(guild, channel, query, requested_by)

    @staticmethod
    def chat_voice_channel(member, channel):
        guild = getattr(member, 'guild', None)
        voice_channel = getattr(getattr(member, 'voice', None), 'channel', None)
        if guild is None or getattr(channel, 'guild', None) is not guild or voice_channel is None:
            raise RuntimeError('請先加入語音頻道，再告訴我想聽哪首歌。')
        permissions = voice_channel.permissions_for(guild.me)
        if not (permissions.view_channel and permissions.connect and permissions.speak):
            raise RuntimeError('我缺少該語音頻道的查看、連線或發話權限。')
        current = guild.voice_client
        if current and current.channel != voice_channel:
            raise RuntimeError('我正在另一個語音頻道，請先加入同一頻道再點歌。')
        return voice_channel

    async def enqueue_from_chat(self, member, channel, query, *, expected_voice_channel=None):
        guild = member.guild
        voice_channel = self.chat_voice_channel(member, channel)
        if expected_voice_channel is not None and voice_channel != expected_voice_channel:
            raise RuntimeError('你已離開原本的語音頻道，這次沒有加入歌曲。')
        info = await self.resolver.resolve(query)
        # Searching may take seconds. Do not join a channel the requester left.
        if getattr(getattr(member, 'voice', None), 'channel', None) != voice_channel:
            raise RuntimeError('你已離開原本的語音頻道，這次沒有加入歌曲。')
        voice_client = await ensure_voice_channel(self.bot, voice_channel, allow_move=False)
        if getattr(getattr(member, 'voice', None), 'channel', None) != voice_channel:
            raise RuntimeError('你已離開原本的語音頻道，這次沒有加入歌曲。')
        self.cancel_idle_disconnect(guild)
        self.application.append_track(guild, QueuedTrack(info=info, requested_by=member.display_name, requester_id=member.id))
        await self.application.start_if_idle(guild, channel, voice_client)
        return info

    async def control_from_web(
        self,
        guild: discord.Guild,
        channel: discord.abc.Messageable,
        action: str,
    ) -> dict[str, object]:
        return await self.application.control(guild, channel, action)

    async def edit_queue_from_web(
        self,
        guild: discord.Guild,
        channel: discord.abc.Messageable,
        item_id: str,
        action: str,
    ) -> dict[str, object]:
        return await self.application.edit_queue(guild, channel, item_id, action)
    def cancel_idle_disconnect(self, guild: discord.Guild | None) -> None:
        if guild is None:
            return

        task = self.idle_tasks.pop(guild.id, None)
        if task and not task.done():
            task.cancel()

    def cancel_start_retry(self, guild: discord.Guild | None) -> None:
        if guild is None:
            return

        task = self.start_retry_tasks.pop(guild.id, None)
        if task and not task.done():
            task.cancel()

    def schedule_idle_disconnect(
        self,
        guild: discord.Guild | None,
        channel: discord.abc.Messageable | None = None,
    ) -> None:
        if guild is None:
            return

        if not self.queue_count(guild):
            self.panels.finish(guild)

        self.cancel_idle_disconnect(guild)
        self.idle_tasks[guild.id] = self.bot.loop.create_task(
            self._disconnect_after_idle(guild.id, channel)
        )

    async def _disconnect_after_idle(
        self,
        guild_id: int,
        channel: discord.abc.Messageable | None,
    ) -> None:
        try:
            await asyncio.sleep(IDLE_DISCONNECT_SECONDS)
        except asyncio.CancelledError:
            return

        guild = self.bot.get_guild(guild_id)
        if not guild:
            return

        voice_client = guild.voice_client
        state = self.get_state(guild)
        if not voice_client:
            return

        is_idle = (
            not voice_client.is_playing()
            and not voice_client.is_paused()
            and not state.queue
            and state.current is None
        )
        if not is_idle:
            return

        tts_cog = self.bot.get_cog("TextToSpeech")
        if (
            tts_cog
            and hasattr(tts_cog, "has_auto_tts_in_voice_channel")
            and isinstance(voice_client.channel, discord.VoiceChannel)
            and tts_cog.has_auto_tts_in_voice_channel(guild.id, voice_client.channel.id)
        ):
            self.idle_tasks.pop(guild_id, None)
            self.idle_tasks[guild_id] = self.bot.loop.create_task(
                self._disconnect_after_idle(guild_id, channel)
            )
            return

        await voice_client.disconnect(force=False)
        self.idle_tasks.pop(guild_id, None)
        if channel:
            await channel.send("閒置超過 5 分鐘，已自動離開語音頻道。")

    def schedule_start_retry(self, guild: discord.Guild, channel: discord.abc.Messageable) -> None:
        task = self.start_retry_tasks.get(guild.id)
        if task and not task.done():
            return
        self.start_retry_tasks[guild.id] = self.bot.loop.create_task(
            self._start_when_voice_free(guild, channel)
        )

    async def _start_when_voice_free(self, guild: discord.Guild, channel: discord.abc.Messageable) -> None:
        try:
            while True:
                await asyncio.sleep(1)
                state = self.get_state(guild)
                voice_client = guild.voice_client
                if not voice_client or not state.queue or state.current is not None:
                    return
                if not voice_client.is_playing() and not voice_client.is_paused():
                    await self.play_next(guild, channel)
                    return
        finally:
            current_task = asyncio.current_task()
            if self.start_retry_tasks.get(guild.id) is current_task:
                self.start_retry_tasks.pop(guild.id, None)

    async def play_next(self, guild: discord.Guild, channel: discord.abc.Messageable) -> None:
        async with self.get_play_lock(guild):
            state = self.get_state(guild)
            voice_client = guild.voice_client
            if not voice_client:
                state.current = None
                state.skip_repeat_once = False
                return

            if voice_client.is_playing() or voice_client.is_paused():
                if state.current is None:
                    self.schedule_start_retry(guild, channel)
                return

            finished_track = state.current
            state.current = None
            if finished_track and state.repeat_current and not state.skip_repeat_once:
                state.queue.appendleft(finished_track)
            state.skip_repeat_once = False

            if not state.queue:
                self.schedule_idle_disconnect(guild, channel)
                if finished_track:
                    await channel.send("\u64ad\u653e\u6e05\u55ae\u5df2\u64ad\u653e\u5b8c\u7562\u3002")
                return

            track = state.queue.popleft()
            try:
                refreshed_info = await self.resolver.resolve(track.info.webpage_url)
                track = QueuedTrack(info=refreshed_info, requested_by=track.requested_by, id=track.id, requester_id=track.requester_id)
            except (DownloadError, RuntimeError) as exc:
                await channel.send(
                    f"\u7121\u6cd5\u5237\u65b0\u97f3\u8a0a\u9023\u7d50\uff0c\u5df2\u8df3\u904e\uff1a{track.info.title}\n"
                    f"{str(exc)[:1200]}"
                )
                self.bot.loop.create_task(self.play_next(guild, channel))
                return

            state.current = track
            self.cancel_idle_disconnect(guild)
            source = self.make_source(track, guild)

            def after_play(error: Exception | None) -> None:
                if error:
                    print(f"Audio playback error: {error}")
                self.bot.loop.call_soon_threadsafe(
                    lambda: self.bot.loop.create_task(self.play_next(guild, channel))
                )

            try:
                voice_client.play(source, after=after_play)
            except discord.ClientException as exc:
                state.current = None
                state.queue.appendleft(track)
                self.schedule_start_retry(guild, channel)
                if "Already playing audio" not in str(exc):
                    await channel.send(f"\u7121\u6cd5\u958b\u59cb\u64ad\u653e\uff1a{str(exc)[:1200]}")
                return

            repeat_label = "\n\u55ae\u66f2\u5faa\u74b0\uff1a\u958b\u555f" if state.repeat_current else ""
            await self.panels.show(guild, channel.send, MusicControls(self), content=(
                f"\u6b63\u5728\u64ad\u653e\uff1a{track.info.title}\n"
                f"{track.info.webpage_url}\n"
                f"\u76ee\u524d\u64ad\u653e\u6e05\u55ae\u5171\u6709 {self.queue_count(guild)} \u9996\u3002"
                f"{repeat_label}"),
            )
    @commands.hybrid_command(name="join", description="讓機器人加入你目前所在的語音頻道。")
    async def join(self, ctx: commands.Context) -> None:
        try:
            voice_client = await ensure_voice(ctx)
        except (RuntimeError, commands.NoPrivateMessage) as exc:
            await ctx.reply(str(exc))
            return
        self.schedule_idle_disconnect(ctx.guild, ctx.channel)
        await ctx.reply(f"已加入 `{voice_client.channel}`。")

    @commands.hybrid_command(name="play", aliases=["p"], description="將 YouTube/Bilibili 音訊或搜尋關鍵字加入播放清單。")
    @app_commands.describe(query="YouTube/Bilibili 網址，或要搜尋的歌曲關鍵字。")
    async def play(self, ctx: commands.Context, *, query: str) -> None:
        status_message = await ctx.reply("正在載入音訊...")
        try:
            voice_client = await ensure_voice(ctx)
        except (RuntimeError, commands.NoPrivateMessage) as exc:
            await status_message.edit(content=str(exc))
            return
        self.cancel_idle_disconnect(ctx.guild)
        info = await self.resolver.resolve(query)
        track = QueuedTrack(info=info, requested_by=ctx.author.display_name, requester_id=ctx.author.id)

        if not ctx.guild:
            return

        self.application.append_track(ctx.guild, track)
        await self.panels.show(ctx.guild, status_message.edit, MusicControls(self),
            content=(
                f"已加入播放清單：{info.title}\n"
                f"目前播放清單共有 {self.queue_count(ctx.guild)} 首。"
            ),
        )

        await self.application.start_if_idle(ctx.guild, ctx.channel, voice_client)

    def can_control(self, guild, member, *, destructive=False):
        client = guild.voice_client if guild else None
        channel = getattr(client, "channel", None)
        if channel is None or getattr(getattr(member, "voice", None), "channel", None) != channel:
            return False
        if not destructive:
            return True
        state = self.get_state(guild)
        track = state.current or (state.queue[0] if state.queue else None)
        return bool(channel.permissions_for(member).manage_channels
                    or any(role.name.casefold() == "dj" for role in getattr(member, "roles", ()))
                    or (track and track.requester_id == member.id)
                    or (track is None and not self.has_other_voice_work(guild, channel.id)))

    def has_other_voice_work(self, guild, channel_id):
        tts = self.bot.get_cog("TextToSpeech")
        return bool(tts and tts.has_auto_tts_in_voice_channel(guild.id, channel_id))

    async def check_context_control(self, ctx, *, destructive=False):
        if self.can_control(ctx.guild, ctx.author, destructive=destructive):
            return True
        await ctx.reply("請加入機器人所在的語音頻道；停止或離開需目前點歌者、DJ 或管理頻道權限。")
        return False

    async def check_interaction_control(self, interaction, *, destructive=False):
        if self.can_control(interaction.guild, interaction.user, destructive=destructive):
            return True
        await interaction.response.send_message("請加入機器人所在的語音頻道；停止需目前點歌者、DJ 或管理頻道權限。", ephemeral=True)
        return False

    @commands.hybrid_command(name="volume", aliases=["vol"], description="查看或設定播放音量，範圍 0 到 100。")
    @app_commands.describe(percent="要設定的音量百分比，範圍 0 到 100；留空則顯示目前音量。")
    async def volume(self, ctx: commands.Context, percent: int | None = None) -> None:
        if percent is None:
            current = round(self.get_volume(ctx.guild) * 100)
            await ctx.reply(f"目前音量：{current}%")
            return

        if not await self.check_context_control(ctx):
            return
        if percent < 0 or percent > 100:
            await ctx.reply("音量必須介於 0 到 100。")
            return

        if ctx.guild:
            self.set_volume_for_guild(ctx.guild, percent)

        await ctx.reply(f"音量已設定為 {percent}%。")

    @commands.hybrid_command(name="stop", description="停止目前音訊並清空播放清單。")
    async def stop(self, ctx: commands.Context) -> None:
        if not await self.check_context_control(ctx, destructive=True):
            return
        if not ctx.guild:
            return

        if self.application.stop(ctx.guild, ctx.channel):
            await ctx.reply("已停止播放並清空播放清單。")
            return
        await ctx.reply("目前沒有正在播放的音訊。")

    @commands.hybrid_command(name="skip", aliases=["next"], description="跳到播放清單中的下一首。")
    async def skip(self, ctx: commands.Context) -> None:
        if not await self.check_context_control(ctx, destructive=False):
            return
        if ctx.guild and self.application.skip_playing(ctx.guild):
            await ctx.reply("已跳到下一首。")
            return
        await ctx.reply("目前沒有正在播放的音訊。")

    @commands.hybrid_command(name="leave", aliases=["disconnect"], description="讓機器人離開語音頻道。")
    async def leave(self, ctx: commands.Context) -> None:
        if not await self.check_context_control(ctx, destructive=True):
            return
        if ctx.guild:
            state = self.get_state(ctx.guild)
            state.queue.clear()
            state.current = None
            self.cancel_start_retry(ctx.guild)
            self.panels.finish(ctx.guild)

        voice_client = ctx.guild.voice_client if ctx.guild else None
        if voice_client:
            self.cancel_idle_disconnect(ctx.guild)
            await voice_client.disconnect(force=False)
            await ctx.reply("已離開語音頻道。")
            return
        await ctx.reply("我目前不在語音頻道內。")

    async def stop_from_interaction(self, interaction: discord.Interaction) -> None:
        if not await self.check_interaction_control(interaction, destructive=True):
            return
        if not interaction.guild:
            await interaction.response.send_message("這個功能只能在伺服器內使用。", ephemeral=True)
            return

        self.application.stop(interaction.guild, interaction.channel)
        await interaction.response.send_message("已停止播放並清空播放清單。", ephemeral=True)

    async def play_pause_from_interaction(self, interaction: discord.Interaction) -> None:
        if not await self.check_interaction_control(interaction, destructive=False):
            return
        await interaction.response.defer()
        if not interaction.guild:
            return

        voice_client = interaction.guild.voice_client
        if not voice_client:
            return

        if voice_client.is_paused():
            self.cancel_idle_disconnect(interaction.guild)
            voice_client.resume()
        elif voice_client.is_playing():
            voice_client.pause()
        else:
            state = self.get_state(interaction.guild)
            if state.queue and interaction.channel:
                self.cancel_idle_disconnect(interaction.guild)
                await self.play_next(interaction.guild, interaction.channel)

    async def next_from_interaction(self, interaction: discord.Interaction) -> None:
        if not await self.check_interaction_control(interaction, destructive=False):
            return
        if not interaction.guild:
            await interaction.response.send_message("這個功能只能在伺服器內使用。", ephemeral=True)
            return

        if self.application.skip_playing(interaction.guild):
            await interaction.response.send_message("已跳到下一首。", ephemeral=True)
            return
        await interaction.response.send_message("目前沒有正在播放的音訊。", ephemeral=True)

    async def queue_from_interaction(self, interaction: discord.Interaction) -> None:
        if not interaction.guild:
            await interaction.response.send_message("這個功能只能在伺服器內使用。", ephemeral=True)
            return
        await interaction.response.send_message(self.format_queue(interaction.guild), ephemeral=True)

    @play.error
    async def play_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingRequiredArgument):
            await ctx.reply(f"用法：`{ctx.prefix}play <YouTube/Bilibili 網址或搜尋文字>`")
            return
        download_error = self.find_download_error(error)
        if download_error:
            message = str(download_error)
            if "HTTP Error 412" in message and "BiliBili" in message:
                await ctx.reply(
                    "Bilibili 以 HTTP 412 擋下這次請求。"
                    "請重新從瀏覽器匯出 `cookies.txt` 後再試一次。"
                )
                return
            if "Requested format is not available" in message and "youtube" in message.lower():
                await ctx.reply(
                    "YouTube 這次沒有回傳可播放的音訊格式。"
                    "請在伺服器安裝 Deno，並用 `python3 -m pip install -U \"yt-dlp[default]\"` "
                    "更新 yt-dlp 的 EJS 解題套件。"
                )
                return
            if "找不到可播放的音訊格式" in message:
                await ctx.reply(message[:1500])
                return
            await ctx.reply(f"yt-dlp 錯誤：{message[:1500]}")
            return
        raise error

    @volume.error
    async def volume_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.BadArgument):
            await ctx.reply(f"用法：`{ctx.prefix}volume <0-100>`")
            return
        raise error


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Music(bot))
