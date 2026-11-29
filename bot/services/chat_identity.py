"""Explicit character configuration; databases and voices never depend on a display name."""
from dataclasses import dataclass, replace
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
