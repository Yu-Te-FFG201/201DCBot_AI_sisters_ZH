"""Assemble model requests, handle results and deliver optional second bubbles."""
from __future__ import annotations

import asyncio
import logging
from base64 import b64encode
from collections.abc import Callable
from random import uniform

import discord
import httpx

from bot.services.chat_config import (
    CHAT_IMAGE_MAX_BYTES,
    CHAT_IMAGE_MIME,
    CHAT_TAIL_DELAY_SECONDS,
    MAX_HISTORY_MESSAGES,
    PROACTIVE_IMAGE_CHANNELS,
    PROACTIVE_SKIP,
)
from bot.services.chat_text import chat_attachment_mime, chat_bubbles
from bot.services.chat_types import ChatHistory, EventRequest
from bot.services.gemini_keys import KeyPoolUnavailable
from bot.services.gemini_output import GeminiEmptyResponse

LOGGER = logging.getLogger(__name__)


class ChatGeneration:
    def __init__(self, chat, *, jitter=uniform, logger=LOGGER):
        self.chat = chat
        self.jitter = jitter
        self.logger = logger

    async def generate(
        self, messages: ChatHistory, *, request_mode: int = 0, context: str = "", first_invited: bool = False,
        event_request: EventRequest | None = None, idle_voice: bool = False,
        image: dict | None = None, high_resolution: bool = False,
    ) -> str:
        if event_request is not None:
            guild = self.chat.bot.get_guild(event_request.guild_id)
            member = event_request.long_memory_member or event_request.experience_member or event_request.recall_member
            targets = [ref['author_id'] for turn in messages[-1:] for ref in turn.get('reply_references',[])]
            context += self.chat.identities.bind(event_request,guild,member,targets)
            context += self.chat.recall.context(event_request)
        routing = {}
        if event_request is not None:
            mode=self.chat.gemini.routing.get(event_request.guild_id,event_request.channel_id)
            if mode!='auto':routing['provider_mode']=mode
        if event_request is not None:
            refs=list(messages[-1].get('asset_refs',[])) if messages else []
            refs.extend(event_request.visual_refs)
            for turn in reversed(messages[:-1]):
                refs.extend(turn.get('asset_refs',[]))
            binding=self.chat.assets.bind(refs,guild,destination=guild.get_channel_or_thread(event_request.channel_id) if guild else None,member=member)
            event_request.visual_snapshot=binding.snapshots
            event_request.visual_channels=binding.channels
            if binding.text:context+='\n'+binding.text+'\n圖像註解不能作為人類原話或記憶寫入證據。'
            if refs:
                # Empty-text sticker turns need a model-only placeholder, never a synthetic self-statement.
                messages=[{**t,'parts':[{'text':'[僅傳送貼圖]'} if p.get('text')=='' else p for p in t['parts']]} for t in messages]
        return await self.chat.gemini.generate(
            messages,
            request_mode=request_mode,
            context=context,
            first_invited=first_invited,
            event_request=event_request,
            idle_voice=idle_voice,
            image=image,
            high_resolution=high_resolution,
            **routing,
        )

    async def answer(
        self, turn: dict, history: ChatHistory, context: str = "", event_request: EventRequest | None = None,
        *, image: dict | None = None, high_resolution: bool = False, defer_learning: bool = False,
    ) -> tuple[str, ChatHistory | None]:
        if event_request is not None:
            turn={**turn,'source_message_id':event_request.source_id,
                  'source_kind':event_request.experience_sources.get(event_request.source_id,{}).get('kind','message')}
        messages = [*history, turn]
        def outcome(kind):
            judge = getattr(self.chat,'local_judge',None)
            if judge is not None and event_request is not None:
                judge.record_control(event_request.guild_id,event_request.channel_id,event_request.source_id,kind)
        try:
            options = {"image": image, "high_resolution": high_resolution} if image is not None else {}
            answer = await self.chat.generate(messages, context=context, event_request=event_request, **options)
        except KeyPoolUnavailable as exc:
            outcome('api_error')
            return str(exc), None
        except httpx.HTTPStatusError as exc:
            outcome('api_error')
            status = exc.response.status_code
            self.logger.warning("Gemini generation failed with HTTP %s", status)
            if status == 429:
                return "Gemini 目前已達用量限制，已嘗試本輪可用的備援金鑰；受限的專案已冷卻。可用 /ai action:quota（維運者） 查看。", None
            if status in {401,403}:
                return "本輪可用的 Gemini 備援金鑰已嘗試，仍遇到金鑰或權限問題；請用 /ai action:quota（維運者） 查看狀態。", None
            if status >= 500:
                return "Gemini 服務暫時異常，本輪可用的備援金鑰已嘗試，請稍後再試。", None
            return f'Gemini API 回傳錯誤（HTTP {status}），這次未能取得回答。', None
        except httpx.RequestError as exc:
            outcome('api_error')
            self.logger.warning("Gemini generation failed: %s", type(exc).__name__)
            return "本輪可用的備援金鑰已嘗試，仍無法連線 Gemini；故障金鑰已冷卻，請稍後再試。", None
        except GeminiEmptyResponse:
            outcome('empty_response')
            return 'Gemini 已回應，但這次沒有產生可用文字。問題已保留，可以直接回覆這則繼續。', None
        except ValueError as exc:
            outcome('invalid_response')
            self.logger.warning("Gemini generation failed: %s", type(exc).__name__)
            return 'Gemini 的回覆格式異常，未能取得回答。問題已保留，可以直接回覆這則繼續。', None
        finally:
            if event_request is not None and not defer_learning:
                self.chat.apply_event_request(event_request)
                self.chat.episode_progress(
                    event_request.guild_id, event_request.channel_id, event_request.source_id, finish="direct",
                )
        if not answer:
            outcome('empty_response')
            return 'Gemini 已回應，但這次沒有產生可用文字。問題已保留，可以直接回覆這則繼續。', None
        if answer.upper().rstrip(".。") == PROACTIVE_SKIP:
            outcome('gemini_skip')
            return f'{self.chat.identity.name} 這次選擇保持安靜，沒有產生回答。', None
        if event_request is not None and not self.chat.event_request_still_visible(event_request):
            return "事件來源或權限剛有變更，請再問我一次。", None
        if len(answer) > 1900:
            answer = answer[:1899] + "…"
        messages.append({"role": "model", "parts": [{"text": "\n".join(filter(None, chat_bubbles(answer)))}],
                         'source_channel_ids': self.chat.request_source_channels(event_request),
                         **({'memory_scope_epoch':event_request.recall_epoch} if event_request and event_request.recall_enabled else {})})
        return answer, messages[-MAX_HISTORY_MESSAGES:]

    async def chat_image_attachment(self, message: discord.Message) -> discord.Attachment | None:
        attachments = message.attachments
        image = next((item for item in attachments if chat_attachment_mime(item).startswith("image/")), None)
        reference = message.reference
        if image is not None or reference is None or reference.message_id is None or reference.channel_id != message.channel.id:
            return image
        target = reference.resolved
        if isinstance(target, discord.DeletedReferencedMessage):
            raise ValueError("原本的圖片訊息已刪除。")
        if target is None:
            target = await message.channel.fetch_message(reference.message_id)
        if not isinstance(target, discord.Message):
            return None
        return next((item for item in target.attachments if chat_attachment_mime(item).startswith("image/")), None)

    async def read_chat_image(self, attachment: discord.Attachment) -> dict:
        mime = chat_attachment_mime(attachment)
        if mime not in CHAT_IMAGE_MIME:
            raise ValueError("目前可以讀取 PNG、JPEG 或 WebP 圖片。")
        if not 0 < attachment.size <= CHAT_IMAGE_MAX_BYTES:
            raise ValueError("一張圖片最多 6 MiB，請縮小後再貼。")
        data = await attachment.read()
        if not data or len(data) > CHAT_IMAGE_MAX_BYTES:
            raise ValueError("圖片是空的或超過 6 MiB。")
        return {"inlineData": {"mimeType": mime, "data": b64encode(data).decode("ascii")}}

    def watch_image_attachment(self, message: discord.Message) -> discord.Attachment | None:
        if message.channel.id not in PROACTIVE_IMAGE_CHANNELS:
            return None
        return next((attachment for attachment in message.attachments
                     if chat_attachment_mime(attachment) in CHAT_IMAGE_MIME
                     and 0 < attachment.size <= CHAT_IMAGE_MAX_BYTES), None)

    async def send_chat_tail(
        self, first: discord.Message, tail: str, *, can_send: Callable[[], bool] | None = None,
    ) -> discord.Message | None:
        if not tail:
            return None
        channel_id = getattr(getattr(first,'channel',None),'id',None)
        epoch = self.chat.latest_human_by_channel.get(channel_id)
        await asyncio.sleep(self.jitter(*CHAT_TAIL_DELAY_SECONDS))
        if channel_id is not None and self.chat.latest_human_by_channel.get(channel_id) != epoch:
            return None
        if can_send is not None and not can_send():
            return None
        try:
            return await first.reply(tail, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            self.logger.warning("Unable to send second chat message: HTTP %s", exc.status)
            return None
