from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import sys
from collections.abc import Sequence
from contextlib import AsyncExitStack

import discord
from discord.ext import commands

from bot.config import PROJECT_ROOT, Settings, load_settings
from bot.runtime.configuration import validate_bot_tokens
from bot.runtime.process import AlreadyRunning, instance_lock, with_shutdown_signals
from bot.runtime.startup_errors import MissingMessageContentIntent
from bot.web_tts import WebTTSServer
from bot.services.gemini_keys import load_key_specs
from bot.services.deepseek_fallback import deepseek_configuration
from bot.services.openai_chat import openai_key
from bot.services.provider_routing import default_chat_provider
from bot.services.chat_identity import I401, U2501, with_persona
from bot.services.twin_routing import TwinRouter
from bot.services.twin_consultation import TwinConsultations
from bot.services.channel_silence import ChannelSilence
from bot.services.shared_stickers import SharedStickerStore, SHARED_STICKER_FILE
from bot.services.shared_people import SharedPersonStore, SHARED_PERSON_FILE
from bot.runtime.lifecycle import run_services
from bot.runtime.workers import close_worker_pools


MUSIC_MANAGEMENT_COGS = (
    "bot.cogs.music",
    "bot.cogs.dynamic_voice",
    "bot.cogs.moderation",
    "bot.cogs.help",
)
VOICE_SERVICE_COGS = (
    "bot.cogs.zhuyin_correction",
    "bot.cogs.tts",
    "bot.cogs.captions",
    "bot.cogs.voice_wake",
    "bot.cogs.translate",
    "bot.cogs.help",
)


def build_activity(activity_type: str, activity_name: str) -> discord.Activity | None:
    name = activity_name.strip()
    if not name:
        return None

    normalized_type = activity_type.strip().lower()
    if normalized_type in {"playing", "game", "play"}:
        return discord.Game(name=name)
    if normalized_type in {"listening", "listen"}:
        return discord.Activity(type=discord.ActivityType.listening, name=name)
    if normalized_type in {"watching", "watch"}:
        return discord.Activity(type=discord.ActivityType.watching, name=name)
    if normalized_type in {"competing", "compete"}:
        return discord.Activity(type=discord.ActivityType.competing, name=name)

    logging.warning("Unknown activity type %s; using playing.", activity_type)
    return discord.Game(name=name)


class SounderBot(commands.Bot):
    def __init__(
        self,
        *,
        settings: Settings,
        service_role: str,
        extensions: Sequence[str],
        activity_type: str,
        activity_name: str,
        intents: discord.Intents,
    ) -> None:
        super().__init__(
            command_prefix=settings.command_prefix,
            intents=intents,
            help_command=None,
        )
        self.settings = settings
        self.service_role = service_role
        identity = U2501 if service_role == 'music-management' else I401
        self.chat_identity = with_persona(identity, os.getenv(f'DC_SOUNDER_{identity.key.upper()}_PROMPT', ''))
        self.extensions_to_load = tuple(extensions)
        self.configured_activity = build_activity(activity_type, activity_name)

    async def setup_hook(self) -> None:
        for extension in self.extensions_to_load:
            await self.load_extension(extension)
        synced = await self.tree.sync()
        logging.info("%s bot synced %s application commands.", self.service_role, len(synced))

    async def on_ready(self) -> None:
        if self.configured_activity:
            await self.change_presence(activity=self.configured_activity)
        logging.info(
            "%s bot logged in as %s (%s)",
            self.service_role,
            self.user,
            self.user.id if self.user else "unknown",
        )

    async def process_commands(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        context = await self.get_context(message)
        # Both clients see literal prefix messages. Preserve the existing 401
        # text TTS owner; U2501 still has its own slash TTS and chat speech.
        if (self.service_role == 'music-management' and context.command is not None
                and context.command.cog_name == 'TextToSpeech'):
            return
        await self.invoke(context)

    async def close(self) -> None:
        try:
            wake = self.get_cog("VoiceWake")
            if wake:
                await wake.shutdown()
        finally:
            try:
                captions = self.get_cog("SpeechCaptions")
                if captions:
                    await captions.shutdown()
            finally:
                await super().close()


def build_intents(*, message_content: bool) -> discord.Intents:
    intents = discord.Intents.default()
    intents.message_content = message_content
    intents.voice_states = True
    return intents


async def start_bot(
    bot: SounderBot,
    token: str,
    display_name: str,
    *,
    role: str,
) -> None:
    try:
        await bot.start(token)
    except discord.errors.PrivilegedIntentsRequired as exc:
        raise MissingMessageContentIntent(role, display_name) from exc


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    settings = load_settings()
    validate_bot_tokens(settings)
    default_chat_provider()
    u2501_ai_enabled = os.getenv('U2501_AI_ENABLED', 'false').strip().lower() in {'1', 'true', 'yes', 'on'}
    deepseek_key, _ = deepseek_configuration()
    chat_configured = bool(openai_key() or load_key_specs() or deepseek_key)

    music_bot = SounderBot(
        settings=settings,
        service_role="music-management",
        extensions=(*MUSIC_MANAGEMENT_COGS, 'bot.cogs.tts', 'bot.cogs.gemini_chat')
        if u2501_ai_enabled and chat_configured else MUSIC_MANAGEMENT_COGS,
        activity_type=settings.music_bot_activity_type,
        activity_name=settings.music_bot_activity_name,
        intents=build_intents(message_content=u2501_ai_enabled),
    )
    voice_bot = SounderBot(
        settings=settings,
        service_role="voice-service",
        extensions=(
            (*VOICE_SERVICE_COGS, "bot.cogs.gemini_chat")
            if chat_configured
            else VOICE_SERVICE_COGS
        ),
        activity_type=settings.voice_bot_activity_type,
        activity_name=settings.voice_bot_activity_name,
        intents=build_intents(message_content=True),
    )
    async with AsyncExitStack() as resources:
        feedback_file = PROJECT_ROOT / 'data' / 'chat_feedback.sqlite3'
        feedback_file.parent.mkdir(parents=True, exist_ok=True)
        feedback_connection = sqlite3.connect(feedback_file)
        resources.callback(feedback_connection.close)
        silence = ChannelSilence(feedback_connection)
        music_bot.channel_silence = voice_bot.channel_silence = silence
        shared_stickers = SharedStickerStore(SHARED_STICKER_FILE, legacy_sources={
            'i401': I401.state_file, 'u2501': U2501.state_file,
        })
        resources.callback(shared_stickers.close)
        shared_people = SharedPersonStore(SHARED_PERSON_FILE, legacy_sources={
            'i401': I401.state_file, 'u2501': U2501.state_file,
        })
        resources.callback(shared_people.close)
        resources.push_async_callback(close_worker_pools)
        music_bot.shared_stickers = voice_bot.shared_stickers = shared_stickers
        music_bot.shared_people = voice_bot.shared_people = shared_people

        await resources.enter_async_context(music_bot)
        await resources.enter_async_context(voice_bot)
        twin_router = TwinRouter(
            enabled=os.getenv('LOCAL_REPLY_JUDGE_MODE', 'off').strip().lower() != 'off',
            endpoint=os.getenv('LOCAL_REPLY_JUDGE_URL', 'http://127.0.0.1:40204/v1/chat/completions'),
        )
        resources.push_async_callback(twin_router.close)
        twin_router.bots = {'i401': voice_bot, 'u2501': music_bot}
        music_bot.twin_router = voice_bot.twin_router = twin_router
        consultations = TwinConsultations()
        music_bot.twin_consultations = voice_bot.twin_consultations = consultations
        web_server = WebTTSServer(
            music_bot=music_bot,
            voice_bot=voice_bot,
            settings=settings,
        )
        if settings.web_tts_enabled:
            # Register cleanup before binding; start() can fail partway through.
            resources.push_async_callback(web_server.stop)
            await web_server.start()
        await run_services(
            music_bot=start_bot(music_bot, settings.music_bot_token, "音樂／管理 Bot", role="music"),
            voice_bot=start_bot(voice_bot, settings.voice_bot_token, "語音服務 Bot", role="voice"),
        )


def run() -> int:
    try:
        with instance_lock(PROJECT_ROOT / 'logs' / 'dc_sounder.instance.lock'):
            asyncio.run(with_shutdown_signals(main))
    except AlreadyRunning as exc:
        print(str(exc), file=sys.stderr)
        return 75
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
