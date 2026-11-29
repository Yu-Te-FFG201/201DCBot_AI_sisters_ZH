from __future__ import annotations

import logging

import discord
from discord.ext import commands


logger = logging.getLogger(__name__)


class DynamicVoice(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.owned_channels: dict[int, int] = {}

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if member.bot:
            return

        await self._maybe_create_private_channel(member, after)
        await self._maybe_delete_empty_channel(before)

    async def _maybe_create_private_channel(
        self,
        member: discord.Member,
        after: discord.VoiceState,
    ) -> None:
        settings = self.bot.settings  # type: ignore[attr-defined]
        trigger_channel_id = settings.dynamic_voice_trigger_channel_id
        if trigger_channel_id is None or not after.channel or after.channel.id != trigger_channel_id:
            return

        guild = member.guild
        existing_channel = self._find_owned_channel(guild, member.id)
        if existing_channel:
            await member.move_to(existing_channel)
            return

        category = self._resolve_category(guild, after.channel.category)
        channel_name = settings.dynamic_voice_name_template.format(
            display_name=member.display_name,
            name=member.name,
            id=member.id,
        )

        overwrites = dict(after.channel.overwrites)
        overwrites[member] = discord.PermissionOverwrite(
            manage_channels=True,
            manage_permissions=True,
            move_members=True,
            mute_members=True,
            deafen_members=True,
            connect=True,
            speak=True,
            view_channel=True,
        )

        channel = await guild.create_voice_channel(
            name=channel_name[:100],
            category=category,
            overwrites=overwrites,
            bitrate=after.channel.bitrate,
            user_limit=after.channel.user_limit,
            reason=f"Dynamic voice channel for {member} ({member.id})",
        )
        self.owned_channels[channel.id] = member.id
        await member.move_to(channel)
        logger.info("Created dynamic voice channel %s for %s", channel.id, member.id)

    async def _maybe_delete_empty_channel(self, before: discord.VoiceState) -> None:
        if not before.channel or before.channel.id not in self.owned_channels:
            return

        channel = before.channel
        if channel.members:
            return

        owner_id = self.owned_channels.pop(channel.id, None)
        try:
            await channel.delete(reason=f"Dynamic voice channel empty; owner was {owner_id}")
            logger.info("Deleted empty dynamic voice channel %s", channel.id)
        except discord.NotFound:
            return
        except discord.Forbidden:
            logger.warning("Missing permission to delete dynamic voice channel %s", channel.id)

    def _find_owned_channel(self, guild: discord.Guild, owner_id: int) -> discord.VoiceChannel | None:
        for channel_id, mapped_owner_id in list(self.owned_channels.items()):
            if mapped_owner_id != owner_id:
                continue
            channel = guild.get_channel(channel_id)
            if isinstance(channel, discord.VoiceChannel):
                return channel
            self.owned_channels.pop(channel_id, None)
        return None

    def _resolve_category(
        self,
        guild: discord.Guild,
        fallback: discord.CategoryChannel | None,
    ) -> discord.CategoryChannel | None:
        settings = self.bot.settings  # type: ignore[attr-defined]
        category_id = settings.dynamic_voice_category_id
        if category_id is None:
            return fallback

        category = guild.get_channel(category_id)
        if isinstance(category, discord.CategoryChannel):
            return category
        logger.warning("DYNAMIC_VOICE_CATEGORY_ID=%s was not found or is not a category", category_id)
        return fallback


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(DynamicVoice(bot))
