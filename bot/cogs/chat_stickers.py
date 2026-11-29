"""Small private administration surface for the shared static-expression catalog."""
import discord

class StickerCommands:
    def __init__(self,chat):self.chat=chat

    async def dispatch(self,interaction,action,*,asset_id=None,kind='emoji',text=None,page=1):
        if action not in {'list','pending'} and not interaction.permissions.manage_channels:
            await interaction.response.send_message('管理貼圖庫需要「管理頻道」權限。',ephemeral=True);return
        catalog=self.chat.assets
        if asset_id is not None and not 0<asset_id<2**63:
            await interaction.response.send_message('貼圖 ID 不正確。',ephemeral=True);return
        if action=='learn':
            await interaction.response.defer(ephemeral=True,thinking=True)
            result=await self.chat.asset_learning.learn(interaction.guild,interaction.channel,interaction.user,kind=kind,ident=asset_id)
            await interaction.followup.send(result,ephemeral=True,allowed_mentions=discord.AllowedMentions.none());return
        if action in {'correct','meaning','forget'}:
            if asset_id is None or (action!='forget' and not text):result='請提供 asset_id、kind，以及更正文字 text。'
            elif action=='forget':
                ok=catalog.forget(interaction.guild,kind,asset_id,destination=interaction.channel,member=interaction.user)
                result='已移除描述／群內用法並忽略這張圖；可用 correct 重新建立。' if ok else '找不到你可管理的貼圖。'
            else:
                ok=catalog.correct(interaction.guild,kind,asset_id,text,destination=interaction.channel,member=interaction.user,meaning=action=='meaning',source_id=getattr(interaction,'id',0))
                result='已保存人工修正。' if ok else '找不到你可管理的貼圖，或來源權限不符。'
        else:
            rows=catalog.listing(interaction.guild,destination=interaction.channel,member=interaction.user,
                                 state={'pending','failed','building'} if action=='pending' else None)
            total=max(1,(len(rows)+3)//4);page=min(page,total)
            lines=[f'貼圖語意庫 · {page}/{total} 頁 · 建庫滾動24小時剩 {self.chat.asset_learning.remaining()}/2 次API嘗試']
            labels={'pending':'待辨識','building':'建庫中','failed':'失敗，待手動重試','ready':'可用','unsupported':'動畫未支援','ignored':'已忽略'}
            for row in rows[(page-1)*4:page*4]:
                line=f"• {row['kind']} `{row['asset_id']}` · {discord.utils.escape_markdown(row['name'])} · {labels.get(row['state'],'未知')}"
                if row['description']:line+='\n'+discord.utils.escape_markdown(row['description'][:100])
                if row.get('description_unavailable'):line+='\n人工描述來源未確認或不可見，未顯示；可由有權限的管理員重新 correct。'
                meaning=catalog.db.execute('SELECT meaning,source_channel_id FROM chat_asset_meanings WHERE guild_id=? AND kind=? AND asset_id=?',(interaction.guild_id,row['kind'],row['asset_id'])).fetchone()
                if meaning:
                    from bot.services.source_visibility import can_use_sources
                    if can_use_sources(interaction.guild,[meaning[1]],destination=interaction.channel,member=interaction.user):line+='\n群內用法：'+discord.utils.escape_markdown(meaning[0][:80])
                line+=f" · [來源](https://discord.com/channels/{interaction.guild_id}/{row['source_channel_id']}/{row['source_message_id']})"
                lines.append(line)
            if not rows:lines.append('尚無可見資料。先貼出靜態表情／PNG貼圖即可入列；背景會在權限及共用建庫額度允許時解析。')
            result='\n'.join(lines)
        await interaction.response.send_message(result[:1900],ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
