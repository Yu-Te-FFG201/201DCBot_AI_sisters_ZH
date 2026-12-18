"""Route local chat context to one provider and account for bounded failover."""
from __future__ import annotations
from bot.services.round_runtime import timed_post
import asyncio
from time import time, monotonic
import httpx
from bot.services.chat_types import ChatHistory, EventRequest
from bot.services.chat_identity import ChatIdentity, get_identity
from bot.services.conversation_store import ConversationStore
from bot.services.gemini_output import GeminiOutputLog, GeminiInvalidResponse, GeminiEmptyResponse
from bot.services.deepseek_fallback import DeepSeekFallback
from bot.services.openai_chat import OpenAIChat, OpenAIUnavailable
from bot.services.provider_routing import PROVIDER_MODES, ProviderRouting, default_chat_provider
from bot.services.gemini_keys import GeminiKeyPool, KeySpec, KeyPoolUnavailable
from bot.services.gemini_request import GeminiRequestBuilder
from bot.services.gemini_response import GeminiResponseDecoder
from bot.services.chat_config import (
    API_URL, WATCHED_REQUEST, PROACTIVE_REQUEST_LIMIT, PROACTIVE_WINDOW,
    INVITED_WINDOW, INVITED_REQUEST, INVITED_REQUEST_LIMIT, VOICE_WATCH_REQUEST, VOICE_WATCH_LIMIT, VOICE_WATCH_WINDOW,
    IMAGE_WATCH_REQUEST, IMAGE_WATCH_LIMIT, IMAGE_WATCH_WINDOW, MODEL,
)

class WatchQuotaExhausted(KeyPoolUnavailable):
    pass

class GeminiBlockedResponse(GeminiEmptyResponse):
    pass

REQUEST_BUDGETS = {
    5: (2, 86400),  # Explicit static-expression catalog attempts, separate from watch pools.
    6: (12, 3600),  # One bounded public sibling consultation; each HTTP attempt counts.
    WATCHED_REQUEST: (PROACTIVE_REQUEST_LIMIT, PROACTIVE_WINDOW),
    INVITED_REQUEST: (INVITED_REQUEST_LIMIT, INVITED_WINDOW),
    VOICE_WATCH_REQUEST: (VOICE_WATCH_LIMIT, VOICE_WATCH_WINDOW),
    IMAGE_WATCH_REQUEST: (IMAGE_WATCH_LIMIT, IMAGE_WATCH_WINDOW),
}

class GeminiClient:
    def __init__(self, api_key: str | list[KeySpec], store: ConversationStore, persona, relationships, *,
                 clock=time, identity: ChatIdentity | None = None, mood=None):
        self.store = store
        self.persona = persona
        self.relationships = relationships
        self.mood = mood
        self.identity = identity or get_identity()
        self.clock = clock
        self.monotonic = monotonic
        self.default_provider = default_chat_provider()
        self.openai = OpenAIChat(store, clock=clock)
        self.deepseek = DeepSeekFallback(store,clock=clock)
        self.keys = GeminiKeyPool(store.connection, api_key, clock=clock,
                                  allow_empty=self.openai.enabled or self.deepseek.enabled)
        self.client = httpx.AsyncClient(timeout=25)
        self.outputs = GeminiOutputLog(store.connection,clock=clock)
        self.routing = ProviderRouting(store.connection)

    async def close(self):
        await self.client.aclose()

    def effective_mode(self, provider_mode: str) -> str:
        if provider_mode not in PROVIDER_MODES:
            raise ValueError('Invalid provider mode')
        return self.default_provider if provider_mode == 'auto' else provider_mode

    def route_label(self, provider_mode: str) -> str:
        mode = self.effective_mode(provider_mode)
        if mode == 'openai':
            label = f'只用 OpenAI `{self.openai.model}`'
        elif mode == 'gemini':
            label = f'只用 Gemini `{MODEL}`'
        elif mode == 'deepseek':
            label = '強制 DeepSeek（不先呼叫其他模型）'
        else:
            providers = ([f'OpenAI `{self.openai.model}`'] if self.openai.enabled else [])
            if self.keys.specs:
                providers.append(f'Gemini `{MODEL}`')
            if self.deepseek.enabled:
                providers.append('DeepSeek')
            label = ' → '.join(providers) or '未設定模型'
        return f'使用預設（{label}）' if provider_mode == 'auto' else label

    async def request_with_failover(self, payload, request_mode, *, before_attempt=None, on_reserved=None):
        """No same-key retry, no sleep, no quota reset, at most 60 seconds per batch."""
        attempted = set()
        deadline = self.monotonic() + 60
        last_error = None
        budgets = REQUEST_BUDGETS
        while True:
            if before_attempt is not None:before_attempt()
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                raise KeyPoolUnavailable(f'Gemini 備援已嘗試 {len(attempted)} 把金鑰，等候超過 60 秒，請稍後再試。')
            if request_mode in budgets:
                limit, window = budgets[request_mode]
                if self.store.request_usage(self.clock(), request_mode, window)[0] >= limit:
                    raise WatchQuotaExhausted('Gemini 主動接話額度已用完，已停止備援嘗試；可用 /ai action:quota（維運者） 查看。')
            try:
                key = self.keys.choose(excluded=attempted)
            except KeyPoolUnavailable:
                if last_error is not None:
                    raise last_error
                raise
            attempted.add(key.id)
            request_id = self.store.reserve_request(self.clock(), request_mode)
            self.keys.reserve(request_id, key)
            if on_reserved is not None:
                on_reserved(request_id)
            try:
                async with asyncio.timeout(min(25, remaining)):
                    response = await timed_post(self.client,
                        API_URL, headers={"x-goog-api-key": key.secret}, json=payload,
                        timeout=min(25, remaining),
                    )
            except (httpx.RequestError, TimeoutError) as exc:
                self.outputs.record(request_id,'api_error',detail='network')
                last_error = exc if isinstance(exc,httpx.RequestError) else httpx.ReadTimeout('Gemini request timed out')
                self.keys.finish(request_id, key, network=True)
                continue
            reason = self.keys.finish(request_id, key, response)
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                self.outputs.record(request_id,'api_error',detail='http_'+str(response.status_code))
                if reason not in {'invalid_key','permission','rate_limit','server'}:
                    raise  # Invalid prompts/schemas do not improve by switching keys.
                last_error = exc
                continue
            return response, request_id

    async def generate(
        self, messages: ChatHistory, *, request_mode: int = 0, context: str = "", first_invited: bool = False,
        event_request: EventRequest | None = None, idle_voice: bool = False,
        image: dict | None = None, high_resolution: bool = False, provider_mode: str = "auto",
        music_plan: str | None = None,
    ) -> str:
        prepared = GeminiRequestBuilder(self.persona, self.relationships, identity=self.identity, mood=self.mood).build(
            messages, request_mode=request_mode, context=context, first_invited=first_invited,
            event_request=event_request, idle_voice=idle_voice, image=image, high_resolution=high_resolution,
            music_plan=music_plan,
        )
        mode = self.effective_mode(provider_mode)
        if mode == 'deepseek':
            return await self.deepseek.generate(prepared,request_mode,event_request,client=self.client,budgets=REQUEST_BUDGETS)
        if mode == 'openai' or (mode == 'auto' and self.openai.enabled):
            if request_mode in REQUEST_BUDGETS:
                limit, window = REQUEST_BUDGETS[request_mode]
                if self.store.request_usage(self.clock(), request_mode, window)[0] >= limit:
                    raise WatchQuotaExhausted('主動接話額度已用完，請用 /ai action:quota（維運者） 查看。')
            try:
                return await self.openai.generate(prepared, request_mode, event_request, client=self.client)
            except OpenAIUnavailable:
                if mode == 'openai' or not (self.keys.specs or self.deepseek.enabled):
                    raise
        if mode == 'gemini':
            return await self._generate_gemini(prepared, request_mode, event_request)
        if not self.keys.specs and self.deepseek.enabled:
            return await self.deepseek.generate(prepared,request_mode,event_request,client=self.client,budgets=REQUEST_BUDGETS)
        try:
            return await self._generate_gemini(prepared,request_mode,event_request)
        except (WatchQuotaExhausted,GeminiBlockedResponse):
            raise
        except (KeyPoolUnavailable,httpx.RequestError,httpx.HTTPStatusError,GeminiEmptyResponse,GeminiInvalidResponse) as exc:
            if not self.deepseek.enabled:
                raise
            if isinstance(exc,httpx.HTTPStatusError) and exc.response.status_code not in {401,403,408,429,500,502,503,504}:
                raise
            return await self.deepseek.generate(prepared,request_mode,event_request,client=self.client,budgets=REQUEST_BUDGETS)

    async def _generate_gemini(self,prepared,request_mode,event_request):
        response, request_id = await self.request_with_failover(prepared.payload, request_mode)
        try:
            payload = response.json()
        except ValueError as exc:
            self.outputs.record(request_id,'invalid',detail='json')
            raise GeminiInvalidResponse('Invalid response JSON') from exc
        if not isinstance(payload,dict):
            self.outputs.record(request_id,'invalid',detail='schema')
            raise GeminiInvalidResponse('Invalid response structure')
        usage = payload.get("usageMetadata") or {}
        if not isinstance(usage,dict):
            usage = {}
        self.store.record_request_usage(request_id, usage)
        try:
            return GeminiResponseDecoder(self.outputs).decode(payload, request_id, prepared, event_request)
        except (GeminiEmptyResponse,GeminiInvalidResponse):
            feedback=payload.get('promptFeedback') or {}
            candidates=payload.get('candidates') or []
            blocked=(isinstance(feedback,dict) and bool(feedback.get('blockReason'))) or (
                isinstance(candidates,list) and any(isinstance(c,dict) and c.get('finishReason') in
                {'SAFETY','RECITATION','BLOCKLIST','PROHIBITED_CONTENT','SPII'} for c in candidates))
            if blocked:
                raise GeminiBlockedResponse('Gemini content unavailable') from None
            raise
