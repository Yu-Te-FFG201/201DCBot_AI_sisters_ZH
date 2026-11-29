from __future__ import annotations

import argparse
import asyncio
from dataclasses import replace
import json
from pathlib import Path

from bot.config import load_settings
from bot.preset_audio import (
    PRESET_AUDIO_DIR,
    PRESET_PHRASES,
    all_preset_candidates,
    find_named_preset_audio,
    preset_output_path,
)
from bot.services.tts_service import TTSService
from bot.runtime.workers import close_worker_pools


def chinese_synthesis_text(phrase: str) -> str:
    if phrase.endswith(("。", "！", "？", "!", "?")):
        return phrase
    return f"{phrase}。"


async def generate_presets(force: bool) -> int:
    settings = replace(
        load_settings(),
        tts_gpt_sovits_text_lang="zh",
    )
    service = TTSService(settings)
    PRESET_AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    manifest: list[dict[str, str]] = []
    failures = 0

    for index, phrase in enumerate(PRESET_PHRASES, start=1):
        existing = find_named_preset_audio(phrase)
        if existing and not force:
            print(f"[{index}/{len(PRESET_PHRASES)}] SKIP {phrase} -> {existing.name}")
            manifest.append(
                {
                    "text": phrase,
                    "synthesis_text": chinese_synthesis_text(phrase),
                    "text_lang": "zh",
                    "file": existing.name,
                }
            )
            continue

        synthesis_text = chinese_synthesis_text(phrase)
        print(
            f"[{index}/{len(PRESET_PHRASES)}] GENERATE "
            f"{synthesis_text} [zh]"
        )
        generated: Path | None = None
        try:
            generated = await service.synthesize(synthesis_text)
            target = preset_output_path(phrase, generated.suffix or ".wav")
            generated.replace(target)
            for candidate in all_preset_candidates(phrase):
                if candidate != target and candidate.is_file():
                    candidate.unlink()
            manifest.append(
                {
                    "text": phrase,
                    "synthesis_text": synthesis_text,
                    "text_lang": "zh",
                    "file": target.name,
                }
            )
            print(f"[{index}/{len(PRESET_PHRASES)}] SAVED {target.name}")
        except Exception as exc:
            failures += 1
            print(f"[{index}/{len(PRESET_PHRASES)}] FAILED {phrase}: {exc}")
            if generated and generated.exists():
                generated.unlink()

    manifest_path = PRESET_AUDIO_DIR / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"Generated {len(manifest)} preset files; failures: {failures}")
    return 1 if failures else 0


async def _run_presets(force: bool) -> int:
    try:
        return await generate_presets(force)
    finally:
        await close_worker_pools()


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate cached audio for web soundboard presets.")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Regenerate every preset even when a named cached file already exists.",
    )
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run_presets(args.force)))


if __name__ == "__main__":
    main()
