"""Best-effort release metadata check. Never downloads or installs code."""
from __future__ import annotations

import re

from aiohttp import ClientError, ClientSession, ClientTimeout


VERSION = '0.1.10'
REPOSITORY = 'Yu-Te-FFG201/201DCBot_AI_sisters_ZH'
RELEASES = f'https://github.com/{REPOSITORY}/releases'
LATEST = f'https://api.github.com/repos/{REPOSITORY}/releases/latest'


def release_status(payload: object) -> dict:
    tag = payload.get('tag_name') if isinstance(payload, dict) else None
    match = re.fullmatch(r'v?(0|[1-9]\d{0,4})\.(0|[1-9]\d{0,4})\.(0|[1-9]\d{0,4})', tag if isinstance(tag, str) else '', re.ASCII)
    if not match:
        return {'state': 'unavailable', 'version': VERSION}
    latest = '.'.join(match.groups())
    newer = tuple(map(int, match.groups())) > tuple(map(int, VERSION.split('.')))
    return {'state': 'available' if newer else 'current', 'version': VERSION, 'latest': latest,
            **({'url': f'{RELEASES}/tag/{tag}'} if newer else {})}


async def check_release() -> dict:
    try:
        async with ClientSession(timeout=ClientTimeout(total=4), trust_env=False) as client:
            async with client.get(LATEST, allow_redirects=False, headers={
                'Accept': 'application/vnd.github+json', 'User-Agent': 'DC-Sounder/release-check',
            }) as response:
                if response.status == 200:
                    return release_status(await response.json())
                if response.status == 404:
                    return {'state': 'unpublished', 'version': VERSION}
    except (ClientError, OSError, TimeoutError, ValueError):
        pass
    return {'state': 'unavailable', 'version': VERSION}
