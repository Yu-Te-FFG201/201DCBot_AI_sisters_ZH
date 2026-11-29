from __future__ import annotations

import asyncio
import contextlib
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands


class Moderation(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    async def _purge_messages(
        self,
        channel: discord.TextChannel | discord.VoiceChannel | discord.Thread,
        amount: int,
        user: discord.Member | discord.User | None = None,
        exclude_message_id: int | None = None,
    ) -> int:
        matched_count = 0

        def is_target_message(message: discord.Message) -> bool:
            nonlocal matched_count
            if matched_count >= amount:
                return False
            if message.id == exclude_message_id:
                return False
            if user is not None and message.author.id != user.id:
                return False
            matched_count += 1
            return True

        search_limit = amount + (1 if exclude_message_id else 0)
        if user is not None:
            search_limit = min(max(amount * 10, 100), 1000)

        if isinstance(channel, discord.VoiceChannel):
            messages = [
                message
                async for message in channel.history(limit=search_limit)
                if is_target_message(message)
            ]
            deleted_count = 0
            for message in messages:
                try:
                    await message.delete()
                except discord.NotFound:
                    continue
                deleted_count += 1
            return deleted_count

        deleted = await channel.purge(limit=search_limit, check=is_target_message)
        return len(deleted)

    async def _send_temporary_notice(
        self,
        channel: discord.abc.Messageable,
        content: str,
    ) -> None:
        notice = await channel.send(content)
        await asyncio.sleep(5)
        with contextlib.suppress(discord.HTTPException):
            await notice.delete()

    @app_commands.command(name="clear", description="批量刪除近期訊息。")
    @app_commands.describe(
        amount="要刪除的訊息數量，範圍 1 到 100。",
        user="只刪除這位使用者的訊息；留空則刪除最近訊息。",
    )
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.checks.has_permissions(manage_messages=True)
    @app_commands.checks.bot_has_permissions(manage_messages=True)
    async def clear_slash_command(
        self,
        interaction: discord.Interaction,
        amount: app_commands.Range[int, 1, 100],
        user: Optional[discord.Member] = None,
    ) -> None:
        if not isinstance(
            interaction.channel,
            (discord.TextChannel, discord.VoiceChannel, discord.Thread),
        ):
            await interaction.response.send_message("這個指令只能在文字頻道或討論串內使用。", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        deleted_count = await self._purge_messages(interaction.channel, int(amount), user)
        if user is None:
            await interaction.followup.send(f"已刪除 {deleted_count} 則訊息。", ephemeral=True)
            return

        await interaction.followup.send(f"已刪除 {user.mention} 的 {deleted_count} 則訊息。", ephemeral=True)

    @clear_slash_command.error
    async def clear_slash_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        if isinstance(error, app_commands.MissingPermissions):
            message = "你需要「管理訊息」權限才能使用這個指令。"
        elif isinstance(error, app_commands.BotMissingPermissions):
            message = "我需要「管理訊息」權限才能刪除訊息。"
        else:
            raise error

        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)

    @commands.command(name="clear", aliases=["purge"], help="批量刪除近期訊息。")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @commands.bot_has_permissions(manage_messages=True)
    async def clear_text_command(
        self,
        ctx: commands.Context,
        amount: int,
        user: discord.Member | None = None,
    ) -> None:
        if amount < 1:
            await ctx.reply("請輸入大於 0 的數字。", delete_after=5)
            return
        if amount > 100:
            await ctx.reply("一次最多只能刪除 100 則訊息。", delete_after=5)
            return
        if not isinstance(
            ctx.channel,
            (discord.TextChannel, discord.VoiceChannel, discord.Thread),
        ):
            await ctx.reply("這個指令只能在文字頻道或討論串內使用。", delete_after=5)
            return

        if user is None:
            deleted_count = await self._purge_messages(
                ctx.channel,
                amount,
                exclude_message_id=ctx.message.id,
            )
            await self._send_temporary_notice(ctx.channel, f"已刪除 {deleted_count} 則訊息。")
            return

        deleted_count = await self._purge_messages(ctx.channel, amount, user)
        await self._send_temporary_notice(ctx.channel, f"已刪除 {user.mention} 的 {deleted_count} 則訊息。")

    @clear_text_command.error
    async def clear_text_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if isinstance(error, commands.MissingRequiredArgument):
            await ctx.reply(f"用法：`{ctx.prefix}clear <1-100> [使用者]`", delete_after=5)
            return
        if isinstance(error, commands.BadArgument):
            await ctx.reply("請輸入有效的數字或使用者。", delete_after=5)
            return
        if isinstance(error, commands.MissingPermissions):
            await ctx.reply("你需要「管理訊息」權限才能使用這個指令。", delete_after=5)
            return
        if isinstance(error, commands.BotMissingPermissions):
            await ctx.reply("我需要「管理訊息」權限才能刪除訊息。", delete_after=5)
            return
        raise error


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Moderation(bot))
