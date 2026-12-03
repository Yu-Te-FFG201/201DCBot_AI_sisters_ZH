"""Archive a native x86-64 one-folder build and collect third-party notices."""
from __future__ import annotations

import argparse
import ast
import hashlib
from importlib import metadata
from pathlib import Path
import platform
import re
import shutil
import sys
import tarfile
from zipfile import ZIP_DEFLATED, ZipFile


def files_for_release(folder: Path):
    for file in sorted(folder.rglob('*')):
        if file.is_symlink() and not file.resolve().is_relative_to(folder):
            raise RuntimeError(f'External symlink is not allowed: {file.name}')
        if file.is_file() or file.is_symlink():
            relative = file.relative_to(folder.parent)
            names = {part.lower() for part in relative.parts}
            if names & {'.env', 'settings.json', 'cookies.txt', 'temp_audio', '__pycache__', 'logs'} or file.suffix in {'.db','.sqlite3','.log','.key','.wav'}:
                raise RuntimeError(f'Runtime data is not allowed in the release: {relative.name}')
            yield file, relative.as_posix()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--media-dir', type=Path, help='Media payload from build_portable_ffmpeg.sh')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    version = next(node.value.value for node in ast.parse((root/'bot/release_updates.py').read_text(encoding='utf-8')).body
                   if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name) and node.targets[0].id == 'VERSION')
    folder = root/'dist'/'desktop'/'DC-Sounder'
    windows = sys.platform == 'win32'
    if sys.platform not in {'win32', 'linux'} or platform.machine().lower() not in {'x86_64', 'amd64'}:
        raise RuntimeError('Public packages currently target Windows and Linux x86-64 only')
    executable = 'DC-Sounder.exe' if windows else 'DC-Sounder'
    if not (folder/executable).is_file() or not (folder/'_internal').is_dir():
        raise RuntimeError('Expected a complete native one-folder build')
    if args.media_dir is not None:
        payload = ['ffmpeg.exe' if windows else 'ffmpeg', 'FFmpeg-LICENSE.txt',
                   'FFmpeg-GPLv3.txt', 'FFmpeg-BUILD.txt']
        if not windows:
            payload += ['libopus.so.0', 'Opus-LICENSE.txt']
        if not all((args.media_dir/name).is_file() for name in payload):
            raise RuntimeError('Expected a complete media payload for the current platform')
        media = folder/'media-tools'
        media.mkdir(exist_ok=True)
        for name in payload:
            shutil.copy2(args.media_dir/name, media/name)
    notices = folder/'third-party-notices'
    notices.mkdir(exist_ok=True)
    for dist in metadata.distributions():
        name = re.sub(r'[^a-zA-Z0-9._-]', '_', dist.metadata['Name'])
        if name.lower() in {'mutagen', 'playwright', 'py_spy', 'py-spy', 'greenlet', 'pyinstaller', 'pyinstaller-hooks-contrib'}:
            continue
        for entry in dist.files or []:
            parts = [part.lower() for part in entry.parts]
            if not any(p.endswith('.dist-info') for p in parts):
                continue
            if not ('licenses' in parts or parts[-1].startswith(('license', 'notice', 'copying'))):
                continue
            source = dist.locate_file(entry)
            if source.is_file():
                destination = notices/name/entry.name
                destination.parent.mkdir(exist_ok=True)
                shutil.copyfile(source, destination)
    python_license = Path(sys.base_prefix)/'LICENSE.txt'
    if python_license.is_file():
        shutil.copyfile(python_license, notices/'Python-LICENSE.txt')
    files = list(files_for_release(folder))
    if windows:
        output = folder.parent/f'DC-Sounder-{version}-windows-x64.zip'
        with ZipFile(output, 'w', ZIP_DEFLATED, compresslevel=6) as archive:
            for file, name in files:
                archive.write(file, name)
    else:
        output = folder.parent/f'DC-Sounder-{version}-linux-x86_64.tar.gz'
        def normalize(info):
            info.uid = info.gid = 0
            info.uname = info.gname = ''
            return info
        with tarfile.open(output, 'w:gz', compresslevel=6) as archive:
            for file, name in files:
                archive.add(file, arcname=name, recursive=False, filter=normalize)
    with output.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    output.with_name(output.name+'.sha256').write_text(f'{digest}  {output.name}\n', encoding='ascii')
    print(f'{output.name}: {output.stat().st_size} bytes; SHA-256 {digest}')


if __name__ == '__main__':
    main()
