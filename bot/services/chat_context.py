"""Assemble authorized context; Discord command registration stays in the Cog."""
from __future__ import annotations

import logging
from time import time

import discord

from bot.runtime.workers import WorkerBusyError, run_blocking
from bot.services.chat_config import (
    HISTORY_SECONDS,
    RECENT_AUTHOR_LIMIT,
    RECENT_CHANNEL_SCAN_LIMIT,
    VOICE_HISTORY_LIMIT,
    WATCH_SCAN_LIMIT,
)
from bot.services.chat_text import compact_recent_lines, speaker_name
from bot.services.group_working_memory import format_group_working_memory, working_entry
from bot.services.recent_bot_context import bot_history_entry, format_bot_context
from bot.services.recent_self_context import OwnReplyChain, format_self_context
from bot.services.round_runtime import round_history, stage
from bot.services.sticker_catalog import asset_refs

LOGGER = logging.getLogger(__name__)


class ChatContext:
    def __init__(self, chat, *, clock=time, logger=LOGGER):
        self.chat = chat
        self.clock = clock
        self.logger = logger

    def chat_context(self, guild_id: int, channel_id: int, user_id: int, *, include_memories: bool = True,
                     member=None,personal_snapshot=None) -> str:
        invite = self.chat.voice_invites.get(guild_id)
        sections = []
        if invite and invite.ready and invite.channel_id == channel_id and invite.recent_messages:
            sections.append("過往訊息（由舊到新）：\n" + invite.recent_messages)
        guild=getattr(member,'guild',None)
        destination=guild.get_channel_or_thread(channel_id) if guild else None
        entries=self.chat.visible_personal_entries(guild_id,user_id,member=member,destination=destination) if include_memories else []
        if personal_snapshot is not None and include_memories:
            personal_snapshot.update(self.chat.long_memory_snapshot(guild_id,user_id,entries))
        memories=[(entry.fact if self.chat.personal_memory.confidence.details(guild_id,user_id,entry.fact)["status"] == "trusted"
                   else "[待審核，僅供詢問確認] " + entry.fact) for entry in entries]
        if memories:
            sections.append("這位發話者已儲存的記憶：\n" + "\n".join(memories))
        profile = self.chat.familiarity.profile(guild_id, user_id)
        _, relationship, _ = self.chat.relationships.profile(guild_id, user_id)
        sections.append(f"與目前發話者的相處狀態：{relationship}。只影響語氣，不影響回答品質、權限或額度。不要提分數。")
        if profile.exchanges:
            sections.append(
                f"本伺服器互動熟悉度：{profile.label}。只用於調整語氣，別提統計或假裝有未發生的共同經歷。"
            )
        return "\n\n".join(sections)

    async def explicit_chat_context(
        self, guild_id: int, channel: discord.abc.Messageable, user_id: int, before: discord.abc.Snowflake,
        *, include_recent: bool = True, selection_prompt: str | None = None,
        include_personal_memories: bool = True, evidence: dict | None = None,
        member=None,personal_snapshot=None, visual_refs=None,
    ) -> str:
        with stage('context'):
            context = self.chat.chat_context(guild_id, channel.id, user_id, include_memories=include_personal_memories,
                                        member=member,personal_snapshot=personal_snapshot)
            if not include_recent:
                return context

            lines = []
            bot_entries = []
            own_entries = []
            user_entries = {}
            working_entries = []
            cutoff = self.clock() - HISTORY_SECONDS
            scan_limit = WATCH_SCAN_LIMIT if selection_prompt is not None else RECENT_CHANNEL_SCAN_LIMIT
            try:
                async for entry in round_history(channel, limit=scan_limit, before=before, oldest_first=False):
                    if entry.created_at.timestamp() <= cutoff:
                        break
                    if entry.channel.id != channel.id or entry.id >= before.id:
                        continue
                    if entry.author.id == self.chat.bot.user.id and not entry.webhook_id:
                        own_entries.append(entry)
                        if evidence is not None:
                            evidence[entry.id] = self.chat.context_evidence(entry, is_bot=True)
                            if self.chat.status_replies.is_notice(entry.id,guild_id,channel.id):
                                evidence[entry.id]['kind'] = 'status'
                        continue
                    bot_entry = bot_history_entry(entry, self.chat.bot.user.id)
                    if bot_entry is not None:
                        bot_entries.append(bot_entry)
                    if entry.author.bot or entry.webhook_id:
                        continue
                    if visual_refs is not None:visual_refs.extend(asset_refs(entry))
                    working = working_entry(entry, channel_id=channel.id, before_id=before.id, cutoff=cutoff)
                    if working is not None:
                        working_entries.append(working)
                        if evidence is not None:
                            evidence[entry.id] = self.chat.context_evidence(entry)
                    if entry.author.id != user_id or not entry.content.strip():
                        continue
                    user_entries[entry.id] = entry
                    if selection_prompt is not None or len(lines) < RECENT_AUTHOR_LIMIT:
                        lines.append(" ".join(entry.clean_content.split())[:180])
            except discord.HTTPException as exc:
                self.logger.warning("I-401 unable to read recent chat in channel %s: HTTP %s", channel.id, exc.status)
            if selection_prompt is not None:
                candidates = list(dict.fromkeys(line[:160] for line in lines))[5:]
                scores = None
                if candidates and self.chat.semantic_history is not None:
                    async with self.chat.semantic_lock:
                        if self.chat.semantic_history is not None:
                            try:
                                scores = await run_blocking('semantic', self.chat.semantic_history.scores, selection_prompt, candidates)
                            except WorkerBusyError:
                                self.logger.warning("Local semantic workers busy; using keyword ranking this round")
                            except Exception:
                                self.logger.exception("Local semantic history search failed; using keyword ranking")
                                self.chat.semantic_history = None
                lines = compact_recent_lines(lines, selection_prompt, scores)
            sections = [context] if context else []
            if lines:
                sections.append("目前發話者在這個頻道的近期過往訊息（由舊到新）：\n" + "\n".join(reversed(lines)))
            bot_context = format_bot_context(bot_entries, selection_prompt or "")
            if bot_context:
                sections.append(bot_context)
            # Own error replies are absent from successful chat snapshots. Recover them
            # from Discord, but only when the reply target/saved snapshot proves ownership.
            owned_ids = set()
            if own_entries:
                ids = [entry.id for entry in own_entries]
                owned_ids = {row[0] for row in self.chat.state.execute(
                    'SELECT message_id FROM chat_turns WHERE guild_id=? AND channel_id=? AND user_id=? '
                    'AND expires_at>? AND message_id IN ('+','.join('?' for _ in ids)+')',
                    (guild_id,channel.id,user_id,self.clock(),*ids),
                )}
                owned_ids.update(self.chat.status_replies.owned_ids(guild_id,channel.id,user_id,ids))
            chains = []
            for entry in own_entries:
                reference = getattr(entry,'reference',None)
                parent_id = getattr(reference,'message_id',None)
                parent = user_entries.get(parent_id)
                if parent is None:
                    resolved = getattr(reference,'resolved',None)
                    if (isinstance(resolved,discord.Message) and resolved.author.id==user_id
                            and not resolved.author.bot and not resolved.webhook_id
                            and resolved.channel.id==channel.id and resolved.id<entry.id
                            and resolved.created_at.timestamp()>cutoff):
                        parent = resolved
                if parent is None and entry.id not in owned_ids:
                    continue
                text = getattr(entry,'clean_content',entry.content).strip()
                if text:
                    chains.append(OwnReplyChain(entry.id,parent.id if parent else None,
                                               parent.clean_content if parent else '',text))
            shown_sources = {}
            own_context = format_self_context(chains,shown_sources=shown_sources,bot_name=self.chat.identity.name)
            if own_context:
                sections.append(own_context)
            group_context = format_group_working_memory(
                working_entries, current_user_id=user_id, prompt=selection_prompt or '',
                reply_to_id=getattr(getattr(before,'reference',None),'message_id',None),
                shown_sources=shown_sources,
            )
            if group_context:
                sections.append(group_context)
            result = "\n\n".join(sections)
            if evidence is not None:
                # Only messages actually shown in this invocation can support a recollection.
                for source_id in list(evidence):
                    if source_id not in shown_sources or not evidence[source_id]['text'].strip():
                        del evidence[source_id]
                    else:
                        evidence[source_id]['text'] = shown_sources[source_id]
            return result

    async def read_voice_history(self, channel: discord.VoiceChannel) -> str:
        lines = []
        try:
            async for entry in channel.history(limit=VOICE_HISTORY_LIMIT):
                if entry.content.strip() and not entry.author.bot and not entry.webhook_id:
                    author = speaker_name(entry.author)
                    content = " ".join(entry.clean_content.split())[:140]
                    lines.append(f"{author}：{content}")
        except discord.HTTPException as exc:
            self.logger.warning("I-401 unable to read voice text history in %s: HTTP %s", channel.id, exc.status)
        return "\n".join(reversed(lines))
