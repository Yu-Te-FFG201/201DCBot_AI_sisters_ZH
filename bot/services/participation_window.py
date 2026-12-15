"""Eight human messages of channel participation, reconstructed after restart."""
from collections import deque
from dataclasses import dataclass, field
import re

_NOTICE = re.compile(r'^(?:我要重[啟启]|我回[來来]了.*重[啟启]|正在播放[：:]|播放清單|閒置超過|自動\s*TTS\s*已啟用|'
                    r'Gemini (?:已回應|的回覆|API 回傳|目前已達|服務暫時|金鑰)|(?:I-401|U-2501) 暫時連不上|'
                    r'本輪可用|連線 Gemini|事件來源或權限|(?:I-401|U-2501) 這次選擇保持安靜|這次沒有收到文字回覆)')
_REPLY_LABEL = re.compile(r'\*\*(?:I-401|U-2501)\*\*')


def message_text(message):
    text = getattr(message, 'content', '')
    if isinstance(text,str) and text.strip():
        return text.strip()
    for embed in getattr(message,'embeds',[]) or []:
        description = getattr(embed,'description',None)
        if isinstance(description,str) and _REPLY_LABEL.search(description):
            return _REPLY_LABEL.split(description)[-1].strip()
    return ''


def is_conversation_reply(message, bot_id):
    return (getattr(getattr(message,'author',None),'id',None)==bot_id
            and not getattr(getattr(message,'flags',None),'suppress_notifications',False)
            and bool(message_text(message)) and not _NOTICE.match(message_text(message)))


@dataclass
class ChannelParticipation:
    anchor: object | None = None
    humans: deque = field(default_factory=lambda:deque(maxlen=64))


@dataclass(frozen=True)
class Participation:
    active: bool = False
    human_count: int = 0
    anchor_id: int = 0


class ParticipationWindow:
    def __init__(self, bot_id=lambda:None):
        self.bot_id=bot_id
        self.channels={}

    def observe(self,message):
        channel_id=getattr(getattr(message,'channel',None),'id',None)
        ident=getattr(message,'id',None)
        if (type(channel_id) is not int or type(ident) is not int
                or type(getattr(getattr(message,'author',None),'id',None)) is not int):
            return
        if channel_id not in self.channels:
            if len(self.channels)>=1024:
                self.channels.pop(next(iter(self.channels)))
            self.channels[channel_id]=ChannelParticipation()
        state=self.channels[channel_id]
        author=getattr(message,'author',None)
        if is_conversation_reply(message,self.bot_id()):
            if state.anchor is None or ident>state.anchor.id:
                state.anchor=message
        elif not getattr(author,'bot',False) and not getattr(message,'webhook_id',None):
            if ident not in state.humans:
                newest=sorted([*state.humans,ident])[-64:]
                state.humans.clear()
                state.humans.extend(newest)

    def seed(self,entries, *, channel_id=None):
        entries=[entry for entry in entries if type(getattr(entry,'id',None)) is int
                 and (channel_id is None or getattr(getattr(entry,'channel',None),'id',None)==channel_id)]
        for entry in sorted(entries,key=lambda m:m.id):
            self.observe(entry)

    def snapshot(self,channel_id,source_id=None):
        state=self.channels.get(channel_id)
        if state is None or state.anchor is None:
            return Participation()
        anchor=state.anchor.id
        if source_id is not None and anchor>=source_id:
            return Participation()
        count=sum(ident>anchor and (source_id is None or ident<=source_id) for ident in state.humans)
        return Participation(count<=8,count,anchor)

    def anchor(self,channel_id):
        state=self.channels.get(channel_id)
        return state.anchor if state else None
