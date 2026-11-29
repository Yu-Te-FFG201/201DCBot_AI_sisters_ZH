from __future__ import annotations

from hashlib import sha256
from pathlib import Path
import re

from bot.config import PROJECT_ROOT


PRESET_AUDIO_DIR = PROJECT_ROOT / "preset_audio"
SUPPORTED_AUDIO_EXTENSIONS = (".wav", ".mp3", ".ogg", ".flac", ".m4a", ".aac")
PRESET_PHRASES = (
    "\u5c0d",
    "\u4e0d\u5c0d",
    "\u53ef\u4ee5",
    "\u4e0d\u884c",
    "\u7b49\u4e00\u4e0b",
    "\u518d\u8aaa\u4e00\u6b21",
    "\u6211\u4e0d\u61c2",
    "\u6211\u77e5\u9053\u4e86",
    "\u6c92\u554f\u984c",
    "\u4f60\u597d",
    "\u8b1d\u8b1d",
    "\u62b1\u6b49",
    "\u518d\u898b",
    "\u8ddf\u6211\u4f86",
    "\u770b\u9019\u88e1",
    "\u63db\u6211\u4e86",
    "\u4f60\u5148",
    "\u505c\u6b62",
    "\u9700\u8981\u5e6b\u5fd9",
    "\u6709\u5371\u96aa",
    "\u6211\u4e0d\u8212\u670d",
    "\u8acb\u4e0d\u8981\u9019\u6a23",
    "\u6211\u66ab\u6642\u96e2\u958b",
    "\u6211\u56de\u4f86\u4e86",
    "\u4e0a",
    "\u4e0b",
    "\u5de6",
    "\u53f3",
    "\u524d\u9032",
    "\u5f8c\u9000",
    "\u96c6\u5408",
    "\u5206\u6563",
    "\u9032\u653b",
    "\u9632\u5b88",
    "\u64a4\u9000",
    "\u6575\u4eba\u5728\u9019\u88e1",
    "\u9700\u8981\u6cbb\u7642",
    "\u505a\u5f97\u597d",
)
PRESET_PHRASE_SET = frozenset(PRESET_PHRASES)


INVALID_FILENAME_PATTERN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def preset_stem(text: str) -> str:
    """Return the legacy hash-based stem used by older preset files."""
    return sha256(text.encode("utf-8")).hexdigest()[:20]


def preset_filename_stem(text: str) -> str:
    cleaned = INVALID_FILENAME_PATTERN.sub("_", text).strip().rstrip(".")
    return cleaned or preset_stem(text)


def named_preset_candidates(text: str) -> tuple[Path, ...]:
    stem = preset_filename_stem(text)
    return tuple(PRESET_AUDIO_DIR / f"{stem}{extension}" for extension in SUPPORTED_AUDIO_EXTENSIONS)


def legacy_preset_candidates(text: str) -> tuple[Path, ...]:
    stem = preset_stem(text)
    return tuple(PRESET_AUDIO_DIR / f"{stem}{extension}" for extension in SUPPORTED_AUDIO_EXTENSIONS)


def all_preset_candidates(text: str) -> tuple[Path, ...]:
    return named_preset_candidates(text) + legacy_preset_candidates(text)


def find_named_preset_audio(text: str) -> Path | None:
    return next((candidate for candidate in named_preset_candidates(text) if candidate.is_file()), None)


def find_preset_audio(text: str) -> Path | None:
    named = find_named_preset_audio(text)
    if named:
        return named
    return next((candidate for candidate in legacy_preset_candidates(text) if candidate.is_file()), None)


def preset_output_path(text: str, extension: str) -> Path:
    normalized_extension = extension if extension.startswith(".") else f".{extension}"
    return PRESET_AUDIO_DIR / f"{preset_filename_stem(text)}{normalized_extension.lower()}"