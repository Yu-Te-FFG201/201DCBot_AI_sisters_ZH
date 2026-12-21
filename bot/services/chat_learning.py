"""Validate and apply source-backed learning through the existing repositories."""
from __future__ import annotations

import logging
from time import time

import discord

from bot.runtime.workers import run_blocking
from bot.services.chat_config import MEMORY_LENGTH
from bot.services.chat_types import EventRequest
from bot.services.event_cues import extract_event_cues
from bot.services.event_memory import Event as ChatEvent, EventChange, rank_events
from bot.services.memory_attribution import validate_candidate
from bot.services.person_alias_request import ALIAS_REQUIRES_MESSAGE, parse_alias_request
from bot.services.round_runtime import stage
from bot.services.source_visibility import can_use_sources

LOGGER = logging.getLogger(__name__)


class ChatLearning:
    def __init__(self, chat, *, clock=time, logger=LOGGER):
        self.chat = chat
        self.clock = clock
        self.logger = logger

    def request_source_channels(self,request):
        if request is None:
            return []
        channels={request.channel_id}
        channels.update(request.long_memory_channels)
        channels.update(request.identity_channels)
        channels.update(request.visual_channels)
        for candidate in request.consolidation_candidates:
            for support in candidate.supports:
                channels.update(support.source_channels)
        for document in request.recall_documents:
            channels.update(document.source_channel_ids)
        for entry in request.experience_candidates:
            channels.update(entry.source_channel_ids)
        for event in request.candidates:
            channels.update(self.chat.events.source_channels(request.guild_id,event.id))
        return sorted(channels)

    def event_capture_enabled(self, guild_id: int, channel_id: int) -> bool:
        invite = self.chat.voice_invites.get(guild_id)
        return channel_id in self.chat.proactive_channels or bool(invite and invite.ready and invite.channel_id == channel_id)

    def shared_event_visible(
        self, event: ChatEvent, guild: discord.Guild, *, destination=None, member=None,
    ) -> bool:
        return can_use_sources(
            guild, self.chat.events.source_channels(guild.id, event.id), destination=destination, member=member,
        )

    def shared_event_candidates(self, guild_id: int, channel_id: int, *, limit: int = 30) -> list[ChatEvent]:
        guild = self.chat.bot.get_guild(guild_id)
        destination = guild.get_channel_or_thread(channel_id) if guild else None
        if destination is None:
            return []
        return [event for event in self.chat.events.recent(guild_id, channel_id, limit=limit)
                if self.chat.shared_event_visible(event, guild, destination=destination)]

    def event_request_still_visible(self, request: EventRequest) -> bool:
        if not self.chat.assets.valid(request,self.chat.bot.get_guild(request.guild_id),
                                 request.long_memory_member or request.experience_member or request.recall_member):return False
        if not self.chat.identities.valid(request,self.chat.bot.get_guild(request.guild_id),
                                     request.long_memory_member or request.experience_member or request.recall_member):
            return False
        if not self.chat.long_memory_still_visible(request):
            return False
        if not self.chat.consolidation_candidates_still_visible(request):
            return False
        if not self.chat.recall.valid(request):
            return False
        if request.experience_enabled and not self.chat.experience_sources_still_visible(request):
            return False
        if not request.candidates:
            return True
        guild = self.chat.bot.get_guild(request.guild_id)
        destination = guild.get_channel_or_thread(request.channel_id) if guild else None
        if destination is None:
            return False
        return all(
            (latest := self.chat.events.get(request.guild_id, request.channel_id, event.id)) is not None
            and self.chat.shared_event_visible(latest, guild, destination=destination)
            for event in request.candidates
        )

    def event_mutations_still_visible(self, request: EventRequest) -> bool:
        """Revalidate event sources at write time, independently of personal learning."""
        guild = self.chat.bot.get_guild(request.guild_id)
        destination = guild.get_channel_or_thread(request.channel_id) if guild else None
        if destination is None or not can_use_sources(guild, [request.channel_id], destination=destination):
            return False
        return all(
            (latest := self.chat.events.get(request.guild_id, request.channel_id, event.id)) is not None
            and self.chat.shared_event_visible(latest, guild, destination=destination)
            for event in request.candidates
        )

    def capture_local_event(
        self, guild_id: int, channel_id: int, source_id: int, text: str, *, direct: bool = False,
    ) -> int | None:
        if not direct and not self.chat.event_capture_enabled(guild_id, channel_id):
            return None
        cues = extract_event_cues(text)
        if not cues:
            return None
        candidates = self.chat.shared_event_candidates(guild_id, channel_id)
        mutation = self.chat.events.local_mutation(
            cues, candidates, channel_id=channel_id, source_id=source_id, text=text,
        )
        if mutation is None:
            return None
        self.chat.events.apply(
            guild_id, channel_id, [mutation], candidates,
            source_message_id=source_id, source_text=text,
        )
        return mutation.get("event_id")

    def finish_episode_change(
        self, guild_id: int, channel_id: int, change: EventChange, outcome: str,
    ) -> None:
        if self.chat.events.claim_episode(guild_id, channel_id, change.event_id, change.source_message_id):
            self.chat.events.finish_episode(guild_id, channel_id, change.event_id, change.source_message_id, outcome)

    def episode_progress(
        self, guild_id: int, channel_id: int, source_id: int, *, finish: str | None = None,
    ) -> list[EventChange]:
        progress = []
        for change in self.chat.events.changes_at(guild_id, channel_id, source_id):
            if change.episode_outcome != "pending":
                continue
            status = change.changes.get("status")
            outcome = "closed" if status in {"completed", "cancelled"} else "initial" if change.is_initial else finish
            if outcome is not None:
                self.chat.finish_episode_change(guild_id, channel_id, change, outcome)
            elif self.chat.events.episode_is_current(guild_id, channel_id, change.event_id, source_id):
                progress.append(change)
        return progress

    async def event_request(
        self, guild_id: int, channel_id: int, source_id: int, text: str, *, can_learn: bool,
    ) -> EventRequest:
        with stage('events'):
            candidates = self.chat.shared_event_candidates(guild_id, channel_id)
            progress = self.chat.episode_progress(guild_id, channel_id, source_id) if can_learn else []
            progress_ids = {change.event_id for change in progress}
            changed_events = [event for event in candidates if event.id in progress_ids]
            other_events = [event for event in candidates if event.id not in progress_ids]
            if len(other_events) > 1:
                async with self.chat.semantic_lock:
                    try:
                        other_events = await run_blocking('semantic', rank_events, other_events, text, self.chat.semantic_history, limit=4)
                    except Exception:
                        self.logger.exception("Local event search failed; using keyword ranking")
                        other_events = rank_events(other_events, text, limit=4)
            return EventRequest(guild_id, channel_id, source_id, text, [*changed_events, *other_events][:4], can_learn, progress=progress)

    def apply_event_request(self, request: EventRequest) -> None:
        if (not self.chat.assets.valid(request,self.chat.bot.get_guild(request.guild_id),
                                  request.long_memory_member or request.experience_member or request.recall_member)
                or not self.chat.identities.valid(request,self.chat.bot.get_guild(request.guild_id),
                                     request.long_memory_member or request.experience_member or request.recall_member)
                or not self.chat.long_memory_still_visible(request) or not self.chat.consolidation_candidates_still_visible(request) or not self.chat.recall.valid(request)
                or (request.experience_enabled and not self.chat.experience_sources_still_visible(request))):
            request.memory_updates = request.persona_update = request.relationship_update = None
            request.experience_update = request.tone_update = request.mutations = None
            request.mood_update = None
            request.mood_sticker_id = None
            request.speech_style = 'normal'
            request.persona_learning = False
            request.consolidation_update = None
            return
        self.chat.apply_auto_memories(request)
        # Our own current-message edits may advance the same personal revision
        # used by consolidation. External changes were checked before this step.
        if request.memory_user_id is not None:
            request.memory_revision=self.chat.personal_memory.revision(request.guild_id,request.memory_user_id)
        proposed,request.consolidation_update=request.consolidation_update,None
        if request.persona_learning and request.memory_user_id is not None and request.requested_profile is None:
            member=request.long_memory_member
            guild=getattr(member,'guild',None)
            if guild is not None:
                self.chat.consolidation.apply(request.guild_id,request.memory_user_id,proposed,
                    candidates=request.consolidation_candidates,revision=request.memory_revision,
                    index_epoch=request.consolidation_epoch,current_index_epoch=self.chat.recall.index.epoch(request.guild_id,request.memory_user_id),
                    validate_document=lambda ident:self.chat.recall.index.get(ident,guild_id=request.guild_id,user_id=request.memory_user_id),
                    guild=guild,member=member,destination=guild.get_channel_or_thread(request.channel_id))
        self.chat.consolidation.purge()
        if request.long_memory_bound:
            request.long_memory_revision=self.chat.personal_memory.revision(request.guild_id,request.long_memory_user_id)
            request.long_memory_facts=tuple(entry.fact for entry in self.chat.visible_personal_entries(
                request.guild_id,request.long_memory_user_id,member=request.long_memory_member,
                destination=request.long_memory_member.guild.get_channel_or_thread(request.channel_id)))
        relationship_update, request.relationship_update = request.relationship_update, None
        if request.memory_user_id is not None and request.requested_profile is None:
            self.chat.relationships.apply(
                request.guild_id, request.memory_user_id, relationship_update,
                revision=request.relationship_revision, source_id=request.source_id, source_text=request.source_text,
            )
        update, request.persona_update = request.persona_update, None
        tone, request.tone_update = request.tone_update, None
        persona_learning, request.persona_learning = request.persona_learning, False
        experience_update, request.experience_update = request.experience_update, None
        if persona_learning and request.memory_user_id is not None and request.requested_profile is None:
            if request.experience_enabled and self.chat.experience_sources_still_visible(request):
                self.chat.experiences.apply(
                    request.guild_id, request.memory_user_id, experience_update,
                    revision=request.experience_revision, source_id=request.source_id,
                    source_channel_id=request.channel_id, source_text=request.source_text,
                    visible_candidates=request.experience_candidates, allowed_evidence=request.experience_sources,
                    bot_user_id=request.experience_bot_user_id,
                )
                # Our own accepted write advances the expected version. A later
                # clear still invalidates this pending answer before publication.
                request.experience_revision = self.chat.experiences.revision(request.guild_id,request.memory_user_id)
                self.chat.recall.sync_experiences(request.guild_id,request.memory_user_id)
                request.recall_documents=[current for doc in request.recall_documents
                    if (current:=self.chat.recall.index.get(doc.id,guild_id=request.guild_id,user_id=request.memory_user_id)) is not None]
            self.chat.persona.apply_tone(
                request.guild_id, request.memory_user_id, tone, revision=request.persona_revision,
                source_id=request.source_id, source_text=request.source_text,
            )
            self.chat.persona.observe(
                request.guild_id, request.memory_user_id, update, revision=request.persona_revision, source_id=request.source_id,
                source_channel_id=request.channel_id, source_text=request.source_text,
            )
        if request.mutations and request.can_learn and self.chat.event_mutations_still_visible(request):
            self.chat.events.apply(
                request.guild_id, request.channel_id, request.mutations, request.candidates,
                source_message_id=request.source_id, source_text=request.source_text,
            )

    def prepare_auto_memory(self, request: EventRequest, user_id: int, *, member=None,destination=None) -> None:
        request.memory_user_id = user_id
        request.persona_user_id = user_id
        entries = self.chat.visible_personal_entries(request.guild_id,user_id,member=member,destination=destination)
        request.memory_snapshot = tuple(entry.fact for entry in entries)
        request.memory_context = tuple({
            "fact": entry.fact, "priority": entry.priority, "reason": entry.reason,
            "pinned": entry.pinned, "reviewed_at": entry.reviewed_at, "expires_at": entry.expires_at,
            "trust": self.chat.personal_memory.confidence.details(request.guild_id,user_id,entry.fact)["status"],
        } for entry in entries)
        request.memory_revision = self.chat.memory_revision(request.guild_id, user_id)
        if member is not None:
            snapshot=self.chat.long_memory_snapshot(request.guild_id,user_id,entries)
            self.chat.bind_long_memory(request,member,snapshot)

    def visible_personal_entries(self,guild_id,user_id,*,member=None,destination=None):
        guild=getattr(member,'guild',None)
        return self.chat.consolidation.visible_entries(guild_id,user_id,guild=guild,member=member,destination=destination)

    def long_memory_snapshot(self,guild_id,user_id,entries):
        channels=set()
        for entry in entries:
            if not entry.pinned:
                channels.update(self.chat.consolidation.source_channels(guild_id,user_id,entry.fact))
        return dict(revision=self.chat.personal_memory.revision(guild_id,user_id),facts=tuple(e.fact for e in entries),
                    channels=tuple(channels))

    def bind_long_memory(self,request,member,snapshot):
        request.long_memory_bound=True
        request.long_memory_member=member
        request.long_memory_user_id=member.id
        request.long_memory_revision=snapshot['revision']
        request.long_memory_facts=snapshot['facts']
        request.long_memory_channels=snapshot['channels']

    def long_memory_still_visible(self,request):
        if not request.long_memory_bound:
            return True
        member=request.long_memory_member;guild=getattr(member,'guild',None)
        if guild is None or self.chat.personal_memory.revision(request.guild_id,request.long_memory_user_id)!=request.long_memory_revision:
            return False
        destination=guild.get_channel_or_thread(request.channel_id)
        return destination is not None and (not request.long_memory_channels or can_use_sources(
            guild,request.long_memory_channels,destination=destination,member=member)) and set(request.long_memory_facts)<= {
                entry.fact for entry in self.chat.visible_personal_entries(request.guild_id,request.long_memory_user_id,
                                                                       member=member,destination=destination)}

    def consolidation_candidates_still_visible(self,request):
        if not request.consolidation_candidates:
            return True
        member=request.long_memory_member;guild=getattr(member,'guild',None)
        if guild is None or self.chat.recall.index.epoch(request.guild_id,member.id)!=request.consolidation_epoch:
            return False
        return self.chat.consolidation.valid_candidates(request.consolidation_candidates,
            validate_document=lambda ident:self.chat.recall.index.get(ident,guild_id=request.guild_id,user_id=member.id),
            guild=guild,member=member,destination=guild.get_channel_or_thread(request.channel_id))

    async def prepare_experiences(self, request: EventRequest, member, channel, sources: dict, *, source_kind='message') -> None:
        with stage('memory'):
            guild = getattr(member, 'guild', None)
            if guild is None or request.memory_user_id != member.id:
                return
            request.experience_bot_user_id = getattr(getattr(self.chat.bot, "user", None), "id", None)
            request.experience_enabled = True
            request.experience_member = member
            request.experience_revision = self.chat.experiences.revision(request.guild_id, member.id)
            request.experience_sources = dict(sources)
            request.experience_sources[request.source_id] = dict(
                channel_id=request.channel_id,author_id=member.id,text=request.source_text,raw_text=request.source_text,
                is_bot=False,kind=source_kind,created_at=self.clock(),
            )
            await self.chat.recall.prepare(request,member,channel)
            request.consolidation_epoch=self.chat.recall.index.epoch(request.guild_id,member.id)
            documents=self.chat.recall.index.candidates(request.guild_id,member.id,guild=guild,member=member,destination=channel)
            request.consolidation_candidates=self.chat.consolidation.candidates(request.guild_id,member.id,documents,
                                                                          guild=guild,member=member,destination=channel,limit=2)
            selected={doc.source_key.split(':')[0] for doc in request.recall_documents if doc.kind=='experience'}
            entries=self.chat.experiences.entries(request.guild_id,member.id)
            request.experience_candidates=[entry for entry in entries if str(entry.id) in selected]
            # A short clarification may have little lexical similarity to the topic.
            # Preserve one ongoing interaction when its last human source is still in view.
            live_ids=set(sorted(request.experience_sources)[-6:])
            linked=next((entry for entry in entries if entry.interaction and entry.source_message_id in live_ids
                         and can_use_sources(guild,entry.source_channel_ids,destination=channel,member=member)),None)
            if linked is not None:
                request.experience_candidates=[linked,*[entry for entry in request.experience_candidates if entry.id!=linked.id]][:3]

    def experience_sources_still_visible(self, request: EventRequest) -> bool:
        if (request.memory_user_id is not None and
                self.chat.experiences.revision(request.guild_id,request.memory_user_id) != request.experience_revision):
            return False
        member = request.experience_member
        guild = getattr(member,'guild',None)
        if guild is None:
            return False
        destination = guild.get_channel_or_thread(request.channel_id)
        sources = {request.channel_id}
        for entry in request.experience_candidates:
            sources.update(entry.source_channel_ids)
        sources.update(record['channel_id'] for record in request.experience_sources.values())
        return destination is not None and can_use_sources(guild,sources,destination=destination,member=member)

    def memory_revision(self, guild_id: int, user_id: int) -> int:
        return self.chat.personal_memory.revision(guild_id, user_id)

    def apply_auto_memories(self, request: EventRequest) -> None:
        updates = request.memory_updates
        request.memory_updates = None
        if not updates or request.memory_user_id is None or request.requested_profile is not None:
            return
        valid = []
        for item in updates:
            if item.get("action") == "save":
                if not validate_candidate(item, request.source_text):
                    continue
            elif item.get("action") not in {"rank", "delete"}:
                continue
            valid.append(item)
        before={entry.fact for entry in self.chat.personal_memory.entries(request.guild_id,request.memory_user_id)}
        changed=self.chat.personal_memory.apply(
            request.guild_id, request.memory_user_id, valid,
            revision=request.memory_revision, snapshot_facts=request.memory_snapshot, source_text=request.source_text,
        )
        if changed:
            after={entry.fact for entry in self.chat.personal_memory.entries(request.guild_id,request.memory_user_id)}
            for item in valid:
                removed=item.get('fact') if item.get('action')=='delete' else item.get('replace','') if item.get('action')=='save' else ''
                if removed in before and removed not in after:
                    self.chat.consolidation.forget(request.guild_id,request.memory_user_id,removed)

    def saved_memories(self, guild_id: int, user_id: int) -> list[str]:
        return [entry.fact for entry in self.chat.visible_personal_entries(guild_id,user_id)]

    def remember(self, guild_id: int, user_id: int, fact: str) -> str:
        if parse_alias_request('記住：' + fact) is not None:
            return ALIAS_REQUIRES_MESSAGE
        fact = " ".join(fact.split())
        if not 1 <= len(fact) <= MEMORY_LENGTH:
            return f"每條記憶請輸入 1 至 {MEMORY_LENGTH} 個字。"
        if self.chat.personal_memory.confidence.blocked(guild_id,user_id,fact):
            return "這條記憶已被管理者判定不可信。"
        if not self.chat.personal_memory.save_manual(guild_id, user_id, fact):
            return "固定記憶已達 12 條，請先整理後再儲存。"
        return "已儲存並固定這條長期記憶。"
