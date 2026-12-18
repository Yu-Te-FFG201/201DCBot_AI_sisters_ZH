from __future__ import annotations

import asyncio
import logging
import time
from functools import lru_cache

import httpx

from bot.config import Settings
from bot.runtime.workers import run_blocking
from bot.runtime.limits import BoundedAsyncGate


logger = logging.getLogger(__name__)


SUPPORTED_LANGUAGES = {
    "zh-TW": "繁體中文",
    "zh-CN": "簡體中文",
    "en": "英文",
    "ja": "日文",
    "ko": "韓文",
    "fr": "法文",
    "de": "德文",
    "es": "西班牙文",
    "it": "義大利文",
    "pt": "葡萄牙文",
    "ru": "俄文",
    "th": "泰文",
    "vi": "越南文",
    "id": "印尼文",
}

GOOGLE_LANGUAGE_CODES = {
    "zh": "zh-TW",
    "zh-tw": "zh-TW",
    "zh-hant": "zh-TW",
    "zh-cn": "zh-CN",
    "zh-hans": "zh-CN",
}

LOCAL_LANGUAGES = {code: SUPPORTED_LANGUAGES[code] for code in
                   ("zh-TW", "zh-CN", "en", "ja", "de", "es")}


class TranslationService:
    @staticmethod
    @lru_cache(maxsize=3)
    def available_languages(backend: str = "google") -> dict[str, str]:
        if backend == "local":
            return dict(LOCAL_LANGUAGES)
        if backend == "transformers":
            return dict(SUPPORTED_LANGUAGES)
        from babel import Locale
        from babel.core import UnknownLocaleError
        from deep_translator import GoogleTranslator

        locale = Locale.parse("zh_Hant")
        languages = dict(SUPPORTED_LANGUAGES)
        for name, code in GoogleTranslator().get_supported_languages(as_dict=True).items():
            if code in languages:
                continue
            try:
                label = Locale.parse(code.replace("-", "_")).get_display_name(locale)
            except (ValueError, LookupError, UnknownLocaleError):
                label = locale.languages.get(code, name)
            languages[code] = label
        return languages

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._pipeline = None
        self._google_lock = BoundedAsyncGate('google-translation')
        self._last_google_request = 0.0
        self._cache: dict[tuple[str, str, str], str] = {}

    async def translate(self, text: str, target: str | None = None, source: str = "auto") -> str:
        normalized_text = text.strip()
        if not normalized_text:
            raise ValueError("翻譯文字不能是空白。")

        target = self._normalize_target(target or self.settings.translate_default_target)
        if self.settings.translate_backend == "local":
            return await self._translate_local(normalized_text, target, source)
        if self.settings.translate_backend == "transformers":
            return await run_blocking('translation', self._translate_transformers, normalized_text, target)

        cache_key = (source.lower(), target.lower(), normalized_text)
        cached = self._cache.get(cache_key)
        if cached is not None:
            return cached

        async with self._google_lock:
            cached = self._cache.get(cache_key)
            if cached is not None:
                return cached

            elapsed = time.monotonic() - self._last_google_request
            if elapsed < 0.25:
                await asyncio.sleep(0.25 - elapsed)

            try:
                translated = await self._translate_google_public(
                    normalized_text,
                    target,
                    source,
                )
            except RuntimeError as public_error:
                logger.warning(
                    "Google public translation endpoint failed; using deep-translator: %s",
                    public_error,
                )
                translated = await run_blocking(
                    'translation',
                    self._translate_google_fallback,
                    normalized_text,
                    target,
                    source,
                )
            finally:
                self._last_google_request = time.monotonic()

            if len(self._cache) >= 256:
                self._cache.pop(next(iter(self._cache)))
            self._cache[cache_key] = translated
            return translated

    async def _translate_local(self, text: str, target: str, source: str) -> str:
        url = self.settings.translate_local_url.rstrip("/") + "/translate"
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self.settings.translate_local_timeout, connect=5),
                trust_env=False,
            ) as client:
                response = await client.post(url, json={"text": text, "source": source, "target": target})
        except httpx.TimeoutException as exc:
            raise RuntimeError("本地翻譯等待逾時，請縮短文字或稍後重試。") from exc
        except httpx.HTTPError as exc:
            raise RuntimeError("無法連線至本地翻譯服務，請檢查 Translator_GPU 是否啟動。") from exc
        if response.status_code == 400:
            raise ValueError("本地翻譯不支援此來源語言，或文字超出長度限制；請分段並確認語言。")
        if response.status_code == 503:
            raise RuntimeError("本地翻譯排隊已滿，請稍後重試。")
        if response.status_code == 504:
            raise RuntimeError("本地翻譯等待逾時，請縮短文字或稍後重試。")
        if not response.is_success:
            logger.error("Local translation API failed: HTTP %s", response.status_code)
            raise RuntimeError("本地翻譯推理失敗，請檢查服務日誌及可用顯存。")
        try:
            data = response.json()
            translated = data.get("translation") if isinstance(data, dict) else None
            if not isinstance(translated, str) or not translated.strip():
                raise ValueError("empty translation")
            if data.get("truncated"):
                raise RuntimeError("翻譯結果超出長度限制，請把文字分段後重試。")
            return translated.strip()
        except ValueError as exc:
            raise RuntimeError("本地翻譯服務回傳格式不正確。") from exc

    async def _translate_google_public(
        self,
        text: str,
        target: str,
        source: str,
    ) -> str:
        payload = {
            "client": "gtx",
            "sl": source,
            "tl": target,
            "dt": "t",
            "q": text,
        }
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                async with httpx.AsyncClient(timeout=15) as client:
                    response = await client.post(
                        "https://translate.googleapis.com/translate_a/single",
                        data=payload,
                    )
                if response.status_code == 429:
                    raise RuntimeError("Google 翻譯請求過於頻繁。")
                response.raise_for_status()
                data = response.json()
                segments = data[0] if isinstance(data, list) and data else None
                if not isinstance(segments, list):
                    raise RuntimeError("Google 翻譯回傳格式不正確。")
                translated = "".join(
                    str(segment[0])
                    for segment in segments
                    if isinstance(segment, list) and segment and segment[0]
                ).strip()
                if not translated:
                    raise RuntimeError("Google 翻譯沒有回傳結果。")
                return translated
            except (httpx.HTTPError, ValueError, RuntimeError) as exc:
                last_error = exc
                if attempt == 0:
                    await asyncio.sleep(1)

        raise RuntimeError(f"Google 公開翻譯端點無法使用：{last_error}")

    @staticmethod
    def _translate_google_fallback(text: str, target: str, source: str) -> str:
        try:
            from deep_translator import GoogleTranslator
            translated = GoogleTranslator(source=source, target=target).translate(text)
        except ImportError as exc:
            raise RuntimeError("缺少 deep-translator 翻譯套件。") from exc
        except Exception as exc:
            raise RuntimeError("Google 翻譯目前忙碌或已限制請求，請稍後再試。") from exc

        if translated is None or not translated.strip():
            raise RuntimeError("翻譯 API 沒有回傳結果。")
        return translated.strip()

    def _translate_transformers(self, text: str, target: str) -> str:
        try:
            import torch
            from transformers import pipeline
        except ImportError as exc:
            raise RuntimeError(
                "Transformers translation dependencies are not installed. See README.md."
            ) from exc

        if self._pipeline is None:
            device = 0 if self.settings.translate_use_cuda and torch.cuda.is_available() else -1
            self._pipeline = pipeline(
                "translation",
                model=self.settings.translate_transformers_model,
                device=device,
            )

        kwargs = {}
        if "nllb" in self.settings.translate_transformers_model.lower():
            kwargs["tgt_lang"] = self._nllb_language_code(target)

        result = self._pipeline(text, **kwargs)
        return result[0]["translation_text"]

    @staticmethod
    def _nllb_language_code(target: str) -> str:
        mapping = {
            "zh": "zho_Hant",
            "zh-tw": "zho_Hant",
            "zh-cn": "zho_Hans",
            "en": "eng_Latn",
            "ja": "jpn_Jpan",
            "ko": "kor_Hang",
        }
        return mapping.get(target.lower(), target)

    def _normalize_target(self, target: str) -> str:
        normalized = GOOGLE_LANGUAGE_CODES.get(target.lower(), target)
        supported = {code.lower(): code for code in self.available_languages(self.settings.translate_backend)}
        if normalized.lower() not in supported:
            raise ValueError(f"不支援的目標語言：`{target}`。請使用 `/help` 查看翻譯說明，或使用 target 自動完成選單。")
        return supported[normalized.lower()]
