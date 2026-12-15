"""Managed-install configuration; never reads the production .env."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
from string import Formatter
import tempfile
from urllib.parse import urlsplit

from bot.runtime.configuration import http_url
from bot.services.twin_personas import I401_CORE_PERSONA, U2501_CORE_PERSONA
from bot.services.voice_hub_catalog import valid_model_id

DEFAULTS = dict(music_token='', voice_token='', tts='edge', hub_url='', hub_key='',
                hub_voice_model='', hub_music_model='',
                ai=False, gemini=[], openai_key='', deepseek_key='', panel_port=40201,
                cookies_file='', dynamic_voice_trigger_channel_id='',
                dynamic_voice_category_id='', dynamic_voice_name_template="{display_name}'s room",
                u2501_ai=False, i401_prompt='', u2501_prompt='')
SINGLE_SECRET_FIELDS = ('music_token', 'voice_token', 'hub_key', 'openai_key', 'deepseek_key')
SECRET_FIELDS = (*SINGLE_SECRET_FIELDS, 'gemini')
PROMPT_DEFAULTS = {'i401_prompt': I401_CORE_PERSONA, 'u2501_prompt': U2501_CORE_PERSONA}


def default_directory() -> Path:
    if os.name == 'nt':
        return Path(os.environ['LOCALAPPDATA']) / 'DC Sounder'
    return Path(os.environ.get('XDG_DATA_HOME', Path.home()/'.local/share')) / 'dc-sounder'


class SettingsError(ValueError):
    pass


def cookie_path(value: str) -> str:
    if not isinstance(value, str) or len(value) > 4096 or any(ord(c) < 32 for c in value.strip()):
        raise SettingsError('Cookie 檔案路徑格式錯誤。')
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        value = value[1:-1]
    if not value:
        return ''
    try:
        path = Path(value).expanduser()
    except (RuntimeError, ValueError):
        raise SettingsError('Cookie 檔案路徑格式錯誤。') from None
    if not path.is_absolute() or (os.name == 'nt' and str(path).startswith('\\\\')):
        raise SettingsError('請填寫此電腦上的 Cookie 檔案完整路徑。')
    return str(path)


def check_cookie_file(value: str) -> None:
    if not value:
        return
    path = Path(value)
    try:
        if not path.is_file():
            raise OSError
        with path.open('rb') as stream:
            header = stream.readline(256)
    except OSError:
        raise SettingsError('找不到 Cookie 檔案，或目前無法讀取。') from None
    if not re.match(rb'#(?: Netscape)? HTTP Cookie File\b', header):
        raise SettingsError('Cookie 檔案必須是 Netscape cookies.txt 格式。')


def validate(payload: dict, previous: dict) -> dict:
    value = {**DEFAULTS, **previous}
    for field in DEFAULTS:
        if field in payload:
            value[field] = payload[field]
    for field in SINGLE_SECRET_FIELDS:
        raw = value[field]
        if not isinstance(raw, str) or len(raw) > 1024 or any(c.isspace() or ord(c) < 32 for c in raw.strip()):
            raise SettingsError('金鑰格式錯誤，請確認沒有空白或換行。')
        value[field] = raw.strip()
    if value['music_token'] and value['music_token'] == value['voice_token']:
        raise SettingsError('兩組 Discord Bot Token 必須不同。')
    if value['tts'] not in ('edge', 'hub'):
        raise SettingsError('不支援的語音後端。')
    url = value['hub_url']
    if not isinstance(url, str) or len(url) > 1024:
        raise SettingsError('Voice Hub 網址格式錯誤。')
    url = url.strip().rstrip('/')
    if url:
        if not http_url(url):
            raise SettingsError('Voice Hub 網址格式錯誤。')
        parsed = urlsplit(url)
        if (parsed.username is not None or parsed.password is not None or parsed.query
                or (parsed.scheme != 'https' and not url.startswith('http://127.0.0.1:'))):
            raise SettingsError('Voice Hub 請使用 HTTPS（本機 127.0.0.1 可用 HTTP），網址不能含憑證或查詢參數。')
    value['hub_url'] = url
    for field in ('hub_voice_model', 'hub_music_model'):
        if value[field] != '' and not valid_model_id(value[field]):
            raise SettingsError('Voice Hub 模型 ID 格式錯誤。')
    if type(value['ai']) is not bool or type(value['u2501_ai']) is not bool:
        raise SettingsError('AI 開關格式錯誤。')
    for field in PROMPT_DEFAULTS:
        prompt = value[field]
        if not isinstance(prompt, str) or len(prompt) > 5000 or '\x00' in prompt:
            raise SettingsError('每台 Bot 的提示詞最多 5000 字，不可含空字元。')
        value[field] = prompt.strip()
    keys = value['gemini']
    if (not isinstance(keys, list) or len(keys) > 20
            or any(not isinstance(k, str) or not 1 <= len(k) <= 256 or
                   any(c.isspace() or c in ',;' for c in k) for k in keys)):
        raise SettingsError('Gemini 金鑰格式錯誤，請每行輸入一組，最多 20 組。')
    value['gemini'] = list(dict.fromkeys(keys))
    port = value['panel_port']
    if type(port) is not int or not 1024 <= port <= 65535:
        raise SettingsError('控制面板連接埠必須介於 1024 和 65535。')
    value['cookies_file'] = cookie_path(value['cookies_file'])
    for field, label in (('dynamic_voice_trigger_channel_id', '入口語音頻道'),
                         ('dynamic_voice_category_id', '分類')):
        raw_id = value[field]
        if not isinstance(raw_id, str) or (raw_id.strip() and (
                not re.fullmatch(r'[1-9][0-9]{0,19}', raw_id.strip()) or int(raw_id) >= 1 << 64)):
            raise SettingsError(f'{label} ID 必須是有效的 Discord 數字 ID。')
        value[field] = raw_id.strip()
    template = value['dynamic_voice_name_template']
    if not isinstance(template, str) or not template.strip() or len(template) > 100:
        raise SettingsError('房間名稱樣板必須介於 1 至 100 字。')
    try:
        if any(field is not None and (field not in {'display_name', 'name', 'id'} or spec or conversion)
               for _, field, spec, conversion in Formatter().parse(template)):
            raise ValueError
    except ValueError:
        raise SettingsError('房名樣板只支援 {display_name}、{name}、{id}。') from None
    value['dynamic_voice_name_template'] = template.strip()
    return value


class Profile:
    def __init__(self, directory: Path):
        self.directory = directory.resolve()
        self.path = self.directory/'settings.json'

    def read(self) -> dict:
        try:
            value = json.loads(self.path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return DEFAULTS.copy()
        except (OSError, UnicodeError, ValueError):
            raise SettingsError('無法讀取本機設定。') from None
        if not isinstance(value, dict):
            raise SettingsError('本機設定格式錯誤。')
        return validate(value, {})

    def save(self, value: dict) -> None:
        check_cookie_file(value['cookies_file'])
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.directory,
                                             delete=False) as stream:
                temporary = Path(stream.name)
                try:
                    json.dump(value, stream, ensure_ascii=False, indent=2)
                except BaseException:
                    stream.close()
                    temporary.unlink(missing_ok=True)
                    raise
            try:
                temporary.replace(self.path)
            finally:
                temporary.unlink(missing_ok=True)
        except OSError:
            raise SettingsError('無法寫入本機設定。') from None

    def public(self) -> dict:
        value = self.read()
        return {**{key: val for key, val in value.items() if key not in SECRET_FIELDS},
                'music_configured': bool(value['music_token']),
                'voice_configured': bool(value['voice_token']),
                'openai_configured': bool(value['openai_key']),
                'deepseek_configured': bool(value['deepseek_key']),
                'prompt_defaults': PROMPT_DEFAULTS,
                'hub_configured': bool(value['hub_key']), 'gemini_count': len(value['gemini'])}

    def worker_environment(self) -> dict[str, str]:
        value = self.read()
        check_cookie_file(value['cookies_file'])
        if not (value['music_token'] and value['voice_token']):
            raise SettingsError('啟動前請設定兩組 Discord Bot Token。')
        use_hub = value['tts'] == 'hub'
        if use_hub and not (value['hub_url'] and value['hub_key']):
            raise SettingsError('使用 Voice Hub 時須填寫網址與金鑰。')
        if value['ai'] and not (value['gemini'] or value['openai_key'] or value['deepseek_key']):
            raise SettingsError('使用 AI 聊天時，請至少填寫 Gemini、OpenAI 或 DeepSeek 的其中一種金鑰。')
        keep = {'PATH', 'HOME', 'USER', 'LOGNAME', 'LANG', 'LC_ALL', 'TMPDIR', 'TEMP', 'TMP',
                'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA',
                'PROGRAMDATA', 'SYSTEMDRIVE', 'VIRTUAL_ENV', 'TZ'}
        env = {key: val for key, val in os.environ.items() if key.upper() in keep}
        env.update(DC_SOUNDER_PROFILE_DIR=str(self.directory), MUSIC_BOT_TOKEN=value['music_token'],
                   VOICE_BOT_TOKEN=value['voice_token'], TTS_BACKEND='gpt-sovits' if use_hub else 'edge',
                   TTS_GATEWAY_URL=value['hub_url'] if use_hub else '',
                   TTS_GATEWAY_API_KEY=value['hub_key'] if use_hub else '',
                   TTS_GATEWAY_PRIMARY_MODEL=value['hub_voice_model'] if use_hub else '',
                   TTS_GATEWAY_SECONDARY_MODEL=value['hub_music_model'] if use_hub else '',
                   GEMINI_API_KEYS=','.join(value['gemini']) if value['ai'] else '',
                   OPENAI_API_KEY=value['openai_key'] if value['ai'] else '',
                   DEEPSEEK_API_KEY=value['deepseek_key'] if value['ai'] else '',
                   WEB_TTS_HOST='127.0.0.1', WEB_TTS_PORT=str(value['panel_port']),
                   WEB_PUBLIC_URL=f"http://127.0.0.1:{value['panel_port']}", TRANSLATE_BACKEND='google',
                   LOCAL_REPLY_JUDGE_MODE='off', U2501_AI_ENABLED='true' if value['ai'] and value['u2501_ai'] else 'false',
                   DC_SOUNDER_I401_PROMPT=value['i401_prompt'], DC_SOUNDER_U2501_PROMPT=value['u2501_prompt'],
                   ZHUYIN_CORRECTION_ENABLED='false',
                   YTDLP_COOKIES_FILE=value['cookies_file'],
                   DYNAMIC_VOICE_TRIGGER_CHANNEL_ID=value['dynamic_voice_trigger_channel_id'],
                   DYNAMIC_VOICE_CATEGORY_ID=value['dynamic_voice_category_id'],
                   DYNAMIC_VOICE_NAME_TEMPLATE=value['dynamic_voice_name_template'],
                   TTS_VAD_BACKEND='rms', PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1')
        return env
