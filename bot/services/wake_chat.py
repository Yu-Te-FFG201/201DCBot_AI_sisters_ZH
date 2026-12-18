"""Fixed-role voice questions using each character's chat and speech services."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import math
from threading import Event
from typing import Callable

import discord

from bot.services.chat_identity import IDENTITIES
from bot.services.chat_speech import ChatSpeechView
from bot.services.chat_silence import register_rejection
from bot.services.chat_text import chat_bubbles, user_turn
from bot.services.delivered_history import delivered_history
from bot.services.round_runtime import round_work, timed_send
from bot.services.chat_mood import delivered_mood, apply_speech_style


@dataclass(frozen=True)
class WakeChatResult:
    """Metadata only; neither question nor answer belongs in wake logs."""
    outcome: str
    message_id: int | None = None
    delivered: bool = False
    tts_queued: bool = False
    spoken: bool = False
    speech_status: str = 'not_requested'


class _StaleVoiceRequest(Exception):
    pass


class _VoiceCancel(Event):
    """Also checked by the audio thread after synthesis and while playing."""
    def __init__(self, still_valid):
        super().__init__()
        self.still_valid = still_valid

    def is_set(self):
        return super().is_set() or not self.still_valid()


class WakeChat:
    def __init__(self, chat, *, target=None, generation_timeout_seconds=60, speech_timeout_seconds=120):
        identity_key = getattr(getattr(chat, 'identity', None), 'key', None)
        target = identity_key if target is None else target
        if not isinstance(target, str) or target not in IDENTITIES or identity_key != target:
            raise ValueError('Voice wake chat target must match its chat identity')
        limits = (generation_timeout_seconds, speech_timeout_seconds)
        if any(not isinstance(value, (int, float)) or not math.isfinite(value)
               or not 0 < value <= 180 for value in limits):
            raise ValueError('Invalid voice chat time limits')
        self.chat = chat
        self.target = target
        self.identity_name = IDENTITIES[target].name
        self.label = '401' if target == 'i401' else '2501'
        self.generation_timeout_seconds = generation_timeout_seconds
        self.speech_timeout_seconds = speech_timeout_seconds

    async def _notice(self, channel, text, valid):
        if not valid():
            return None
        message = await timed_send(
            channel.send, text,
            allowed_mentions=discord.AllowedMentions.none())
        if not valid():
            await self._delete(message)
            return None
        return message.id

    @staticmethod
    async def _delete(message):
        try:
            await message.delete()
        except discord.HTTPException:
            pass

    async def _speak(self, member, channel, answer, view, valid):
        tts = self.chat.bot.get_cog('TextToSpeech')
        if tts is None:
            return False, False, 'unavailable'
        if self.chat.speech.muted(channel.id, voice_trigger=True):
            return False, False, 'muted'
        token = view.cancelled
        self.chat.speech.events[token] = channel.id
        finished = asyncio.Event()
        loop = asyncio.get_running_loop()

        def on_finished():
            if not loop.is_closed():
                loop.call_soon_threadsafe(finished.set)

        queued = False
        try:
            async with asyncio.timeout(self.speech_timeout_seconds):
                if not valid():
                    raise _StaleVoiceRequest
                queued = await tts.speak_from_chat(
                    member, channel, channel, answer, token, model=view.model,
                    on_finished=on_finished, **({'tempo': view.tempo} if view.tempo != 1.0 else {}))
                if not valid():
                    raise _StaleVoiceRequest
                if token.is_set():
                    return False, False, 'cancelled'
                if not queued:
                    return False, False, 'skipped'
                # speak_from_chat only schedules audio. Keep the wake reply
                # active until the queue's actual audio cleanup callback fires.
                while not finished.is_set():
                    if token.is_set():
                        return queued, False, 'cancelled'
                    try:
                        await asyncio.wait_for(finished.wait(), .1)
                    except TimeoutError:
                        pass
                # Queue cleanup proves completion, not that Discord listeners
                # heard audio. Do not equate a queued item with spoken audio.
                return True, False, 'finished' if not token.is_set() else 'cancelled'
        except TimeoutError:
            return queued, False, 'timeout'
        except (RuntimeError, discord.DiscordException, OSError):
            return queued, False, 'error'
        finally:
            # A queued item retains this event, so stop/mute/leave remains
            # effective even when an HTTP request or caller was cancelled.
            token.set()
            self.chat.speech.events.pop(token, None)

    async def reply(self, member, channel, text: str, *, still_valid: Callable[[], bool],
                    request_id: int) -> WakeChatResult:
        """Answer an explicit wake without routing, local classification or invites.

        request_id orders an internal voice event; it is not a Discord message.
        The delivered answer supplies the actual source anchor for the stores.
        """
        if type(request_id) is not int or request_id <= 0:
            raise ValueError('Voice chat requires a positive internal voice request ID')
        if not isinstance(text, str):
            raise ValueError('Voice question must contain text')

        def valid():
            try:
                return bool(still_valid() and self.chat.identity.key == self.target
                            and not self.chat.speech.background.closing
                            and member.voice and member.voice.channel == channel
                            and member.guild.id == channel.guild.id)
            except Exception:
                return False

        def check():
            if not valid():
                raise _StaleVoiceRequest

        if not valid():
            return WakeChatResult('cancelled')
        prompt = text.strip()
        if not prompt:
            return WakeChatResult('empty')
        if len(prompt) > 1000:
            ident = await self._notice(channel, '這句辨識超過 1000 字，請縮短後重新喚醒。', valid)
            return WakeChatResult('too_long', ident)

        session = (channel.id, member.id)
        server_session = (member.guild.id, member.id)
        if session in self.chat.pending or server_session in self.chat.server_pending:
            ident = await self._notice(channel, '上一句還在回覆中，請稍後重新喚醒。', valid)
            return WakeChatResult('busy', ident)
        self.chat.pending.add(session)
        self.chat.server_pending.add(server_session)
        token = _VoiceCancel(valid)
        reply = None
        try:
            with round_work(self.target, request_id, channel.id, member):
                generation_deadline = asyncio.get_running_loop().time()+self.generation_timeout_seconds
                async with asyncio.timeout_at(generation_deadline):
                    check()
                    self.chat.cancel_watch_batch(session)
                    self.chat.latest_human_by_channel[channel.id] = max(
                        request_id, self.chat.latest_human_by_channel.get(channel.id, 0))
                    history = self.chat.current_chat_history(member, channel)
                    sources, visual_refs = {}, []
                    context = await self.chat.explicit_chat_context(
                        member.guild.id, channel, member.id, discord.Object(id=request_id),
                        selection_prompt=prompt, include_personal_memories=False,
                        evidence=sources, visual_refs=visual_refs, member=member)
                    check()
                    context += (f'\n這次是使用者明確喚醒 {self.identity_name} 後的語音提問。'
                                f'收件角色已固定為 {self.identity_name}，'
                                '直接回答原發話者，使用適合朗讀的簡短繁體中文，通常一至三句；'
                                '不要呼叫其他角色，不要宣稱已執行程式或控制頻道。')
                    request = await self.chat.event_request(
                        member.guild.id, channel.id, request_id, prompt, can_learn=True)
                    check()
                    request.visual_refs = visual_refs
                    request.persona_user_id = member.id
                    request.sibling_consultation_enabled = False
                    self.chat.prepare_auto_memory(request, member.id, member=member, destination=channel)
                    await self.chat.prepare_experiences(request, member, channel, sources, source_kind='command')
                    check()
                    answer, updated_history = await self.chat.generation.answer(
                        user_turn(member, prompt), history, context, request, defer_learning=True)
                    check()
                    first, tail = chat_bubbles(answer)
                    view = ChatSpeechView(member, channel, identity_key=self.target) if updated_history is not None else None
                    if view is not None:
                        view.cancelled = token
                        apply_speech_style(view, request)
                    reply = await timed_send(
                        channel.send, first, view=None,
                        allowed_mentions=discord.AllowedMentions.none())
                    if not valid():
                        await self._delete(reply)
                        raise _StaleVoiceRequest
                    if updated_history is None:
                        return WakeChatResult('error', reply.id, delivered=True)
                    # There is no await from this check through the commit. A
                    # stopped/left request can never apply delayed model edits.
                    if not self.chat.event_request_still_visible(request):
                        await self._delete(reply)
                        raise _StaleVoiceRequest
                    register_rejection(self.chat, reply, request_id, 'voice_wake',
                                       {'speech_channel_id': channel.id})
                    self.chat.apply_event_request(request)
                    delivered_mood(self.chat, request, reply.id)
                    self.chat.episode_progress(member.guild.id, channel.id, request_id, finish='direct')
                    self.chat.events.register_source_message(member.guild.id, request_id, reply.id)
                    self.chat.experiences.register_source_message(member.guild.id, request_id, reply.id)
                    self.chat.recall.sync_experiences(member.guild.id, member.id)
                    self.chat.remember_reply(
                        reply.id, *session, delivered_history(updated_history, first), guild_id=member.guild.id)
                    self.chat.familiarity.record(member.guild.id, member.id, reply.id)
                can_send = lambda: valid() and self.chat.event_request_still_visible(request)
                # Use the standard chat's second-bubble policy. Its newer-turn
                # check and this session guard both apply before delivery.
                try:
                    async with asyncio.timeout_at(generation_deadline):
                        second = await self.chat.send_chat_tail(reply, tail, can_send=can_send)
                except TimeoutError:
                    # The optional tail shares the generation/delivery budget;
                    # the delivered first message can still be spoken.
                    second = None
                if second is not None and not can_send():
                    await self._delete(second)
                    second = None
                if not can_send():
                    raise _StaleVoiceRequest
                if second is not None:
                    self.chat.amend_delivered_history(
                        reply.id, *session, updated_history, guild_id=member.guild.id)
                    self.chat.remember_reply(
                        second.id, *session, updated_history, guild_id=member.guild.id, make_current=False)
                spoken_text = f'{first}\n{tail}' if second is not None else first
                queued, spoken, speech_status = await self._speak(member, channel, spoken_text, view, valid)
                return WakeChatResult('completed', reply.id, True, queued, spoken, speech_status)
        except _StaleVoiceRequest:
            return WakeChatResult('cancelled', reply.id if reply is not None else None)
        except TimeoutError:
            ident = await self._notice(channel, 'AI 這次等待逾時，請稍後重新喚醒。', valid)
            return WakeChatResult('timeout', ident)
        finally:
            token.set()
            self.chat.pending.discard(session)
            self.chat.server_pending.discard(server_session)
