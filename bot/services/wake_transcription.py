"""Bounded HTTP access to the existing Whisper service, using in-memory WAVs."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import io
import json
import math
import re
import time
from typing import Callable
import unicodedata
from urllib.parse import urlsplit
import wave

import aiohttp


PCM_BYTES_PER_SECOND = 48000 * 2 * 2
MAX_PCM_SECONDS = 30
MAX_RESPONSE_BYTES = 256 * 1024
LANGUAGES = frozenset({'auto', 'zh', 'en', 'ja', 'de', 'es'})


class WakeTranscriptionError(RuntimeError):
    def __init__(self, message: str, *, code: str = 'service_error'):
        super().__init__(message)
        self.code = code


class WakeTranscriptionBusy(WakeTranscriptionError):
    def __init__(self):
        super().__init__('語音辨識仍在處理上一段音訊。', code='busy')


class WakeTranscriptionCancelled(asyncio.CancelledError):
    """The speaker/session stopped being valid; never publish this result."""


@dataclass(frozen=True)
class WakeTranscript:
    raw_text: str
    text: str
    language: str
    duration_seconds: float
    processing_seconds: float | None
    latency_seconds: float
    model: str
    empty: bool
    empty_reason: str | None


def strip_wake_prefix(text: str, wake_phrase: str | None = None) -> str:
    """Remove only the selected role's known wake phrase at the start.

    The original text is retained separately. This is presentation cleanup,
    never an additional wake decision or a recipient classifier.
    """
    original = text.strip()
    if wake_phrase is None:
        # Preserve the original 401-only default for callers that do not pass
        # the confirmed wake phrase. Cleanup never selects a recipient.
        prefix = r'(?:嘿|hey|ok(?:ay)?)'
        identity = r'(?:i[\s\-]*)?(?:401|四[零〇○]一)'
    elif wake_phrase == '嘿四零一':
        prefix = r'(?:嘿|hey)'
        identity = r'(?:i[\s\-]*)?(?:401|四[零〇○]一)'
    elif wake_phrase == 'OK四零一':
        prefix = r'ok(?:ay)?'
        identity = r'(?:i[\s\-]*)?(?:401|四[零〇○]一)'
    elif wake_phrase == '嘿二五零一':
        prefix = r'(?:嘿|hey)'
        identity = r'(?:u[\s\-]*)?(?:2501|二五[零〇○]一)'
    elif wake_phrase == 'OK二五零一':
        prefix = r'ok(?:ay)?'
        identity = r'(?:u[\s\-]*)?(?:2501|二五[零〇○]一)'
    else:
        return original
    expression = (r'^' + prefix + r'[\s,，、:：\-]*'
                  + identity + r'(?![0-9])'
                  r'[\s,，、:：。.!！?？\-]*')
    # Normalize only for matching and map its end back into the original.
    # Keep punctuation and wording in the remaining transcript untouched.
    normalized, ends = [], [0]
    for index, character in enumerate(original):
        folded = unicodedata.normalize('NFKC', character)
        normalized.append(folded)
        ends.extend([index+1]*len(folded))
    match = re.match(expression, ''.join(normalized), flags=re.I)
    return original[ends[match.end()]:].strip() if match is not None else original


def pcm_wav(pcm: bytes) -> bytes:
    if not isinstance(pcm, (bytes, bytearray, memoryview)):
        raise ValueError('PCM must contain 48 kHz stereo PCM16 bytes')
    if not pcm or len(pcm) % 4 or len(pcm) > MAX_PCM_SECONDS * PCM_BYTES_PER_SECOND:
        raise ValueError('PCM must contain 0-30 seconds of complete stereo PCM16 samples')
    output = io.BytesIO()
    with wave.open(output, 'wb') as audio:
        audio.setnchannels(2)
        audio.setsampwidth(2)
        audio.setframerate(48000)
        audio.writeframes(pcm)
    return output.getvalue()


def _finite_seconds(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


class WakeTranscriptionClient:
    """At most one in-flight transcription; the caller owns any bounded queue.

    Closing/cancelling the HTTP request does not imply that the server's GPU
    worker has stopped. A session validity callback is checked around every
    request, retry and response to suppress stale text.
    """

    def __init__(self, api_url: str, *, timeout_seconds: float = 30,
                 health_timeout_seconds: float = 3, max_attempts: int = 2,
                 retry_delay: float = .5):
        endpoint = urlsplit(api_url)
        if (endpoint.scheme not in {'http', 'https'} or not endpoint.hostname
                or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment):
            raise ValueError('Whisper URL must be an HTTP(S) service URL without credentials/query')
        if (not math.isfinite(timeout_seconds) or not 0 < timeout_seconds <= 120
                or not math.isfinite(health_timeout_seconds) or not 0 < health_timeout_seconds <= 10
                or type(max_attempts) is not int or not 1 <= max_attempts <= 2
                or not math.isfinite(retry_delay) or not 0 <= retry_delay <= 2):
            raise ValueError('Invalid wake transcription limits')
        self.api_url = api_url.rstrip('/')
        self.timeout_seconds = timeout_seconds
        self.health_timeout_seconds = health_timeout_seconds
        self.max_attempts = max_attempts
        self.retry_delay = retry_delay
        self.http: aiohttp.ClientSession | None = None
        self.closed = False
        self._busy = False
        self._active: set[asyncio.Task] = set()
        self._shutdown: asyncio.Task | None = None

    def _client(self) -> aiohttp.ClientSession:
        if self.closed:
            raise WakeTranscriptionError('語音辨識服務正在關閉。', code='closed')
        if self.http is None:
            self.http = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout_seconds),
                connector=aiohttp.TCPConnector(limit=2, limit_per_host=2),
                trust_env=False)
        return self.http

    def _valid(self, still_valid: Callable[[], bool] | None) -> None:
        if self.closed or (still_valid is not None and not still_valid()):
            raise WakeTranscriptionCancelled('Voice capture is no longer active')

    @staticmethod
    async def _json(response: aiohttp.ClientResponse) -> dict:
        body = bytearray()
        async for chunk in response.content.iter_chunked(16384):
            body.extend(chunk)
            if len(body) > MAX_RESPONSE_BYTES:
                raise WakeTranscriptionError('辨識服務回傳資料過大。', code='invalid_response')
        try:
            result = json.loads(body)
        except (ValueError, UnicodeError) as exc:
            raise WakeTranscriptionError('辨識服務未回傳有效 JSON。', code='invalid_response') from exc
        if not isinstance(result, dict):
            raise WakeTranscriptionError('辨識服務回傳格式不正確。', code='invalid_response')
        return result

    async def check_health(self) -> dict:
        client = self._client()
        owner = asyncio.current_task()
        self._active.add(owner)
        try:
            async with client.get(self.api_url+'/health', allow_redirects=False,
                                  timeout=aiohttp.ClientTimeout(total=self.health_timeout_seconds)) as response:
                if response.status != 200:
                    raise WakeTranscriptionError('本地 Whisper 服務尚未就緒。', code='unavailable')
                payload = await self._json(response)
            if payload.get('ready') is not True:
                raise WakeTranscriptionError('本地 Whisper 模型尚未就緒。', code='unavailable')
            self._valid(None)
            return {key: payload[key] for key in
                    ('ready', 'busy', 'model', 'device', 'compute_type', 'max_audio_seconds') if key in payload}
        except (aiohttp.ClientError, TimeoutError) as exc:
            if self.closed:
                raise WakeTranscriptionCancelled('Whisper client closed') from exc
            raise WakeTranscriptionError('無法連線本地 Whisper 服務。', code='unavailable') from exc
        finally:
            self._active.discard(owner)

    async def transcribe(self, pcm: bytes, *, language: str = 'zh',
                         wake_phrase: str | None = None,
                         still_valid: Callable[[], bool] | None = None) -> WakeTranscript:
        if language not in LANGUAGES:
            raise ValueError('Unsupported recognition language')
        if self.closed:
            raise WakeTranscriptionError('語音辨識服務正在關閉。', code='closed')
        self._valid(still_valid)
        if self._busy:
            raise WakeTranscriptionBusy()
        # No await between checking and claiming this slot on its event loop.
        self._busy = True
        owner = asyncio.current_task()
        self._active.add(owner)
        started = time.perf_counter()
        try:
            async with asyncio.timeout(self.timeout_seconds):
                # This is a bounded memory copy, without filesystem or model
                # work; no physical worker can outlive request cancellation.
                body = pcm_wav(pcm)
                self._valid(still_valid)
                client = self._client()
                for attempt in range(self.max_attempts):
                    self._valid(still_valid)
                    async with client.post(
                        self.api_url+'/transcribe', params={'language': language}, data=body,
                        headers={'Content-Type': 'audio/wav'}, allow_redirects=False,
                    ) as response:
                        if response.status == 503:
                            # The existing recognizer has one physical worker.
                            if attempt+1 == self.max_attempts:
                                raise WakeTranscriptionBusy()
                            await response.content.read(1024)
                        elif response.status != 200:
                            raise WakeTranscriptionError(
                                f'Whisper 辨識服務回報 HTTP {response.status}。', code='http_error')
                        else:
                            payload = await self._json(response)
                            break
                    self._valid(still_valid)
                    await asyncio.sleep(self.retry_delay)
                self._valid(still_valid)
                raw_text = payload.get('text')
                if not isinstance(raw_text, str) or len(raw_text) > 16000:
                    raise WakeTranscriptionError('辨識服務回傳文字格式不正確。', code='invalid_response')
                raw_text = raw_text.strip()
                text = strip_wake_prefix(raw_text, wake_phrase)
                found_language = payload.get('language', language)
                if not isinstance(found_language, str) or len(found_language) > 32:
                    raise WakeTranscriptionError('辨識服務回傳語言格式不正確。', code='invalid_response')
                model = payload.get('model', '')
                if not isinstance(model, str) or len(model) > 256:
                    raise WakeTranscriptionError('辨識服務回傳模型格式不正確。', code='invalid_response')
                return WakeTranscript(
                    raw_text=raw_text, text=text, language=found_language,
                    duration_seconds=len(pcm)/PCM_BYTES_PER_SECOND,
                    processing_seconds=_finite_seconds(payload.get('processing_seconds')),
                    latency_seconds=time.perf_counter()-started, model=model,
                    empty=not text, empty_reason=('wake_only' if raw_text else 'no_text') if not text else None)
        except (aiohttp.ClientError, TimeoutError) as exc:
            if self.closed:
                raise WakeTranscriptionCancelled('Whisper client closed') from exc
            raise WakeTranscriptionError('Whisper 辨識逾時或無法連線。', code='unavailable') from exc
        finally:
            self._active.discard(owner)
            self._busy = False

    async def _close(self):
        self.closed = True
        tasks = tuple(task for task in self._active if task is not asyncio.current_task())
        for task in tasks:
            task.cancel()
        if self.http is not None:
            await self.http.close()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self):
        if self._shutdown is None:
            self.closed = True
            self._shutdown = asyncio.create_task(self._close(), name='wake-whisper-client-shutdown')
        try:
            await asyncio.shield(self._shutdown)
        except asyncio.CancelledError:
            await asyncio.shield(self._shutdown)
            raise
