from __future__ import annotations

import discord
from discord.ext import commands

from bot.services.chat_identity import I401, U2501, discord_address


def help_embed(bot: commands.Bot, guild=None, *, permissions=None, maintainer=False) -> discord.Embed:
    voice = getattr(bot, "service_role", "") == "voice-service"
    name = discord_address(bot, guild, identity=I401 if voice else U2501).name
    embed = discord.Embed(title=f"{name} · {'語音服務' if voice else '音樂與管理'}指令",
                          color=discord.Color.blurple())

    def field(name, command, lines):
        if bot.tree.get_command(command) is not None:
            embed.add_field(name=name, value="\n".join(lines), inline=False)

    manage_channels = bool(permissions and permissions.manage_channels)
    manage_guild = bool(permissions and permissions.manage_guild)
    field("基本", "help", ["`/help` 顯示本機器人指令。"])
    field("音樂", "play", [
        "`/play query` 點歌 · `/join` 加入語音",
        "`/skip` 下一首 · `/volume [percent]` 音量",
        "`/stop` 停止並清空 · `/leave` 離開（目前點歌者、DJ 或頻道管理者）",
        "播放控制須與 Bot 同頻道。音量查詢不限頻道。"])
    if permissions and permissions.manage_messages:
        field("訊息管理", "clear", ["`/clear amount` 或 `/clear minutes`，可指定 user；大量清除須 confirm。"])
    field("朗讀", "t", ["`/t text [model] [accent]` 單次朗讀。"])
    field("自動朗讀", "tauto", [
        "`/tauto action:start [mode] [language] [accent]` 原文朗讀（中英或日中英）",
        "`/tauto action:translate [mode] [language]` 翻譯朗讀（繁中、簡中、英、日）",
        "`/tauto action:stop` 關閉 · `/tauto action:status` 查看"])
    translation = bot.get_cog("Translate")
    if translation and bot.tree.get_command("tr") is not None:
        from bot.cogs.translate import build_language_help
        lines = build_language_help("/", translation.language_options()).splitlines()
        chunks = ["`/tr target text` 翻譯，target 可搜尋語言名稱或縮寫。"]
        for line in lines:
            if len(chunks[-1]) + len(line) + 1 > 1000:
                chunks.append(line)
            else:
                chunks[-1] += "\n" + line
        for index, chunk in enumerate(chunks):
            embed.add_field(name="翻譯" if not index else "翻譯語言（續）", value=chunk, inline=False)
    field("即時字幕", "caption", [
        "`/caption action:start [user] [language]` 開啟本人或指定成員字幕",
        "`/caption action:group user [user2…4] [language]` 最多四人",
        "`/caption action:stop [user]` 結束個人字幕 · `/caption action:groupstop` 結束群組",
        "須在同一語音頻道，被辨識者須同意；字幕連結私下傳送，結束後失效。"])
    field("語音喚醒", "voicewake", [
        "`/voicewake action:status/trial/label` 查詢、試叫、標註本人",
        "`/voicewake action:start mode:chat/transcribe/wake` 啟動（管理頻道）",
        "`/voicewake action:stop` 停止（發起者或管理頻道）",
        *(["`/voicewake action:export` 匯出報告"] if maintainer else []),
        "喚醒詞：嘿／OK 四零一、二五零一。"])
    field("AI 聊天", "ask", ["`/ask message [fresh]` 聊天或新對話", "`/profile` 私下查看互動資料", "`/chatvoice action:start/status/stop [mode]` 語音聊天室接話",
        "訊息右鍵功能：靜音、恢復放送、不是和你講話!"])
    memory = ["`/memory action:list/save/clear` 個人長期記憶", "`/memory action:recent` 短期對話 · `/memory action:people` 人物 · `/memory action:experiences` 經歷",
              "`/memory action:events/open/timeline/episode` 共享事件", "`/memory action:persona/history` 查看人格",
              "儲存填 text；查看單一事件填 event_id；分頁查詢可填 page。"]
    if manage_channels or manage_guild:
        memory.append("`/memory action:forget event_id confirm:True` 移除事件（須所有來源頻道管理權或管理伺服器）")
    if manage_guild:
        memory.append("`/memory action:reset confirm:True` 重設人格")
    if maintainer:
        memory.append("`/memory action:semantic` 語意記憶診斷")
    field("記憶", "memory", memory)
    ai = ["`/ai action:model` 查看模型 · `/ai action:watch` 接話狀態",
          "`/ai action:stickers/stickers_pending` 查看貼圖語意"]
    if manage_channels:
        ai.extend(["`/ai action:watch_start/watch_stop` 開關接話",
                   "`/ai action:watch_judge_active/watch_judge_shadow/watch_judge_off` 判斷模式",
                   "`/ai action:model_auto/model_openai/model_gemini/model_deepseek` 切換模型"])
    if manage_guild:
        ai.append("`/ai action:stickers_learn/stickers_correct/stickers_meaning/stickers_forget` 維護貼圖，可填 asset_id、kind、text")
    if maintainer:
        ai.append("`/ai action:quota` 模型用量與維運資訊")
    field("AI 管理", "ai", ai)
    if not voice:
        embed.add_field(name="動態語音", value="加入已設定的入口，建立專屬語音房；無人時自動刪除。", inline=False)
    if bot.tree.get_command("ai") is None:
        extra = "" if voice else "，並勾選「啟用 U2501 的 AI 聊天」"
        embed.add_field(name="尚未啟用 AI 聊天",
                        value=f"在設定台開啟 AI 聊天並填寫任一模型金鑰{extra}。儲存後重啟 Bot，才會同步 `/ai` 等指令。",
                        inline=False)
    embed.set_footer(text="依目前 Bot 與你的使用權限顯示")
    return embed


class Help(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.hybrid_command(name="help", description="顯示本機器人指令與使用權限。")
    async def help_command(self, ctx: commands.Context) -> None:
        permissions = ctx.channel.permissions_for(ctx.author) if ctx.guild else None
        embed = help_embed(self.bot, ctx.guild, permissions=permissions,
                           maintainer=await self.bot.is_owner(ctx.author))
        await ctx.reply(embed=embed, ephemeral=ctx.interaction is not None)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Help(bot))
