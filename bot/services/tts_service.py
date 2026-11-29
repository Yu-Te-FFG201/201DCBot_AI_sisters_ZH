from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

import httpx

from bot.config import Settings
from bot.runtime.tasks import BackgroundTasks
from bot.runtime.workers import run_blocking
from bot.runtime.limits import BoundedAsyncGate


logger = logging.getLogger(__name__)
VoiceProfile = Literal["primary", "secondary", "tertiary", "quaternary"]
HUB_TEXT_LIMIT = 500


@dataclass(frozen=True)
class GPTSoVITSProfile:
    name: str
    url: str
    ref_audio_path: str
    prompt_text: str
    prompt_lang: str
    text_lang: str


class TTSService:
    def __init__(self, settings: Settings, output_dir: Path = Path("temp_audio")) -> None:
        self.settings = settings
        self.output_dir = output_dir
        self.output_dir.mkdir(exist_ok=True)
        self._coqui_model = None
        self._gpt_sovits_semaphore = BoundedAsyncGate('tts-api')
        self._hub_model_cache = (0.0, [])
        self._hub_model_refresh_task: asyncio.Task[list[dict]] | None = None
        self._hub_model_retry_after = 0.0
        self._background = BackgroundTasks('tts-models')

    async def synthesize(self, text: str, voice_profile: VoiceProfile = "primary") -> Path:
        if not text.strip():
            raise ValueError("TTS text cannot be empty.")
        if voice_profile not in {"primary", "secondary", "tertiary", "quaternary"}:
            raise ValueError(f"Unknown TTS voice profile: {voice_profile}")
        if self.settings.tts_backend == "coqui":
            if voice_profile != "primary":
                raise RuntimeError("第二聲線僅支援 GPT-SoVITS backend。")
            return await run_blocking('tts', self._synthesize_coqui, text, on_abandoned=self._discard_audio)
        if self.settings.tts_backend in {"gpt-sovits", "gptsovits"}:
            return await self._synthesize_gpt_sovits(text, voice_profile)
        if voice_profile != "primary":
            raise RuntimeError("第二聲線僅支援 GPT-SoVITS backend。")
        return await self._synthesize_edge(text)

    async def synthesize_google(self, text: str, text_lang: str = "zh") -> Path:
        if not text.strip() or len(text) > 500:
            raise RuntimeError("Google TTS 文字長度須為 1–500 字。")
        return await run_blocking('tts', self._synthesize_google_sync, text, text_lang,
                                  on_abandoned=self._discard_audio)

    @staticmethod
    def _discard_audio(path: Path) -> None:
        path.unlink(missing_ok=True)

    def _synthesize_google_sync(self, text: str, text_lang: str) -> Path:
        try:
            from gtts import gTTS
            from gtts.tts import gTTSError
        except ImportError as exc:
            raise RuntimeError("尚未安裝 Google TTS 套件 gTTS。") from exc

        has_japanese_kana = any(
            "\u3040" <= character <= "\u30ff"
            for character in text
        )
        has_cjk = any(
            "\u3400" <= character <= "\u9fff"
            for character in text
        )
        if text_lang == "ja":
            language = "ja"
        elif text_lang == "en":
            language = "en"
        elif text_lang == "auto" and has_japanese_kana:
            language = "ja"
        elif has_cjk:
            language = "zh-TW"
        else:
            language = "en"

        output = self.output_dir / f"tts-google-{uuid4().hex}.mp3"
        try:
            gTTS(text=text, lang=language, timeout=(5, 30)).save(str(output))
        except gTTSError as exc:
            output.unlink(missing_ok=True)
            raise RuntimeError("Google TTS 生成失敗，請稍後再試。") from exc
        return output

    async def _synthesize_edge(self, text: str) -> Path:
        try:
            import edge_tts
        except ImportError as exc:
            raise RuntimeError(
                "Edge TTS is not installed. Install edge-tts or select another TTS backend."
            ) from exc

        output = self.output_dir / f"tts-{uuid4().hex}.mp3"
        communicate = edge_tts.Communicate(text, self.settings.tts_voice)
        try:
            await communicate.save(str(output))
        except BaseException:
            output.unlink(missing_ok=True)
            raise
        return output

    def _synthesize_coqui(self, text: str) -> Path:
        try:
            from TTS.api import TTS
        except ImportError as exc:
            raise RuntimeError(
                "Coqui TTS is not installed. Install optional GPU dependencies from README.md."
            ) from exc

        if self._coqui_model is None:
            self._coqui_model = TTS(
                model_name=self.settings.tts_coqui_model,
                progress_bar=False,
                gpu=self.settings.tts_use_cuda,
            )

        output = self.output_dir / f"tts-{uuid4().hex}.wav"
        try:
            self._coqui_model.tts_to_file(text=text, file_path=str(output))
        except BaseException:
            output.unlink(missing_ok=True)
            raise
        return output

    def _gpt_sovits_profile(self, voice_profile: VoiceProfile) -> GPTSoVITSProfile:
        if voice_profile == "quaternary":
            return GPTSoVITSProfile(
                name="麥克阿瑟",
                url=self.settings.tts4_gpt_sovits_url,
                ref_audio_path=self.settings.tts4_gpt_sovits_ref_audio_path,
                prompt_text=self.settings.tts4_gpt_sovits_prompt_text,
                prompt_lang=self.settings.tts4_gpt_sovits_prompt_lang,
                text_lang=self.settings.tts4_gpt_sovits_text_lang,
            )
        if voice_profile == "tertiary":
            return GPTSoVITSProfile(
                name="若葉睦",
                url=self.settings.tts3_gpt_sovits_url,
                ref_audio_path=self.settings.tts3_gpt_sovits_ref_audio_path,
                prompt_text=self.settings.tts3_gpt_sovits_prompt_text,
                prompt_lang=self.settings.tts3_gpt_sovits_prompt_lang,
                text_lang=self.settings.tts3_gpt_sovits_text_lang,
            )
        if voice_profile == "secondary":
            return GPTSoVITSProfile(
                name="鬼方佳代子",
                url=self.settings.tts2_gpt_sovits_url,
                ref_audio_path=self.settings.tts2_gpt_sovits_ref_audio_path,
                prompt_text=self.settings.tts2_gpt_sovits_prompt_text,
                prompt_lang=self.settings.tts2_gpt_sovits_prompt_lang,
                text_lang=self.settings.tts2_gpt_sovits_text_lang,
            )
        return GPTSoVITSProfile(
            name="Murasame",
            url=self.settings.tts_gpt_sovits_url,
            ref_audio_path=self.settings.tts_gpt_sovits_ref_audio_path,
            prompt_text=self.settings.tts_gpt_sovits_prompt_text,
            prompt_lang=self.settings.tts_gpt_sovits_prompt_lang,
            text_lang=self.settings.tts_gpt_sovits_text_lang,
        )

    async def _synthesize_gpt_sovits(
        self,
        text: str,
        voice_profile: VoiceProfile,
    ) -> Path:
        if os.getenv("TTS_GATEWAY_URL", "").strip():
            model_ids = {"primary": "murasame", "secondary": "kayoko", "tertiary": "mutsumi", "quaternary": "macarthur"}
            profile = self._gpt_sovits_profile(voice_profile)
            return await self.synthesize_model(text, model_ids[voice_profile], profile.text_lang)
        profile = self._gpt_sovits_profile(voice_profile)
        if not profile.ref_audio_path:
            raise RuntimeError(f"{profile.name} 缺少 GPT-SoVITS 參考音訊設定。")
        if not profile.prompt_text:
            raise RuntimeError(f"{profile.name} 缺少 GPT-SoVITS 參考文本設定。")

        output = self.output_dir / (
            f"tts-{voice_profile}-{uuid4().hex}."
            f"{self.settings.tts_gpt_sovits_response_extension}"
        )
        payload: dict[str, object] = {
            "text": text,
            "text_lang": profile.text_lang,
            "ref_audio_path": profile.ref_audio_path,
            "prompt_text": profile.prompt_text,
            "prompt_lang": profile.prompt_lang,
            "text_split_method": self.settings.tts_gpt_sovits_text_split_method,
            "batch_size": self.settings.tts_gpt_sovits_batch_size,
            "speed_factor": self.settings.tts_gpt_sovits_speed_factor,
            "fragment_interval": self.settings.tts_gpt_sovits_fragment_interval,
            "media_type": self.settings.tts_gpt_sovits_media_type,
            "streaming_mode": False,
            "parallel_infer": True,
            "top_k": self.settings.tts_gpt_sovits_top_k,
            "top_p": self.settings.tts_gpt_sovits_top_p,
            "temperature": self.settings.tts_gpt_sovits_temperature,
            "repetition_penalty": self.settings.tts_gpt_sovits_repetition_penalty,
            "sample_steps": self.settings.tts_gpt_sovits_sample_steps,
        }

        async with self._gpt_sovits_semaphore:
            async with httpx.AsyncClient(timeout=self.settings.tts_gpt_sovits_timeout) as client:
                response = await client.post(profile.url, json=payload)
                if response.is_error:
                    detail = self._format_error_response(response)
                    logger.error("GPT-SoVITS %s request failed: %s", profile.name, detail)
                    raise RuntimeError(f"GPT-SoVITS {profile.name} API error: {detail}")
                output.write_bytes(response.content)

        return output

    def _hub_connection(self) -> tuple[str, dict[str, str]]:
        url = os.getenv("TTS_GATEWAY_URL", "").strip().rstrip("/")
        key = os.getenv("TTS_GATEWAY_API_KEY", "").strip()
        if not url or not key:
            raise RuntimeError("尚未設定 Voice Hub 網址或金鑰。")
        if not url.startswith("https://") and not url.startswith("http://127.0.0.1:"):
            raise RuntimeError("Voice Hub 需要 HTTPS。")
        return url, {"Authorization": "Bearer " + key}

    async def list_hub_models(self) -> list[dict]:
        now = time.monotonic()
        if now - self._hub_model_cache[0] < 30:
            return self._hub_model_cache[1]
        url, headers = self._hub_connection()
        try:
            async with httpx.AsyncClient(timeout=2, follow_redirects=False) as client:
                response = await client.get(url + "/v1/models", headers=headers)
                response.raise_for_status()
                models = response.json()["data"]
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            raise RuntimeError("無法取得 Voice Hub 模型清單，請稍後再試。") from exc
        if not isinstance(models, list) or any(
            not isinstance(model, dict)
            or not isinstance(model.get("id"), str)
            or not 1 <= len(model["id"]) <= 100
            or not isinstance(model.get("name"), str)
            or not model["name"]
            for model in models
        ):
            raise RuntimeError("Voice Hub 模型清單格式不正確。")
        self._hub_model_cache = (time.monotonic(), models)
        return models

    async def _refresh_hub_models_for_autocomplete(self) -> list[dict]:
        try:
            return await self.list_hub_models()
        except RuntimeError:
            self._hub_model_retry_after = time.monotonic() + 5
            logger.warning("Voice Hub model suggestions unavailable; retaining cached choices")
            return self._hub_model_cache[1]

    async def autocomplete_hub_models(self) -> list[dict]:
        now = time.monotonic()
        cached_at, models = self._hub_model_cache
        if self._background.closing:
            return models
        if cached_at and now - cached_at < 30:
            return models
        if now < self._hub_model_retry_after:
            return models
        if self._hub_model_refresh_task is None or self._hub_model_refresh_task.done():
            self._hub_model_refresh_task = self._background.create(
                self._refresh_hub_models_for_autocomplete(), name='refresh',
            )
        if cached_at:
            return models
        # Autocomplete cannot defer: leave time for Discord's response request.
        try:
            return await asyncio.wait_for(
                asyncio.shield(self._hub_model_refresh_task), timeout=0.6
            )
        except asyncio.TimeoutError:
            return models

    def cancel_hub_model_refresh(self) -> None:
        if self._hub_model_refresh_task is not None:
            self._hub_model_refresh_task.cancel()

    async def close(self) -> None:
        await self._background.close()
        await self._gpt_sovits_semaphore.close()

    async def synthesize_model(self, text: str, model: str, text_lang: str | None = None) -> Path:
        if not text.strip() or len(text) > HUB_TEXT_LIMIT:
            raise RuntimeError(f"Voice Hub 文字長度須為 1–{HUB_TEXT_LIMIT} 字。")
        url, headers = self._hub_connection()
        payload = {"model": model, "text": text,
                   "text_lang": text_lang or self.settings.tts_gpt_sovits_text_lang,
                   "speed_factor": self.settings.tts_gpt_sovits_speed_factor}
        async with self._gpt_sovits_semaphore:
            try:
                async with httpx.AsyncClient(timeout=max(210, self.settings.tts_gpt_sovits_timeout), follow_redirects=False) as client:
                    response = await client.post(url + "/v1/tts", json=payload, headers=headers)
            except httpx.HTTPError as exc:
                raise RuntimeError("無法連線至 Voice Hub，請稍後再試。") from exc
            if response.status_code != 200:
                raise RuntimeError(f"Voice Hub HTTP {response.status_code}: {self._format_error_response(response)}")
            if not response.content.startswith(b"RIFF") or response.content[8:12] != b"WAVE":
                raise RuntimeError("Voice Hub 沒有回傳 WAV 音訊。")
            output = self.output_dir / f"tts-hub-{uuid4().hex}.wav"
            output.write_bytes(response.content)
            return output

    @staticmethod
    def _format_error_response(response: httpx.Response) -> str:
        try:
            data = response.json()
        except json.JSONDecodeError:
            data = response.text

        if isinstance(data, dict):
            message = data.get("message")
            exception = data.get("Exception")
            if message and exception:
                return f"{message}: {exception}"
            if message:
                return str(message)
            if exception:
                return str(exception)
        return str(data)[:800]
