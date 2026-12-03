"""Build attributed conversation evidence, without deciding who may speak."""
from dataclasses import dataclass
import re
from bot.services.sticker_catalog import marker
from bot.services.chat_identity import I401

_NOTICE = re.compile(r'^(?:我要重[啟启]|我回[來来]了.*重[啟启]|正在播放[：:]|播放清單|閒置超過|自動\s*TTS\s*已啟用)')


@dataclass(frozen=True)
class DialogueContext:
    text: str = ''
    anchor_id: int = 0


def dialogue_context(entries, *, user_id, bot_id, now, channel_id, anchor_id=0, explicit_reference=False,
                     identity=I401, peer_names=None, current_name=None):
    """Preserve speaker/reply edges. A notice does not change the addressee."""
    turns = []
    notices = []
    anchored = {anchor_id} if anchor_id else set()
    for entry in entries:
        if getattr(entry,'id',None)==anchor_id:
            parent_id=getattr(getattr(entry,'reference',None),'message_id',None)
            if type(parent_id) is int:
                anchored.add(parent_id)
    for entry in entries:
        try:
            if (entry.channel.id != channel_id or type(entry.id) is not int
                    or (entry.id not in anchored and not (anchor_id and entry.id>anchor_id)
                        and not 0 <= now - entry.created_at.timestamp() <= 300)):
                continue
            if entry.author.bot and _NOTICE.match(entry.content):
                notices.append(entry)
                continue
            if not marker(entry).strip():
                continue
            turns.append(entry)
        except (AttributeError, TypeError, ValueError):
            continue
    turns.sort(key=lambda entry: entry.id)
    by_id = {entry.id: entry for entry in turns}
    def parent(entry):
        return by_id.get(getattr(getattr(entry, 'reference', None), 'message_id', None))
    exchanges = [entry for entry in turns if entry.author.bot
                 and parent(entry) is not None and parent(entry).author.id == user_id]
    priority = []
    if explicit_reference and anchor_id in by_id:
        if parent(by_id[anchor_id]) is not None:
            priority.append(parent(by_id[anchor_id]))
        priority.append(by_id[anchor_id])
    for entry in reversed(exchanges[-2:]):
        priority.extend([parent(entry), entry])
    if anchor_id in by_id:
        priority.append(by_id[anchor_id])
        if parent(by_id[anchor_id]) is not None:
            priority.append(parent(by_id[anchor_id]))
    priority.extend(reversed(turns[-4:]))
    note = ('系統通知（不改變對話對象）：'+notices[-1].content[:40]) if notices else ''
    chosen, used, remaining = {}, set(), 480-len(note)-1
    for entry in priority:
        if entry.id in used:
            continue
        used.add(entry.id)
        owner = parent(entry)
        who = (current_name or identity.name) if entry.author.id == bot_id else (peer_names or {}).get(entry.author.id) or (
            f'其他Bot({str(entry.author.display_name)[:12]})' if entry.author.bot else (
                '目前使用者' if entry.author.id == user_id else f'群友({str(entry.author.display_name)[:12]})')
        )
        reply = ('→補充自己上一句' if owner.author.id == bot_id and entry.author.id == bot_id else (
            '→目前使用者' if owner.author.id == user_id else '→其他人')) if owner is not None else ''
        line = f'{who}{reply}：' + ' '.join(marker(entry).split())[:100]
        if len(line) <= remaining:
            chosen[entry.id] = line
            remaining -= len(line) + 1
    return DialogueContext('\n'.join([*(chosen[mid] for mid in sorted(chosen)),*([note] if note else [])]),
                           exchanges[-1].id if exchanges else 0)
