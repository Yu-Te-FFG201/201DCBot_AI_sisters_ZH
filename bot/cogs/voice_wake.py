"""Explicit wake testing with local hit cues; never dispatches an AI answer."""
from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timezone
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import threading
import time
from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands

from bot.runtime.tasks import BackgroundTasks
from bot.services.voice_wake import (
    VoiceWakeObserver, DEFAULT_MANIFEST, DEFAULT_THRESHOLD, is_allowed_wake_phrase,
)
from bot.services.wake_capture import WakeCapture
from bot.services.wake_chat import WakeChat
from bot.services.wake_transcription import (
    WakeTranscriptionClient, WakeTranscriptionBusy, WakeTranscriptionError,
    WakeTranscriptionCancelled,
)
from bot.utils.receiving_voice_client import CaptionVoiceClient
from bot.utils.voice_connection import ensure_voice_channel

from bot.config import PROJECT_ROOT

ROOT = PROJECT_ROOT
TARGET_NAMES = {'i401': '四零一', 'u2501': '二五零一'}
LOG = logging.getLogger(__name__)


class _MetadataHandler(RotatingFileHandler):
    def handleError(self, record):
        # Let _metadata record disk failures without letting them escape into
        # inference or shutdown. The default handler only writes to stderr.
        raise OSError('Unable to write voice-wake metadata')


class VoiceWake(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.observer = None
        self.sessions = {}
        self.trials = set()
        self._trial_packets = {}
        self._invalid_trials = set()
        self._trial_lock = threading.Lock()
        self._log_error = ''
        self.active_targets = ('i401', 'u2501')
        self.prompt_paths = {key: ROOT / 'data' / 'voice-wake-prompts' / (key + '.mp3')
                             for key in TARGET_NAMES}
        self._loop = None
        self._cue_lock = threading.RLock()
        self._cue_pending = {}
        self._cue_cooldown = {}
        self._cue_counts = {}
        self.capture = WakeCapture()
        self.transcriber = None
        self.wake_chat = None
        self._wake_chats = {}
        self._starting_outputs = {}
        self._last_voice_request_id = 0
        self._chat_turns = {}
        self._transcription_queue = asyncio.Queue(maxsize=2)
        self._transcription_lock = threading.RLock()
        self._transcription_keys = {}
        self._capture_sessions = {}
        self._transcription_counts = {}
        self._transcription_echo_until = {}
        self._session_modes = {}
        self._capture_task = None
        self._transcription_worker_task = None
        self._transcription_task = None
        self._transcription_job = None
        self.background = BackgroundTasks('voice-wake-shadow')
        self._lock = asyncio.Lock()
        self._shutdown_task = None
        self._handler = _MetadataHandler(
            ROOT / 'logs' / 'voice-wake-shadow.jsonl', maxBytes=2*1024*1024,
            backupCount=2, encoding='utf-8', delay=True)
        self._handler.setFormatter(logging.Formatter('%(message)s'))

    async def cog_load(self):
        self._loop = asyncio.get_running_loop()
        self.background.create(self._watch(), name='voice-wake-shadow-watch')

    async def cog_unload(self):
        await self.shutdown()

    def _metadata(self, event):
        # Called only by the model worker or asyncio.to_thread. Never log PCM.
        try:
            Path(self._handler.baseFilename).parent.mkdir(parents=True, exist_ok=True)
            record = {'kind': 'candidate', 'created_at': datetime.now(timezone.utc).isoformat(), **event}
            self._handler.handle(logging.LogRecord(
                __name__, logging.INFO, __file__, 0,
                json.dumps(record, ensure_ascii=False), (), None))
        except Exception as exc:
            if not self._log_error:
                LOG.exception('Voice-wake metadata could not be saved')
            self._log_error = type(exc).__name__

    def _check_open(self):
        if self.background.closing or self._shutdown_task is not None:
            raise RuntimeError('語音喚醒服務正在關閉。')

    def _transcription_count(self, scope, name):
        with self._transcription_lock:
            self._transcription_counts.setdefault(scope, Counter())[name] += 1
            if len(self._transcription_counts) > 128:
                active = {(guild_id, session['channel_id']) for guild_id, session in self.sessions.items()}
                victim = next((key for key in self._transcription_counts if key not in active), None)
                if victim is not None:
                    self._transcription_counts.pop(victim, None)

    async def _ensure_transcription(self):
        self._check_open()
        if self.transcriber is None:
            self.transcriber = WakeTranscriptionClient(self.bot.settings.stt_api_url)
        health = await self.transcriber.check_health()
        self._check_open()
        if self._capture_task is None:
            self._capture_task = self.background.create(self._capture_watch(), name='wake-capture-watch')
        if self._transcription_worker_task is None:
            self._transcription_worker_task = self.background.create(self._transcription_worker(), name='wake-transcription-worker')
        return health

    def _target_bot(self, target):
        if target not in self.active_targets:
            raise ValueError('未知的語音喚醒角色。')
        if target == 'i401':
            return self.bot
        peer = getattr(getattr(self.bot, 'twin_router', None), 'bots', {}).get(target)
        if peer is None:
            raise ValueError('2501 Bot 尚未就緒，請確認雙 Bot 已連線。')
        return peer

    def _ensure_chat(self, target='i401'):
        bot = self._target_bot(target)
        chat = bot.get_cog('GeminiChat')
        number = '401' if target == 'i401' else '2501'
        if chat is None or getattr(getattr(chat, 'identity', None), 'key', None) != target:
            raise ValueError(f'{number} AI 尚未啟用，請先啟用該角色的 AI 聊天並設定可用模型。')
        service = self.wake_chat if target == 'i401' else self._wake_chats.get(target)
        if service is None or service.chat is not chat:
            service = WakeChat(chat, target=target)
            if target == 'i401':
                self.wake_chat = service
            else:
                self._wake_chats[target] = service
        return service

    def _target_context(self, target, guild_id, channel_id, user_id, *, require_voice=True):
        bot = self._target_bot(target)
        ready = getattr(bot, 'is_ready', None)
        if callable(ready) and not ready():
            raise ValueError('對應的 Bot 尚未連線，請稍後再試。')
        guild = bot.get_guild(guild_id)
        channel = guild.get_channel(channel_id) if guild else None
        member = guild.get_member(user_id) if guild else None
        number = '401' if target == 'i401' else '2501'
        if (guild is None or channel is None or member is None or member.bot
                or getattr(guild, 'me', None) is None):
            raise ValueError(f'{number} 無法取得此頻道或原發話者，請稍後再試。')
        if require_voice and (not member.voice or member.voice.channel.id != channel_id):
            raise ValueError('原發話者已離開語音頻道。')
        own, human = channel.permissions_for(guild.me), channel.permissions_for(member)
        if not (own.view_channel and own.send_messages
                and own.connect and own.speak and human.view_channel and human.connect):
            raise ValueError(f'{number} 需要此語音頻道的查看、連線、發言及聊天室傳送權限。')
        tts = bot.get_cog('TextToSpeech')
        if tts is None:
            raise ValueError(f'{number} 語音服務尚未啟用。')
        return {'bot': bot, 'guild': guild, 'channel': channel, 'member': member, 'tts': tts}

    def _output_current(self, result, session):
        try:
            output = self._target_context(result.target, result.guild_id, result.channel_id, result.user_id)
        except (ValueError, AttributeError):
            return False
        client = output['guild'].voice_client
        expected = session.get('output_clients', {}).get(
            result.target, session['client'] if result.target == 'i401' else None)
        return bool(client is not None and client is expected and client.is_connected()
                    and getattr(client.channel, 'id', None) == result.channel_id
                    and session.get('output_bots', {}).get(result.target, output['bot']) is output['bot'])

    def _schedule_output_idle(self, guild_id, output_bots):
        for bot in output_bots.values():
            guild = bot.get_guild(guild_id)
            tts = bot.get_cog('TextToSpeech')
            if guild and tts:
                tts.schedule_idle_disconnect(guild)

    def _voice_request_id(self):
        # This is an internal voice-command ID, never a fabricated Discord
        # message reference. Learning maps it to the real delivered AI reply.
        self._last_voice_request_id = max(
            self._last_voice_request_id+1, discord.utils.time_snowflake(datetime.now(timezone.utc)))
        return self._last_voice_request_id

    def _capture_begin(self, event, session):
        """Model-thread admission; PCM has already entered the per-user ring."""
        if session.get('mode', 'wake') not in {'transcribe', 'chat'} or self.background.closing:
            return False
        key = (event['guild_id'], event['channel_id'], event['user_id'])
        cutoff = max(session.get('started_monotonic', 0), session.get('speaker_since', {}).get(key[2], 0))
        if (key in self.trials or event.get('audio_received_monotonic', 0) < cutoff
                or not is_allowed_wake_phrase(event.get('phrase'), event.get('target'))):
            return False
        if time.monotonic() < self._transcription_echo_until.get(key[:2], 0):
            self._transcription_count(key[:2], 'suppressed_end_cue_echo_guard')
            return False
        with self._transcription_lock:
            if session.get('mode') == 'chat' and key[:2] in self._chat_turns:
                self._transcription_count(key[:2], 'suppressed_chat_busy')
                return False
            if self.sessions.get(key[0]) is not session or key in self._transcription_keys:
                self._transcription_count(key[:2], 'suppressed_pending')
                return False
            if len(self._transcription_keys) >= 7:
                self._transcription_count(key[:2], 'pipeline_full')
                return False
            if not self.capture.begin(event):
                self._transcription_count(key[:2], 'capture_rejected')
                return False
            self._transcription_keys[key] = event['id']
            self._capture_sessions[event['id']] = (session, key)
            if session.get('mode') == 'chat':
                self._chat_turns[key[:2]] = (event['id'], key[2])
        self._transcription_count(key[:2], 'capture_started')
        self._metadata({'kind': 'transcription', 'outcome': 'capture_started',
                        'guild_id': key[0], 'channel_id': key[1], 'user_id': key[2],
                        'event_id': event['id'], 'target': event['target'], 'phrase': event['phrase']})
        return True

    def _transcription_current(self, result, session):
        if (self.background.closing or self.sessions.get(result.guild_id) is not session
                or result.target not in self.active_targets
                or not is_allowed_wake_phrase(result.phrase, result.target)
                or session.get('mode', 'wake') not in {'transcribe', 'chat'} or not self.capture.is_current(result)):
            return False
        client = session['client']
        if not client.is_connected() or getattr(client.channel, 'id', None) != result.channel_id:
            return False
        guild = self.bot.get_guild(result.guild_id)
        member = guild.get_member(result.user_id) if guild else None
        if (member is None or getattr(member, 'bot', False) or not member.voice
                or getattr(member.voice.channel, 'id', None) != result.channel_id):
            return False
        channel = guild.get_channel(result.channel_id)
        if channel is None or getattr(guild, 'me', None) is None:
            return False
        own = channel.permissions_for(guild.me)
        human = channel.permissions_for(member)
        permitted = bool(own.view_channel and own.send_messages
                         and (session.get('mode') == 'chat' or own.embed_links)
                         and human.view_channel and human.connect)
        return permitted and (session.get('mode') != 'chat' or self._output_current(result, session))

    def _release_transcription(self, result):
        key = (result.guild_id, result.channel_id, result.user_id)
        with self._transcription_lock:
            if self._transcription_keys.get(key) == result.event_id:
                self._transcription_keys.pop(key, None)
        self._finish_chat_turn(key[0], key[1], result.event_id)

    def _finish_chat_turn(self, guild_id, channel_id, event_id):
        scope = (guild_id, channel_id)
        with self._transcription_lock:
            turn = self._chat_turns.get(scope)
            if turn is None or turn[0] != event_id:
                return
            self._chat_turns.pop(scope, None)
            self._transcription_echo_until[scope] = time.monotonic()+2
            session = self.sessions.get(guild_id)
            if session is not None and session['channel_id'] == channel_id:
                session['started_monotonic'] = time.monotonic()
        self.capture.clear_preroll(*scope)
        # Do not acquire the observer lock while holding admission's lock:
        # its model callback can concurrently be waiting to enter admission.
        if self.observer is not None:
            self.observer.reset_channel(*scope)

    def _enqueue_transcription(self, result, session):
        if not self._transcription_current(result, session):
            self._release_transcription(result)
            return False

        try:
            self._transcription_queue.put_nowait((result, session))
            self._transcription_count((result.guild_id, result.channel_id), 'queued')
            return True
        except asyncio.QueueFull:
            self._transcription_count((result.guild_id, result.channel_id), 'queue_full')
            self._release_transcription(result)
            return False

    def _prune_capture_owners(self):
        # Capture can invalidate a whole scope when its bounded tombstone map
        # rolls over. Release matching admission slots even without a result.
        orphaned = []
        with self._transcription_lock:
            snapshot = self.capture.snapshot()
            live = set(snapshot['active_event_ids']) | set(snapshot['ready_event_ids'])
            for event_id, (_, key) in list(self._capture_sessions.items()):
                if event_id not in live:
                    self._capture_sessions.pop(event_id, None)
                    if self._transcription_keys.get(key) == event_id:
                        self._transcription_keys.pop(key, None)
                    orphaned.append((key, event_id))
        for key, event_id in orphaned:
            self._finish_chat_turn(key[0], key[1], event_id)

    async def _capture_watch(self):
        while True:
            for result in self.capture.tick():
                with self._transcription_lock:
                    owner = self._capture_sessions.pop(result.event_id, None)
                if owner is None:
                    self._release_transcription(result)
                    continue
                await self._deliver_capture_end_cue(result, owner[0])
                accepted = self._enqueue_transcription(result, owner[0])
                if not accepted and self._transcription_current(result, owner[0]):
                    await self._publish_transcription(
                        result, owner[0], error='Whisper 等待佇列已滿，這句未送出；請稍後重新喚醒。')
                await asyncio.to_thread(self._metadata, {
                    'kind': 'transcription', 'outcome': 'queued' if accepted else 'discarded',
                    **result.metadata()})
            self._prune_capture_owners()
            await asyncio.sleep(.05)

    async def _deliver_capture_end_cue(self, result, session):
        """The clip is already frozen; this audio is never appended to it."""
        if not self._transcription_current(result, session):
            return
        scope = (result.guild_id, result.channel_id)
        event = {'id': result.id+':end', 'guild_id': result.guild_id,
                 'channel_id': result.channel_id, 'user_id': result.user_id,
                 'target': result.target, 'phrase': result.phrase,
                 'audio_received_monotonic': time.monotonic(),
                 'cue_stage': 'capture_end', 'capture_id': result.id}
        with self._cue_lock:
            if scope in self._cue_pending:
                pending = True
            else:
                pending = False
                self._cue_pending[scope] = {'event_id': event['id'], 'session': session,
                                            'cancelled': threading.Event(), 'timer': None,
                                            'stage': 'capture_end', 'user_id': result.user_id}
                self._transcription_echo_until[scope] = time.monotonic()+4
        if pending:
            await asyncio.to_thread(self._cue_outcome, event, 'suppressed_end_cue_busy')
            return
        # End cues bypass the wake-cue cooldown, while retaining its bounded
        # playback, expiry and cancellation rules.
        await self._deliver_cue(event, session)

    async def _transcription_worker(self):
        while True:
            result, session = await self._transcription_queue.get()
            try:
                self._transcription_job = result
                self._transcription_task = self.background.create(
                    self._run_transcription(result, session), name='wake-transcription-request')
                try:
                    await self._transcription_task
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
            finally:
                self._release_transcription(result)
                self._transcription_task = None
                self._transcription_job = None
                self._transcription_queue.task_done()

    async def _publish_transcription(self, result, session, transcript=None, error=None, *, return_message=False):
        if not self._transcription_current(result, session):
            return False
        guild = self.bot.get_guild(result.guild_id)
        member = guild.get_member(result.user_id)
        channel = guild.get_channel(result.channel_id)
        if session.get('mode') == 'chat':
            output = self._target_context(result.target, result.guild_id, result.channel_id, result.user_id)
            guild, member, channel = output['guild'], output['member'], output['channel']
            if error is None:
                return False
            reply = await channel.send(error, allowed_mentions=discord.AllowedMentions.none())
            if not self._transcription_current(result, session):
                try:
                    await reply.delete()
                except discord.HTTPException:
                    pass
                return False
            return reply if return_message else True
        escape = lambda text: discord.utils.escape_markdown(discord.utils.escape_mentions(str(text)))
        if error is not None:
            description = error
        elif transcript.empty:
            description = ('只辨識到喚醒詞，尚無後續內容。' if transcript.empty_reason == 'wake_only'
                           else '沒有辨識到文字，請在提示音後再說一句話。')
            if transcript.raw_text:
                description += '\n辨識原文：\n' + escape(transcript.raw_text[:1200])
        else:
            description = '辨識原文：\n' + escape(transcript.raw_text[:1500])
        number = '401' if result.target == 'i401' else '2501'
        embed = discord.Embed(title=f'{number} 語音辨識測試', description=description,
                              color=discord.Color.blurple())
        embed.set_author(name=str(member.display_name)[:80])
        if transcript is not None and not transcript.empty and transcript.text != transcript.raw_text:
            embed.add_field(name='去除喚醒詞後', value=escape(transcript.text[:800]), inline=False)
        footer = f'只收原發話者 · 音訊 {len(result.pcm)/192000:.1f} 秒'
        if transcript is not None:
            footer += f' · 辨識往返 {transcript.latency_seconds:.2f} 秒'
        if result.reason == 'max_duration':
            footer += ' · 已達 20 秒收音上限'
        embed.set_footer(text=footer)
        if not self._transcription_current(result, session):
            return False
        reply = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        if not self._transcription_current(result, session):
            try:
                await reply.delete()
            except discord.HTTPException:
                pass
            return False
        return reply if return_message else True

    async def _run_transcription(self, result, session):
        scope = (result.guild_id, result.channel_id)
        if not self._transcription_current(result, session):
            return
        if session.get('mode') == 'chat' and time.monotonic()-result.ended_at > 30:
            self._transcription_count(scope, 'expired')
            await self._publish_transcription(result, session, error='這句等候太久，請重新喚醒後再說一次。')
            return
        self._transcription_count(scope, 'requests')
        try:
            transcript = await self.transcriber.transcribe(
                result.pcm, language='zh', wake_phrase=result.phrase,
                still_valid=lambda: self._transcription_current(result, session))
            if not self._transcription_current(result, session):
                return
            chatting = session.get('mode') == 'chat'
            published = False if chatting else await self._publish_transcription(result, session, transcript)
            self._transcription_count(scope, 'empty' if transcript.empty else 'completed')
            await asyncio.to_thread(self._metadata, {
                'kind': 'transcription', 'outcome': 'empty' if transcript.empty else 'completed',
                **result.metadata(), 'published': bool(published), 'text_characters': len(transcript.raw_text),
                'language': transcript.language, 'latency_seconds': transcript.latency_seconds,
                'processing_seconds': transcript.processing_seconds})
            if chatting and not transcript.empty and self._transcription_current(result, session):
                await self._run_chat(result, session, transcript, self._voice_request_id())
        except WakeTranscriptionCancelled:
            self._transcription_count(scope, 'cancelled')
        except WakeTranscriptionBusy:
            self._transcription_count(scope, 'busy')
            await self._publish_transcription(result, session, error='Whisper 目前忙碌，這句未完成辨識；請稍後重新喚醒。')
        except WakeTranscriptionError:
            self._transcription_count(scope, 'errors')
            await self._publish_transcription(result, session, error='Whisper 暫時無法完成辨識；請稍後重試。')
        except asyncio.CancelledError:
            raise
        except Exception:
            self._transcription_count(scope, 'errors')
            LOG.exception('Wake transcription test failed')

    async def _run_chat(self, result, session, transcript, source_id):
        scope = (result.guild_id, result.channel_id)
        if not self._transcription_current(result, session) or not transcript.text.strip():
            return
        try:
            service = self._ensure_chat(result.target)
            output = self._target_context(result.target, result.guild_id, result.channel_id, result.user_id)
            member, channel = output['member'], output['channel']
            self._transcription_count(scope, 'ai_requests')
            self._transcription_count(scope, result.target+'_ai_requests')
            started = time.monotonic()
            outcome = await service.reply(
                member, channel, transcript.text,
                still_valid=lambda: self._transcription_current(result, session), request_id=source_id)
            self._transcription_count(scope, 'ai_'+outcome.outcome)
            self._transcription_count(scope, result.target+'_ai_'+outcome.outcome)
            self._transcription_count(scope, 'ai_tts_queued' if outcome.tts_queued else 'ai_tts_skipped')
            await asyncio.to_thread(self._metadata, {
                'kind': 'voice_chat', **result.metadata(), 'outcome': outcome.outcome,
                'tts_queued': outcome.tts_queued,
                'speech_status': getattr(outcome, 'speech_status', 'unknown'),
                'elapsed_seconds': time.monotonic()-started})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._transcription_count(scope, 'ai_errors')
            self._transcription_count(scope, result.target+'_ai_errors')
            LOG.warning('Wake AI reply failed: %s', type(exc).__name__)
            number = '401' if result.target == 'i401' else '2501'
            await self._publish_transcription(result, session, error=f'{number} AI 這次未能完成回覆，請稍後再試。')

    def _cancel_transcriptions(self, guild_id, channel_id, user_id=None):
        scope = (guild_id, channel_id)
        matches = lambda result: ((result.guild_id, result.channel_id) == scope
                                   and (user_id is None or result.user_id == user_id))
        with self._transcription_lock:
            for key in list(self._transcription_keys):
                if key[:2] == scope and (user_id is None or key[2] == user_id):
                    self._transcription_keys.pop(key, None)
            for event_id, (_, key) in list(self._capture_sessions.items()):
                if key[:2] == scope and (user_id is None or key[2] == user_id):
                    self._capture_sessions.pop(event_id, None)
        retained = []
        while True:
            try:
                queued = self._transcription_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            self._transcription_queue.task_done()
            if not matches(queued[0]):
                retained.append(queued)
        for queued in retained:
            self._transcription_queue.put_nowait(queued)
        if (self._transcription_job is not None and matches(self._transcription_job)
                and self._transcription_task is not None):
            self._transcription_task.cancel()
        turn = self._chat_turns.get(scope)
        if turn is not None and (user_id is None or turn[1] == user_id):
            self._finish_chat_turn(guild_id, channel_id, turn[0])
        with self._cue_lock:
            pending = self._cue_pending.get(scope)
            if (pending is not None and pending.get('stage') == 'capture_end'
                    and (user_id is None or pending.get('user_id') == user_id)):
                pending['cancelled'].set()
                self._cue_finished(scope, pending['event_id'])

    def _cue_outcome(self, event, outcome):
        scope = (event['guild_id'], event['channel_id'])
        with self._cue_lock:
            self._cue_counts.setdefault(scope, Counter())[outcome] += 1
            if len(self._cue_counts) > 128:
                victim = next((key for key in self._cue_counts if key != scope and key not in self._cue_pending), None)
                if victim is not None:
                    self._cue_counts.pop(victim, None)
        self._metadata({'kind': 'cue', 'event_id': event['id'], 'target': event['target'],
                        'guild_id': scope[0], 'channel_id': scope[1], 'outcome': outcome,
                        'stage': event.get('cue_stage', 'wake'), 'capture_id': event.get('capture_id')})

    def _on_candidate(self, event):
        """Model-thread callback; at most one queued/playing cue per channel."""
        self._metadata(event)
        if (event.get('target') not in self.active_targets
                or not is_allowed_wake_phrase(event.get('phrase'), event.get('target'))):
            return
        scope = (event['guild_id'], event['channel_id'])
        owner = self.sessions.get(scope[0])
        if owner is not None and owner['channel_id'] == scope[1]:
            accepted = self._capture_begin(event, owner)
            key = (*scope, event['user_id'])
            if owner.get('mode', 'wake') in {'transcribe', 'chat'} and key not in self.trials and not accepted:
                self._cue_outcome(event, 'suppressed_capture_unavailable')
                return
        with self._cue_lock:
            session = self.sessions.get(scope[0])
            if (self.background.closing or self._loop is None or session is None
                    or session['channel_id'] != scope[1]):
                return
            if event.get('audio_received_monotonic', time.monotonic()) < session.get('started_monotonic', 0):
                return
            if scope in self._cue_pending or time.monotonic() < self._cue_cooldown.get(scope, 0):
                suppressed = True
            else:
                suppressed = False
                self._cue_pending[scope] = {'event_id': event['id'], 'session': session,
                                            'cancelled': threading.Event(), 'timer': None,
                                            'stage': 'wake', 'user_id': event['user_id']}
        if suppressed:
            self._cue_outcome(event, 'suppressed_busy_or_cooldown')
            return
        try:
            self._loop.call_soon_threadsafe(self._schedule_cue, dict(event), session)
        except RuntimeError:
            self._cue_finished(scope, event['id'])

    def _schedule_cue(self, event, session):
        scope = (event['guild_id'], event['channel_id'])
        if self.background.closing:
            self._cue_finished(scope, event['id'])
            return
        self.background.create(self._deliver_cue(event, session), name='wake-hit-cue')

    def _cue_finished(self, scope, event_id):
        with self._cue_lock:
            pending = self._cue_pending.get(scope)
            if pending is None or pending['event_id'] != event_id:
                return
            self._cue_pending.pop(scope, None)
            if pending['timer'] is not None:
                pending['timer'].cancel()
            self._cue_cooldown[scope] = time.monotonic()+2
            if pending.get('stage') == 'capture_end':
                self._transcription_echo_until[scope] = time.monotonic()+2

    def _expire_cue(self, scope, event_id):
        with self._cue_lock:
            pending = self._cue_pending.get(scope)
            if pending is None or pending['event_id'] != event_id:
                return
            pending['cancelled'].set()
            self._cue_counts.setdefault(scope, Counter())['expired'] += 1
        self._cue_finished(scope, event_id)

    async def _deliver_cue(self, event, session):
        scope = (event['guild_id'], event['channel_id'])
        enqueued = False
        try:
            with self._cue_lock:
                pending = self._cue_pending.get(scope)
                if pending is None or pending['event_id'] != event['id']:
                    return
            current = self.sessions.get(scope[0])
            client = session['client']
            guild = self.bot.get_guild(scope[0])
            member = guild.get_member(event['user_id']) if guild else None
            if (current is not session or self.background.closing or pending['cancelled'].is_set()
                    or event['target'] not in self.active_targets or not client.is_connected()
                    or not is_allowed_wake_phrase(event.get('phrase'), event.get('target'))
                    or getattr(client.channel, 'id', None) != scope[1]
                    or member is None or not member.voice or member.voice.channel.id != scope[1]):
                await asyncio.to_thread(self._cue_outcome, event, 'skipped_session_changed')
                return
            if event.get('audio_received_monotonic', time.monotonic()) < session.get('started_monotonic', 0):
                await asyncio.to_thread(self._cue_outcome, event, 'skipped_stale')
                return
            age = time.monotonic()-event.get('audio_received_monotonic', time.monotonic())
            if age > 3 or age < 0:
                await asyncio.to_thread(self._cue_outcome, event, 'skipped_stale')
                return
            tts = self.bot.get_cog('TextToSpeech')
            if session.get('mode') == 'chat':
                output = self._target_context(event['target'], scope[0], scope[1], event['user_id'])
                client = output['guild'].voice_client
                expected = session.get('output_clients', {}).get(event['target'])
                if (client is None or client is not expected or not client.is_connected()
                        or getattr(client.channel, 'id', None) != scope[1]):
                    await asyncio.to_thread(self._cue_outcome, event, 'skipped_output_changed')
                    return
                tts = output['tts']
            if tts is None:
                await asyncio.to_thread(self._cue_outcome, event, 'skipped_playback_unavailable')
                return

            def finished():
                if self._loop is not None and not self._loop.is_closed():
                    self._loop.call_soon_threadsafe(self._cue_finished, scope, event['id'])

            pending['timer'] = self._loop.call_later(4, self._expire_cue, scope, event['id'])
            enqueued = await tts.application.play_cue(
                client, self.prompt_paths[event['target']], cancelled=pending['cancelled'],
                on_finished=finished, max_wait=1.0)
            await asyncio.to_thread(self._cue_outcome, event, 'queued' if enqueued else 'skipped_playback_busy')
        except asyncio.CancelledError:
            with self._cue_lock:
                pending = self._cue_pending.get(scope)
                if pending is not None and pending['event_id'] == event['id']:
                    pending['cancelled'].set()
            raise
        except Exception:
            LOG.exception('Voice-wake hit cue failed')
            await asyncio.to_thread(self._cue_outcome, event, 'error')
        finally:
            if not enqueued:
                self._cue_finished(scope, event['id'])

    async def _engine(self):
        if self.observer is None:
            self.observer = VoiceWakeObserver(
                manifest_path=Path(os.getenv('VOICE_WAKE_MANIFEST', str(DEFAULT_MANIFEST))),
                threshold=float(os.getenv('VOICE_WAKE_THRESHOLD', str(DEFAULT_THRESHOLD))),
                score=float(os.getenv('VOICE_WAKE_SCORE', '1.0')),
                targets=self.active_targets, callback=self._on_candidate)
        await self.observer.start()
        return self.observer

    def has_active_in_voice_channel(self, guild_id, channel_id):
        session = self.sessions.get(guild_id)
        return bool(session and session['channel_id'] == channel_id)

    def has_active_output_for(self, bot, guild_id, channel_id):
        for session in (self.sessions.get(guild_id), self._starting_outputs.get(guild_id)):
            if (session is not None and session['channel_id'] == channel_id
                    and any(peer is bot for peer in session.get('output_bots', {}).values())):
                return True
        return False

    async def start_session(self, member, *, mode='wake'):
        if mode not in {'wake', 'transcribe', 'chat'}:
            raise ValueError('未知的語音測試模式。')
        guild, channel = member.guild, member.voice.channel
        async with self._lock:
            self._check_open()
            self._loop = asyncio.get_running_loop()
            if guild.id in self.sessions:
                if self.sessions[guild.id]['channel_id'] != channel.id:
                    raise RuntimeError('請先停止另一個語音頻道的喚醒旁觀。')
                if self.sessions[guild.id].get('mode', 'wake') != mode:
                    raise ValueError('此頻道已在其他測試模式，請先 /voicewake action:stop 再切換模式。')
                return
            outputs = {}
            if mode in {'transcribe', 'chat'}:
                own = channel.permissions_for(guild.me)
                if not (own.view_channel and own.send_messages and (mode == 'chat' or own.embed_links)):
                    raise ValueError('401 需要語音聊天室的查看與傳送權限；文字測試模式另需嵌入連結權限。')
                if mode == 'chat':
                    if not own.speak:
                        raise ValueError('401 需要此語音頻道的發言權限，才能播放 AI 回覆。')
                    for target in self.active_targets:
                        self._ensure_chat(target)
                        output = self._target_context(target, guild.id, channel.id, member.id)
                        existing = output['guild'].voice_client
                        if existing and getattr(existing.channel, 'id', None) != channel.id:
                            number = '401' if target == 'i401' else '2501'
                            raise ValueError(f'{number} 正在另一個語音頻道，請先結束該處連線再啟用。')
                        outputs[target] = output
                await self._ensure_transcription()
            observer = await self._engine()
            self._check_open()
            if not member.voice or member.voice.channel != channel:
                raise RuntimeError('你已離開原本的語音頻道，請重新開始。')
            client = await ensure_voice_channel(self.bot, channel, allow_move=False)
            self._check_open()
            if not member.voice or member.voice.channel != channel or client.channel != channel:
                raise RuntimeError('語音頻道已變更，請重新開始。')
            if not isinstance(client, CaptionVoiceClient):
                raise RuntimeError('這個功能需要 I-401 的語音接收連線。')
            output_bots = {target: output['bot'] for target, output in outputs.items()}
            output_clients = {'i401': client}
            if outputs:
                self._starting_outputs[guild.id] = {'channel_id': channel.id, 'output_bots': output_bots}
                try:
                    for target, output in outputs.items():
                        peer_client = client if target == 'i401' else await ensure_voice_channel(
                            output['bot'], output['channel'], allow_move=False)
                        self._check_open()
                        if (not peer_client.is_connected() or getattr(peer_client.channel, 'id', None) != channel.id
                                or not member.voice or member.voice.channel.id != channel.id):
                            raise RuntimeError('啟用途中語音連線已變更，請重新開始。')
                        output_clients[target] = peer_client
                        output['tts'].cancel_idle_disconnect(output['guild'])
                except BaseException:
                    self._starting_outputs.pop(guild.id, None)
                    self._schedule_output_idle(guild.id, output_bots)
                    raise
            try:
                observer.enable(guild.id, channel.id)
                if mode in {'transcribe', 'chat'}:
                    self.capture.enable(guild.id, channel.id)
            except BaseException:
                self._starting_outputs.pop(guild.id, None)
                observer.disable(guild.id, channel.id)
                self.capture.disable(guild.id, channel.id)
                self._schedule_output_idle(guild.id, output_bots)
                raise
            session = {'channel_id': channel.id, 'owner_id': member.id, 'client': client,
                       'started_monotonic': time.monotonic(), 'mode': mode, 'speaker_since': {},
                       'output_bots': output_bots, 'output_clients': output_clients}
            self.sessions[guild.id] = session
            self._starting_outputs.pop(guild.id, None)
            self._session_modes[(guild.id, channel.id)] = mode
            if len(self._session_modes) > 128:
                active = {(gid, value['channel_id']) for gid, value in self.sessions.items()}
                victim = next((scope for scope in self._session_modes if scope not in active), None)
                if victim is not None:
                    self._session_modes.pop(victim, None)

            def feed(user, data):
                # Re-check current membership, not just a stale queued SSRC.
                voice = getattr(user, 'voice', None)
                if (voice is not None and getattr(getattr(voice, 'channel', None), 'id', None) == channel.id):
                    if mode == 'chat':
                        with self._transcription_lock:
                            turn = self._chat_turns.get((guild.id, channel.id))
                            if turn is not None:
                                # Once admitted, only the original speaker feeds
                                # capture. KWS sleeps through ASR, AI and playback.
                                if user.id == turn[1] and turn[0] in self._capture_sessions:
                                    self.capture.feed(guild.id, channel.id, user, data.pcm)
                                return
                            if time.monotonic() < self._transcription_echo_until.get((guild.id, channel.id), 0):
                                return
                    if mode in {'transcribe', 'chat'}:
                        self.capture.feed(guild.id, channel.id, user, data.pcm)
                    accepted = observer.feed(guild.id, channel.id, user, data.pcm)
                    if accepted:
                        with self._trial_lock:
                            key = (guild.id, channel.id, user.id)
                            if key in self._trial_packets:
                                self._trial_packets[key] += 1

            client.subscribe_audio('voice-wake-shadow', feed)
            try:
                await client.ensure_speech_monitor()
                self._check_open()
                if self.sessions.get(guild.id) is not session:
                    raise RuntimeError('旁觀已在啟用途中停止，請重新開始。')
            except BaseException:
                client.unsubscribe_audio('voice-wake-shadow')
                self.sessions.pop(guild.id, None)
                observer.disable(guild.id, channel.id)
                self.capture.disable(guild.id, channel.id)
                self._cancel_transcriptions(guild.id, channel.id)
                self._schedule_output_idle(guild.id, output_bots)
                raise
            tts = self.bot.get_cog('TextToSpeech')
            if tts:
                tts.cancel_idle_disconnect(guild)
            labels = getattr(getattr(observer, 'engine', None), 'labels', {})
            await asyncio.to_thread(self._metadata, {
                'kind': 'start', 'mode': 'shadow', 'guild_id': guild.id,
                'channel_id': channel.id, 'owner_id': member.id,
                'threshold': getattr(observer, 'threshold', DEFAULT_THRESHOLD),
                'score': getattr(observer, 'score', 1.0),
                'test_mode': mode,
                'active_targets': list(self.active_targets),
                'keyword_policy': 'hey_or_ok_prefix_v1',
                'wake_phrases': {target: sorted(phrase for phrase, identity in labels.items() if identity == target)
                                 for target in self.active_targets}})

    async def stop_session(self, guild_id, reason='stopped'):
        session = self.sessions.pop(guild_id, None)
        if session is None:
            return
        client = session['client']
        scope = (guild_id, session['channel_id'])
        self.capture.disable(*scope)
        self._cancel_transcriptions(*scope)
        self._transcription_echo_until.pop(scope, None)
        with self._cue_lock:
            pending = self._cue_pending.get(scope)
            if pending is not None:
                pending['cancelled'].set()
                self._cue_finished(scope, pending['event_id'])
            self._cue_cooldown.pop(scope, None)
        client.unsubscribe_audio('voice-wake-shadow')
        self.observer.disable(guild_id, session['channel_id'])
        # Do not stop the reader: captions and VAD may still own it.
        guild = self.bot.get_guild(guild_id)
        tts = self.bot.get_cog('TextToSpeech')
        if guild and tts:
            tts.schedule_idle_disconnect(guild)
        self._schedule_output_idle(guild_id, {target: bot for target, bot in session.get('output_bots', {}).items()
                                             if bot is not self.bot})
        await asyncio.to_thread(self._metadata, {
            'kind': 'stop', 'mode': 'shadow', 'guild_id': guild_id,
            'channel_id': session['channel_id'], 'reason': reason,
            'snapshot': self.snapshot(guild_id, session['channel_id'])})

    def snapshot(self, guild_id, channel_id):
        if self.observer is None:
            return {'mode': 'shadow', 'ready': False, 'channels': []}
        result = {**self.observer.snapshot(guild_id, channel_id), 'metadata_error': self._log_error,
                  'active_targets': list(self.active_targets)}
        with self._transcription_lock:
            result['transcription'] = {
                'mode': self._session_modes.get((guild_id, channel_id), 'wake'),
                'chat_busy': (guild_id, channel_id) in self._chat_turns,
                'queue_depth': self._transcription_queue.qsize(),
                'running': bool(self._transcription_job is not None
                                and (self._transcription_job.guild_id, self._transcription_job.channel_id)
                                == (guild_id, channel_id)),
                'capture': self.capture.snapshot(guild_id, channel_id),
                'counters': dict(self._transcription_counts.get((guild_id, channel_id), {})),
            }
        with self._cue_lock:
            for channel in result['channels']:
                channel['cue_counts'] = dict(self._cue_counts.get(
                    (channel.get('guild_id', guild_id), channel.get('channel_id', channel_id)), {}))
        return result

    @staticmethod
    def status_text(snapshot):
        channels = snapshot.get('channels', [])
        if not channels:
            return '尚無此頻道的語音喚醒觀察紀錄。'
        item = channels[0]
        counts = item['counters']
        labels = item.get('annotations', item.get('candidate_labels_recent', {}))
        active = snapshot.get('active_targets', ['i401', 'u2501'])
        enabled_names = '、'.join('401' if target == 'i401' else '2501' for target in active)
        transcription = snapshot.get('transcription', {})
        chatting = transcription.get('mode') == 'chat'
        transcribing = transcription.get('mode') in {'transcribe', 'chat'}
        lines = [
            '語音喚醒旁觀：' + ('啟用中' if item['enabled'] else '已停止'),
            (f'啟用角色：{enabled_names}；Whisper → 對應角色的 AI 文字與語音回覆，只收原發話者，每輪都需喚醒。' if chatting else
             f'啟用角色：{enabled_names}；Whisper 文字測試，只收原發話者，不接 AI 回答。' if transcribing else
             f'啟用角色：{enabled_names}；命中播放本機提示音，不啟動 Whisper、AI 或 TTS 生成。'),
            f"觀察 {item['elapsed_seconds']/60:.1f} 分鐘；已分析音訊 {item['processed_audio_seconds']:.1f} 秒（各人累計）。",
            f"候選：401 {item['targets'].get('i401', 0)}／2501 {'未啟用' if 'u2501' not in active else item['targets'].get('u2501', 0)}；"
            f"人工確認 {labels.get('confirmed', 0)}／誤觸 {labels.get('false_positive', 0)}。",
            f"喚醒運算 CPU：單核心等效 {item['worker_cpu_one_core_percent']:.2f}%（按觀察時間平均）。",
            f"佇列丟棄 {counts.get('queue_dropped_packets', 0)}／過時丟棄 {counts.get('stale_dropped_packets', 0)}／"
            f"推論錯誤 {counts.get('inference_errors', 0)}。",
        ]
        if transcribing:
            stt = transcription.get('counters', {})
            active_clips = transcription.get('capture', {}).get('active_captures', 0)
            lines.append(f"Whisper：收音 {active_clips}／共用待辨識 {transcription.get('queue_depth', 0)}／"
                         f"辨識中 {int(transcription.get('running', False))}；完成 {stt.get('completed', 0)}／"
                         f"空白 {stt.get('empty', 0)}／忙碌 {stt.get('busy', 0)}／錯誤 {stt.get('errors', 0)}。")
            if chatting:
                lines.append(f"AI 問答：請求 {stt.get('ai_requests', 0)}／回覆 {stt.get('ai_completed', 0)}／"
                             f"忙碌 {stt.get('ai_busy', 0)}／逾時 {stt.get('ai_timeout', 0)}／"
                             f"錯誤 {stt.get('ai_errors', 0)+stt.get('ai_error', 0)}；本頻道問答"
                             + ('處理中，暫停新喚醒。' if transcription.get('chat_busy') else '待命。'))
                lines.append(f"AI 語音：已排入 {stt.get('ai_tts_queued', 0)}／"
                             f"未排入 {stt.get('ai_tts_skipped', 0)}（含靜音、忙碌或錯誤）。")
                lines.append(f"角色回覆：401 {stt.get('i401_ai_completed', 0)}／2501 {stt.get('u2501_ai_completed', 0)}。")
        words = snapshot.get('wake_phrases', {})
        if words:
            allowed = [phrase for target in active for phrase in words.get(target, [])]
            lines.insert(2, '有效喚醒詞：' + '／'.join(allowed) + '；單獨叫數字名字不觸發。')
        for target, trial in item['trials'].items():
            if target not in active:
                lines.append(f'{TARGET_NAMES[target]}：未啟用測試。')
                continue
            hit, miss = trial.get('hit', 0), trial.get('miss', 0)
            value = f'{100*hit/(hit+miss):.1f}%' if hit+miss else '尚無試叫'
            lines.append(f'{TARGET_NAMES[target]} 受控試叫：{value}（命中 {hit}／漏接 {miss}）。')
        cues = item.get('cue_counts', {})
        skipped = sum(count for key, count in cues.items() if key.startswith(('skipped_', 'suppressed_', 'expired')))
        lines.append(f"提示音：已排入 {cues.get('queued', 0)}／略過 {skipped}／錯誤 {cues.get('error', 0)}。")
        elapsed = item['elapsed_seconds']
        if elapsed:
            lines.append(f"已標註誤觸／頻道觀察小時：{labels.get('false_positive', 0)*3600/elapsed:.2f}（未完整標註時為下限）。")
        if item.get('speaker_audio_hours'):
            lines.append(f"已標註誤觸／已分析發話者音訊小時：{labels.get('false_positive', 0)/item['speaker_audio_hours']:.2f}。")
        lines.append('最近候選（可用 action:label 標註）：')
        for event in item['events'][-5:]:
            lines.append(f"`{event['id']}` {TARGET_NAMES[event['target']]}／使用者 {event['user_id']}／{event['label']}")
        if snapshot.get('threshold') is not None:
            lines.insert(2, f"叫名門檻：{snapshot['threshold']:g}（越低越容易觸發）；關鍵詞加權：{snapshot.get('score', 1):g}。")
        if snapshot.get('error'):
            lines.append('喚醒推論曾發生錯誤，請查看服務日誌。')
        if snapshot.get('metadata_error'):
            lines.append('事件日誌無法保存，請先匯出本次統計並檢查磁碟。')
        return '\n'.join(lines)

    async def _trial(self, interaction, channel, target, session, before, deadline=None, expected_phrase=None):
        key = (interaction.guild_id, channel.id, interaction.user.id)
        try:
            deadline = time.monotonic()+10 if deadline is None else deadline
            seen = {event['id'] for event in before['events']}
            await asyncio.sleep(10)
            with self._trial_lock:
                packets = self._trial_packets.pop(key, 0)
            # Allow the bounded decoder backlog and end-of-speech lookahead to
            # finish; late audio is excluded by its receive clock below.
            await asyncio.sleep(1.6)
            if self.sessions.get(interaction.guild_id) is not session:
                await interaction.followup.send('旁觀已停止或連線變更，這次試叫不列入統計。', ephemeral=True)
                return
            member = interaction.guild.get_member(interaction.user.id)
            if key in self._invalid_trials or not member or not member.voice or member.voice.channel.id != channel.id:
                await interaction.followup.send('你已離開測試頻道，這次試叫不列入統計。', ephemeral=True)
                return
            after = self.snapshot(interaction.guild_id, channel.id)['channels'][0]
            if not packets:
                await interaction.followup.send('沒有收到你的音訊，這次試叫不列入統計。', ephemeral=True)
                return
            settled = getattr(self.observer, 'settled', None)
            if settled is not None and not settled(interaction.guild_id, channel.id, interaction.user.id, deadline):
                await interaction.followup.send('音訊尚未處理完或超過試叫視窗仍在說話，這次試叫不列入統計。', ephemeral=True)
                return
            invalid_counters = ('queue_dropped_packets', 'stale_dropped_packets', 'inference_errors')
            if any(after['counters'].get(key, 0) != before['counters'].get(key, 0) for key in invalid_counters):
                await interaction.followup.send('測試期間有音訊丟棄或推論錯誤，這次試叫不列入統計。', ephemeral=True)
                return
            found = [event for event in after['events'] if event['id'] not in seen
                     and event['user_id'] == interaction.user.id
                     and event.get('audio_received_monotonic', deadline) <= deadline]
            detected = any(event['target'] == target
                           and (expected_phrase is None or event.get('phrase') == expected_phrase)
                           for event in found)
            other_phrases = sorted({event.get('phrase') for event in found
                                    if event['target'] == target and event.get('phrase') != expected_phrase
                                    and is_allowed_wake_phrase(event.get('phrase'), target)})
            if expected_phrase is not None and not detected and other_phrases:
                await asyncio.to_thread(self._metadata, {
                    'kind': 'trial_invalid', 'guild_id': interaction.guild_id, 'channel_id': channel.id,
                    'user_id': interaction.user.id, 'expected_phrase': expected_phrase,
                    'observed_phrases': other_phrases, 'reason': 'different_valid_phrase'})
                await interaction.followup.send(
                    f"偵測到「{'／'.join(other_phrases)}」，本次指定「{expected_phrase}」。"
                    '請依提示試叫，這次不列入命中率。', ephemeral=True)
                return
            self.observer.record_trial(interaction.guild_id, channel.id, interaction.user.id, target, detected)
            await asyncio.to_thread(self._metadata, {
                'kind': 'trial', 'guild_id': interaction.guild_id, 'channel_id': channel.id,
                'user_id': interaction.user.id, 'expected': target, 'detected': detected,
                'expected_phrase': expected_phrase,
                'observed_targets': [event['target'] for event in found],
                'observed_phrases': [event.get('phrase') for event in found]})
            await interaction.followup.send(
                f"這次 {expected_phrase or TARGET_NAMES[target]} 試叫：{'命中' if detected else '漏接'}。"
                '請每次只叫一次；沒有實際試叫的回合請勿作為辨識率依據。', ephemeral=True)
        finally:
            self.trials.discard(key)
            self._invalid_trials.discard(key)
            self.capture.remove_user(*key)
            with self._trial_lock:
                self._trial_packets.pop(key, None)

    async def _watch(self):
        while True:
            for guild_id, session in list(self.sessions.items()):
                client = session['client']
                if self.sessions.get(guild_id) is not session:
                    continue
                if not client.is_connected() or getattr(client.channel, 'id', None) != session['channel_id']:
                    await self.stop_session(guild_id, 'voice_connection_changed')
                    continue
                output_changed = False
                for target, peer in session.get('output_bots', {}).items():
                    peer_guild = peer.get_guild(guild_id)
                    peer_client = peer_guild.voice_client if peer_guild else None
                    ready = getattr(peer, 'is_ready', None)
                    if (self._target_bot(target) is not peer
                            or peer_client is None or peer_client is not session['output_clients'].get(target)
                            or not peer_client.is_connected()
                            or getattr(peer_client.channel, 'id', None) != session['channel_id']
                            or (callable(ready) and not ready())):
                        output_changed = True
                        break
                if output_changed:
                    await self.stop_session(guild_id, 'output_voice_connection_changed')
                    continue
                guild = self.bot.get_guild(guild_id)
                channel = guild.get_channel(session['channel_id']) if guild else None
                if not channel or not any(not user.bot for user in channel.members):
                    await self.stop_session(guild_id, 'no_human_members')
                    continue
                captions = self.bot.get_cog('SpeechCaptions')
                if not captions or guild_id not in captions.starting_receivers:
                    try:
                        if 'voice-wake-shadow' not in getattr(client, '_audio_observers', {}):
                            await self.stop_session(guild_id, 'audio_observer_failed')
                            continue
                        if not client.is_listening():
                            self.observer.reset_channel(guild_id, session['channel_id'])
                            session['started_monotonic'] = time.monotonic()
                            self.capture.reset_channel(guild_id, session['channel_id'])
                            self._cancel_transcriptions(guild_id, session['channel_id'])
                            self._invalid_trials.update(key for key in self.trials if key[:2] == (guild_id, session['channel_id']))
                        await client.ensure_speech_monitor()
                    except Exception:
                        LOG.exception('Voice-wake receive monitor failed')
                        if self.sessions.get(guild_id) is session:
                            await self.stop_session(guild_id, 'receive_monitor_failed')
            await asyncio.sleep(2)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        session = self.sessions.get(member.guild.id)
        if session is None or before.channel == after.channel:
            return
        if member.id == getattr(self.bot.user, 'id', None):
            await self.stop_session(member.guild.id, 'bot_moved_or_disconnected')
        elif (any(member.id == getattr(getattr(peer, 'user', None), 'id', None)
                  for peer in session.get('output_bots', {}).values())
              and getattr(after.channel, 'id', None) != session['channel_id']):
            await self.stop_session(member.guild.id, 'output_bot_moved_or_disconnected')
        elif ((before.channel and before.channel.id == session['channel_id'])
              or (after.channel and after.channel.id == session['channel_id'])):
            session.setdefault('speaker_since', {})[member.id] = time.monotonic()
            if len(session['speaker_since']) > 256:
                session['speaker_since'].pop(next(iter(session['speaker_since'])))
            self.observer.remove_user(member.guild.id, session['channel_id'], member.id)
            self.capture.remove_user(member.guild.id, session['channel_id'], member.id)
            self._cancel_transcriptions(member.guild.id, session['channel_id'], member.id)
            key = (member.guild.id, session['channel_id'], member.id)
            if key in self.trials:
                self._invalid_trials.add(key)

    @app_commands.command(name='voicewake', description='401／2501 獨立語音喚醒，可選單句辨識或對應角色的 AI 語音問答。')
    @app_commands.guild_only()
    @app_commands.describe(action='start/stop/status、trial 十秒試叫、label 標註候選、export 匯出報告。',
                           target='trial 要試叫的角色。', event_id='label 的候選事件編號。',
                           prefix='trial 的喚醒前綴：嘿或 OK，預設嘿。',
                           mode='start 的模式：wake 只測喚醒；transcribe 顯示辨識文字；chat 由喚醒角色正常聊天並朗讀。',
                           verdict='confirmed 正確、false_positive 誤觸、uncertain 不確定。')
    async def voicewake(self, interaction: discord.Interaction,
                        action: Literal['start', 'stop', 'status', 'trial', 'label', 'export'],
                        target: Literal['401', '2501'] | None = None, event_id: str | None = None,
                        verdict: Literal['confirmed', 'false_positive', 'uncertain'] | None = None,
                        prefix: Literal['嘿', 'OK'] = '嘿',
                        mode: Literal['wake', 'transcribe', 'chat'] = 'wake'):
        member = interaction.user
        channel = member.voice.channel if isinstance(member, discord.Member) and member.voice else None
        if not isinstance(channel, discord.VoiceChannel):
            await interaction.response.send_message('請先加入要測試的一般語音頻道。', ephemeral=True)
            return
        manager = channel.permissions_for(member).manage_channels
        session = self.sessions.get(interaction.guild_id)
        owner = bool(session and session['owner_id'] == member.id and session['channel_id'] == channel.id)
        if action == 'export' and not await self.bot.is_owner(member):
            await interaction.response.send_message('匯出報告限 Bot 維運者。', ephemeral=True)
            return
        if action in {'start', 'stop'} and not (manager or (action != 'start' and owner)):
            await interaction.response.send_message('開始旁觀需要管理頻道權限；停止也可由本次發起者操作。', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            if action == 'start':
                await self.start_session(member, mode=mode)
                if mode == 'chat':
                    await interaction.followup.send(
                        '已啟用 401／2501 語音問答。每次說「嘿／OK 四零一」或「嘿／OK 二五零一」後接一句話；'
                        '只收原發話者，開始及收音結束各播一次該角色的提示音。\n'
                        '由叫到的角色正常聊天回覆並依目前放送設定朗讀，不顯示辨識測試文字框。'
                        '同頻道一次一輪，等待 AI 及播報期間暫停新喚醒。\n'
                        'action:stop 結束。', ephemeral=True)
                    return
                if mode == 'transcribe':
                    await interaction.followup.send(
                        '已啟用 401／2501 Whisper 文字測試。說「嘿／OK＋名字」後接一句話；'
                        '只收原發話者，辨識文字會顯示在此語音頻道聊天室。\n'
                        '命中及收音結束各播一次提示音。前四秒保留說話時間，之後靜音一秒收尾，最多收二十秒。\n'
                        '不接 AI 回答或長期記憶。', ephemeral=True)
                    return
                await interaction.followup.send('已啟用 401／2501 語音喚醒測試，只接受「嘿／OK＋完整名字」。\n'
                                                '命中播放你提供的對應角色提示音。\n'
                                                '不啟動 Whisper 或 AI 回答。\n'
                                                '可用 action:trial 開始十秒試叫；action:status 查看結果。', ephemeral=True)
            elif action == 'stop':
                if not self.has_active_in_voice_channel(interaction.guild_id, channel.id):
                    raise ValueError('此頻道目前未啟用喚醒旁觀。')
                await self.stop_session(interaction.guild_id)
                await interaction.followup.send('已停止語音喚醒旁觀，保留本次執行的統計。', ephemeral=True)
            elif action == 'status':
                await interaction.followup.send(self.status_text(self.snapshot(interaction.guild_id, channel.id)), ephemeral=True)
            elif action == 'export':
                payload = json.dumps(self.snapshot(interaction.guild_id, channel.id), ensure_ascii=False, indent=2)
                await interaction.followup.send(file=discord.File(io.BytesIO(payload.encode('utf-8')), filename='voice-wake-shadow.json'), ephemeral=True)
            elif action == 'label':
                snapshot = self.snapshot(interaction.guild_id, channel.id)
                events = snapshot['channels'][0]['events'] if snapshot['channels'] else []
                event = next((item for item in events if item['id'] == event_id), None)
                if not event or verdict is None:
                    raise ValueError('請提供本頻道仍可查到的 event_id 及 verdict。')
                if event['user_id'] != member.id and not manager:
                    raise ValueError('只能標註自己的候選；管理頻道者可標註其他人的候選。')
                labeled = self.observer.annotate(event_id, verdict, guild_id=interaction.guild_id, channel_id=channel.id)
                await asyncio.to_thread(self._metadata, {'kind': 'annotation', 'annotator_id': member.id, **labeled})
                await interaction.followup.send('候選標註已更新。', ephemeral=True)
            elif action == 'trial':
                key = (interaction.guild_id, channel.id, member.id)
                if not self.has_active_in_voice_channel(interaction.guild_id, channel.id) or target is None:
                    raise ValueError('請先啟用此頻道的旁觀，並選擇 trial 的 target。')
                if (interaction.guild_id, channel.id) in self._chat_turns:
                    raise ValueError('語音問答尚在處理中，請等回覆結束再試叫。')
                if key in self.trials:
                    raise ValueError('你的上一回試叫尚未結束。')
                self.trials.add(key)
                with self._trial_lock:
                    self._trial_packets[key] = 0
                selected = 'i401' if target == '401' else 'u2501'
                expected_phrase = prefix + TARGET_NAMES[selected]
                display_phrase = prefix + (' ' if prefix == 'OK' else '') + TARGET_NAMES[selected]
                self.observer.remove_user(interaction.guild_id, channel.id, member.id)
                self.capture.remove_user(interaction.guild_id, channel.id, member.id)
                self._cancel_transcriptions(interaction.guild_id, channel.id, member.id)
                before = self.snapshot(interaction.guild_id, channel.id)['channels'][0]
                try:
                    await interaction.followup.send(f'十秒試叫開始：請現在說一次「{display_phrase}」。結果會私下顯示。', ephemeral=True)
                    deadline = time.monotonic()+10
                    self.background.create(self._trial(interaction, channel, selected, session, before, deadline,
                                                       expected_phrase), name='voice-wake-trial')
                except BaseException:
                    self.trials.discard(key)
                    with self._trial_lock:
                        self._trial_packets.pop(key, None)
                    raise
        except (ValueError, RuntimeError, OSError, ImportError) as exc:
            LOG.warning('Voice-wake command failed: %s', type(exc).__name__)
            await interaction.followup.send('無法完成：' + str(exc)[:500], ephemeral=True)

    async def _shutdown(self):
        await self.background.close()
        async with self._lock:
            try:
                for guild_id in list(self.sessions):
                    await self.stop_session(guild_id, 'shutdown')
            finally:
                try:
                    if self.observer is not None:
                        await self.observer.close()
                finally:
                    try:
                        if self.transcriber is not None:
                            await self.transcriber.close()
                    finally:
                        self.capture.close()
                        while not self._transcription_queue.empty():
                            self._transcription_queue.get_nowait()
                            self._transcription_queue.task_done()
                        self._handler.close()

    async def shutdown(self):
        if self._shutdown_task is None:
            self._shutdown_task = asyncio.create_task(self._shutdown(), name='voice-wake-shutdown')
        try:
            await asyncio.shield(self._shutdown_task)
        except asyncio.CancelledError:
            await asyncio.shield(self._shutdown_task)
            raise


async def setup(bot):
    await bot.add_cog(VoiceWake(bot))
