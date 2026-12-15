"""Local-only setup and process control on Windows and Linux."""
from __future__ import annotations

import argparse
import asyncio
from codecs import BOM_UTF8
from contextlib import suppress
import hmac
import importlib
import logging
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time
import traceback
import webbrowser

from aiohttp import ClientError, ClientSession, ClientTimeout, web

from bot.desktop_settings import Profile, SettingsError, default_directory, validate
from bot.desktop_updater import child_env, package_target, prepare_update
from bot.release_updates import VERSION, check_release
from bot.services.voice_hub_catalog import parse_hub_catalog
from bot.runtime.media_tools import find_ffmpeg, load_bundled_opus
from bot.runtime.process import AlreadyRunning, instance_lock, with_shutdown_signals
from bot.runtime.startup_errors import MissingMessageContentIntent, worker_startup_error
from deploy.install_semantic_search import ASSETS, install

STATIC = Path(__file__).resolve().parent/'web'


def worker_command(mode: str) -> tuple[str, ...]:
    if getattr(sys, 'frozen', False):
        return sys.executable, mode
    return sys.executable, '-m', 'bot.desktop', mode


def open_worker_log(directory: Path):
    directory.mkdir(exist_ok=True)
    path = directory/'bot.log'
    if path.exists():
        with path.open('rb') as old_log:
            prefix = old_log.read(len(BOM_UTF8))
        if prefix and prefix != BOM_UTF8:
            # Older Windows workers used the host code page for redirected output.
            path.rename(directory/f'bot.pre-utf8-{time.time_ns()}.log')
    if not path.exists() or not path.stat().st_size:
        path.write_bytes(BOM_UTF8)
    return path.open('ab')


def check_runtime() -> int:
    from zoneinfo import ZoneInfo
    from bot.main import MUSIC_MANAGEMENT_COGS, VOICE_SERVICE_COGS
    from bot.services.taiwan_guoyu import taiwan_guoyu_reading
    import discord

    ZoneInfo('Asia/Taipei')
    for name in set(MUSIC_MANAGEMENT_COGS + VOICE_SERVICE_COGS + ('bot.cogs.gemini_chat',)):
        importlib.import_module(name)
    if taiwan_guoyu_reading('\u6e2c\u8a66') != '\u81ed\u7d20':
        print('Taiwan Guoyu runtime check failed.', file=sys.stderr)
        return 1
    assets = all((STATIC/file).is_file() for file in ('desktop.html', 'desktop.js', 'desktop.css', 'index.html'))
    load_bundled_opus()
    discord.opus.Encoder()
    executable = find_ffmpeg()
    ffmpeg = False
    if executable:
        try:
            ffmpeg = subprocess.run(
                [executable, '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                 'sine=frequency=440', '-t', '0.05', '-f', 's16le', '-ar', '48000', '-ac', '2', '-'],
                stdout=subprocess.PIPE, check=True, timeout=10,
            ).stdout != b''
        except (OSError, subprocess.SubprocessError) as exc:
            print(f'FFmpeg runtime check failed: {exc}', file=sys.stderr)
    print(f'Extensions and Opus OK; web assets: {assets}; FFmpeg: {ffmpeg}')
    print(f'Version: {VERSION}')
    return 0 if assets and ffmpeg else 1


def wait_for_parent_input() -> None:
    fd = sys.stdin.fileno()
    if os.name != 'nt':
        os.read(fd, 1)
        return

    import ctypes
    from ctypes import wintypes
    import msvcrt

    # No blocking read may be outstanding while Windows loads native DLLs.
    peek = ctypes.WinDLL('kernel32', use_last_error=True).PeekNamedPipe
    dword_pointer = ctypes.POINTER(wintypes.DWORD)
    peek.argtypes = (wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                     dword_pointer, dword_pointer, dword_pointer)
    peek.restype = wintypes.BOOL
    handle = msvcrt.get_osfhandle(fd)
    available = wintypes.DWORD()
    while peek(handle, None, 0, None, ctypes.byref(available), None) and not available.value:
        time.sleep(.2)


async def run_worker():
    from bot.main import main
    load_bundled_opus()
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()

    def wait_for_parent():
        try:
            wait_for_parent_input()
        finally:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(stop.set)

    threading.Thread(target=wait_for_parent, name='launcher-parent', daemon=True).start()
    running = asyncio.create_task(main(), name='discord-bots')
    stopping = asyncio.create_task(stop.wait(), name='launcher-stop')
    try:
        await asyncio.wait({running, stopping}, return_when=asyncio.FIRST_COMPLETED)
        if running.done():
            await running
    finally:
        stopping.cancel()
        if not running.done() and not running.cancelling():
            running.cancel()
        await asyncio.gather(running, stopping, return_exceptions=True)


class Launcher:
    def __init__(self, profile: Profile):
        self.profile = profile
        self.worker = None
        self.panel_port = None
        self.closing = asyncio.Lock()
        self.stop_pending = False
        self.model_job: asyncio.Task | None = None
        self.model_error = False
        self.key = secrets.token_urlsafe(32)
        self.worker_access = secrets.token_urlsafe(32)
        self.release = {'state': 'checking', 'version': VERSION}
        self.release_check = asyncio.Lock()
        self.can_install_updates = bool(getattr(sys, 'frozen', False) and package_target())
        self.update_install = 'idle'
        self.update_job: asyncio.Task | None = None
        self.updated_executable: Path | None = None
        self.update_ready = asyncio.Event()

    async def refresh_release(self):
        async with self.release_check:
            self.release = {'state': 'checking', 'version': VERSION}
            self.release = await check_release()

    def require_no_update_install(self):
        if self.update_install in {'installing', 'restarting'}:
            raise SettingsError('正在安裝更新，請等待設定台重新啟動。')

    async def install_update(self):
        async with self.closing:
            self.require_no_update_install()
            if not self.can_install_updates:
                raise SettingsError('此執行方式僅支援檢查更新，請使用 Git 或下載發行套件。')
            if self.worker and self.worker.returncode is None:
                raise SettingsError('請先停止 Bot，再安裝更新。')
            if self.model_job and not self.model_job.done():
                raise SettingsError('請等本機模型安裝完成，再安裝更新。')
            if self.release['state'] != 'available':
                raise SettingsError('請先檢查更新。')
            self.update_install = 'installing'
            self.update_job = asyncio.create_task(self.prepare_manual_update(), name='launcher-update')

    async def prepare_manual_update(self):
        try:
            if executable := await prepare_update(self.profile.directory):
                self.updated_executable = executable
                self.update_install = 'restarting'
                self.update_ready.set()
                return
            await self.refresh_release()
        except Exception:
            logging.exception('Desktop update failed')
        self.update_install = 'failed'

    async def start(self):
        async with self.closing:
            self.require_no_update_install()
            if self.worker and self.worker.returncode is None:
                return
            env = self.profile.worker_environment()
            env['DC_SOUNDER_LAUNCHER_KEY'] = self.worker_access
            executable = find_ffmpeg()
            if not executable:
                raise SettingsError('找不到 FFmpeg。請完整解壓發行套件；若從原始碼執行，請安裝 FFmpeg。')
            env['FFMPEG_EXECUTABLE'] = str(Path(executable).resolve())
            port = int(env['WEB_TTS_PORT'])
            try:
                with socket.socket() as check:
                    check.bind(('127.0.0.1', port))
            except OSError:
                raise SettingsError('控制面板連接埠已被使用。') from None
            log_dir = self.profile.directory/'logs'
            env['PYTHONPATH'] = str(STATIC.parent.parent)
            kwargs = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {}
            with open_worker_log(log_dir) as output:
                self.worker = await asyncio.create_subprocess_exec(
                    *worker_command('--worker'), cwd=self.profile.directory, env=env,
                    stdin=subprocess.PIPE, stdout=output, stderr=subprocess.STDOUT, **kwargs,
                )
            self.panel_port = port
            self.stop_pending = False

    async def stop(self):
        async with self.closing:
            if not self.worker or self.worker.returncode is not None:
                return
            self.stop_pending = True
            self.worker.stdin.close()
            try:
                await asyncio.wait_for(self.worker.wait(), 25)
            except TimeoutError:
                raise SettingsError('仍在關閉；請等待工作完成，勿重複啟動。') from None

    async def status(self):
        result = dict(state='stopped', panel_url=None, release=self.release,
                      can_install_updates=self.can_install_updates, update_install=self.update_install)
        if self.worker and self.worker.returncode is not None and self.worker.returncode != 0:
            result.update(state='failed')
            if error := worker_startup_error(self.worker.returncode):
                result['error'] = error
        elif self.worker and self.worker.returncode is None:
            result.update(state='stopping' if self.stop_pending else 'starting')
            if not self.stop_pending:
                url = f'http://127.0.0.1:{self.panel_port}'
                try:
                    async with ClientSession(timeout=ClientTimeout(total=.75), trust_env=False) as client:
                        async with client.get(url+'/api/status', allow_redirects=False) as response:
                            payload = await response.json()
                            if all(payload.get(key) is True for key in ('music_bot_ready', 'voice_bot_ready')):
                                result.update(state='ready', panel_url=url)
                except (ClientError, OSError, ValueError, AttributeError, TimeoutError):
                    pass
        directory = self.profile.directory/'models'/'bge-small-zh-v1.5'
        model_ready = all((directory/Path(asset).name).is_file() for asset in ASSETS)
        result['bge'] = ('installing' if self.model_job and not self.model_job.done() else
                         'failed' if self.model_error else 'installed' if model_ready else 'available')
        return result

    async def install_model(self):
        self.require_no_update_install()
        if self.worker and self.worker.returncode is None:
            raise SettingsError('請先停止 Bot，再安裝本機模型。')
        if self.model_job and not self.model_job.done():
            return
        self.model_error = False

        async def download():
            try:
                await asyncio.to_thread(install, self.profile.directory/'models'/'bge-small-zh-v1.5')
            except Exception:
                self.model_error = True
        self.model_job = asyncio.create_task(download(), name='install-bge')

    async def verify_hub(self, draft: dict):
        saved = self.profile.read()
        value = validate({field: draft[field] for field in ('hub_url', 'hub_key') if field in draft}, saved)
        if value['hub_url'] != saved['hub_url'] and not draft.get('hub_key'):
            raise SettingsError('Voice Hub 網址已變更，請重新輸入金鑰再檢查。')
        if not value['hub_url'] or not value['hub_key']:
            raise SettingsError('請填寫 Voice Hub 網址及金鑰。')
        try:
            async with ClientSession(timeout=ClientTimeout(total=5), trust_env=False) as client:
                async with client.get(value['hub_url']+'/v1/models', allow_redirects=False,
                                      headers={'Authorization': 'Bearer '+value['hub_key']}) as response:
                    if response.status in (401, 403):
                        raise SettingsError('Voice Hub 拒絕授權，請檢查金鑰。')
                    if response.status != 200:
                        raise SettingsError('Voice Hub 模型清單無法取得，請檢查網址或服務狀態。')
                    result = await response.json()
        except SettingsError:
            raise
        except (OSError, ClientError, TimeoutError, ValueError):
            raise SettingsError('無法完成 Voice Hub 連線檢查。') from None
        try:
            return parse_hub_catalog(result)
        except ValueError:
            raise SettingsError('Voice Hub 模型清單格式不正確。') from None

    async def dynamic_voice_options(self):
        if not self.worker or self.worker.returncode is not None or self.stop_pending:
            raise SettingsError('請先啟動音樂／管理 Bot，或手動輸入頻道 ID。')
        url = f'http://127.0.0.1:{self.panel_port}/_launcher/dynamic-voice'
        try:
            async with ClientSession(timeout=ClientTimeout(total=3), trust_env=False) as client:
                async with client.get(url, allow_redirects=False,
                                      headers={'Authorization': 'Bearer '+self.worker_access}) as response:
                    if response.status == 200:
                        return await response.json()
        except (ClientError, OSError, TimeoutError, ValueError):
            pass
        raise SettingsError('尚未能讀取 Discord 頻道，請確認音樂／管理 Bot 已就緒。')


def application(launcher: Launcher) -> web.Application:
    @web.middleware
    async def local_only(request, handler):
        port = request.transport.get_extra_info('sockname')[1]
        host = f'127.0.0.1:{port}'
        if request.host != host:
            raise web.HTTPForbidden()
        if request.path.startswith('/api/'):
            supplied = request.headers.get('Authorization', '')
            if not hmac.compare_digest(supplied.encode(), ('Bearer '+launcher.key).encode()):
                raise web.HTTPUnauthorized()
            if request.method == 'POST' and (request.headers.get('Origin') != 'http://'+host
                    or request.content_type != 'application/json'):
                raise web.HTTPForbidden()
        try:
            response = await handler(request)
        except SettingsError as exc:
            response = web.json_response({'error': str(exc)}, status=400)
        response.headers.update({'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
                                 'Referrer-Policy': 'no-referrer', 'X-Frame-Options': 'DENY',
                                 'Content-Security-Policy': "default-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'"})
        return response

    async def index(request):
        return web.FileResponse(STATIC/'desktop.html')

    async def styles(request):
        return web.FileResponse(STATIC/'desktop.css')

    async def script(request):
        return web.FileResponse(STATIC/'desktop.js')

    async def settings(request):
        if request.method == 'POST':
            try:
                payload = await request.json()
            except ValueError:
                payload = None
            if not isinstance(payload, dict):
                raise SettingsError('設定格式錯誤。')
            launcher.profile.save(validate(payload, launcher.profile.read()))
        return web.json_response(launcher.profile.public())

    async def state(request):
        return web.json_response(await launcher.status())

    async def dynamic_voice_options(request):
        return web.json_response(await launcher.dynamic_voice_options())

    async def control(request):
        action = request.match_info['action']
        if action == 'start':
            await launcher.start()
        elif action == 'stop':
            await launcher.stop()
        elif action == 'install-bge':
            await launcher.install_model()
        elif action == 'check-update':
            launcher.require_no_update_install()
            await launcher.refresh_release()
        elif action == 'install-update':
            await launcher.install_update()
        elif action == 'verify-hub':
            try:
                draft = await request.json()
            except ValueError:
                draft = None
            if not isinstance(draft, dict):
                raise SettingsError('Voice Hub 設定格式錯誤。')
            choices = await launcher.verify_hub(draft)
            return web.json_response({'models': len(choices), 'choices': choices})
        else:
            raise web.HTTPNotFound()
        return web.json_response(await launcher.status())

    app = web.Application(middlewares=[local_only], client_max_size=32*1024)
    app.add_routes([web.get('/', index), web.get('/desktop.css', styles), web.get('/desktop.js', script),
                    web.get('/api/settings', settings), web.post('/api/settings', settings),
                    web.get('/api/dynamic-voice/options', dynamic_voice_options),
                    web.get('/api/state', state), web.post('/api/actions/{action}', control)])
    return app


async def serve(launcher: Launcher, port: int, open_browser: bool, url_file: Path | None):
    runner = web.AppRunner(application(launcher), access_log=None)
    update_task = None
    url_file_created = False
    await runner.setup()
    try:
        await web.TCPSite(runner, '127.0.0.1', port).start()
        update_task = asyncio.create_task(launcher.refresh_release(), name='release-check')
        address = f'http://127.0.0.1:{runner.addresses[0][1]}/#{launcher.key}'
        if url_file is not None:
            # Used by local integration tests, in their private temporary directory.
            with os.fdopen(os.open(url_file, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600), 'w') as output:
                url_file_created = True
                output.write(address)
        print(f'DC Sounder: {address}', flush=True)
        if open_browser:
            await asyncio.to_thread(webbrowser.open, address)
        await launcher.update_ready.wait()
        return launcher.updated_executable
    finally:
        if update_task is not None:
            update_task.cancel()
            with suppress(asyncio.CancelledError):
                await update_task
        await runner.cleanup()
        if url_file_created:
            with suppress(OSError):
                url_file.unlink()
        if launcher.update_job is not None and not launcher.update_job.done():
            launcher.update_job.cancel()
            with suppress(asyncio.CancelledError):
                await launcher.update_job
        with suppress(SettingsError):
            await launcher.stop()


def main(argv=None):
    parser = argparse.ArgumentParser(description='DC Sounder 本機控制台')
    parser.add_argument('--version', action='version', version=VERSION)
    parser.add_argument('--port', type=int, default=40211)
    parser.add_argument('--data-dir', type=Path)
    parser.add_argument('--no-browser', action='store_true')
    parser.add_argument('--no-update', action='store_true', help='以目前版本啟動，不自動安裝更新。')
    parser.add_argument('--check-runtime', action='store_true', help='驗證封裝模組、Opus、FFmpeg 與網頁資源。')
    parser.add_argument('--url-file', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    arguments = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(arguments)
    try:
        if args.check_runtime:
            # Skip .env even when the check is used from an existing checkout.
            os.environ['DC_SOUNDER_PROFILE_DIR'] = str(args.data_dir or default_directory())
            return check_runtime()
        if args.worker:
            for stream in (sys.stdout, sys.stderr):
                if stream is not None:
                    stream.reconfigure(encoding='utf-8', errors='backslashreplace')
            if not os.environ.get('DC_SOUNDER_PROFILE_DIR'):
                return 2
            root = Path(os.environ['DC_SOUNDER_PROFILE_DIR'])
            with instance_lock(root/'logs'/'dc_sounder.instance.lock'):
                try:
                    asyncio.run(with_shutdown_signals(run_worker))
                except MissingMessageContentIntent as exc:
                    traceback.print_exc()
                    return exc.exit_code
        else:
            root = (args.data_dir or default_directory()).resolve()
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            with instance_lock(root/'launcher.lock'):
                updated = (asyncio.run(with_shutdown_signals(lambda: prepare_update(root)))
                           if getattr(sys, 'frozen', False) and not args.no_update else None)
                if not updated:
                    updated = asyncio.run(with_shutdown_signals(lambda: serve(
                        Launcher(Profile(root)), args.port, not args.no_browser, args.url_file)))
            if updated:
                command = [str(updated), *arguments, '--no-update']
                if os.name == 'posix':
                    os.execve(updated, command, child_env())
                return subprocess.call(command, env=child_env())
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 0
    except AlreadyRunning:
        print('DC Sounder 已在執行。', file=sys.stderr)
        return 75
    except OSError:
        print('無法啟動 DC Sounder，請確認目錄可寫且設定埠未被佔用。', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
