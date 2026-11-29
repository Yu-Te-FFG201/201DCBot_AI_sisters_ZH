"""Validate configuration without connecting to Discord or inference APIs."""
from __future__ import annotations

import math
from urllib.parse import urlsplit


class ConfigurationError(ValueError):
    """Safe to print: messages contain field names, never supplied values."""


def http_url(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        return (parsed.scheme in {'http', 'https'} and bool(parsed.hostname)
                and parsed.port != 0 and not any(c.isspace() for c in value)
                and not parsed.fragment)
    except (ValueError, TypeError, AttributeError):
        return False


def validate_settings(settings) -> None:
    errors = []

    def require(ok, field, message):
        if not ok:
            errors.append(f'{field}: {message}')

    def positive(field, value, *, zero=False):
        require(isinstance(value, (int, float)) and not isinstance(value, bool)
                and math.isfinite(value) and (value >= 0 if zero else value > 0),
                field, '必須為有限的非負數。' if zero else '必須為有限的正數。')

    require(bool(settings.command_prefix.strip()), 'COMMAND_PREFIX', '不可空白。')
    require(bool(settings.ffmpeg_executable.strip()), 'FFMPEG_EXECUTABLE', '不可空白。')
    require(settings.tts_backend in {'edge', 'edge-tts', 'edge_tts', 'gpt-sovits', 'gptsovits', 'coqui'},
            'TTS_BACKEND', '不支援的語音後端。')
    require(settings.translate_backend in {'google', 'local', 'transformers'},
            'TRANSLATE_BACKEND', '不支援的翻譯後端。')
    for field, value in (('DYNAMIC_VOICE_TRIGGER_CHANNEL_ID', settings.dynamic_voice_trigger_channel_id),
                         ('DYNAMIC_VOICE_CATEGORY_ID', settings.dynamic_voice_category_id)):
        if value is not None:
            require(isinstance(value, int) and not isinstance(value, bool) and value > 0,
                    field, '必須為正整數，未使用時請留空。')
    if settings.web_tts_enabled:
        require(bool(settings.web_tts_host.strip()), 'WEB_TTS_HOST', '不可空白。')
        require(isinstance(settings.web_tts_port, int) and not isinstance(settings.web_tts_port, bool)
                and 1 <= settings.web_tts_port <= 65535, 'WEB_TTS_PORT', '必須介於 1 與 65535。')
        require(isinstance(settings.web_tts_max_chars, int) and not isinstance(settings.web_tts_max_chars, bool)
                and settings.web_tts_max_chars > 0, 'WEB_TTS_MAX_CHARS', '必須為正整數。')
        require(http_url(settings.web_public_url), 'WEB_PUBLIC_URL', '必須為有效的 HTTP(S) 網址。')
    require(http_url(settings.stt_api_url), 'STT_API_URL', '必須為有效的 HTTP(S) 網址。')
    if settings.translate_backend == 'local':
        require(http_url(settings.translate_local_url), 'TRANSLATE_LOCAL_URL', '必須為有效的 HTTP(S) 網址。')
        positive('TRANSLATE_LOCAL_TIMEOUT', settings.translate_local_timeout)
    if settings.tts_backend in {'gpt-sovits', 'gptsovits'}:
        for prefix, url in (('TTS', settings.tts_gpt_sovits_url), ('TTS2', settings.tts2_gpt_sovits_url),
                            ('TTS3', settings.tts3_gpt_sovits_url), ('TTS4', settings.tts4_gpt_sovits_url)):
            # Optional profiles may be disabled with an empty URL.
            if prefix == 'TTS' or url:
                require(http_url(url), prefix+'_GPT_SOVITS_URL', '必須為有效的 HTTP(S) 網址。')
        for name in ('timeout', 'batch_size', 'speed_factor', 'top_k', 'temperature',
                     'repetition_penalty', 'sample_steps'):
            positive('TTS_GPT_SOVITS_'+name.upper(), getattr(settings, 'tts_gpt_sovits_'+name))
        positive('TTS_GPT_SOVITS_FRAGMENT_INTERVAL', settings.tts_gpt_sovits_fragment_interval, zero=True)
        require(math.isfinite(settings.tts_gpt_sovits_top_p) and 0 <= settings.tts_gpt_sovits_top_p <= 1,
                'TTS_GPT_SOVITS_TOP_P', '必須介於 0 與 1。')
        extension = settings.tts_gpt_sovits_response_extension
        require(bool(extension) and extension.isascii() and extension.isalnum(),
                'TTS_GPT_SOVITS_RESPONSE_EXTENSION', '只能包含英文字母及數字。')
    if errors:
        raise ConfigurationError('\n'.join(errors))


def validate_bot_tokens(settings) -> None:
    if not settings.music_bot_token:
        raise ConfigurationError('MUSIC_BOT_TOKEN is missing. You may keep the existing token in DISCORD_TOKEN '
                                 'for backward compatibility.')
    if not settings.voice_bot_token:
        raise ConfigurationError('VOICE_BOT_TOKEN is missing. Add the second bot token to .env.')
    if settings.music_bot_token == settings.voice_bot_token:
        raise ConfigurationError('MUSIC_BOT_TOKEN and VOICE_BOT_TOKEN must belong to different bots.')
