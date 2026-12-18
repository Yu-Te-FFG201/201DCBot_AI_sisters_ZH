"""Coordinate direct replies without owning Discord command metadata or stores."""
from __future__ import annotations

import logging
from types import SimpleNamespace

import discord
from discord import app_commands
from discord.ext import commands

from bot.services.ambiguous_target import has_ambiguous_personal_insult
from bot.services.bot_contacts import automated_recipients
from bot.services.chat_identity import discord_address
from bot.services.chat_config import CHAT_BUBBLE_SEPARATOR, CHAT_IMAGE_HIGH
from bot.services.chat_text import (
    chat_bubbles,
    eligible_watch_profile_text,
    requested_watch_profile,
    user_turn,
    voice_watch_occupied,
)
from bot.services.delivered_history import delivered_history
from bot.services.person_alias_request import ALIAS_REQUIRES_MESSAGE, parse_alias_request, resolve_alias_target
from bot.services.person_identity import introduced_name
from bot.services.quote_lookup import resolve_quote_lookup
from bot.services.reply_reference import referenced_turn
from bot.services.round_runtime import round_work, timed_call, timed_send
from bot.services.sticker_catalog import asset_refs
from bot.services.chat_silence import responses_allowed, send_chat_response, silence_token
from bot.services.chat_mood import delivered_mood, apply_speech_style, mood_greeting, available_stickers, sticker_options


LOGGER = logging.getLogger(__name__)


class ChatReplies:
    def __init__(self, chat, *, logger=LOGGER):
        self.chat = chat
        self.logger = logger

    async def remember_person_alias(self, message, claim) -> str:
        target = await resolve_alias_target(message, claim)
        if target is None:
            return '這次沒有儲存稱呼。請用 @ 標註要綁定的 Discord 成員，或直接回覆對方的原訊息。'
        status = self.chat.identities.remember_alias(
            message, alias=claim.alias, target_id=target.user_id,
            target_name=target.label, reference_message_id=target.source_message_id,
        )
        if status == 'conflict':
            return '這個稱呼已有另一個 Discord 帳號的綁定，這次沒有改寫。'
        if status != 'saved':
            return '稱呼寫入未確認，請稍後再試。'
        alias = discord.utils.escape_markdown(claim.alias)
        name = discord.utils.escape_markdown(target.label)
        scope = '401／2501 共用這筆稱呼。' if getattr(self.chat, 'shared_people', None) is not None else ''
        return f'已記住「{alias}」對應 {name}（Discord ID `{target.user_id}`）。{scope}'

    async def reply_to_bot(self, message: discord.Message) -> None:
        router = getattr(self.chat.bot, 'twin_router', None)
        peers = {peer.user.id: peer for peer in getattr(router, 'bots', {}).values()
                 if getattr(peer, 'user', None) is not None}
        if message.author.id in peers:
            # Only the explicit consultation controller may invite a sister Bot.
            return
        bot_id = self.chat.bot.user.id
        addresses = {peer_id: discord_address(peer, message.guild) for peer_id, peer in peers.items()}
        addresses[bot_id] = discord_address(self.chat.bot, message.guild, identity=self.chat.identity)
        addressed = automated_recipients(message, addresses).get(bot_id)
        if addressed is None:
            return
        prompt, mentioned = addressed
        if parse_alias_request(prompt) is not None:
            return
        if len(prompt) > 1000:
            prompt = prompt[:790] + "\n（中間省略）\n" + prompt[-190:]
        session = (message.channel.id, message.author.id)
        server_session = (message.guild.id, message.author.id)
        if session in self.chat.pending or server_session in self.chat.server_pending:
            return
        if not self.chat.bot_contacts.reserve(message.guild.id, message.channel.id, message.id):
            return
        self.chat.pending.add(session)
        self.chat.server_pending.add(server_session)
        try:
            image = None
            if mentioned:
                attachment = await self.chat.chat_image_attachment(message)
                if attachment is not None:
                    image = await self.chat.read_chat_image(attachment)
            if not prompt:
                prompt = "簡短說明這張圖片的內容。" if image is not None else "你好，簡短打個招呼。"
            async with message.channel.typing():
                context = await self.chat.explicit_chat_context(
                    message.guild.id, message.channel, message.author.id, message, selection_prompt=prompt,
                )
                context += "\n目前發話者是其他機器人的自動訊息。只回覆對話，不宣稱已改設定、人格、額度或長期記憶；需要管理操作時請真人使用指令。"
                request = await self.chat.event_request(
                    message.guild.id, message.channel.id, message.id, prompt, can_learn=False,
                )
                history = self.chat.current_chat_history(message.author, message.channel) if getattr(message.author, "guild", None) is message.guild else []
                answer, history = await self.chat.answer(
                    user_turn(message.author, prompt), history, context, request,
                    image=image, high_resolution=bool(CHAT_IMAGE_HIGH.search(prompt)),
                )
            # Automated callers receive one message; no mention ping, second bubble,
            # voice playback, personal learning or familiarity farming.
            reply = await timed_send(message.reply,
                answer.replace(CHAT_BUBBLE_SEPARATOR, "\n"), allowed_mentions=discord.AllowedMentions.none(),
            )
            if history is not None:
                self.chat.remember_reply(reply.id, *session, history, guild_id=message.guild.id,indexable=False)
        except (discord.HTTPException, ValueError, OSError, TimeoutError) as exc:
            self.logger.warning("Unable to handle automated caller in %s: %s", message.channel.id, type(exc).__name__)
        finally:
            self.chat.pending.discard(session)
            self.chat.server_pending.discard(server_session)

    async def on_message(self, message: discord.Message) -> None:
        with round_work(self.chat.identity.key,message.id,message.channel.id,message.author,
                        received_at=message.created_at.timestamp() if getattr(message,"created_at",None) else None):
            bot_user = self.chat.bot.user
            if bot_user is None or message.guild is None:
                return
            if message.author.id == bot_user.id:
                self.chat.participation.observe(message)
                return
            if message.author.bot or message.webhook_id:
                if message.type in (discord.MessageType.default, discord.MessageType.reply):
                    await self.chat.reply_to_bot(message)
                return
            if (
                isinstance(message.channel, discord.VoiceChannel)
                and message.channel.id in self.chat.proactive_channels
                and voice_watch_occupied(message.channel)
            ):
                self.chat.reset_idle_voice_watch(message.channel)
            if message.type not in (discord.MessageType.default, discord.MessageType.reply):
                return

            # Any new human turn can interrupt a pending second bubble, including
            # turns addressed to the sister or another person. This is delivery
            # bookkeeping, not permission to learn from another recipient's turn.
            channel_id = message.channel.id
            pause_version = silence_token(self.chat, message.guild.id, channel_id)
            self.chat.latest_human_by_channel[channel_id] = max(message.id,self.chat.latest_human_by_channel.get(channel_id,0))
            ambiguous_target = has_ambiguous_personal_insult(message.content)
            router = getattr(self.chat.bot, 'twin_router', None)
            route = await timed_call('recipient',router.route,message) if router is not None else None
            if route is not None and route.addressed and not route.includes(self.chat.identity.key):
                # A literal introduction replying to a human is passive identity
                # evidence, even though that reply does not invite us to answer.
                # Explicit requests to the sister remain fully isolated.
                if (not ambiguous_target and route.target == 'other' and route.source == 'reference'
                        and introduced_name(message.content) is not None):
                    introduction = await referenced_turn(message, message.content)
                    self.chat.identities.observe(message, message.content, introduction)
                # Do not observe assets, names, events or memories addressed to her sister.
                self.chat.participation.observe(message)
                self.chat.cancel_watch_batch((message.channel.id, message.author.id))
                return
            self.chat.assets.observe(message)
            self.chat.participation.observe(message)
            reference = message.reference
            previous = (
                self.chat.replied_chat_history(reference.message_id, channel_id, message.author)
                if reference and reference.message_id is not None else None
            )
            mentioned = bot_user.id in message.raw_mentions
            prompt = message.content.replace(f"<@{bot_user.id}>", "").replace(f"<@!{bot_user.id}>", "").strip()
            address = discord_address(self.chat.bot, message.guild, identity=self.chat.identity)
            alias = address.opening(prompt) if not mentioned else None
            if alias:
                prompt = prompt[alias.end():]
            alias_prompt = prompt
            if mentioned and route is not None and route.target == 'both':
                for peer in getattr(router, 'bots', {}).values():
                    peer_id = getattr(getattr(peer, 'user', None), 'id', None)
                    if peer_id != bot_user.id and peer_id in message.raw_mentions:
                        alias_prompt = alias_prompt.removeprefix(f'<@{peer_id}>').removeprefix(f'<@!{peer_id}>').lstrip()
            alias_claim = parse_alias_request(alias_prompt)
            if reference and not ambiguous_target and alias_claim is None:
                introduction = await referenced_turn(message,prompt)
                self.chat.identities.observe(message,prompt,introduction)
            replied_401 = await self.chat.replied_401_message(message) if reference else None
            if route is not None:
                addressed = route.includes(self.chat.identity.key)
            else:
                addressed = (mentioned or alias is not None or address.named_in(prompt)
                             or replied_401 is not None)
            if ambiguous_target:
                explicit_route = (addressed and route is not None
                                  and route.source in {'mention', 'vocative', 'fallback'})
                direct_reply = (reference is not None
                                and getattr(reference, 'type', discord.MessageReferenceType.default)
                                == discord.MessageReferenceType.default
                                and (replied_401 is not None or previous is not None
                                     or (addressed and getattr(route, 'source', None) == 'reference')))
                if not (mentioned or alias or explicit_route or direct_reply):
                    self.chat.cancel_watch_batch((channel_id, message.author.id))
                    return
            profile = requested_watch_profile(prompt) if mentioned else None
            if profile and isinstance(message.channel, (discord.TextChannel, discord.VoiceChannel)):
                await self.chat.apply_watch_profile(message, profile)
                return
            invite = self.chat.voice_invites.get(message.guild.id)
            invited_owner = bool(invite and invite.ready and invite.channel_id == channel_id and invite.owner_id == message.author.id)
            inferred = (addressed and route is not None and route.source in {'local', 'mention+local'}
                        and not (mentioned or alias or replied_401 or previous is not None or invited_owner))

            def can_reply():
                return not inferred or responses_allowed(self.chat, message.guild.id, channel_id, pause_version)

            if not can_reply():
                self.chat.cancel_watch_batch((channel_id, message.author.id))
                return
            if alias_claim is not None:
                self.chat.cancel_watch_batch((channel_id, message.author.id))
                explicit = (mentioned or alias is not None or replied_401 is not None
                            or (addressed and route is not None and route.source in {'vocative', 'fallback'}))
                if explicit and not ambiguous_target:
                    result = await self.remember_person_alias(message, alias_claim)
                    await timed_send(message.reply, result, allowed_mentions=discord.AllowedMentions.none())
                return
            if (not ambiguous_target and prompt.startswith(("記住：", "記住:"))
                    and (addressed or previous is not None or invited_owner)):
                result = self.chat.remember(message.guild.id, message.author.id, prompt[3:])
                await timed_send(message.reply,result, allowed_mentions=discord.AllowedMentions.none())
                return
            music_followup = (self.chat.identity.key == 'u2501' and not addressed and not ambiguous_target and reference is None
                              and self.chat.music_requests.is_followup(message.author, message.channel, prompt))
            if not addressed and previous is None and not music_followup:
                await self.chat.maybe_reply_proactively(message)
                return

            self.chat.cancel_watch_batch((channel_id, message.author.id))
            if self.chat.message_cooldown.update_rate_limit(message):
                return
            no_mentions = discord.AllowedMentions.none()
            if len(prompt) > 1000:
                if not ambiguous_target:
                    await timed_send(message.reply,"每次最多輸入 1000 個字元，縮短一點再送出。", allowed_mentions=no_mentions)
                return

            session = (channel_id, message.author.id)
            server_session = (message.guild.id, message.author.id)
            if session in self.chat.pending or server_session in self.chat.server_pending:
                if not ambiguous_target:
                    await timed_send(message.reply,"上一句還在回覆中，稍等一下再接著說。", allowed_mentions=no_mentions)
                return
            self.chat.pending.add(session)
            self.chat.server_pending.add(server_session)
            try:
                explicit_music = addressed and (mentioned or alias is not None or replied_401 is not None
                                                or getattr(route, 'source', None) in {'vocative', 'reference', 'fallback'})
                if (explicit_music or music_followup) and not ambiguous_target:
                    music_result = await self.chat.music_requests.execute(
                        message.author, message.channel, message.id, prompt,
                        reference_id=getattr(reference, 'message_id', None),
                        quoted_reply=getattr(replied_401, 'content', None),
                    )
                    if music_result is not None:
                        post = await send_chat_response(self.chat, message.reply, music_result.text,
                            channel=message.channel, source_message_id=message.id, allowed_mentions=no_mentions,
                            view=self.chat.speech_view(message.author))
                        self.chat.music_requests.delivered(message.author, message.channel, post, music_result)
                        return
                if addressed and (mentioned or alias or replied_401 is not None):
                    quote = await resolve_quote_lookup(message, prompt, bot_user)
                    if quote is not None:
                        if can_reply():
                            await send_chat_response(
                                self.chat, message.reply, quote.text,
                                channel=message.channel, source_message_id=message.id,
                                trigger_kind='quote_lookup', allowed_mentions=no_mentions,
                                # Keep links in feedback without retaining quoted history there.
                                context_snapshot={'quote_source_ids': quote.source_ids, 'reply_text': ''},
                            )
                        return
                if ambiguous_target:
                    return
                image = None
                if mentioned:
                    try:
                        attachment = await self.chat.chat_image_attachment(message)
                        if attachment is not None:
                            image = await self.chat.read_chat_image(attachment)
                    except ValueError as exc:
                        await timed_send(message.reply,str(exc), allowed_mentions=no_mentions)
                        return
                    except (discord.HTTPException, OSError, TimeoutError):
                        await timed_send(message.reply,"這次沒能讀取圖片或原訊息，請重新貼圖並標註我。", allowed_mentions=no_mentions)
                        return
                if not prompt and not asset_refs(message):
                    if image is None:
                        greeting = mood_greeting(self.chat, message.guild.id)
                        view = self.chat.speech_view(message.author)
                        reply = await send_chat_response(self.chat, message.reply,greeting,
                            channel=message.channel, source_message_id=message.id,
                            trigger_kind='direct_greeting', allowed_mentions=no_mentions, view=view)
                        self.chat.remember_reply(reply.id, channel_id, message.author.id, previous or [], guild_id=message.guild.id, make_current=False)
                        self.chat.start_speech(view, message.channel, greeting)
                        return
                    prompt = "簡短說明這張圖片的內容。"
                async with message.channel.typing():
                    # The shared router has already determined the recipient. A
                    # second full local judgment cannot change this direct answer,
                    # and makes both sisters queue behind the same CPU slot.
                    if route is None:
                        await self.chat.understand_direct_chat(message,prompt)
                    if image is None:
                        self.chat.capture_local_event(message.guild.id, channel_id, message.id, prompt, direct=True)
                    experience_sources = {}
                    visual_refs = []
                    personal_snapshot = {}
                    context = await self.chat.explicit_chat_context(
                        message.guild.id, message.channel, message.author.id, message, selection_prompt=prompt,
                        include_personal_memories=image is not None, evidence=experience_sources, visual_refs=visual_refs,
                        member=message.author,personal_snapshot=personal_snapshot,
                    )
                    context += self.chat.direct_reference_context(message)
                    context += self.chat.direct_context.pop((channel_id,message.id),'')
                    event_request = await self.chat.event_request(
                        message.guild.id, channel_id, message.id, prompt,
                        can_learn=image is None,
                    )
                    event_request.mood_source_text = message.content
                    if image is None:
                        event_request.mood_stickers = available_stickers(message.guild)
                    event_request.visual_refs = visual_refs
                    self.chat.enable_sibling_consultation(event_request, message.author, message.channel, image=image)
                    event_request.persona_user_id = message.author.id
                    if image is None:
                        self.chat.prepare_auto_memory(event_request, message.author.id,member=message.author,destination=message.channel)
                        await self.chat.prepare_experiences(event_request,message.author,message.channel,experience_sources)
                    elif not event_request.recall_enabled:
                        await self.chat.recall.prepare(event_request,message.author,message.channel)
                    if image is not None and personal_snapshot:
                        self.chat.bind_long_memory(event_request,message.author,personal_snapshot)
                    event_request.classify_watch_profile = (
                        mentioned and image is None
                        and isinstance(message.channel, (discord.TextChannel, discord.VoiceChannel))
                        and eligible_watch_profile_text(prompt)
                    )
                    input_history = previous if previous is not None else self.chat.current_chat_history(message.author, message.channel)
                    turn = self.chat.assets.stamp(await referenced_turn(message, prompt),message)
                    if not can_reply():
                        return
                    answer, history = await self.chat.answer(
                        turn, input_history, context, event_request,
                        image=image, high_resolution=bool(CHAT_IMAGE_HIGH.search(prompt)),
                    )
                if not can_reply():
                    return
                if event_request.requested_profile is not None:
                    await self.chat.apply_watch_profile(message, event_request.requested_profile)
                    return
                view = self.chat.speech_view(message.author) if history is not None else None
                apply_speech_style(view, event_request)
                first, tail = chat_bubbles(answer)
                reply = await send_chat_response(self.chat, message.reply,first,
                    channel=message.channel, source_message_id=message.id, trigger_kind='chat_reply',
                    context_snapshot={'prompt':prompt[:1000], 'source_author_id':message.author.id,
                        'recipient_target':getattr(route,'target',None),
                        'recipient_source':getattr(route,'source',None)},
                    allowed_mentions=no_mentions, view=view,
                    **(sticker_options(event_request, message.guild) if history is not None else {}))
                if not can_reply():
                    try:
                        await reply.delete()
                    except discord.HTTPException:
                        self.logger.warning('Unable to remove late inferred reply in %s', channel_id)
                    return
                if history is None:
                    self.chat.status_replies.record(reply.id,message.guild.id,channel_id,message.author.id,message.id,answer,
                                               [*input_history,turn])
                if history is not None:
                    delivered_mood(self.chat, event_request, reply.id)
                    self.chat.local_judge.record_control(message.guild.id,channel_id,message.id,'sent')
                    self.chat.remember_reply(reply.id, channel_id, message.author.id, delivered_history(history,first), guild_id=message.guild.id)
                    tail_guard = {'can_send': can_reply} if inferred else {}
                    second = await self.chat.send_chat_tail(reply, tail, **tail_guard)
                    if not can_reply():
                        if second is not None:
                            try:
                                await second.delete()
                            except discord.HTTPException:
                                self.logger.warning('Unable to remove late inferred reply tail in %s', channel_id)
                        return
                    if second:
                        self.chat.amend_delivered_history(reply.id,channel_id,message.author.id,history,guild_id=message.guild.id)
                        self.chat.remember_reply(second.id, channel_id, message.author.id, history, guild_id=message.guild.id, make_current=False)
                    self.chat.familiarity.record(message.guild.id, message.author.id, reply.id)
                    self.chat.start_speech(view, message.channel, f"{first}\n{tail}" if second else first)
                    await self.chat.finish_sibling_consultation(event_request, message.author, message.channel)
            finally:
                self.chat.pending.discard(session)
                self.chat.server_pending.discard(server_session)
                self.chat.direct_context.pop((channel_id,message.id),None)
                self.chat.direct_parents.pop(message.id,None)

    async def ask(
        self, interaction: discord.Interaction, message: app_commands.Range[str, 1, 1000],
        fresh: bool = False,
    ) -> None:
        with round_work(self.chat.identity.key,interaction.id,interaction.channel_id,interaction.user):
            self.chat.latest_human_by_channel[interaction.channel_id] = max(interaction.id,self.chat.latest_human_by_channel.get(interaction.channel_id,0))
            if (
                isinstance(interaction.channel, discord.VoiceChannel)
                and interaction.channel_id in self.chat.proactive_channels
                and voice_watch_occupied(interaction.channel)
            ):
                self.chat.reset_idle_voice_watch(interaction.channel)
            message = message.strip()
            if not message:
                await interaction.response.send_message("先輸入一句話再送出。", ephemeral=True)
                return
            if parse_alias_request(message) is not None:
                await interaction.response.send_message(ALIAS_REQUIRES_MESSAGE, ephemeral=True)
                return
            if message.startswith(("記住：", "記住:")):
                result = self.chat.remember(interaction.guild_id, interaction.user.id, message[3:])
                await interaction.response.send_message(result, ephemeral=True)
                return
            session = (interaction.channel_id, interaction.user.id)
            server_session = (interaction.guild_id, interaction.user.id)
            self.chat.cancel_watch_batch(session)
            if session in self.chat.pending or server_session in self.chat.server_pending:
                await interaction.response.send_message("上一句還在回覆中。", ephemeral=True)
                return

            self.chat.pending.add(session)
            self.chat.server_pending.add(server_session)
            try:
                await interaction.response.defer(thinking=True)
                music_result = await self.chat.music_requests.execute(interaction.user, interaction.channel, interaction.id, message)
                if music_result is not None:
                    post = await send_chat_response(self.chat, interaction.followup.send, music_result.text,
                        channel=interaction.channel, allowed_mentions=discord.AllowedMentions.none(),
                        view=self.chat.speech_view(interaction.user), wait=True)
                    self.chat.music_requests.delivered(interaction.user, interaction.channel, post, music_result)
                    return
                if fresh:
                    self.chat.reset_chat_history(interaction.guild, interaction.user.id)
                incoming = SimpleNamespace(id=interaction.id,channel=interaction.channel,guild=interaction.guild,
                                           author=interaction.user,created_at=discord.utils.utcnow(),webhook_id=None)
                self.chat.participation.observe(incoming)
                await self.chat.understand_direct_chat(incoming,message,fresh=fresh)
                history = self.chat.current_chat_history(interaction.user, interaction.channel)
                self.chat.capture_local_event(interaction.guild_id, interaction.channel_id, interaction.id, message, direct=True)
                experience_sources = {}
                visual_refs = []
                if isinstance(interaction.channel, discord.abc.Messageable):
                    context = await self.chat.explicit_chat_context(
                        interaction.guild_id, interaction.channel, interaction.user.id,
                        discord.Object(id=interaction.id), include_recent=not fresh, selection_prompt=message,
                        include_personal_memories=False, evidence=experience_sources, visual_refs=visual_refs,
                    )
                else:
                    context = self.chat.chat_context(interaction.guild_id, interaction.channel_id, interaction.user.id,include_memories=False)
                event_request = await self.chat.event_request(
                    interaction.guild_id, interaction.channel_id, interaction.id, message,
                    can_learn=True,
                )
                event_request.visual_refs = visual_refs
                self.chat.prepare_auto_memory(event_request, interaction.user.id,member=interaction.user,destination=interaction.channel)
                await self.chat.prepare_experiences(event_request,interaction.user,interaction.channel,experience_sources,source_kind='command')
                self.chat.enable_sibling_consultation(event_request, interaction.user, interaction.channel)
                context += self.chat.direct_context.pop((interaction.channel_id,interaction.id),'')
                answer, history = await self.chat.answer(user_turn(interaction.user, message), history, context, event_request)
                author = discord.utils.escape_markdown(interaction.user.display_name)
                question = discord.utils.escape_markdown(message)
                first, tail = chat_bubbles(answer)
                embed = discord.Embed(description=f"**{author} 問**\n{question}\n\n**{self.chat.identity.name}**\n{first}")
                view = self.chat.speech_view(interaction.user) if history is not None else None
                apply_speech_style(view, event_request)
                reply = await send_chat_response(self.chat, interaction.followup.send,
                    channel=interaction.channel, source_message_id=interaction.id, trigger_kind='command',
                    context_snapshot={'prompt':message[:1000], 'source_author_id':interaction.user.id, 'reply_text':first},
                    embed=embed, wait=True, allowed_mentions=discord.AllowedMentions.none(), view=view,
                )
                self.chat.participation.observe(reply)
                self.chat.events.register_source_message(interaction.guild_id, interaction.id, reply.id)
                self.chat.experiences.register_source_message(interaction.guild_id,interaction.id,reply.id)
                self.chat.recall.sync_experiences(interaction.guild_id,interaction.user.id)
                if history is None:
                    self.chat.status_replies.record(reply.id,interaction.guild_id,interaction.channel_id,interaction.user.id,
                                               interaction.id,answer,[*self.chat.current_chat_history(interaction.user,interaction.channel),
                                                                      user_turn(interaction.user,message)])
                    return

                delivered_mood(self.chat, event_request, reply.id)
                self.chat.remember_reply(reply.id, *session, delivered_history(history,first), guild_id=interaction.guild_id)
                self.chat.local_judge.record_control(interaction.guild_id,interaction.channel_id,interaction.id,'sent')
                second = await self.chat.send_chat_tail(reply, tail)
                if second:
                    self.chat.amend_delivered_history(reply.id,*session,history,guild_id=interaction.guild_id)
                    self.chat.remember_reply(second.id, *session, history, guild_id=interaction.guild_id, make_current=False)
                self.chat.familiarity.record(interaction.guild_id, interaction.user.id, reply.id)
                if view is not None:
                    self.chat.start_speech(view, interaction.channel, f"{first}\n{tail}" if second else first)
                await self.chat.finish_sibling_consultation(event_request, interaction.user, interaction.channel)
            finally:
                self.chat.pending.discard(session)
                self.chat.server_pending.discard(server_session)
                self.chat.direct_context.pop((interaction.channel_id,interaction.id),None)
