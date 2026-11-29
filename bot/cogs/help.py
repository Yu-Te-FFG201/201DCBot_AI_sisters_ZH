from __future__ import annotations

import discord
from discord.ext import commands


MUSIC_MANAGEMENT_HELP = """音樂
`/join` - 讓音樂機器人加入你目前所在的語音頻道。
`/play query:<網址或搜尋文字>` - 將 YouTube/Bilibili 音訊加入播放清單。
`/stop` - 停止播放並清空播放清單。
`/skip` - 跳到下一首。
`/leave` - 離開語音頻道。
`/volume` - 查看目前音量。
`/volume percent:<0-100>` - 設定音樂音量。

管理
`/clear amount:<1-100>` - 批量刪除文字或語音頻道聊天的近期訊息，需要「管理訊息」權限。
`/clear amount:<1-100> user:<可選使用者>` - 只刪除指定使用者的近期訊息。

動態語音
加入指定入口語音頻道後，機器人會自動建立你的專屬臨時語音房。
專屬房間沒人時會自動刪除。

說明
`/help` - 在目前聊天室顯示音樂與管理指令。
"""

VOICE_SERVICE_HELP = """TTS
`/t text:<文字>` - 將文字轉成語音並播放，可用按鈕終止生成。
`/tauto mode:<模型> language:<語言>` - 啟用自動 TTS，模型提示清單與 `/t model:` 相同，另可選擇 Google 小姐。
`mode:Google 小姐` - 使用 Google TTS，不經 Voice Hub。
`language:中英` 是預設值；只有選擇 `language:日中英` 才會啟用日文。
`/tauto mode:off` - 關閉自動 TTS。
再次選擇其他模型或語言即可更新設定。

`/trtauto mode:<模型> language:<翻譯目標>` - 將後續訊息翻譯後，用指定聲線朗讀。
翻譯目標可選繁體中文、簡體中文、英文或日文。
`/trtauto mode:off` - 關閉翻譯自動 TTS。
`/tauto` 與 `/trtauto` 共用設定，後呼叫的模式會取代前一個。

語音字幕
`/transnow user:<使用者> language:<語言>` - 辨識指定使用者的語音，提供字幕與翻譯網頁。
辨識可選中文、英文、日文或自動偵測；你必須與指定使用者在同一語音頻道。
`/transstop user:<可選使用者>` - 結束字幕。留空會結束你啟用或自己的字幕。
使用者離開語音頻道時會自動結束。
`/transgroup user1:<必填> user2:<選填> user3:<選填> user4:<選填> language:<語言>` - 最多四人共用一個字幕網頁，依姓名與發話時間區分。
發起者與所有成員必須在同一個語音頻道；成員離開只結束該人的辨識。
`/transgroupstop` - 結束你啟用的群組字幕；管理員會結束本伺服器所有群組字幕。

翻譯
`/tr target:<語言> text:<文字>` - 翻譯文字。
`/trhelp` - 查看支援的翻譯語言縮寫。

聊天記憶
`/chatprofile` - 私下查看自己的熟悉度、好感度與最近好感變動。
`/chatmemory action:list/save/clear` - 查看、儲存或清除自己的長期記憶。
`/chatmemory action:recent page:<選填頁碼>` - 查看自己的短期對話、來源和剩餘保留時間。
`/chatmemory action:events/open/timeline/episode` - 查看共享事件；單件進展加上 `event_id`，`forget` 刪除事件。
`/chatmemory action:persona/persona_history/persona_reset` - 查看性格、調整紀錄或由管理伺服器者重設。
原 `/chatrecent`、`/chatevents`、`/chatpersona` 仍可使用。

說明
`/help` - 在目前聊天室顯示語音服務指令。
"""


class Help(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.hybrid_command(name="help", description="在目前聊天室顯示這台機器人的指令說明。")
    async def help_command(self, ctx: commands.Context) -> None:
        is_voice_service = getattr(self.bot, "service_role", "") == "voice-service"
        embed = discord.Embed(
            title="DC Sounder 語音服務指令" if is_voice_service else "DC Sounder 音樂與管理指令",
            description=VOICE_SERVICE_HELP if is_voice_service else MUSIC_MANAGEMENT_HELP,
            color=discord.Color.blurple(),
        )
        await ctx.reply(embed=embed)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Help(bot))
