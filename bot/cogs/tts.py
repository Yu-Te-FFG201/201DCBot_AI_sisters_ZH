from __future__ import annotations

import asyncio
import contextlib
import re
from pathlib import Path
from dataclasses import dataclass
from threading import Event

import discord
from discord import app_commands
from discord.ext import commands

from bot.application.speech import SpeechApplication, completion_once
from bot.cogs.music import ensure_voice
from bot.services.translation_service import TranslationService
from bot.services.tts_service import HUB_TEXT_LIMIT, TTSService, VoiceProfile, hub_model_for
from bot.services.taiwan_guoyu import taiwan_guoyu_reading
from bot.services.chat_identity import get_identity
from bot.runtime.tasks import BackgroundTasks
from bot.runtime.workers import run_blocking
from bot.utils.audio_mixer import MixingAudioSource
from bot.utils.speech_turns import SpeechActivity, SpeechQueueSource, configured_activity
from bot.utils.voice_connection import ensure_voice_channel, voice_wake_active


CUSTOM_EMOJI_PATTERN = re.compile(r"<a?:[A-Za-z0-9_]+:\d+>")
URL_PATTERN = re.compile(r"(?i)\b(?:https?://|www\.|discord\.gg/)\S+")
WHITESPACE_PATTERN = re.compile(r"\s+")
IDLE_DISCONNECT_SECONDS = 300


@dataclass(frozen=True)
class AutoTTSState:
    guild_id: int
    text_channel_id: int
    voice_channel_id: int
    model: str
    text_lang: str
    translate_target: str | None = None
    accent: str = "original"


class TTSCancelView(discord.ui.View):
    def __init__(self, task: asyncio.Task[None], requester_id: int) -> None:
        super().__init__(timeout=300)
        self.task = task
        self.requester_id = requester_id

    @discord.ui.button(label="終止生成", style=discord.ButtonStyle.danger)
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "只有發起這次 TTS 的使用者可以終止生成。",
                ephemeral=True,
            )
            return

        if self.task.done():
            await interaction.response.send_message("這次 TTS 任務已經結束。", ephemeral=True)
            return

        self.task.cancel()
        button.disabled = True
        await interaction.response.edit_message(content="TTS 生成已終止。", view=self)


class TextToSpeech(commands.Cog):

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.application = SpeechApplication(self)
        self.tts = TTSService(bot.settings)  # type: ignore[attr-defined]
        self.translator = TranslationService(bot.settings)  # type: ignore[attr-defined]
        self.auto_tts_users: dict[int, AutoTTSState] = {}
        self.idle_tasks: dict[int, asyncio.Task[None]] = {}
        self.background = BackgroundTasks(f'tts-{get_identity(bot).key}')

    async def cog_load(self) -> None:
        await run_blocking('voice', configured_activity)
        await self.tts.autocomplete_hub_models()

    def has_auto_tts_in_voice_channel(self, guild_id: int, voice_channel_id: int) -> bool:
        captions = self.bot.get_cog("SpeechCaptions")
        gemini = self.bot.get_cog("GeminiChat")
        return bool(
            (captions and captions.has_active_in_voice_channel(guild_id, voice_channel_id))
            or (gemini and gemini.has_voice_invite(guild_id, voice_channel_id))
            or voice_wake_active(self.bot, guild_id, voice_channel_id)
        ) or any(
            state.guild_id == guild_id and state.voice_channel_id == voice_channel_id
            for state in self.auto_tts_users.values()
        )

    async def cog_unload(self) -> None:
        self.auto_tts_users.clear()
        try:
            await self.background.close()
        finally:
            self.idle_tasks.clear()
            await self.tts.close()

    def cancel_idle_disconnect(self, guild: discord.Guild | None) -> None:
        if guild is None:
            return
        task = self.idle_tasks.pop(guild.id, None)
        if task:
            task.cancel()

    def schedule_idle_disconnect(
        self,
        guild: discord.Guild | None,
        channel: discord.abc.Messageable | None = None,
    ) -> None:
        if guild is None or self.background.closing:
            return
        self.cancel_idle_disconnect(guild)
        voice_client = guild.voice_client
        if not voice_client or not voice_client.channel:
            return
        if self.has_auto_tts_in_voice_channel(guild.id, voice_client.channel.id):
            return
        self.idle_tasks[guild.id] = self.background.create(
            self._disconnect_after_idle(guild.id, channel), name=f'idle-{guild.id}',
        )

    async def _disconnect_after_idle(
        self,
        guild_id: int,
        channel: discord.abc.Messageable | None,
    ) -> None:
        try:
            await asyncio.sleep(IDLE_DISCONNECT_SECONDS)
            guild = self.bot.get_guild(guild_id)
            voice_client = guild.voice_client if guild else None
            if not guild or not voice_client or not voice_client.channel:
                return
            if self.has_auto_tts_in_voice_channel(guild.id, voice_client.channel.id):
                return
            if voice_client.is_playing() or voice_client.is_paused():
                self.schedule_idle_disconnect(guild, channel)
                return
            await voice_client.disconnect()
        except asyncio.CancelledError:
            raise
        finally:
            current = self.idle_tasks.get(guild_id)
            if current is asyncio.current_task():
                self.idle_tasks.pop(guild_id, None)

    def _schedule_idle_if_no_auto_tts(
        self,
        guild: discord.Guild | None,
        voice_channel_id: int,
        channel: discord.abc.Messageable | None,
    ) -> None:
        if guild is None or self.has_auto_tts_in_voice_channel(guild.id, voice_channel_id):
            return
        self.schedule_idle_disconnect(guild, channel)

    async def _speak(
        self,
        voice_client: discord.VoiceClient,
        guild: discord.Guild | None,
        channel: discord.abc.Messageable | None,
        text: str,
        voice_profile: VoiceProfile | None = None,
        model: str | None = None,
        text_lang: str | None = None,
        *,
        cancelled: Event | None = None,
        voice_member: discord.Member | None = None,
        on_finished=None,
        tempo: float = 1.0,
    ) -> bool:
        options = {'on_finished': on_finished} if on_finished is not None else {}
        if tempo != 1.0:
            options['tempo'] = tempo
        return await self.application.speak(voice_client, guild, channel, text, voice_profile, model, text_lang, cancelled=cancelled, voice_member=voice_member, **options)

    async def _generate_and_play(
        self,
        voice_client: discord.VoiceClient,
        guild: discord.Guild | None,
        channel: discord.abc.Messageable | None,
        text: str,
        voice_profile: VoiceProfile | None = None,
        model: str | None = None,
        text_lang: str | None = None,
        *,
        cancelled: Event | None = None,
        voice_member: discord.Member | None = None,
        on_finished=None,
        tempo: float = 1.0,
    ) -> bool:
        options = {'on_finished': on_finished} if on_finished is not None else {}
        if tempo != 1.0:
            options['tempo'] = tempo
        return await self.application.generate_and_play(voice_client, guild, channel, text, voice_profile, model, text_lang, cancelled=cancelled, voice_member=voice_member, **options)

    async def speak_from_chat(
        self, member: discord.Member, voice_channel: discord.VoiceChannel,
        text_channel: discord.abc.Messageable, text: str, cancelled: Event,
        *, model: str | None = None, on_finished=None, tempo: float = 1.0,
    ) -> bool:
        finish = completion_once(on_finished)
        if self.background.closing or cancelled.is_set() or not member.voice or member.voice.channel != voice_channel:
            finish()
            return False
        try:
            voice_client = await ensure_voice_channel(self.bot, voice_channel, allow_move=False)
            return await self._speak(
                voice_client, member.guild, text_channel, text, model=model,
                cancelled=cancelled, voice_member=member,
                **({'on_finished': finish} if on_finished is not None else {}),
                **({'tempo': tempo} if tempo != 1.0 else {}),
            )
        except BaseException:
            finish()
            raise
        finally:
            self.schedule_idle_disconnect(member.guild, text_channel)

    async def speak_from_web(
        self,
        voice_client: discord.VoiceClient,
        text: str,
    ) -> None:
        await self._speak(voice_client, voice_client.guild, None, text)

    async def play_cached_from_web(
        self,
        voice_client: discord.VoiceClient,
        audio_path: Path,
    ) -> None:
        return await self.application.play_cached(voice_client, audio_path)

    def _play_audio_path(
        self,
        voice_client: discord.VoiceClient,
        guild: discord.Guild | None,
        channel: discord.abc.Messageable | None,
        audio_path: Path,
        delete_after: bool = True,
        *,
        cancelled: Event | None = None,
        on_finished=None,
        tempo: float = 1.0,
    ) -> None:
        options = {'on_finished': on_finished} if on_finished is not None else {}
        if tempo != 1.0:
            options['tempo'] = tempo
        return self.application.play_audio(voice_client, guild, channel, audio_path, delete_after, cancelled=cancelled, **options)

    @commands.command(name="t", help="將文字轉成語音並播放到你目前所在的語音頻道。")
    async def tts_command(self, ctx: commands.Context, *, text: str) -> None:
        voice_client = await ensure_voice(ctx)
        await self._speak(voice_client, ctx.guild, ctx.channel, text)

    async def _disable_auto_tts(self, ctx: commands.Context) -> None:
        state = self.auto_tts_users.get(ctx.author.id)
        if state and (not ctx.guild or ctx.guild.id != state.guild_id):
            await ctx.reply("請在啟用自動朗讀的伺服器操作。")
            return
        state = self.auto_tts_users.pop(ctx.author.id, None)
        await ctx.reply("自動 TTS 已關閉。")
        if state:
            self._schedule_idle_if_no_auto_tts(
                ctx.guild,
                state.voice_channel_id,
                ctx.channel,
            )

    async def _set_auto_tts(
        self,
        ctx: commands.Context,
        model: str,
        model_name: str,
        text_lang: str,
        language_name: str,
        translate_target: str | None = None,
        accent: str = "original",
    ) -> None:
        try:
            await ensure_voice(ctx)
        except (RuntimeError, commands.NoPrivateMessage) as exc:
            await ctx.reply(str(exc))
            return
        if (
            not isinstance(ctx.author, discord.Member)
            or not ctx.author.voice
            or not ctx.author.voice.channel
        ):
            await ctx.reply("請先加入語音頻道。")
            return

        self.auto_tts_users[ctx.author.id] = AutoTTSState(
            guild_id=ctx.guild.id if ctx.guild else 0,
            text_channel_id=ctx.channel.id,
            voice_channel_id=ctx.author.voice.channel.id,
            model=model,
            text_lang=text_lang,
            translate_target=translate_target,
            accent=accent,
        )
        if translate_target:
            message = (
                f"翻譯自動 TTS 已啟用，目前聲線：{model_name}，"
                f"翻譯目標：{language_name}。"
                "之後你在這個文字頻道的訊息會先翻譯再朗讀。"
            )
        else:
            message = (
                f"自動 TTS 已啟用，目前聲線：{model_name}，語言：{language_name}。"
                "之後你在這個文字頻道的訊息會被朗讀。"
            )
        if accent == "taiwan-guoyu":
            message += " 朗讀方式：台語腔（近音字實驗）。"
        await ctx.reply(message)
        self.cancel_idle_disconnect(ctx.guild)

    @app_commands.command(name="tauto", description="啟用、關閉或查詢原文與翻譯自動朗讀。")
    @app_commands.guild_only()
    @app_commands.describe(action="選擇自動朗讀功能。", mode="聲線模型。",
                           language="原文朗讀選中英或日中英；翻譯朗讀選目標語言。",
                           accent="口音，僅原文朗讀使用。")
    @app_commands.choices(
        action=[
            app_commands.Choice(name="啟用原文朗讀", value="start"),
            app_commands.Choice(name="啟用翻譯朗讀", value="translate"),
            app_commands.Choice(name="關閉自動朗讀", value="stop"),
            app_commands.Choice(name="查看目前狀態", value="status"),
        ],
        language=[
            app_commands.Choice(name="原文｜中英", value="zh"),
            app_commands.Choice(name="原文｜日中英", value="auto"),
            app_commands.Choice(name="翻譯｜繁體中文", value="zh-TW"),
            app_commands.Choice(name="翻譯｜簡體中文", value="zh-CN"),
            app_commands.Choice(name="翻譯｜英文", value="en"),
            app_commands.Choice(name="翻譯｜日文", value="ja"),
        ],
        accent=[app_commands.Choice(name="原文", value="original"),
                app_commands.Choice(name="台語腔", value="taiwan-guoyu")])
    async def auto_command(self, interaction: discord.Interaction, action: str, mode: str = "on",
                           language: str | None = None, accent: str = "original"):
        if action == "start":
            if language is not None and language not in {"zh", "auto"}:
                await interaction.response.send_message("原文朗讀請選中英或日中英。", ephemeral=True)
                return
            await self.auto_start(interaction, mode, language or "zh", accent)
        elif action == "translate":
            if language is not None and language not in {"zh-TW", "zh-CN", "en", "ja"}:
                await interaction.response.send_message("翻譯朗讀請選繁中、簡中、英文或日文。", ephemeral=True)
                return
            if accent != "original":
                await interaction.response.send_message("台語腔僅適用於原文朗讀。", ephemeral=True)
                return
            await self.auto_translate(interaction, mode, language or "zh-TW")
        elif action == "stop":
            await self.auto_stop(interaction)
        elif action == "status":
            await self.auto_status(interaction)
        else:
            await interaction.response.send_message("請從 action 選單選擇有效功能。", ephemeral=True)

    async def auto_start(self, interaction: discord.Interaction, mode: str = "on", language: str = "zh", accent: str = "original"):
        await interaction.response.defer(thinking=True, ephemeral=True)
        ctx = await self.bot.get_context(interaction)
        await self.tauto_command.callback(self, ctx, mode, language, accent)

    async def auto_translate(self, interaction: discord.Interaction, mode: str = "on", language: str = "zh-TW"):
        await interaction.response.defer(thinking=True, ephemeral=True)
        ctx = await self.bot.get_context(interaction)
        await self.trtauto_command.callback(self, ctx, mode, language)

    @auto_command.autocomplete("mode")
    async def auto_model_choices(self, interaction: discord.Interaction, current: str):
        return await self.tauto_mode_autocomplete(interaction, current)

    async def auto_stop(self, interaction: discord.Interaction):
        ctx = await self.bot.get_context(interaction)
        await self._disable_auto_tts(ctx)

    async def auto_status(self, interaction: discord.Interaction):
        state = self.auto_tts_users.get(interaction.user.id)
        if state is None or state.guild_id != interaction.guild_id:
            message = "本伺服器尚未啟用自動朗讀。"
        else:
            mode = f"翻譯至 {state.translate_target}" if state.translate_target else f"原文（{state.text_lang}）"
            message = f"已啟用 {mode}｜音色 {state.model}｜口音 {state.accent}｜文字 <#{state.text_channel_id}>｜語音 <#{state.voice_channel_id}>"
        await interaction.response.send_message(message, ephemeral=True)

    @commands.hybrid_command(
        name="tauto",
        with_app_command=False,
        aliases=["ttsauto"],
        description="選擇 Voice Hub 聲線並自動朗讀，或關閉自動 TTS。",
    )
    @app_commands.describe(
        mode="輸入或選擇 Voice Hub 模型；off 代表關閉。",
        language="語言範圍；預設中英，選擇日中英才會啟用日文。",
        accent="原文朗讀或台語腔近音字實驗。",
    )
    @app_commands.choices(
        accent=[
            app_commands.Choice(name="原文朗讀", value="original"),
            app_commands.Choice(name="台語腔（近音字實驗）", value="taiwan-guoyu"),
        ],
        language=[
            app_commands.Choice(name="中英（預設）", value="zh"),
            app_commands.Choice(name="日中英", value="auto"),
        ]
    )
    async def tauto_command(
        self,
        ctx: commands.Context,
        mode: str = "on",
        language: str = "zh",
        accent: str = "original",
    ) -> None:
        normalized_mode = mode.strip().lower()
        if normalized_mode in {"off", "stop", "cancel", "disable"}:
            await self._disable_auto_tts(ctx)
            return
        if accent not in {"original", "taiwan-guoyu"}:
            await ctx.reply("請從 accent 選單選擇朗讀方式。")
            return
        if accent == "taiwan-guoyu":
            try:
                taiwan_guoyu_reading("測試")
            except RuntimeError as exc:
                await ctx.reply(str(exc))
                return
        if normalized_mode in {"on", "start", "enable"}:
            normalized_mode = hub_model_for(get_identity(self.bot).voice_profile)

        if normalized_mode in {"google", "google-tts"}:
            selected_model = {
                "id": "google-tts",
                "name": "Google 小姐",
                "online": True,
            }
        else:
            try:
                models = await self.tts.list_hub_models()
            except RuntimeError as exc:
                await ctx.reply(str(exc)[:1800])
                return

            selected_model = next(
                (
                    model
                    for model in models
                    if str(model.get("id", "")).casefold() == normalized_mode.casefold()
                ),
                None,
            )
        if selected_model is None:
            await ctx.reply("找不到這個 Voice Hub 模型，請從 mode 提示清單選擇。")
            return
        if not selected_model.get("online", False):
            await ctx.reply("這個 Voice Hub 模型目前離線，請選擇其他聲線。")
            return

        language_modes = {
            "zh": "中英",
            "auto": "日中英",
        }
        language_name = language_modes.get(language)
        if language_name is None:
            await ctx.reply("語言模式只能選擇中英或日中英。")
            return

        await self._set_auto_tts(
            ctx,
            str(selected_model["id"]),
            str(selected_model["name"]),
            language,
            language_name,
            accent=accent,
        )

    async def tauto_mode_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        query = current.casefold()
        choices: list[app_commands.Choice[str]] = []
        if not query or query in "off" or query in "關閉自動 tts".casefold():
            choices.append(app_commands.Choice(name="關閉自動 TTS", value="off"))
        if (
            not query
            or query in "google-tts"
            or query in "google 小姐".casefold()
        ):
            choices.append(app_commands.Choice(name="Google 小姐", value="google-tts"))

        models = await self.tts.autocomplete_hub_models()

        for model in models:
            model_id = str(model.get("id", ""))
            model_name = str(model.get("name", model_id))
            if query and query not in model_id.casefold() and query not in model_name.casefold():
                continue
            status = "" if model.get("online", False) else "（離線）"
            choices.append(
                app_commands.Choice(
                    name=(model_name + status)[:100],
                    value=model_id,
                )
            )
            if len(choices) >= 25:
                break
        return choices

    @commands.hybrid_command(
        name="trtauto",
        with_app_command=False,
        description="將後續訊息翻譯成指定語言，再用選定聲線自動朗讀。",
    )
    @app_commands.describe(
        mode="輸入或選擇語音模型；off 代表關閉。",
        language="選擇訊息要翻譯成的目標語言。",
    )
    @app_commands.choices(
        language=[
            app_commands.Choice(name="繁體中文", value="zh-TW"),
            app_commands.Choice(name="簡體中文", value="zh-CN"),
            app_commands.Choice(name="英文", value="en"),
            app_commands.Choice(name="日文", value="ja"),
        ]
    )
    async def trtauto_command(
        self,
        ctx: commands.Context,
        mode: str = "on",
        language: str = "zh-TW",
    ) -> None:
        normalized_mode = mode.strip().lower()
        if normalized_mode in {"off", "stop", "cancel", "disable"}:
            await self._disable_auto_tts(ctx)
            return
        if normalized_mode in {"on", "start", "enable"}:
            normalized_mode = hub_model_for(get_identity(self.bot).voice_profile)

        if normalized_mode in {"google", "google-tts"}:
            selected_model = {
                "id": "google-tts",
                "name": "Google 小姐",
                "online": True,
            }
        else:
            try:
                models = await self.tts.list_hub_models()
            except RuntimeError as exc:
                await ctx.reply(str(exc)[:1800])
                return

            selected_model = next(
                (
                    model
                    for model in models
                    if str(model.get("id", "")).casefold() == normalized_mode.casefold()
                ),
                None,
            )

        if selected_model is None:
            await ctx.reply("找不到這個語音模型，請從 mode 提示清單選擇。")
            return
        if not selected_model.get("online", False):
            await ctx.reply("這個語音模型目前離線，請選擇其他聲線。")
            return

        translation_languages = {
            "zh-TW": ("繁體中文", "zh"),
            "zh-CN": ("簡體中文", "zh"),
            "en": ("英文", "en"),
            "ja": ("日文", "ja"),
        }
        language_settings = translation_languages.get(language)
        if language_settings is None:
            await ctx.reply("翻譯目標只能選擇繁中、簡中、英文或日文。")
            return

        language_name, text_lang = language_settings
        await self._set_auto_tts(
            ctx,
            str(selected_model["id"]),
            str(selected_model["name"]),
            text_lang,
            language_name,
            translate_target=language,
        )

    async def trtauto_mode_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        return await self.tauto_mode_autocomplete(interaction, current)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not message.guild:
            return

        correction = self.bot.get_cog("ZhuyinCorrection")
        if correction and correction.is_candidate(message):
            return

        state = self.auto_tts_users.get(message.author.id)
        if not state:
            return
        if state.guild_id != message.guild.id or state.text_channel_id != message.channel.id:
            return
        if message.content.startswith(tuple(self.bot.command_prefix)):  # type: ignore[arg-type]
            return

        text = self._auto_tts_text(message)
        if not text:
            return

        member = message.author
        if not isinstance(member, discord.Member) or not member.voice or not member.voice.channel:
            self.auto_tts_users.pop(message.author.id, None)
            return
        if member.voice.channel.id != state.voice_channel_id:
            self.auto_tts_users.pop(message.author.id, None)
            return

        try:
            voice_client = await ensure_voice_channel(self.bot, member.voice.channel)
        except RuntimeError as exc:
            await message.reply(str(exc), mention_author=False)
            return

        if self.background.closing:
            return
        self.background.create(
            self._auto_speak_message(
                voice_client,
                message,
                text,
                state.model,
                state.text_lang,
                state.translate_target,
                state.accent,
            ), name='auto-speak',
        )

    def _auto_tts_text(self, message: discord.Message) -> str:
        text = message.clean_content

        for sticker in message.stickers:
            text = text.replace(sticker.name, " ")

        return self._sanitize_tts_text(text)

    def _sanitize_tts_text(self, text: str) -> str:
        text = URL_PATTERN.sub(" ", text)
        text = CUSTOM_EMOJI_PATTERN.sub(" ", text)
        return WHITESPACE_PATTERN.sub(" ", text).strip()

    async def _auto_speak_message(
        self,
        voice_client: discord.VoiceClient,
        message: discord.Message,
        text: str,
        model: str,
        text_lang: str,
        translate_target: str | None,
        accent: str = "original",
    ) -> None:
        try:
            if translate_target:
                text = await self.translator.translate(text, target=translate_target)
                author_name = discord.utils.escape_markdown(message.author.display_name)
                attribution = f"\n\n**由使用者 {author_name} 送出**"
                translated_message = f"{text[: 2000 - len(attribution)]}{attribution}"
                await message.channel.send(
                    translated_message,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            if accent == "taiwan-guoyu":
                text = taiwan_guoyu_reading(text)
            await self._speak(
                voice_client,
                message.guild,
                message.channel,
                text,
                model=model,
                text_lang=text_lang,
            )
        except (ValueError, RuntimeError) as exc:
            await message.reply(str(exc)[:1800])

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        state = self.auto_tts_users.get(member.id)
        if not state:
            return
        if not after.channel or after.channel.id != state.voice_channel_id:
            self.auto_tts_users.pop(member.id, None)
            text_channel = member.guild.get_channel(state.text_channel_id)
            channel = text_channel if isinstance(text_channel, discord.abc.Messageable) else None
            self._schedule_idle_if_no_auto_tts(member.guild, state.voice_channel_id, channel)

    @app_commands.command(name="t", description="將文字轉成語音並播放到你目前所在的語音頻道。")
    @app_commands.describe(
        text="要朗讀的文字。", model="Voice Hub 模型；留空使用預設聲線。",
        accent="可選的近音字實驗；沿用原本引擎和聲線。",
    )
    @app_commands.choices(accent=[
        app_commands.Choice(name="原文朗讀", value="original"),
        app_commands.Choice(name="台語腔（近音字實驗）", value="taiwan-guoyu"),
    ])
    async def t_slash_command(
        self, interaction: discord.Interaction, text: str, model: str | None = None,
        accent: str = "original",
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        if accent not in {"original", "taiwan-guoyu"}:
            await interaction.followup.send("請從 accent 選單選擇朗讀方式。", ephemeral=True)
            return
        preview = ""
        if accent == "taiwan-guoyu":
            try:
                text = taiwan_guoyu_reading(text)
            except RuntimeError as exc:
                await interaction.followup.send(str(exc), ephemeral=True)
                return
            preview = "\n實驗朗讀：" + discord.utils.escape_markdown(discord.utils.escape_mentions(text))[:1500]
        try:
            voice_client = await self._ensure_voice_interaction(interaction)
        except RuntimeError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        task = self.background.create(
            self._speak(voice_client, interaction.guild, interaction.channel, text, model=model),
            name='slash-speak', report_errors=False,
        )
        view = TTSCancelView(task, interaction.user.id)
        message = await interaction.followup.send("TTS 生成中..." + preview, view=view, ephemeral=True)

        try:
            await task
        except asyncio.CancelledError:
            return
        except RuntimeError as exc:
            for child in view.children:
                child.disabled = True
            await message.edit(content=str(exc)[:1800], view=view)
            return

        for child in view.children:
            child.disabled = True
        await message.edit(content="TTS 已送出。" + preview, view=view)

    @t_slash_command.autocomplete("model")
    async def t_model_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        models = await self.tts.autocomplete_hub_models()
        query = current.casefold()
        return [app_commands.Choice(name=(m["name"] + ("" if m["online"] else "（離線）"))[:100], value=m["id"])
                for m in models if query in m["id"].casefold() or query in m["name"].casefold()][:25]

    async def _ensure_voice_interaction(self, interaction: discord.Interaction) -> discord.VoiceClient:
        if not interaction.guild:
            raise RuntimeError("這個指令只能在伺服器內使用。")

        user = interaction.user
        if not isinstance(user, discord.Member) or not user.voice or not user.voice.channel:
            raise RuntimeError("請先加入語音頻道。")

        return await ensure_voice_channel(self.bot, user.voice.channel)

    @tts_command.error
    async def tts_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingRequiredArgument):
            return
        if isinstance(error, commands.CommandInvokeError) and isinstance(error.original, RuntimeError):
            await ctx.reply(str(error.original)[:1800])
            return
        raise error


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TextToSpeech(bot))
