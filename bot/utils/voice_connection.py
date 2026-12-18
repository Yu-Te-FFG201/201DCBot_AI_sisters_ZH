from __future__ import annotations

import asyncio

import discord
from bot.utils.receiving_voice_client import CaptionVoiceClient


def voice_wake_active(bot, guild_id: int, channel_id: int) -> bool:
    """Keep only the actual wake receiver and its leased output clients in place."""
    wake = bot.get_cog('VoiceWake')
    if wake and wake.has_active_in_voice_channel(guild_id, channel_id):
        return True
    peers = getattr(getattr(bot, 'twin_router', None), 'bots', {})
    receiver = peers.get('i401')
    controller = receiver.get_cog('VoiceWake') if receiver is not None else None
    leased = getattr(controller, 'has_active_output_for', None)
    return bool(callable(leased) and leased(bot, guild_id, channel_id))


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
                raise RuntimeError("機器人正在另一個頻道提供語音字幕，請先用 /caption action:stop 結束。")
            if voice_wake_active(bot, channel.guild.id, current.channel.id):
                raise RuntimeError('機器人正在另一個頻道觀察語音喚醒，請先用 /voicewake action:stop 結束。')
            await current.move_to(channel)
            if isinstance(current, CaptionVoiceClient):
                current.speech_activity.reset()
        elif not current:
            cls = CaptionVoiceClient if getattr(bot, "service_role", "") == "voice-service" else discord.VoiceClient
            current = await channel.connect(cls=cls, self_deaf=False)
        if isinstance(current, CaptionVoiceClient):
            await current.ensure_speech_monitor()
        return current
