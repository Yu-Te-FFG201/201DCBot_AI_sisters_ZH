from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path

from bot.runtime.configuration import ConfigurationError, validate_settings


_PROFILE_DIR = os.getenv('DC_SOUNDER_PROFILE_DIR')
PROJECT_ROOT = Path(_PROFILE_DIR).resolve() if _PROFILE_DIR else Path(__file__).resolve().parents[1]


def _load_env_file(path: Path) -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        _load_env_file_fallback(path)
        return

    load_dotenv(path, encoding="utf-8-sig")
    if not os.getenv("DISCORD_TOKEN"):
        _load_env_file_fallback(path)


def _load_env_file_fallback(path: Path) -> None:
    if not path.exists():
        return

    for line in path.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue

        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


if not _PROFILE_DIR:
    _load_env_file(PROJECT_ROOT / ".env")


def _bool_env(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "y", "on"}


def _optional_path_env(name: str) -> str | None:
    value = os.getenv(name)
    if not value:
        return None

    normalized = value.strip().strip('"').strip("'")
    path = Path(normalized).expanduser()
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return str(path)


def _optional_int_env(name: str) -> int | None:
    value = os.getenv(name)
    if not value:
        return None

    stripped = value.strip().strip('"').strip("'")
    if not stripped:
        return None
    try:
        return int(stripped)
    except ValueError:
        raise ConfigurationError(f'{name}: 必須為整數。') from None


def _int_env(name: str, default: str) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        raise ConfigurationError(f'{name}: 必須為整數。') from None


def _float_env(name: str, default: str) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        raise ConfigurationError(f'{name}: 必須為數字。') from None


@dataclass(frozen=True)
class Settings:
    music_bot_token: str = field(repr=False)
    voice_bot_token: str = field(repr=False)
    command_prefix: str
    music_bot_activity_type: str
    music_bot_activity_name: str
    voice_bot_activity_type: str
    voice_bot_activity_name: str
    ffmpeg_executable: str
    ytdlp_cookies_file: str | None
    ytdlp_youtube_player_clients: tuple[str, ...]
    dynamic_voice_trigger_channel_id: int | None
    dynamic_voice_category_id: int | None
    dynamic_voice_name_template: str
    tts_backend: str
    tts_language: str
    tts_voice: str
    tts_coqui_model: str
    tts_use_cuda: bool
    tts_gpt_sovits_url: str
    tts_gpt_sovits_timeout: float
    tts_gpt_sovits_response_extension: str
    tts_gpt_sovits_ref_audio_path: str
    tts_gpt_sovits_prompt_text: str
    tts_gpt_sovits_prompt_lang: str
    tts_gpt_sovits_text_lang: str
    tts2_gpt_sovits_url: str
    tts2_gpt_sovits_ref_audio_path: str
    tts2_gpt_sovits_prompt_text: str
    tts2_gpt_sovits_prompt_lang: str
    tts2_gpt_sovits_text_lang: str
    tts3_gpt_sovits_url: str
    tts3_gpt_sovits_ref_audio_path: str
    tts3_gpt_sovits_prompt_text: str
    tts3_gpt_sovits_prompt_lang: str
    tts3_gpt_sovits_text_lang: str
    tts4_gpt_sovits_url: str
    tts4_gpt_sovits_ref_audio_path: str
    tts4_gpt_sovits_prompt_text: str
    tts4_gpt_sovits_prompt_lang: str
    tts4_gpt_sovits_text_lang: str
    tts_gpt_sovits_text_split_method: str
    tts_gpt_sovits_batch_size: int
    tts_gpt_sovits_speed_factor: float
    tts_gpt_sovits_fragment_interval: float
    tts_gpt_sovits_media_type: str
    tts_gpt_sovits_top_k: int
    tts_gpt_sovits_top_p: float
    tts_gpt_sovits_temperature: float
    tts_gpt_sovits_repetition_penalty: float
    tts_gpt_sovits_sample_steps: int
    web_tts_enabled: bool
    web_tts_host: str
    web_tts_port: int
    web_tts_max_chars: int
    translate_backend: str
    translate_default_target: str
    translate_transformers_model: str
    translate_use_cuda: bool
    stt_api_url: str = "http://127.0.0.1:40202"
    web_public_url: str = "http://127.0.0.1:40201"
    translate_local_url: str = "http://127.0.0.1:40203"
    translate_local_timeout: float = 125.0


def load_settings() -> Settings:
    settings = Settings(
        music_bot_token=os.getenv("MUSIC_BOT_TOKEN", "") or os.getenv("DISCORD_TOKEN", ""),
        voice_bot_token=os.getenv("VOICE_BOT_TOKEN", ""),
        command_prefix=os.getenv("COMMAND_PREFIX", "/"),
        music_bot_activity_type=os.getenv(
            "MUSIC_BOT_ACTIVITY_TYPE",
            os.getenv("BOT_ACTIVITY_TYPE", "playing"),
        ).lower(),
        music_bot_activity_name=os.getenv(
            "MUSIC_BOT_ACTIVITY_NAME",
            os.getenv("BOT_ACTIVITY_NAME", "DC Sounder Music"),
        ),
        voice_bot_activity_type=os.getenv("VOICE_BOT_ACTIVITY_TYPE", "listening").lower(),
        voice_bot_activity_name=os.getenv("VOICE_BOT_ACTIVITY_NAME", "TTS 語音服務"),
        ffmpeg_executable=os.getenv("FFMPEG_EXECUTABLE", "ffmpeg"),
        ytdlp_cookies_file=_optional_path_env("YTDLP_COOKIES_FILE"),
        ytdlp_youtube_player_clients=tuple(
            client.strip()
            for client in os.getenv("YTDLP_YOUTUBE_PLAYER_CLIENTS", "default,web").split(",")
            if client.strip()
        ),
        dynamic_voice_trigger_channel_id=_optional_int_env("DYNAMIC_VOICE_TRIGGER_CHANNEL_ID"),
        dynamic_voice_category_id=_optional_int_env("DYNAMIC_VOICE_CATEGORY_ID"),
        dynamic_voice_name_template=os.getenv("DYNAMIC_VOICE_NAME_TEMPLATE", "{display_name}'s room"),
        tts_backend=os.getenv("TTS_BACKEND", "gpt-sovits").lower(),
        tts_language=os.getenv("TTS_LANGUAGE", "zh"),
        tts_voice=os.getenv("TTS_VOICE", "zh-TW-HsiaoChenNeural"),
        tts_coqui_model=os.getenv(
            "TTS_COQUI_MODEL",
            "tts_models/zh-CN/baker/tacotron2-DDC-GST",
        ),
        tts_use_cuda=_bool_env("TTS_USE_CUDA", True),
        tts_gpt_sovits_url=os.getenv("TTS_GPT_SOVITS_URL", "http://127.0.0.1:9880/tts"),
        tts_gpt_sovits_timeout=_float_env("TTS_GPT_SOVITS_TIMEOUT", "120"),
        tts_gpt_sovits_response_extension=os.getenv("TTS_GPT_SOVITS_RESPONSE_EXTENSION", "wav").lstrip("."),
        tts_gpt_sovits_ref_audio_path=os.getenv("TTS_GPT_SOVITS_REF_AUDIO_PATH", ""),
        tts_gpt_sovits_prompt_text=os.getenv("TTS_GPT_SOVITS_PROMPT_TEXT", ""),
        tts_gpt_sovits_prompt_lang=os.getenv("TTS_GPT_SOVITS_PROMPT_LANG", "ja"),
        tts_gpt_sovits_text_lang=os.getenv("TTS_GPT_SOVITS_TEXT_LANG", "auto"),
        tts2_gpt_sovits_url=os.getenv("TTS2_GPT_SOVITS_URL", "http://127.0.0.1:9881/tts"),
        tts2_gpt_sovits_ref_audio_path=os.getenv("TTS2_GPT_SOVITS_REF_AUDIO_PATH", ""),
        tts2_gpt_sovits_prompt_text=os.getenv("TTS2_GPT_SOVITS_PROMPT_TEXT", ""),
        tts2_gpt_sovits_prompt_lang=os.getenv("TTS2_GPT_SOVITS_PROMPT_LANG", "ja"),
        tts2_gpt_sovits_text_lang=os.getenv("TTS2_GPT_SOVITS_TEXT_LANG", "auto"),
        tts3_gpt_sovits_url=os.getenv("TTS3_GPT_SOVITS_URL", "http://127.0.0.1:9882/tts"),
        tts3_gpt_sovits_ref_audio_path=os.getenv("TTS3_GPT_SOVITS_REF_AUDIO_PATH", ""),
        tts3_gpt_sovits_prompt_text=os.getenv("TTS3_GPT_SOVITS_PROMPT_TEXT", ""),
        tts3_gpt_sovits_prompt_lang=os.getenv("TTS3_GPT_SOVITS_PROMPT_LANG", "ja"),
        tts3_gpt_sovits_text_lang=os.getenv("TTS3_GPT_SOVITS_TEXT_LANG", "auto"),
        tts4_gpt_sovits_url=os.getenv("TTS4_GPT_SOVITS_URL", "http://127.0.0.1:9883/tts"),
        tts4_gpt_sovits_ref_audio_path=os.getenv("TTS4_GPT_SOVITS_REF_AUDIO_PATH", ""),
        tts4_gpt_sovits_prompt_text=os.getenv("TTS4_GPT_SOVITS_PROMPT_TEXT", ""),
        tts4_gpt_sovits_prompt_lang=os.getenv("TTS4_GPT_SOVITS_PROMPT_LANG", "en"),
        tts4_gpt_sovits_text_lang=os.getenv("TTS4_GPT_SOVITS_TEXT_LANG", "auto"),
        tts_gpt_sovits_text_split_method=os.getenv("TTS_GPT_SOVITS_TEXT_SPLIT_METHOD", "cut5"),
        tts_gpt_sovits_batch_size=_int_env("TTS_GPT_SOVITS_BATCH_SIZE", "1"),
        tts_gpt_sovits_speed_factor=_float_env("TTS_GPT_SOVITS_SPEED_FACTOR", "1.0"),
        tts_gpt_sovits_fragment_interval=_float_env("TTS_GPT_SOVITS_FRAGMENT_INTERVAL", "0.3"),
        tts_gpt_sovits_media_type=os.getenv("TTS_GPT_SOVITS_MEDIA_TYPE", "wav"),
        tts_gpt_sovits_top_k=_int_env("TTS_GPT_SOVITS_TOP_K", "16"),
        tts_gpt_sovits_top_p=_float_env("TTS_GPT_SOVITS_TOP_P", "1.0"),
        tts_gpt_sovits_temperature=_float_env("TTS_GPT_SOVITS_TEMPERATURE", "1.0"),
        tts_gpt_sovits_repetition_penalty=_float_env("TTS_GPT_SOVITS_REPETITION_PENALTY", "1.35"),
        tts_gpt_sovits_sample_steps=_int_env("TTS_GPT_SOVITS_SAMPLE_STEPS", "32"),
        web_tts_enabled=_bool_env("WEB_TTS_ENABLED", True),
        web_tts_host=os.getenv("WEB_TTS_HOST", "0.0.0.0"),
        web_tts_port=_int_env("WEB_TTS_PORT", "40201"),
        web_tts_max_chars=_int_env("WEB_TTS_MAX_CHARS", "500"),
        translate_backend=os.getenv("TRANSLATE_BACKEND", "google").lower(),
        translate_default_target=os.getenv("TRANSLATE_DEFAULT_TARGET", "zh-TW"),
        translate_transformers_model=os.getenv(
            "TRANSLATE_TRANSFORMERS_MODEL",
            "facebook/nllb-200-distilled-600M",
        ),
        translate_use_cuda=_bool_env("TRANSLATE_USE_CUDA", True),
        translate_local_url=os.getenv("TRANSLATE_LOCAL_URL", "http://127.0.0.1:40203").rstrip("/"),
        translate_local_timeout=_float_env("TRANSLATE_LOCAL_TIMEOUT", "125"),
        stt_api_url=os.getenv("STT_API_URL", "http://127.0.0.1:40202").rstrip("/"),
        web_public_url=os.getenv("WEB_PUBLIC_URL", "http://127.0.0.1:40201").rstrip("/"),
    )
    validate_settings(settings)
    return settings
