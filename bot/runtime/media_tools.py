"""Locate optional media tools shipped beside the frozen launcher."""

import os
from pathlib import Path
import shutil
import sys


def bundled_tool(name: str) -> Path | None:
    if getattr(sys, 'frozen', False):
        path = Path(sys.executable).resolve().parent / 'media-tools' / name
        if path.is_file():
            return path
    return None


def find_ffmpeg() -> str | None:
    bundled = bundled_tool('ffmpeg.exe' if os.name == 'nt' else 'ffmpeg')
    return shutil.which(str(bundled)) if bundled is not None else shutil.which('ffmpeg')


def load_bundled_opus() -> None:
    if sys.platform == 'linux' and (path := bundled_tool('libopus.so.0')):
        import discord

        if not discord.opus.is_loaded():
            discord.opus.load_opus(str(path))
