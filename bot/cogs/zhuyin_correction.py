from __future__ import annotations

import asyncio
import logging
import os

import discord
from discord.ext import commands

from bot.services.zhuyin_correction import ZhuyinCorrectionService, candidate_tokens, preserve_suffix

LOG = logging.getLogger(__name__)


class ZhuyinCorrection(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.service = ZhuyinCorrectionService()
        self.enabled = os.getenv('ZHUYIN_CORRECTION_ENABLED', 'true').lower() not in {'false', '0', 'off'}
        self.pending = 0
        self.gate = asyncio.Semaphore(2)

    async def cog_load(self):
        if not self.enabled:
            return
        try:
            if await self.service.correct(['su3cl3']) != '你好':
                raise RuntimeError('Zhuyin self-test failed')
            if await self.service.correct(['xj04a83hk4g4']) != '亂碼測試':
                raise RuntimeError('Zhuyin sentence self-test failed')
        except Exception:
            self.enabled = False
            LOG.warning('Zhuyin correction disabled: local converter self-test failed')
        else:
            LOG.info('Zhuyin correction ready: IME first choice, occupied voice-channel new messages only, no TTS')

    def is_candidate(self, message):
        return bool(
            self.enabled and message.guild and not message.author.bot
            and not getattr(message, 'webhook_id', None)
            and isinstance(message.channel, discord.VoiceChannel)
            and any(not member.bot for member in message.channel.members)
            and candidate_tokens(message.content)
        )

    @commands.Cog.listener()
    async def on_message(self, message):
        if not self.is_candidate(message):
            return
        permissions = message.channel.permissions_for(message.guild.me)
        if not permissions.view_channel or not permissions.send_messages or not permissions.read_message_history:
            return
        if self.pending >= 20:
            LOG.warning('Zhuyin pending queue full in channel %s', message.channel.id)
            return
        original = message.content
        self.pending += 1
        try:
            async with self.gate:
                if message.content != original or not self.is_candidate(message):
                    return
                result = await self.service.correct(candidate_tokens(original))
                if result is None or message.content != original or not self.is_candidate(message):
                    return
                result = preserve_suffix(original, result)
                await message.reply(
                    f'推測你想說：「{result}」', mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        except discord.HTTPException:
            LOG.warning('Could not send Zhuyin correction in channel %s', message.channel.id)
        except Exception:
            LOG.warning('Zhuyin correction failed; message was left unchanged')
        finally:
            self.pending -= 1


async def setup(bot):
    await bot.add_cog(ZhuyinCorrection(bot))
