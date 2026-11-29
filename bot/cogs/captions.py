from __future__ import annotations

import asyncio
import contextlib
import logging
import time

import discord
from discord import app_commands
from discord.ext import commands, voice_recv

from bot.services.speech_captions import CaptionGroup, CaptionPipeline, CaptionSession, CaptionSink
from bot.utils.voice_connection import ensure_voice_channel
from bot.utils.receiving_voice_client import CaptionVoiceClient

LOG = logging.getLogger(__name__)


class SpeechCaptions(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.pipeline = CaptionPipeline(bot.settings)
        self.sinks: dict[int, CaptionSink] = {}
        self.locks: dict[int, asyncio.Lock] = {}
        self.watch_task: asyncio.Task | None = None
        self.starting_receivers: set[int] = set()

    async def ensure_receiver(self, guild, client, *, restart=False):
        sink = self.sinks.get(guild.id)
        if sink is not None and client.is_listening() and not restart:
            return sink
        self.starting_receivers.add(guild.id)
        try:
            self.sinks.pop(guild.id, None)
            client.stop_listening()
            sink = CaptionSink(asyncio.get_running_loop(), self.pipeline.enqueue)
            for session in self.active_sessions(guild.id):
                sink.add(session.target_id, session.id)
            self.sinks[guild.id] = sink

            async def receiver_failed():
                if self.sinks.get(guild.id) is sink:
                    await self.stop_guild(guild.id, "語音接收發生錯誤，請重新啟用。")

            def after(error):
                if error:
                    LOG.error("Caption receiver failed in guild %s: %s", guild.id, error)
                    self.bot.loop.call_soon_threadsafe(lambda: asyncio.create_task(receiver_failed()))

            try:
                await client.listen_ready(sink, after=after)
            except Exception:
                self.sinks.pop(guild.id, None)
                sink.cleanup()
                await self.stop_guild(guild.id, "語音接收器啟動失敗，請重新啟用。")
                raise
            LOG.info("Caption receiver started in guild %s (restart=%s)", guild.id, restart)
            return sink
        finally:
            self.starting_receivers.discard(guild.id)

    async def cog_load(self) -> None:
        await self.pipeline.start()
        self.watch_task = asyncio.create_task(self._watch(), name="caption-receive-watch")

    async def cog_unload(self) -> None:
        await self.shutdown()

    def active_sessions(self, guild_id: int):
        return [s for s in self.pipeline.sessions.values() if s.active and s.guild_id == guild_id]

    def has_active_in_voice_channel(self, guild_id: int, channel_id: int) -> bool:
        return any(s.channel_id == channel_id for s in self.active_sessions(guild_id))

    def url(self, session: CaptionSession | CaptionGroup) -> str:
        return f"{self.bot.settings.web_public_url.rstrip('/')}/captions/{session.id}"

    async def begin(self, guild, target, owner_id: int, language: str) -> CaptionSession:
        if language not in {"zh", "en", "ja", "auto"}:
            raise RuntimeError("辨識語言只能選擇中文、英文、日文或自動偵測。")
        if target.bot or not target.voice or not target.voice.channel:
            raise RuntimeError("指定使用者必須正在語音頻道，且不能是機器人。")
        channel = target.voice.channel
        if not isinstance(channel, discord.VoiceChannel):
            raise RuntimeError("目前只支援一般語音頻道。")
        await self.pipeline.check_health()
        async with self.locks.setdefault(guild.id, asyncio.Lock()):
            existing = next((s for s in self.active_sessions(guild.id) if s.target_id == target.id), None)
            if existing:
                if owner_id not in {existing.owner_id, existing.target_id}:
                    return existing
            if not existing and len(self.active_sessions(guild.id)) >= 4:
                raise RuntimeError("同一伺服器最多同時為 4 位使用者提供字幕。")
            if not existing and sum(s.active for s in self.pipeline.sessions.values()) >= 16:
                raise RuntimeError("目前字幕工作已滿，請先結束其他工作。")
            client = await ensure_voice_channel(self.bot, channel)
            if not isinstance(client, CaptionVoiceClient):
                raise RuntimeError("目前語音連線不支援收音，請重新啟動語音機器人。")
            if target.voice is None or target.voice.channel != channel:
                raise RuntimeError("指定使用者已離開語音頻道，請重新選擇。")
            self.pipeline.prune()
            sink = await self.ensure_receiver(guild, client, restart=bool(existing))
            if target.voice is None or target.voice.channel != channel:
                if not self.active_sessions(guild.id):
                    self.sinks.pop(guild.id, None)
                    client.stop_listening()
                raise RuntimeError("指定使用者已離開語音頻道，請重新選擇。")
            if existing:
                existing.language = language
                LOG.info("Caption session resumed in guild %s for user %s", guild.id, target.id)
                return existing
            session = CaptionSession(guild.id, channel.id, channel.name, target.id,
                                     target.display_name, owner_id, language)
            sink.add(target.id, session.id)
            self.pipeline.sessions[session.id] = session
            LOG.info("Caption session started in guild %s for user %s", guild.id, target.id)
            tts = self.bot.get_cog("TextToSpeech")
            if tts:
                tts.cancel_idle_disconnect(guild)
            return session

    async def begin_group(self, guild, targets, owner_id: int, language: str) -> CaptionGroup:
        if language not in {"zh", "en", "ja", "auto"}:
            raise RuntimeError("辨識語言只能選擇中文、英文、日文或自動偵測。")
        if not 1 <= len(targets) <= 4 or len({m.id for m in targets}) != len(targets):
            raise RuntimeError("請指定 1 至 4 位不重複的使用者。")
        if any(m.bot or not m.voice or not m.voice.channel for m in targets):
            raise RuntimeError("所有指定使用者都必須正在語音頻道，且不能是機器人。")
        channel = targets[0].voice.channel
        if not isinstance(channel, discord.VoiceChannel) or any(m.guild.id != guild.id or m.voice.channel != channel for m in targets):
            raise RuntimeError("所有指定使用者必須在同一個一般語音頻道。")
        await self.pipeline.check_health()
        async with self.locks.setdefault(guild.id, asyncio.Lock()):
            target_ids = {m.id for m in targets}
            existing = next((g for g in self.pipeline.groups.values()
                             if g.guild_id == guild.id and g.owner_id == owner_id and not g.stopped_at
                             and all(self.pipeline.sessions[sid].active for sid in g.session_ids)
                             and {self.pipeline.sessions[sid].target_id for sid in g.session_ids} == target_ids), None)
            if not existing:
                if any(s.target_id in target_ids for s in self.active_sessions(guild.id)):
                    raise RuntimeError("有人已有字幕工作，請先用 /transstop 或 /transgroupstop 結束原工作，再建立群組。")
                if len(self.active_sessions(guild.id)) + len(targets) > 4:
                    raise RuntimeError("同一伺服器最多同時辨識 4 人，請先結束其他字幕工作。")
                if sum(s.active for s in self.pipeline.sessions.values()) + len(targets) > 16:
                    raise RuntimeError("目前字幕工作已滿，請先結束其他工作。")
            client = await ensure_voice_channel(self.bot, channel)
            if not isinstance(client, CaptionVoiceClient):
                raise RuntimeError("目前語音連線不支援收音，請重新啟動語音機器人。")
            if any(not m.voice or m.voice.channel != channel for m in targets):
                raise RuntimeError("有人已離開語音頻道，請重新選擇。")
            sink = await self.ensure_receiver(guild, client, restart=bool(existing))
            if any(not m.voice or m.voice.channel != channel for m in targets):
                if not self.active_sessions(guild.id):
                    self.sinks.pop(guild.id, None)
                    client.stop_listening()
                raise RuntimeError("有人已離開語音頻道，請重新選擇。")
            if existing:
                for sid in existing.session_ids:
                    self.pipeline.sessions[sid].language = language
                return existing
            # Other guilds may create jobs while this guild awaits voice setup.
            if sum(s.active for s in self.pipeline.sessions.values()) + len(targets) > 16:
                if not self.active_sessions(guild.id):
                    self.sinks.pop(guild.id, None)
                    client.stop_listening()
                raise RuntimeError("目前字幕工作已滿，請先結束其他工作。")
            self.pipeline.prune()
            sessions = [CaptionSession(guild.id, channel.id, channel.name, m.id,
                                       m.display_name, owner_id, language) for m in targets]
            group = CaptionGroup(guild.id, channel.id, channel.name, owner_id, [s.id for s in sessions])
            for session in sessions:
                self.pipeline.sessions[session.id] = session
                sink.add(session.target_id, session.id)
            self.pipeline.groups[group.id] = group
            tts = self.bot.get_cog("TextToSpeech")
            if tts:
                tts.cancel_idle_disconnect(guild)
            LOG.info("Caption group started in guild %s for %s users", guild.id, len(sessions))
            return group

    async def stop_groups_for(self, guild_id: int, owner_id: int, *, can_manage=False):
        groups = [g for g in self.pipeline.groups.values() if g.guild_id == guild_id
                  and not g.stopped_at and (g.owner_id == owner_id or can_manage)]
        for group in groups:
            for sid in group.session_ids:
                await self.stop_session(self.pipeline.sessions[sid], "群組字幕已手動結束。")
        return len(groups)

    async def stop_session(self, session: CaptionSession, reason="已手動結束語音字幕。") -> None:
        if not session.active:
            return
        session.active = False
        session.reason = reason
        session.stopped_at = time.monotonic()
        session.pending = 0
        for group in self.pipeline.groups.values():
            if session.id in group.session_ids and not any(self.pipeline.sessions[sid].active for sid in group.session_ids):
                group.stopped_at = session.stopped_at
        LOG.info("Caption session stopped in guild %s for user %s: %s", session.guild_id, session.target_id, reason)
        sink = self.sinks.get(session.guild_id)
        if sink:
            sink.remove(session.target_id)
        if not self.active_sessions(session.guild_id):
            self.sinks.pop(session.guild_id, None)
            guild = self.bot.get_guild(session.guild_id)
            client = guild.voice_client if guild else None
            if isinstance(client, voice_recv.VoiceRecvClient):
                client.stop_listening()
                if isinstance(client, CaptionVoiceClient) and client.is_connected():
                    await client.ensure_speech_monitor()
            tts = self.bot.get_cog("TextToSpeech")
            if tts and guild:
                tts.schedule_idle_disconnect(guild)

    async def stop_guild(self, guild_id: int, reason: str) -> None:
        for session in self.active_sessions(guild_id):
            await self.stop_session(session, reason)

    async def _watch(self) -> None:
        try:
            while True:
                for guild_id, sink in list(self.sinks.items()):
                    if guild_id in self.starting_receivers:
                        continue
                    guild = self.bot.get_guild(guild_id)
                    client = guild.voice_client if guild else None
                    if not client or not client.is_connected():
                        await self.stop_guild(guild_id, "機器人已離開或中斷語音連線。")
                        continue
                    if not isinstance(client, voice_recv.VoiceRecvClient) or not client.is_listening():
                        await self.stop_guild(guild_id, "語音接收已停止，請重新啟用。")
                        continue
                    counts = sink.flush()
                    for session in self.active_sessions(guild_id):
                        session.received_frames = counts.get(session.id, 0)
                        member = guild.get_member(session.target_id)
                        if client.channel.id != session.channel_id or not member or not member.voice or member.voice.channel != client.channel:
                            await self.stop_session(session, "使用者或機器人已離開指定語音頻道。")
                self.pipeline.prune()
                await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            return

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        for session in list(self.pipeline.sessions.values()):
            if not session.active or session.guild_id != member.guild.id:
                continue
            if member.id in {session.target_id, self.bot.user.id} and (not after.channel or after.channel.id != session.channel_id):
                await self.stop_session(session, "使用者或機器人已離開指定語音頻道。")

    @app_commands.command(name="transnow", description="為指定使用者開啟語音字幕，並提供即時字幕與翻譯網頁。")
    @app_commands.guild_only()
    @app_commands.describe(user="要辨識語音的使用者。", language="說話使用的語言，預設自動偵測。")
    @app_commands.choices(language=[
        app_commands.Choice(name="自動偵測", value="auto"),
        app_commands.Choice(name="中文", value="zh"),
        app_commands.Choice(name="英文", value="en"),
        app_commands.Choice(name="日文", value="ja"),
    ])
    async def transnow(self, interaction: discord.Interaction, user: discord.Member, language: str = "auto"):
        await interaction.response.defer(thinking=True)
        caller = interaction.user
        if (not isinstance(caller, discord.Member) or not user.voice or not user.voice.channel
                or not caller.voice or caller.voice.channel != user.voice.channel):
            await interaction.followup.send("請先加入指定使用者所在的語音頻道，再啟用字幕。", ephemeral=True)
            return
        if not self.bot.settings.web_tts_enabled:
            await interaction.followup.send("字幕網頁尚未啟用，請先開啟網頁服務。", ephemeral=True)
            return
        try:
            session = await self.begin(interaction.guild, user, caller.id, language)
        except (RuntimeError, discord.DiscordException) as exc:
            await interaction.followup.send(str(exc)[:1800], ephemeral=True)
            return
        label = discord.utils.escape_markdown(discord.utils.escape_mentions(session.target_name))
        await interaction.followup.send(
            f"已開啟 **{label}** 的語音字幕。\n字幕與翻譯網頁：{self.url(session)}\n"
            "結束：`/transstop` 或 `/transstop user:<使用者>`",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="transstop", description="結束指定使用者的語音字幕；留空則結束你啟用或自己的字幕。")
    @app_commands.guild_only()
    @app_commands.describe(user="要結束字幕的使用者；可留空。")
    async def transstop(self, interaction: discord.Interaction, user: discord.Member | None = None):
        caller = interaction.user
        sessions = self.active_sessions(interaction.guild_id)
        if user:
            sessions = [s for s in sessions if s.target_id == user.id]
            can_manage = isinstance(caller, discord.Member) and caller.guild_permissions.manage_guild
            if any(caller.id not in {s.owner_id, s.target_id} for s in sessions) and not can_manage:
                await interaction.response.send_message("只有發起者、被辨識者或管理員可以結束這個字幕工作。", ephemeral=True)
                return
        else:
            sessions = [s for s in sessions if caller.id in {s.owner_id, s.target_id}]
        for session in sessions:
            await self.stop_session(session)
        await interaction.response.send_message(f"已結束 {len(sessions)} 個語音字幕工作。" if sessions else "目前沒有符合的語音字幕工作。", ephemeral=True)

    @app_commands.command(name="transgroup", description="為最多四位使用者開啟共用的即時字幕與翻譯網頁。")
    @app_commands.guild_only()
    @app_commands.describe(user1="第一位使用者，必填。", user2="第二位使用者，可留空。",
                           user3="第三位使用者，可留空。", user4="第四位使用者，可留空。",
                           language="所有成員的辨識語言，預設自動偵測。")
    @app_commands.choices(language=[
        app_commands.Choice(name="自動偵測", value="auto"),
        app_commands.Choice(name="中文", value="zh"),
        app_commands.Choice(name="英文", value="en"),
        app_commands.Choice(name="日文", value="ja"),
    ])
    async def transgroup(self, interaction: discord.Interaction, user1: discord.Member,
                         user2: discord.Member | None = None, user3: discord.Member | None = None,
                         user4: discord.Member | None = None, language: str = "auto"):
        await interaction.response.defer(thinking=True)
        targets = [m for m in (user1, user2, user3, user4) if m is not None]
        caller = interaction.user
        if not isinstance(caller, discord.Member) or not caller.voice or not caller.voice.channel or any(
            not m.voice or m.voice.channel != caller.voice.channel for m in targets
        ):
            await interaction.followup.send("你與所有指定使用者必須在同一個語音頻道。", ephemeral=True)
            return
        if not self.bot.settings.web_tts_enabled:
            await interaction.followup.send("字幕網頁尚未啟用，請先開啟網頁服務。", ephemeral=True)
            return
        try:
            group = await self.begin_group(interaction.guild, targets, caller.id, language)
        except (RuntimeError, discord.DiscordException) as exc:
            await interaction.followup.send(str(exc)[:1800], ephemeral=True)
            return
        names = "、".join(discord.utils.escape_markdown(discord.utils.escape_mentions(m.display_name)) for m in targets)
        await interaction.followup.send(
            f"已開啟 {len(targets)} 人群組字幕：**{names}**\n共用字幕與翻譯網頁：{self.url(group)}\n"
            "關閉整組：`/transgroupstop`；個別成員離開語音頻道時，只結束該人的辨識。",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @app_commands.command(name="transgroupstop", description="結束你啟用的群組字幕；管理員可結束本伺服器的所有群組。")
    @app_commands.guild_only()
    async def transgroupstop(self, interaction: discord.Interaction):
        caller = interaction.user
        can_manage = isinstance(caller, discord.Member) and caller.guild_permissions.manage_guild
        count = await self.stop_groups_for(interaction.guild_id, caller.id, can_manage=can_manage)
        await interaction.response.send_message(
            f"已結束 {count} 組多人字幕。" if count else "目前沒有你可關閉的群組字幕。", ephemeral=True,
        )

    async def shutdown(self) -> None:
        if self.watch_task:
            self.watch_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.watch_task
            self.watch_task = None
        for session in list(self.pipeline.sessions.values()):
            await self.stop_session(session, "機器人已重新啟動或關閉。")
        await self.pipeline.close()


async def setup(bot):
    await bot.add_cog(SpeechCaptions(bot))
