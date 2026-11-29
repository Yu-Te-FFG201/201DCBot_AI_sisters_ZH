from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
from pathlib import Path

from bot.services.zhuyin_worker import KEYS, TONES

ALLOWED = set(KEYS) | set(TONES)
SUFFIX = re.compile(r'(?:\s*(?:[:;]-?[()OoDPp]|[!?！？。，、…]|[\U0001f300-\U0001faff\u2600-\u27bf][\ufe0f\u200d\U0001f300-\U0001faff\u2600-\u27bf]*))+\s*$')


def message_parts(text):
    if not isinstance(text, str):
        return '', ''
    match = SUFFIX.search(text)
    return (text[:match.start()].strip(), match.group()) if match else (text.strip(), '')


def preserve_suffix(original, corrected):
    return corrected + message_parts(original)[1]


def candidate_tokens(text):
    if not isinstance(text, str) or not 4 <= len(text) <= 240:
        return None
    if text.startswith(('/', '!', '&')) or any(mark in text for mark in ('`', '\n', '\r', '://', 'www.')):
        return None
    text, suffix = message_parts(text)
    if len(suffix) > 32:
        return None
    tokens = text.split(' ')
    if not 1 <= len(tokens) <= 24:
        return None
    if not any(tone in text for tone in TONES) or sum(key.isalpha() for key in text) < 2:
        return None
    if any(not 1 <= len(token) <= 120 or not set(token) <= ALLOWED for token in tokens):
        return None
    if re.search(r'\.(?:com|net|org|io|gg|tw)\b', text):
        return None
    return tokens


class ZhuyinCorrectionService:
    async def correct(self, tokens):
        # Parent owns cleanup, including when the native child crashes or times out.
        with tempfile.TemporaryDirectory(prefix='sounder-ime-') as directory:
            return await self._run(tokens, directory)

    async def _run(self, tokens, directory):
        process = await asyncio.create_subprocess_exec(
            sys.executable, '-m', 'bot.services.zhuyin_worker',
            cwd=str(Path(__file__).resolve().parents[2]),
            env={**os.environ, 'SOUNDER_IME_USERDIR': directory},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            output, _ = await asyncio.wait_for(
                process.communicate(json.dumps({'tokens': tokens}).encode()), timeout=2,
            )
            if process.returncode != 0 or len(output) > 2048:
                raise RuntimeError('Local Zhuyin converter failed')
            result = json.loads(output).get('text')
            if result is not None and (not isinstance(result, str) or not re.fullmatch(r'[\u3400-\u9fff]{2,24}', result)):
                raise RuntimeError('Invalid Zhuyin result')
            return result
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
