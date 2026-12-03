"""Install verified GitHub releases beside, not over, a running launcher."""
from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
import platform
import posixpath
import re
import stat
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from urllib.parse import urljoin, urlsplit
from zipfile import BadZipFile, ZipFile

from aiohttp import ClientError, ClientSession, ClientTimeout

from bot.release_updates import LATEST, RELEASES, VERSION, release_status


MAX_DOWNLOAD = 256 * 1024**2
MAX_EXPANDED = 768 * 1024**2
MAX_MEMBERS = 12_000
DOWNLOAD_HOSTS = {'github.com', 'release-assets.githubusercontent.com', 'objects.githubusercontent.com'}
VERSION_PATTERN = re.compile(r'(0|[1-9][0-9]{0,4})(\.(0|[1-9][0-9]{0,4})){2}')


class UpdateError(ValueError):
    pass


def version_key(version: str) -> tuple[int, ...]:
    return tuple(map(int, version.split('.')))


def package_target() -> tuple[str, str] | None:
    if platform.machine().lower() not in {'amd64', 'x86_64'}:
        return None
    return {'win32': ('windows-x64.zip', 'DC-Sounder.exe'),
            'linux': ('linux-x86_64.tar.gz', 'DC-Sounder')}.get(sys.platform)


def release_asset(release: object, suffix: str, minimum: str) -> tuple[str, str, str, int] | None:
    state = release_status(release)
    version = state.get('latest')
    if not version or version_key(version) <= version_key(minimum):
        return None
    tag = 'v'+version
    if release.get('tag_name') != tag or release.get('draft') is not False or release.get('prerelease') is not False:
        raise UpdateError('Not a published stable release')
    name = f'DC-Sounder-{version}-{suffix}'
    url = f'{RELEASES}/download/{tag}/{name}'
    assets = release.get('assets')
    if not isinstance(assets, list):
        raise UpdateError('Missing release assets')
    matches = [a for a in assets if isinstance(a, dict) and a.get('name') == name]
    if len(matches) != 1:
        raise UpdateError('No unique package for this platform')
    asset = matches[0]
    size, digest = asset.get('size'), asset.get('digest')
    if (asset.get('state') != 'uploaded' or asset.get('browser_download_url') != url
            or type(size) is not int or not 0 < size <= MAX_DOWNLOAD
            or not isinstance(digest, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', digest)):
        raise UpdateError('Unverified release metadata')
    return version, url, digest.removeprefix('sha256:'), size


def check_download_url(url: str) -> None:
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.netloc not in DOWNLOAD_HOSTS:
        raise UpdateError('Unexpected download origin')


async def download(client, url: str, path: Path, expected: str, size: int) -> None:
    for _ in range(5):
        check_download_url(url)
        async with client.get(url, allow_redirects=False) as response:
            if response.status in {301, 302, 303, 307, 308} and response.headers.get('Location'):
                url = urljoin(url, response.headers['Location'])
                continue
            if response.status != 200:
                raise UpdateError('Download failed')
            digest = hashlib.sha256()
            actual_size = 0
            with path.open('xb') as output:
                async for chunk in response.content.iter_chunked(256 * 1024):
                    actual_size += len(chunk)
                    if actual_size > size:
                        raise UpdateError('Download exceeds expected size')
                    output.write(chunk)
                    digest.update(chunk)
            if actual_size != size or digest.hexdigest() != expected:
                raise UpdateError('Incorrect package checksum')
            return
    raise UpdateError('Too many download redirects')


def package_member(name: str) -> str:
    parts = name.rstrip('/').split('/')
    if (parts[0] != 'DC-Sounder' or any(part in {'', '.', '..'} or part.endswith(('.', ' '))
            or any(c in part for c in '\\:\x00<>"|?*') for part in parts)):
        raise UpdateError('Unsafe archive path')
    return '/'.join(parts)


def unpack(path: Path, dest: Path, suffix: str) -> None:
    seen = set()
    expanded = 0

    def add(name, size):
        nonlocal expanded
        key = name.casefold() if suffix.endswith('.zip') else name
        expanded += size
        if key in seen or len(seen) >= MAX_MEMBERS or size < 0 or expanded > MAX_EXPANDED:
            raise UpdateError('Invalid archive size or duplicate path')
        seen.add(key)

    if suffix.endswith('.zip'):
        with ZipFile(path) as archive:
            for item in archive.infolist():
                name = package_member(item.orig_filename)
                add(name, item.file_size)
                if stat.S_IFMT(item.external_attr >> 16) not in {0, stat.S_IFREG, stat.S_IFDIR}:
                    raise UpdateError('Unexpected ZIP member type')
                if any((dest/part).is_reserved() for part in name.split('/')):
                    raise UpdateError('Reserved ZIP member name')
            archive.extractall(dest)
    else:
        with tarfile.open(path, 'r:gz') as archive:
            members = []
            for item in archive:
                name = package_member(item.name)
                add(name, item.size)
                if item.issym():
                    target = posixpath.normpath(posixpath.join(posixpath.dirname(name), item.linkname))
                    if not target.startswith('DC-Sounder/'):
                        raise UpdateError('Symlink outside package')
                elif not (item.isfile() or item.isdir()):
                    raise UpdateError('Unexpected TAR member type')
                members.append(item)
            archive.extractall(dest, members=members, filter='data')


def child_env() -> dict[str, str]:
    return {**os.environ, 'PYINSTALLER_RESET_ENVIRONMENT':'1'}


def probe(executable: Path, profile: Path, version: str) -> None:
    result = subprocess.run([str(executable), '--check-runtime', '--data-dir', str(profile)],
                            cwd=executable.parent, env=child_env(), timeout=35,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if result.returncode or f'Version: {version}'.encode('ascii') not in result.stdout.splitlines():
        raise UpdateError('New runtime failed its startup check')


def verify_archive(archive: Path, stage: Path, suffix: str, executable: str,
                   profile: Path, version: str) -> Path:
    unpack(archive, stage, suffix)
    app = stage/'DC-Sounder'
    binary = app/executable
    if not binary.is_file() or binary.is_symlink() or not (app/'_internal').is_dir():
        raise UpdateError('Incomplete application')
    probe(binary, profile, version)
    return app


async def prepare_update(profile: Path) -> Path | None:
    target = package_target()
    if not target:
        return None
    suffix, executable = target
    cache = profile/'updates'
    minimum = VERSION
    selected = None
    try:
        cache.mkdir(mode=0o700, exist_ok=True)
        if cache.resolve() != cache:
            raise UpdateError('Unsafe update cache path')
        for folder in cache.iterdir():
            version = folder.name
            app = folder/'DC-Sounder'
            binary = app/executable
            if (VERSION_PATTERN.fullmatch(version) and version_key(version) > version_key(minimum)
                    and binary.is_file() and binary.resolve() == binary and (app/'_internal').is_dir()):
                minimum, selected = version, binary

        async with ClientSession(timeout=ClientTimeout(total=4), trust_env=False,
                                 headers={'User-Agent':'DC-Sounder/updater'}) as client:
            async with client.get(LATEST, allow_redirects=False,
                                  headers={'Accept':'application/vnd.github+json'}) as response:
                if response.status != 200:
                    raise UpdateError('Release information unavailable')
                asset = release_asset(await response.json(), suffix, minimum)
        if not asset:
            return selected
        version, url, digest, size = asset
        print(f'正在下載 DC Sounder {version}…', flush=True)
        with TemporaryDirectory(dir=cache, prefix='.staging-') as tmp:
            stage = Path(tmp)
            archive = stage/'package'
            async with ClientSession(timeout=ClientTimeout(total=180, connect=8, sock_read=20),
                                     trust_env=False, auto_decompress=False,
                                     headers={'User-Agent':'DC-Sounder/updater'}) as client:
                await download(client, url, archive, digest, size)
            verification = asyncio.create_task(asyncio.to_thread(
                verify_archive, archive, stage, suffix, executable, profile, version))
            try:
                app = await asyncio.shield(verification)
            except asyncio.CancelledError:
                # Keep the staging directory alive until the thread releases it.
                await asyncio.gather(verification, return_exceptions=True)
                raise
            destination = cache/version
            if destination.exists() or destination.is_symlink():
                raise UpdateError('Cached version path already exists')
            # Publish only the completely downloaded and tested application.
            staging_version = stage/'version'
            staging_version.mkdir()
            app.rename(staging_version/app.name)
            staging_version.rename(destination)
            print(f'已驗證並安裝 DC Sounder {version}。', flush=True)
            return destination/app.name/executable
    except (ClientError, OSError, TimeoutError, ValueError, BadZipFile, tarfile.TarError, subprocess.SubprocessError):
        print('本次無法更新，使用已安裝的版本。', flush=True)
        return selected
