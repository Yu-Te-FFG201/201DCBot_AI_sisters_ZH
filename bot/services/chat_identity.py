"""Explicit character configuration; databases and voices never depend on a display name."""
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
import re

from bot.config import PROJECT_ROOT
from bot.services.twin_personas import COMMON_PERSONA_RULES, I401_PERSONA, U2501_PERSONA


@dataclass(frozen=True)
class ChatIdentity:
    key: str
    name: str
    persona: str
    state_file: Path
    voice_profile: str
    call_prefix: re.Pattern
    name_mention: re.Pattern

    def instruction(self, text: str) -> str:
        """Adapt generic policy text only; never apply this to conversation data."""
        if self.key == 'i401':
            return text
        return re.sub(r'(?<![a-zA-Z0-9])(?:I-401|I401|401)(?![a-zA-Z0-9])', self.name, text)


def _patterns(number, prefix):
    digits = ''.join(f'[{c}{chr(ord(c)+0xFEE0)}]' for c in number)
    name = rf'(?:[{prefix}{prefix.upper()}{chr(ord(prefix)+0xFEE0)}][ \t\-－‐‑–]*)?{digits}'
    end = r'(?![a-zａ-ｚ\d_%％]|[.．\-－/／:：]\d)'
    return (
        re.compile(r'^(?:(?:召喚|召唤|呼叫)[ \t]*)?[@＠]?' + name + end + r'[\s，,、。.!！?？:：~～]*', re.I),
        re.compile(r'(?<![a-zａ-ｚ\d_])' + name + end, re.I),
    )


I401 = ChatIdentity('i401', 'I-401', I401_PERSONA, PROJECT_ROOT/'data'/'gemini_chat.sqlite3',
                    'primary', *_patterns('401', 'i'))
U2501 = ChatIdentity('u2501', 'U-2501', U2501_PERSONA, PROJECT_ROOT/'data'/'u2501_chat.sqlite3',
                     'secondary', *_patterns('2501', 'u'))
IDENTITIES = {'i401': I401, 'u2501': U2501}


def with_persona(identity: ChatIdentity, prompt: str) -> ChatIdentity:
    core = prompt.strip()
    return replace(identity, persona=core+'\n\n'+COMMON_PERSONA_RULES) if core else identity


def get_identity(bot=None):
    identity = getattr(bot, 'chat_identity', None)
    return identity if isinstance(identity, ChatIdentity) else I401


_OPENING = r'^\s*(?:(?:召喚|召唤|呼叫|請|麻煩)[ \t]*)?[@＠]?'
_LEFT = r'(?<![a-zａ-ｚ\d_])'
_RIGHT = r'(?![a-zａ-ｚ\d_%％]|[.．\-－/／:：]\d)'
_PUNCTUATION = r'[\s，,、。.!！?？:：~～]*'


@dataclass(frozen=True)
class DiscordAddress:
    name: str
    aliases: tuple[str, ...]
    opening_patterns: tuple[re.Pattern, ...]
    mention_patterns: tuple[re.Pattern, ...]
    automated_patterns: tuple[re.Pattern, ...]

    def opening(self, text: str):
        return max((m for pattern in self.opening_patterns if (m := pattern.match(text))),
                   key=lambda match: match.end(), default=None)

    def mentions(self, text: str):
        return (match.span() for pattern in self.mention_patterns for match in pattern.finditer(text))

    def named_in(self, text: str) -> bool:
        return next(self.mentions(text), None) is not None


def _aliases(values) -> tuple[str, ...]:
    unique = {}
    for value in values:
        if isinstance(value, str) and (name := ' '.join(value.split())[:80]):
            unique.setdefault(name.casefold(), name)
    return tuple(unique.values())


@lru_cache(maxsize=512)
def _discord_address(role: str, names: tuple[str, ...], legacy: bool) -> DiscordAddress:
    identity = IDENTITIES[role]
    literals = '|'.join(re.escape(name) for name in sorted(names, key=len, reverse=True))
    opening = [re.compile(_OPENING + '(?:' + literals + ')' + _RIGHT + _PUNCTUATION, re.I)]
    mention = [re.compile(_LEFT + '(?:' + literals + ')' + _RIGHT, re.I)]
    named = '|'.join(re.escape(name) for name in sorted(names, key=len, reverse=True) if not name.isdecimal())
    automated = [re.compile(_LEFT + '(?:' + named + ')' + _RIGHT, re.I)] if named else []
    aliases = names
    if legacy:
        number = '401' if role == 'i401' else '2501'
        prefix = 'i' if role == 'i401' else 'u'
        default_rx = identity.name_mention
        old_name = default_rx.pattern.removeprefix(_LEFT)
        opening.append(re.compile(_OPENING + old_name + _PUNCTUATION, re.I))
        mention.append(default_rx)
        digits = ''.join(f'[{c}{chr(ord(c)+0xFEE0)}]' for c in number)
        automated.append(re.compile(_LEFT + f'[{prefix}{chr(ord(prefix)+0xFEE0)}][ \t\-－‐‑–]*' + digits + _RIGHT, re.I))
        aliases = _aliases((*names, identity.name, number))
    return DiscordAddress(names[0], aliases, tuple(opening), tuple(mention), tuple(automated))


def discord_address(bot=None, guild=None, *, identity: ChatIdentity | None = None) -> DiscordAddress:
    """Resolve the authenticated Discord user and, optionally, a cached server nickname."""
    identity = identity or get_identity(bot)
    user = getattr(bot, 'user', None)
    member = None
    if guild is not None and type(user_id := getattr(user, 'id', None)) is int:
        get_member = getattr(guild, 'get_member', None)
        if get_member is not None:
            member = get_member(user_id)
        if member is None and getattr(getattr(guild, 'me', None), 'id', None) == user_id:
            member = guild.me
    names = _aliases((getattr(member, 'nick', None), getattr(user, 'global_name', None),
                      getattr(user, 'name', None), getattr(user, 'display_name', None)))
    canonical = IDENTITIES[identity.key]
    legacy = not names or any(canonical.name_mention.fullmatch(name) for name in names)
    return _discord_address(identity.key, names or (canonical.name,), legacy)
