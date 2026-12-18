"""Shared private UI handlers for the unified memory command and legacy aliases."""
from __future__ import annotations
from bot.services.interaction_memory import describe_interaction
from math import ceil
from typing import Literal
import discord
from discord import app_commands
from bot.services.adaptive_persona import TRAITS
from bot.services.chat_config import EVENT_STATUS
from bot.services.chat_identity import get_identity
from bot.services.chat_text import event_change_line
from bot.services.source_visibility import can_use_sources

MemoryAction = Literal[
    "list", "save", "clear", "recent",
    "events", "open", "timeline", "episode", "forget",
    "persona", "persona_history", "persona_reset",
    "experiences",
    "semantic", "people",
]


class MemoryCommands:
    def __init__(self, chat):
        self.chat = chat

    @property
    def bot_name(self):
        return get_identity(getattr(self.chat, 'bot', None)).name

    async def dispatch(self, interaction, action: MemoryAction, *, text=None, page=1, event_id=None):
        if action in {"list", "save", "clear"}:
            await self.long_term(interaction, action, text)
        elif action == 'people':
            await self.people(interaction, page)
        elif action == "recent":
            await self.recent(interaction, page)
        elif action == 'experiences':
            await self.experiences(interaction,page)
        elif action == 'semantic':
            await self.semantic(interaction,page)
        elif action in {"events", "open", "timeline", "episode", "forget"}:
            await self.events(interaction, "list" if action == "events" else action, event_id)
        elif action in {"persona", "persona_history", "persona_reset"}:
            await self.persona(interaction, {"persona": "status", "persona_history": "history", "persona_reset": "reset"}[action])
        else:
            await interaction.response.send_message("請從選單選擇記憶操作。", ephemeral=True)

    async def people(self, interaction, page=1):
        identities = self.chat.identities
        guild, destination, member = interaction.guild, interaction.channel, interaction.user
        names = identities.visible(guild, destination=destination, member=member)
        aliases = identities.visible_aliases(guild, destination=destination, member=member)
        rows = [(source, target, name, introducer, channel)
                for target, name, introducer, channel, source, _, _ in names]
        rows.extend((entry.source_message_id, entry.target_id, f'稱呼「{entry.alias}」→ {entry.target_name}',
                     entry.introducer_id, entry.channel_id) for entry in aliases)
        rows.sort(key=lambda row: row[0], reverse=True)
        total = max(1, ceil(len(rows)/8))
        page = min(page, total)
        scope = '（兩姊妹共用）' if getattr(self.chat, 'shared_people', None) is not None else ''
        lines = [f'人物記憶{scope} · 第 {page}/{total} 頁']
        for source, target, name, introducer, channel in rows[(page-1)*8:page*8]:
            lines.append(f'• {discord.utils.escape_markdown(name)} · Discord ID `{target}` · 介紹者 `{introducer}`\n'
                         f'[來源](https://discord.com/channels/{interaction.guild_id}/{channel}/{source})')
        await interaction.response.send_message('\n'.join(lines)[:1900], ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none())

    async def semantic(self,interaction,page=1):
        docs=self.chat.recall.index.candidates(interaction.guild_id,interaction.user.id,
                                               guild=interaction.guild,member=interaction.user)
        total=max(1,ceil(len(docs)/8));page=min(page,total)
        model=self.chat.semantic_history
        signature=getattr(model,'model_signature',None)
        ready=sum(d.vector is not None and d.embedding_model==signature for d in docs) if isinstance(signature,str) else 0
        lines=[f'可見記憶片段 {len(docs)} 筆，本機向量就緒 {ready} 筆。\n對話保留 7 天；共同經歷沿原期限。來源不可見時不召回。']
        for doc in docs[(page-1)*8:page*8]:
            source=next((s for s in doc.sources if s.message_id>0),None)
            link=f' · [接話點](https://discord.com/channels/{doc.guild_id}/{source.channel_id}/{source.message_id})' if source else ''
            kind='對話' if doc.kind=='conversation' else '經歷'
            lines.append(f'**#{doc.id} {kind}** · <t:{int(doc.observed_at)}:R> · <t:{int(doc.expires_at)}:R>到期{link}\n'
                         +discord.utils.escape_markdown(doc.text[:180]))
        if not docs:lines.append('目前沒有可查看的跨日記憶；成功聊天後會在本機建立索引。')
        await interaction.response.send_message(embed=discord.Embed(title=f'跨日語意記憶 · {page}/{total} 頁',
                                               description='\n\n'.join(lines)[:4096]),ephemeral=True,
                                               allowed_mentions=discord.AllowedMentions.none())

    async def experiences(self, interaction, page=1):
        entries = [entry for entry in self.chat.experiences.entries(interaction.guild_id,interaction.user.id)
                   if can_use_sources(interaction.guild,entry.source_channel_ids,member=interaction.user)]
        pages = max(1,ceil(len(entries)/8))
        page = min(page,pages)
        lines = []
        for entry in entries[(page-1)*8:page*8]:
            sources = self.chat.experiences.sources(entry.id,guild_id=interaction.guild_id,user_id=interaction.user.id)
            source = next((r for r in reversed(sources) if r['display_message_id']),None)
            link = (f" · [來源](https://discord.com/channels/{interaction.guild_id}/{source['channel_id']}/{source['display_message_id']})"
                    if source else ' · 來源指令尚無訊息連結')
            status = {'ongoing':'進行中','resolved':'已解決','cancelled':'已取消'}[entry.status]
            lines.append(f"**#{entry.id} {discord.utils.escape_markdown(entry.topic)} · {status}**\n"
                         f"{discord.utils.escape_markdown(entry.summary[:220])}\n"
                         + (f"互動解讀（暫定）：{describe_interaction(entry.interaction, bot_name=self.bot_name)}\n" if entry.interaction else '')
                         + f"<t:{int(entry.updated_at)}:R>更新 · <t:{int(entry.expires_at)}:R>到期{link}")
        body = '\n\n'.join(lines) or f'目前沒有你可查看的共同經歷。有值得留下的互動時，{self.bot_name} 會沿用聊天回覆整理。'
        embed=discord.Embed(title=f'與 {self.bot_name} 的共同經歷 · {page}/{pages} 頁',description=body[:4096])
        await interaction.response.send_message(embed=embed,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def recent(
        self, interaction: discord.Interaction, page: app_commands.Range[int, 1, 8] = 1,
    ) -> None:
        now = self.chat.history.clock()
        visible_rows = self.chat.history.recent_history(interaction.user, now=now)
        if not visible_rows:
            await interaction.response.send_message(
                "目前沒有你在這個伺服器可查看、尚未到期的短期對話。\n"
                f"和 {self.bot_name} 聊天後就會保存。Discord 頻道歷史搜尋和長期記憶另外運作。",
                ephemeral=True,
            )
            return
        message_id, encoded, expires_at, is_current, source_channel_id, history = visible_rows[0]
        pages = []
        for turn in history:
            label = "你" if turn.get("role") == "user" else self.bot_name
            parts = [
                part["text"] for part in turn.get("parts", [])
                if isinstance(part.get("text"), str) and not part["text"].startswith("發話者：")
            ]
            text = "\n".join(parts).strip()
            if text:
                pages.append(f"**{label}** · <#{turn['source_channel_id']}>\n{text}")
        total = max(1, len(pages))
        if page > total:
            await interaction.response.send_message(
                f"這段對話目前有 {total} 頁，請用 `/memory action:recent page:{total}` 查看最後一頁。", ephemeral=True,
            )
            return
        remaining = max(0, ceil(expires_at - now))
        hours, rest = divmod(remaining, 3600)
        minutes, seconds = divmod(rest, 60)
        source = "這段是 /ask 目前會接續的對話。" if is_current else "這段可回覆原訊息接續；/ask 目前尚未選定對話。"
        detail = (
            f"{source}\n還會保留 **{hours} 小時 {minutes} 分 {seconds} 秒**"
            f"（<t:{int(expires_at)}:F> 到期）。\n"
            f"[跳到接話點](https://discord.com/channels/{interaction.guild_id}/{source_channel_id}/{message_id})\n\n"
            f"{pages[page - 1] if pages else '這個接話點尚無問答內容。'}"
        )
        embed = discord.Embed(title="你在本伺服器的短期對話", description=detail[:4096])
        links = [
            f"<#{origin}> · [接話點](https://discord.com/channels/{interaction.guild_id}/{origin}/{anchor_id})"
            f" · <t:{int(expiry)}:R>到期"
            for anchor_id, _, expiry, _, origin, _ in visible_rows
        ]
        embed.add_field(name="最近保存的接話點", value="\n".join(links), inline=False)
        embed.set_footer(text=f"第 {page} / {total} 頁 · 用 /memory action:recent page:頁碼 翻頁 · 資料來自 SQLite")
        await interaction.response.send_message(embed=embed, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    async def events(
        self, interaction: discord.Interaction, action: Literal["list", "open", "episode", "timeline", "forget"] = "list",
        event_id: int | None = None,
    ) -> None:
        guild_id, channel_id = interaction.guild_id, interaction.channel_id
        event = self.chat.events.get(guild_id, channel_id, event_id) if event_id is not None else None
        if event is not None and not self.chat.shared_event_visible(event, interaction.guild, member=interaction.user):
            event = None
        if action == "forget":
            if event is None:
                result = "請提供你可查看的伺服器事件編號，可用 `/memory action:events` 查詢。"
            elif not interaction.permissions.manage_guild and not (
                (sources := tuple(self.chat.events.source_channels(guild_id, event.id))) and all(
                    (channel := interaction.guild.get_channel_or_thread(source)) is not None
                    and channel.permissions_for(interaction.user).manage_channels for source in sources)
            ):
                result = "移除共享事件需要管理伺服器，或具有各來源頻道的「管理頻道」權限。"
            elif self.chat.events.forget(guild_id, channel_id, event.id):
                result = f"已移除本伺服器的事件 #{event.id} 和相關進展。"
            else:
                result = "找不到本伺服器的這個事件。"
            await interaction.response.send_message(result, ephemeral=True)
            return
        if action == "episode":
            if event is None:
                await interaction.response.send_message(
                    "請提供你可查看的伺服器事件編號，可用 `/memory action:events` 查詢。", ephemeral=True,
                )
                return
            lines = [
                f"#{event.id} {event.title}" + (f" · {event.event_date}" if event.event_date else ""),
                f"時間 {event.time or '待確認'}｜地點 {event.place or '待確認'}｜{EVENT_STATUS.get(event.status, '進行中')}",
                f"最新來源 <#{event.source_channel_id}> · [原訊息](https://discord.com/channels/{guild_id}/{event.source_channel_id}/{self.chat.events.source_message_id(guild_id, event.source_message_id)})",
            ]
            if event.notes:
                lines.append(event.notes)
            lines.extend(event_change_line(change, guild_id, channel_id,
                                           source_message_id=self.chat.events.source_message_id(guild_id, change.source_message_id))
                         for change in reversed(
                self.chat.events.timeline(guild_id, channel_id, limit=5, event_id=event.id)
            ))
        elif action == "open":
            lines = []
            for event in [item for item in self.chat.events.open_events(guild_id, channel_id, limit=30)
                          if self.chat.shared_event_visible(item, interaction.guild, member=interaction.user)][:5]:
                missing = [label for label, value in (("時間", event.time), ("地點", event.place)) if not value]
                pending = "、".join(missing) or "安排"
                lines.append(f"• #{event.id} {event.title}" + (f" · {event.event_date}" if event.event_date else "") + f" · {pending}待確認 · <#{event.source_channel_id}>")
            if not lines:
                lines.append("目前沒有待確認的事件。")
        elif action == "timeline":
            visible_ids = {item.id for item in self.chat.events.recent(guild_id, channel_id, limit=100)
                           if self.chat.shared_event_visible(item, interaction.guild, member=interaction.user)}
            lines = [event_change_line(change, guild_id, channel_id,
                                       source_message_id=self.chat.events.source_message_id(guild_id, change.source_message_id))
                     for change in self.chat.events.timeline(guild_id, channel_id, limit=100)
                     if change.event_id in visible_ids][:5]
        else:
            lines = []
            for event in [item for item in self.chat.events.recent(guild_id, channel_id)
                          if self.chat.shared_event_visible(item, interaction.guild, member=interaction.user)][:5]:
                details = "｜".join(value for value in (event.event_date, event.time, event.place, EVENT_STATUS.get(event.status)) if value)
                lines.append(f"• #{event.id} {event.title} · {details or '細節待補'} · <#{event.source_channel_id}> "
                             f"[原訊息](https://discord.com/channels/{guild_id}/{event.source_channel_id}/{self.chat.events.source_message_id(guild_id, event.source_message_id)})")
        result = "\n".join(lines) or "目前沒有你可查看的伺服器事件紀錄。"
        await interaction.response.send_message(result[:1900], ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


    async def persona(
        self, interaction: discord.Interaction, action: Literal["status", "history", "reset"] = "status",
    ) -> None:
        if action == "reset":
            if not interaction.permissions.manage_guild:
                await interaction.response.send_message("重設性格需要「管理伺服器」權限。", ephemeral=True)
                return
            self.chat.persona.reset(interaction.guild_id)
            result = "已恢復預設表達偏好。"
        elif action == "history":
            rows = self.chat.state.execute(
                "SELECT changes.trait,old_value,new_value,changed_at,COALESCE(p.signals,0),COALESCE(p.people,0) "
                "FROM adaptive_persona_changes AS changes LEFT JOIN adaptive_persona_promotions AS p ON p.change_id=changes.id "
                "WHERE guild_id = ? ORDER BY changes.id DESC LIMIT 10", (interaction.guild_id,),
            ).fetchall()
            result = "\n".join(f"{TRAITS[key][0]}：{old} → {new} · <t:{int(at)}:R>"
                               + (f" · 累積 {count} 次反應／{people} 人" if count else "")
                               for key, old, new, at, count, people in rows) or "目前還沒有長期常態調整紀錄。"
        else:
            traits, revision = self.chat.persona.snapshot(interaction.guild_id)
            result = f"{self.bot_name} 本伺服器的長期常態（版本 {revision}，0 低 → 4 高）\n" + "\n".join(
                f"{label}：{traits[key]} / 4" for key, (label, _) in TRAITS.items()
            )
            effective = self.chat.persona.effective(interaction.guild_id, interaction.user.id)
            result += "\n\n目前對你的情境語氣（會衰減，不影響其他人）：\n" + "\n".join(
                f"{label}：{effective[key]:.2f} / 4" for key, (label, _) in TRAITS.items()
            )
            trends = self.chat.persona.trends(interaction.guild_id)
            result += "\n\n近期反應累積：" + ("、".join(
                f"{TRAITS[key][0]} {data['count']} 次／{data['people']} 人" for key,data in trends.items()
            ) or "目前沒有待評估訊號")
            result += "\n短期偏移約 10 分鐘減半；長期需多次一致反應，每次最多一項一級、至少間隔 15 分鐘。"
        await interaction.response.send_message(result, ephemeral=True)


    async def long_term(
        self, interaction: discord.Interaction, action: Literal["save", "list", "clear"],
        text: app_commands.Range[str, 1, 160] | None = None,
    ) -> None:
        scope = (interaction.guild_id, interaction.user.id)
        if action == "save":
            result = self.chat.remember(*scope, text or "")
        elif action == "clear":
            self.chat.personal_memory.clear(*scope)
            self.chat.consolidation.clear(*scope)
            self.chat.experiences.clear(*scope)
            self.chat.recall.clear(*scope)
            result = "已清除你在本伺服器的長期記憶、共同經歷及跨日語意記憶。"
        else:
            entries = self.chat.visible_personal_entries(*scope,member=interaction.user)
            labels = {1: "低", 2: "一般", 3: "高"}
            lines = []
            for index, entry in enumerate(entries, 1):
                marker = "固定" if entry.pinned else labels[entry.priority]
                expiry = "" if entry.pinned else f" · <t:{int(entry.expires_at)}:R>到期"
                sources=self.chat.consolidation.sources(*scope,entry.fact) if not entry.pinned else []
                origin=''
                if sources:
                    source=sources[-1]
                    rounds=len({s['round_key'] for s in sources})
                    origin=f" · 歷史整理／{rounds} 輪支持 [來源](https://discord.com/channels/{scope[0]}/{source['channel_id']}/{source['message_id']})"
                lines.append(f"{index}. 【{marker}】{entry.fact}\n　{entry.reason}{expiry}{origin}")
            result = "\n".join(lines) if lines else "目前沒有已儲存的長期記憶。"
            result += '\n共同經歷可用 `/memory action:experiences` 查看（依來源權限顯示）。'
            if len(result) > 1900:
                await interaction.response.send_message(
                    embed=discord.Embed(description=result[:4096]), ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return
        await interaction.response.send_message(result, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

