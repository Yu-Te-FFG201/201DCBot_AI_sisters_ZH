"""Build a one-folder application for the current OS."""
import argparse
from importlib.util import find_spec
from pathlib import Path
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--public', action='store_true', help='Exclude unused optional bundled integrations.')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    return subprocess.run([
        sys.executable, '-m', 'PyInstaller', '--noconfirm', '--onedir', '--name', 'DC-Sounder',
        '--paths', str(root), '--add-data', f'{root / "bot" / "web"}:bot/web',
        '--collect-submodules', 'bot.cogs', '--collect-data', 'discord',
        '--collect-data', 'yt_dlp_ejs', '--hidden-import', 'tzdata',
        '--collect-data', 'opencc', '--collect-data', 'pypinyin',
        *(['--collect-all', 'sherpa_onnx'] if find_spec('sherpa_onnx') else []),
        *(['--exclude-module', 'mutagen'] if args.public else []),
        '--specpath', str(root/'build'/'desktop'), '--workpath', str(root/'build'/'desktop'),
        '--distpath', str(root/'dist'/'desktop'), str(root/'deploy'/'desktop_entry.py'),
    ], cwd=root, check=False).returncode


if __name__ == '__main__':
    raise SystemExit(main())
