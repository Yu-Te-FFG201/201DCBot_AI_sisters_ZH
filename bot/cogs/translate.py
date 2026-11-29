from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from bot.services.translation_service import SUPPORTED_LANGUAGES, TranslationService


def build_language_help(prefix: str, languages: dict[str, str] | None = None) -> str:
    lines = ["支援的翻譯語言縮寫："]
    for code, name in (languages or SUPPORTED_LANGUAGES).items():
        lines.append(f"`{code}` - {name}")
    lines.extend(
        [
            "",
            "範例：",
            f"`{prefix}tr target:ja text:早安`" if prefix == "/" else f"`{prefix}tr ja 早安`",
            f"`{prefix}tr target:en text:這都是什麼玩意？`" if prefix == "/" else f"`{prefix}translate en 這都是什麼玩意？`",
        ]
    )
    return "\n".join(lines)


class Translate(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self.translator = TranslationService(bot.settings)  # type: ignore[attr-defined]

    @commands.command(name="translate", aliases=["tr"], help="翻譯文字。用法：translate <目標語言> <文字>")
    async def translate_command(
        self,
        ctx: commands.Context,
        target: str | None = None,
        *,
        text: str | None = None,
    ) -> None:
        if target is None or target.lower() == "help":
            await ctx.reply(build_language_help(ctx.prefix, self.language_options()))
            return

        if text is None:
            await ctx.reply(f"用法：`{ctx.prefix}tr help` 或 `{ctx.prefix}tr <目標語言> <文字>`")
            return

        try:
            translated = await self.translator.translate(text, target=target)
        except ValueError as exc:
            await ctx.reply(str(exc))
            return
        except RuntimeError as exc:
            await ctx.reply(f"翻譯服務錯誤：{exc}")
            return

        await ctx.reply(translated)

    @app_commands.command(name="tr", description="翻譯文字。")
    @app_commands.describe(target="選擇目標語言。", text="要翻譯的文字。")
    async def tr_slash_command(self, interaction: discord.Interaction, target: str, text: str) -> None:
        await interaction.response.defer(thinking=True)
        try:
            translated = await self.translator.translate(text, target=target)
        except (ValueError, RuntimeError) as exc:
            await interaction.followup.send(str(exc)[:1800], ephemeral=True)
            return
        await interaction.followup.send(translated)

    def language_options(self) -> dict[str, str]:
        return self.translator.available_languages(self.translator.settings.translate_backend)

    @tr_slash_command.autocomplete("target")
    async def target_autocomplete(self, interaction: discord.Interaction, current: str):
        query = current.casefold()
        return [app_commands.Choice(name=f"{name}（{code}）", value=code)
                for code, name in self.language_options().items()
                if not query or query in code.casefold() or query in name.casefold()][:25]

    @app_commands.command(name="trhelp", description="查看支援的翻譯語言縮寫。")
    async def trhelp_slash_command(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(build_language_help("/", self.language_options()), ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Translate(bot))
