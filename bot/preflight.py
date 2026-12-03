"""Read-only deployment checks; no Discord login or model inference."""
from __future__ import annotations

import argparse
from http.client import HTTPConnection, HTTPException
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys

from bot.config import PROJECT_ROOT, load_settings
from bot.runtime.configuration import ConfigurationError, http_url, validate_bot_tokens
from bot.services.provider_routing import default_chat_provider


def panel_health(settings) -> dict:
    if not settings.web_tts_enabled:
        return {'name': 'panel', 'status': 'error', 'message': '面板已停用，無法檢查雙 Bot 就緒狀態。'}
    host = {'0.0.0.0': '127.0.0.1', '::': '::1'}.get(settings.web_tts_host, settings.web_tts_host)
    connection = HTTPConnection(host, settings.web_tts_port, timeout=3)
    try:
        connection.request('GET', '/api/status')
        response = connection.getresponse()
        payload = json.loads(response.read(65537))
        if response.status != 200 or not isinstance(payload, dict) or not all(
                payload.get(key) is True for key in ('ready', 'music_bot_ready', 'voice_bot_ready')):
            return {'name': 'panel', 'status': 'error', 'message': '面板可連線，但雙 Bot 尚未全部就緒。'}
        return {'name': 'panel', 'status': 'ok', 'message': '面板與雙 Bot 已就緒。'}
    except (OSError, ValueError, UnicodeError, HTTPException) as exc:
        return {'name': 'panel', 'status': 'error', 'message': '無法取得面板狀態：'+type(exc).__name__}
    finally:
        connection.close()


def inspect_environment(settings, *, root=PROJECT_ROOT, environ=None) -> list[dict]:
    environ = os.environ if environ is None else environ
    checks = []

    def check(name, ok, message, *, warning=False):
        checks.append(dict(name=name, status='ok' if ok else ('warning' if warning else 'error'), message=message))

    check('python', sys.version_info >= (3, 11), 'Python 需為 3.11 或更新版本。')
    packages = ['discord', 'discord.ext.voice_recv', 'aiohttp', 'httpx', 'yt_dlp', 'nacl']
    if settings.tts_backend in {'edge', 'edge-tts', 'edge_tts'}:
        packages.append('edge_tts')
    elif settings.tts_backend == 'coqui':
        packages.append('TTS')
    if settings.translate_backend == 'google':
        packages.append('deep_translator')
    elif settings.translate_backend == 'transformers':
        packages.extend(['torch', 'transformers'])
    for name in packages:
        try:
            found = importlib.util.find_spec(name) is not None
        except (ImportError, ValueError):
            found = False
        check('package:'+name, found, '必要套件可供匯入。' if found else '缺少必要套件。')
    check('ffmpeg', shutil.which(settings.ffmpeg_executable) is not None, 'FFmpeg 需可執行。')
    root = Path(root)
    for name in ('data', 'logs', 'temp_audio'):
        path = root/name
        while not path.exists() and path != path.parent:
            path = path.parent
        check('storage:'+name, path.is_dir() and os.access(path, os.R_OK | os.W_OK | os.X_OK),
              '儲存目錄或其父目錄需可讀寫；檢查不會建立目錄。')
    try:
        free = shutil.disk_usage(root).free
        check('disk', free >= 512*1024*1024, f'可用空間約 {free//(1024*1024)} MiB。', warning=True)
    except OSError:
        check('disk', False, '無法檢查可用空間。', warning=True)
    if settings.ytdlp_cookies_file:
        path = Path(settings.ytdlp_cookies_file)
        check('cookies', path.is_file() and os.access(path, os.R_OK), '音樂 cookies 檔需可讀。', warning=True)
    gateway = environ.get('TTS_GATEWAY_URL', '').strip()
    if gateway:
        check('TTS_GATEWAY_URL', http_url(gateway) and (
            gateway.startswith('https://') or gateway.startswith('http://127.0.0.1:')),
            'Voice Hub 需為 HTTPS 或本機 127.0.0.1 HTTP。', warning=True)
        check('TTS_GATEWAY_API_KEY', bool(environ.get('TTS_GATEWAY_API_KEY', '').strip()),
              'Voice Hub 金鑰需已設定；不會顯示金鑰內容。', warning=True)
    if settings.web_tts_max_chars > 1900:
        check('WEB_TTS_MAX_CHARS', False, '較長內容加上署名可能超過 Discord 訊息長度。', warning=True)
    return checks


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='DCBOT 唯讀部署檢查，不登入 Discord、不呼叫生成 API。')
    parser.add_argument('--json', action='store_true', help='以 JSON 輸出檢查結果，不含金鑰。')
    parser.add_argument('--health', action='store_true', help='額外查詢既有面板，確認雙 Bot 就緒。')
    args = parser.parse_args(argv)
    try:
        settings = load_settings()
        validate_bot_tokens(settings)
        default_chat_provider()
        checks = [dict(name='configuration', status='ok', message='組態格式及雙 Bot 金鑰設定通過。')]
        checks.extend(inspect_environment(settings))
        if args.health:
            checks.append(panel_health(settings))
    except ConfigurationError as exc:
        checks = [dict(name='configuration', status='error', message=str(exc))]
    ok = not any(item['status'] == 'error' for item in checks)
    if args.json:
        print(json.dumps(dict(ok=ok, checks=checks), ensure_ascii=False))
    else:
        for item in checks:
            print(f"[{item['status']}] {item['name']}: {item['message']}")
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
