from __future__ import annotations

import discord
from discord.ext import commands

from bot.services.chat_identity import I401, U2501, discord_address


MUSIC = (
    ("/play query:<網址或關鍵字>", "把 YouTube／Bilibili 音訊加入播放清單。"),
    ("/join", "加入你所在的語音頻道。"),
    ("/skip", "跳到下一首。"),
    ("/stop", "停止並清空播放清單。"),
    ("/leave", "離開語音頻道。"),
    ("/volume [percent:0–100]", "調整音樂音量；留空查看。"),
)
MODERATION = (
    ("/clear amount:<1–100> [user:<成員>]", "刪除本頻道近期訊息；可只刪指定成員。需要「管理訊息」。"),
)
SPEECH = (
    ("/t text:<文字> [model] [accent]", "在語音頻道朗讀；可選音色或台語腔實驗，也可用按鈕終止生成。"),
    ("/tauto [mode] [language] [accent]", "自動朗讀你在本聊天室的後續訊息。預設中英，可選日中英或 Google 小姐；`mode:off` 關閉。"),
    ("/trtauto [mode] [language]", "把後續訊息翻譯後朗讀，可選繁中、簡中、英或日文；`mode:off` 關閉。與 `/tauto` 共用設定。"),
)
CAPTIONS = (
    ("/transnow user:<成員> [language]", "辨識同一語音頻道的指定成員，並提供字幕與翻譯網頁。"),
    ("/transstop [user]", "結束字幕；留空會結束你啟用的字幕或自己的字幕。"),
    ("/transgroup user1:<成員> [user2] [user3] [user4] [language]", "最多四人共用字幕網頁；辨識語言可選中、英、日或自動。"),
    ("/transgroupstop", "結束你開啟的群組字幕；具「管理伺服器」權限者可結束本伺服器的群組字幕。"),
)
TRANSLATION = (
    ("/tr target:<語言> text:<文字>", "翻譯文字。"),
    ("/trhelp", "查看支援的語言與縮寫。"),
)
CHAT = (
    ("/ask message:<文字> [fresh]", "和這台 Bot 聊天；可選擇開啟新對話。"),
    ("/chatwatch action:start", "在目前聊天室開啟主動接話。`action:status` 查看，`action:stop` 關閉；`action:judge` 可調整判斷模式。需要「管理頻道」。"),
    ("/chatmodel [mode]", "按頻道選擇 OpenAI、Gemini 或 DeepSeek；`mode:auto` 恢復預設，`mode:status` 查看。切換需要「管理頻道」。"),
    ("/chatvoice action:<start/status/stop> [mode]", "邀請 Bot 在語音頻道的內建聊天室接你的文字；AI 聊天預設靜音，不收聽語音。"),
    ("訊息右鍵／長按 → 應用程式", "在機器人回覆上選擇靜音、恢復放送或不是和你講話!。語音喚醒可朗讀回覆，手動靜音仍有效。"),
    ("/geminiquota", "查看模型用量與主動接話額度。"),
)
MEMORY = (
    ("/chatprofile", "私下查看熟悉度、好感度與最近變動。"),
    ("/chatmemory action:<操作>", "`list/save/clear` 管理長期記憶；`recent` 查看短期對話；`events/open/timeline/episode/forget` 管理事件；`persona/persona_history/persona_reset` 查看或重設性格。"),
    ("/chatrecent", "查看短期對話與保留時間。"),
    ("/chatevents", "查看伺服器共享事件及最近進展。"),
    ("/chatpersona", "查看這台 Bot 的說話風格。"),
    ("/chatstickers [action]", "查看或修正貼圖／表情符號語意庫。"),
)


def help_embed(bot: commands.Bot, guild=None) -> discord.Embed:
    voice = getattr(bot, "service_role", "") == "voice-service"
    name = discord_address(bot, guild, identity=I401 if voice else U2501).name
    embed = discord.Embed(
        title=f"{name} · {'語音服務' if voice else '音樂與管理'}指令",
        color=discord.Color.blurple(),
    )
    groups = (
        ("音樂", MUSIC), ("管理", MODERATION), ("語音朗讀", SPEECH), ("文字翻譯", TRANSLATION),
        ("語音字幕", CAPTIONS), ("AI 聊天與監看", CHAT), ("聊天記憶", MEMORY),
    )
    for title, entries in groups:
        lines = [
            f"`{usage}` · {description}" for usage, description in entries
            if bot.tree.get_command(usage.split(maxsplit=1)[0][1:]) is not None
        ]
        if lines:
            embed.add_field(name=title, value="\n".join(lines), inline=False)
    if not voice:
        embed.add_field(name="動態語音", value="已設定入口時，加入入口頻道會建立專屬語音房；無人時自動刪除。", inline=False)
    if bot.tree.get_command("chatwatch") is None:
        extra = "" if voice else "，並勾選「啟用 U2501 的 AI 聊天」"
        embed.add_field(name="尚未啟用 AI 聊天",
                        value=f"在設定台開啟 AI 聊天並填寫任一模型金鑰{extra}。儲存後重啟 Bot，才會同步 `/chatwatch` 等指令。",
                        inline=False)
    embed.set_footer(text="/help · 在目前聊天室顯示這台 Bot 的指令")
    return embed


class Help(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.hybrid_command(name="help", description="在目前聊天室顯示這台機器人的指令說明。")
    async def help_command(self, ctx: commands.Context) -> None:
        await ctx.reply(embed=help_embed(self.bot, ctx.guild))


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Help(bot))
