"""Responses API transport for the existing local chat and memory pipeline."""
from __future__ import annotations

import asyncio
from base64 import b64decode
from copy import copy
import json
import os

import httpx

from bot.services.chat_config import CHAT_IMAGE_MAX_BYTES, CHAT_IMAGE_MIME
from bot.services.gemini_keys import KeyPoolUnavailable
from bot.services.gemini_response import GeminiResponseDecoder
from bot.services.round_runtime import timed_post


API_URL = 'https://api.openai.com/v1/responses'
DEFAULT_MODEL = 'gpt-6-luna'
TIMEOUT = 25


def openai_key() -> str:
    return os.getenv('OPENAI_API_KEY', '').strip()


class OpenAIUnavailable(KeyPoolUnavailable):
    """An availability error that permits the configured automatic fallback."""


def strict_schema(schema: dict) -> dict:
    result = dict(schema)
    if 'properties' in schema:
        required = set(schema.get('required', []))
        result['properties'] = {
            name: strict_schema(child) if name in required else {
                'anyOf': [strict_schema(child), {'type': 'null'}]
            }
            for name, child in schema['properties'].items()
        }
        result['required'] = list(result['properties'])
        result['additionalProperties'] = False
    if 'items' in schema:
        result['items'] = strict_schema(schema['items'])
    if 'anyOf' in schema:
        result['anyOf'] = [strict_schema(child) for child in schema['anyOf']]
    return result


def omit_optional_nulls(value, schema: dict):
    # Preserve the original semantics: an omitted event field does not clear it.
    if isinstance(value, dict) and 'properties' in schema:
        required = set(schema.get('required', []))
        return {name: omit_optional_nulls(item, schema['properties'].get(name, {}))
                for name, item in value.items() if item is not None or name in required}
    if isinstance(value, list) and 'items' in schema:
        return [omit_optional_nulls(item, schema['items']) for item in value]
    return value


def image_part(part: dict, *, high_resolution: bool) -> dict:
    image = part['inlineData']
    if not isinstance(image, dict) or image.get('mimeType') not in CHAT_IMAGE_MIME:
        raise ValueError('Unsupported image')
    data = image.get('data')
    if not isinstance(data, str) or len(data) > 4 * ((CHAT_IMAGE_MAX_BYTES+2) // 3):
        raise ValueError('Invalid image size')
    if not 0 < len(b64decode(data, validate=True)) <= CHAT_IMAGE_MAX_BYTES:
        raise ValueError('Invalid image size')
    return {'type': 'input_image', 'image_url': f"data:{image['mimeType']};base64,{data}",
            'detail': 'high' if high_resolution else 'low'}


def response_text(payload: object) -> str:
    if not isinstance(payload, dict) or payload.get('status') != 'completed':
        raise ValueError('incomplete')
    output = payload.get('output')
    if not isinstance(output, list):
        raise ValueError('schema')
    texts = []
    for item in output:
        if not isinstance(item, dict) or item.get('type') != 'message':
            continue
        content = item.get('content')
        if item.get('role') != 'assistant' or item.get('status') != 'completed' or not isinstance(content, list):
            raise ValueError('incomplete')
        for part in content:
            if not isinstance(part, dict):
                raise ValueError('schema')
            if part.get('type') == 'refusal':
                raise ValueError('refusal')
            if part.get('type') == 'output_text' and isinstance(part.get('text'), str):
                texts.append(part['text'])
    if not ''.join(texts).strip():
        raise ValueError('no_text')
    return ''.join(texts)


class OpenAIChat:
    def __init__(self, store, *, clock):
        self.store = store
        self.clock = clock
        self.key = openai_key()
        self.model = os.getenv('OPENAI_MODEL', '').strip() or DEFAULT_MODEL

    @property
    def enabled(self) -> bool:
        return bool(self.key)

    def record(self, request_id, kind, payload=None, detail=''):
        # Shared decoder hook; never persist the provider's raw body or prompts.
        with self.store.connection:
            self.store.connection.execute(
                'UPDATE llm_provider_requests SET outcome=? WHERE request_id=?',
                (kind, request_id),
            )

    def status(self) -> str:
        if not self.enabled:
            return 'OpenAI：尚未設定金鑰。'
        count, total = self.store.connection.execute(
            'SELECT COUNT(*),COALESCE(SUM(r.total_tokens),0) '
            'FROM requests r JOIN llm_provider_requests p ON r.id=p.request_id '
            "WHERE p.provider='openai' AND r.started_at>?",
            (self.clock()-86400,),
        ).fetchone()
        return f'OpenAI `{self.model}`：最近 24 小時 {count} 次，共 {total:,} token。'

    def payload(self, prepared) -> dict:
        source = prepared.payload
        config = source['generationConfig']
        turns = []
        for turn in source['contents']:
            role = {'model': 'assistant', 'user': 'user'}[turn['role']]
            if role == 'assistant':
                turns.append({'role': role, 'content': '\n'.join(part['text'] for part in turn['parts'])})
                continue
            content = []
            for part in turn['parts']:
                if isinstance(part.get('text'), str):
                    content.append({'type': 'input_text', 'text': part['text']})
                elif 'inlineData' in part:
                    content.append(image_part(part, high_resolution=config.get('mediaResolution') == 'MEDIA_RESOLUTION_HIGH'))
                else:
                    raise ValueError('Unsupported chat part')
            turns.append({'role': role, 'content': content})
        body = {
            'model': self.model,
            'instructions': '\n'.join(part['text'] for part in source['systemInstruction']['parts']),
            'input': turns,
            'max_output_tokens': config['maxOutputTokens'],
            'store': False,
        }
        if self.model == DEFAULT_MODEL:
            body['reasoning'] = {'effort': 'none'}
        if schema := config.get('responseJsonSchema'):
            body['text'] = {'format': {'type': 'json_schema', 'name': 'discord_chat',
                                       'strict': True, 'schema': strict_schema(schema)}}
        return body

    async def generate(self, prepared, request_mode, event_request, *, client):
        if not self.enabled:
            raise OpenAIUnavailable('OpenAI 尚未設定 OPENAI_API_KEY。')
        try:
            body = self.payload(prepared)
        except (ValueError, TypeError, KeyError):
            raise KeyPoolUnavailable('這次圖片或訊息格式無法送到 OpenAI。') from None
        request_id = self.store.reserve_request(self.clock(), request_mode, provider='openai', model=self.model)
        try:
            async with asyncio.timeout(TIMEOUT):
                response = await timed_post(client, API_URL, json=body, timeout=TIMEOUT,
                                            headers={'Authorization': 'Bearer '+self.key})
        except asyncio.CancelledError:
            self.record(request_id, 'cancelled')
            raise
        except (httpx.RequestError, TimeoutError):
            self.record(request_id, 'api_error')
            raise OpenAIUnavailable('無法連線 OpenAI，或請求已逾時。') from None
        if response.status_code != 200:
            self.record(request_id, 'api_error')
            status = response.status_code
            if status in {401, 403, 404}:
                raise OpenAIUnavailable(f'OpenAI 無法使用此金鑰或模型（HTTP {status}）。')
            if status == 429:
                raise OpenAIUnavailable('OpenAI 目前受到用量或速率限制（HTTP 429）。')
            if status in {408, 409} or status >= 500:
                raise OpenAIUnavailable(f'OpenAI 服務暫時無法使用（HTTP {status}）。')
            raise KeyPoolUnavailable(f'OpenAI API 拒絕這次請求（HTTP {status}）。')
        try:
            if len(response.content) > 262144:
                raise ValueError('oversized')
            data = response.json()
            usage = data.get('usage') if isinstance(data, dict) else None
            if isinstance(usage, dict):
                self.store.record_request_usage(request_id, {
                    'promptTokenCount': usage.get('input_tokens'),
                    'totalTokenCount': usage.get('total_tokens'),
                })
            answer = response_text(data)
            if schema := prepared.payload['generationConfig'].get('responseJsonSchema'):
                answer = json.dumps(omit_optional_nulls(json.loads(answer), schema), ensure_ascii=False)
            proposal = copy(event_request) if event_request is not None else None
            answer = GeminiResponseDecoder(self).decode(
                {'candidates': [{'content': {'parts': [{'text': answer}]}}]},
                request_id, prepared, proposal,
            )
            if event_request is not None:
                event_request.__dict__.update(proposal.__dict__)
            return answer
        except (ValueError, TypeError):
            self.record(request_id, 'invalid')
            raise KeyPoolUnavailable('OpenAI 未提供完整、可用的回覆；這次未套用學習提案。') from None
