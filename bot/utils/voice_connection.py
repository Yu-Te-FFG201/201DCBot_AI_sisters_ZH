from __future__ import annotations

import asyncio

import discord
from bot.utils.receiving_voice_client import CaptionVoiceClient


async def ensure_voice_channel(bot, channel, *, allow_move: bool = True) -> discord.VoiceClient:
    locks = getattr(bot, "_voice_connection_locks", None)
    if locks is None:
        locks = bot._voice_connection_locks = {}
    async with locks.setdefault(channel.guild.id, asyncio.Lock()):
        current = channel.guild.voice_client
        captions = bot.get_cog("SpeechCaptions")
        if current and current.channel != channel:
            if not allow_move:
                raise RuntimeError("機器人正在另一個語音頻道。")
            if captions and captions.has_active_in_voice_channel(channel.guild.id, current.channel.id):
                raise RuntimeError("機器人正在另一個頻道提供語音字幕，請先用 /transstop 結束。")
            await current.move_to(channel)
            if isinstance(current, CaptionVoiceClient):
                current.speech_activity.reset()
        elif not current:
            cls = CaptionVoiceClient if getattr(bot, "service_role", "") == "voice-service" else discord.VoiceClient
            current = await channel.connect(cls=cls, self_deaf=False)
        if isinstance(current, CaptionVoiceClient):
            await current.ensure_speech_monitor()
        return current
