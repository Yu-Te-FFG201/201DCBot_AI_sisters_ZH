"""Conservative, source-backed promotion from expiring dialogue to personal facts."""
from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import json
import re
from time import time

from bot.services.memory_attribution import validate_candidate
from bot.services.personal_memory import MEMORY_LENGTH, REASON_LENGTH, clean_text
from bot.services.shared_experiences import _sensitive
from bot.services.source_visibility import can_use_sources


CONSOLIDATION_SCHEMA = {
    'type':['object','null'], 'properties':{
        'candidate_id':{'type':'string'}, 'fact':{'type':'string','maxLength':160},
        'priority':{'type':'integer','enum':[2,3]}, 'reason':{'type':'string','maxLength':80},
        'confidence':{'type':'string','enum':['high']},
        'evidence':{'type':'array','maxItems':3,'items':{'type':'object','properties':{
            'message_id':{'type':'integer'},'quote':{'type':'string','maxLength':160},
        },'required':['message_id','quote']}},
    },'required':['candidate_id','fact','priority','reason','confidence','evidence'],
}
CONSOLIDATION_INSTRUCTION = (
    '\nlong_memory_consolidation 平常填 null；只從「可整理的真人歷史自述」候選中選最多一筆。'
    '候選已由本機確認為跨輪重複自述或明確重要經歷，但你仍需判斷是否真的值得長期留存。'
    'fact 記穩定、仍有效的本人偏好／目標／重要經歷，不記一時需求、推測、玩笑、別人或 AI 說的事。'
    '只能選提供的 candidate_id；evidence 逐字填候選 message_id 與 quote，不可引用本輪未提供的紀錄。'
    'repeated 候選至少引用兩輪；important 可引用一輪，priority 3 只用於明確重要目標／里程碑，否則 2。'
    '不要捏造頻率、日期、關係或結論；與目前長期記憶同義就不重存，不覆寫手動固定記憶。'
    '含糊的名稱或喜好保留原詞，不擅自補成特定樂團、食物、品牌、原因或人物背景。'
    '若舊說法已被較新的自述更正，不能提升過時內容。沒有可靠候選就 null，不為湊記憶而保存。'
)

_IMPORTANT = re.compile(r'對我(?:來說)?很重要|我的(?:長期)?目標|'
                        r'我.{0,8}(?:第一次|完成|畢業|考上|轉職|目標|長期計畫)|'
                        r'去年(?:完成|開始)|今年(?:完成|開始)|一直以來|長期(?:習慣|目標|計畫)')
_TEMPORARY = re.compile(r'今天|今晚|等一下|待會|這次|這一餐|現在想|暫時|幫我|你(?:可以|要|能)|401|2501|Gemini|API',re.I)
_BOT_REPLY_BOUNDARY = re.compile(r'\n(?:I-401|U-2501) 當時回覆：')
_STABLE = re.compile(r'喜歡|最愛|不愛|討厭|習慣|平常|通常|一向|總是|長期|目標|在學|在練|興趣|職業|工作是|我是|有養|養了')
_NEGATIVE = re.compile(r'不喜歡|不愛|討厭|不喝|不吃|避免')
_WORD = re.compile(r'[a-z0-9]+|[\u3400-\u9fff]+')
_BOILER = re.compile(r'我|平常|通常|最愛|喜歡|習慣|一直以來|長期|最近|每天|一般|通常|都是|都會|常常')
_CLAUSE = re.compile(r'[^。！？!?；;\n，,]+[。！？!?；;，,]?')


def _terms(text):
    result=set()
    for word in _WORD.findall(_BOILER.sub('',text.casefold())):
        if word.isascii():result.add(word)
        elif len(word)==1:result.add(word)
        else:result.update(word[n:n+2] for n in range(len(word)-1))
    return result


def _similar(a,b):
    if bool(_NEGATIVE.search(a))!=bool(_NEGATIVE.search(b)):return False
    aa,bb=_terms(a),_terms(b)
    return bool(aa and bb and (aa==bb or (len(aa&bb)>=2 and len(aa&bb)/min(len(aa),len(bb))>=.65)))


def _term_hashes(text):
    return {sha256(term.encode()).hexdigest() for term in _terms(text)}


def _blocked(text,observed_at,blocks):
    terms=_term_hashes(text);negative=int(bool(_NEGATIVE.search(text)))
    for tokens,blocked_negative,blocked_at in blocks:
        if observed_at>blocked_at or negative!=blocked_negative or not terms or not tokens:continue
        overlap=len(terms&tokens)
        if terms==tokens or (overlap>=min(2,len(terms),len(tokens)) and overlap/min(len(terms),len(tokens))>=.65):
            return True
    return False


@dataclass(frozen=True)
class ConsolidationSupport:
    document_id:int
    content_hash:str
    round_key:str
    channel_id:int
    message_id:int
    quote:str
    observed_at:float
    source_channels:tuple[int,...]
    source_text:str=field(repr=False)


@dataclass(frozen=True)
class ConsolidationCandidate:
    candidate_id:str
    guild_id:int
    user_id:int
    eligibility:str
    supports:tuple[ConsolidationSupport,...]

    def as_context(self):
        return dict(candidate_id=self.candidate_id,eligibility=self.eligibility,
                    supports=[dict(message_id=s.message_id,source_channel_id=s.channel_id,
                                   observed_at=s.observed_at,quote=s.quote) for s in self.supports])


class MemoryConsolidation:
    def __init__(self,connection,personal_memory,*,clock=time):
        self.connection,self.personal_memory,self.clock=connection,personal_memory,clock
        connection.executescript('''
            CREATE TABLE IF NOT EXISTS chat_memory_consolidations (
                guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,fact TEXT NOT NULL,
                candidate_id TEXT NOT NULL,eligibility TEXT NOT NULL,created_at REAL NOT NULL,
                expires_at REAL NOT NULL,PRIMARY KEY(guild_id,user_id,fact),
                UNIQUE(guild_id,user_id,candidate_id)
            );
            CREATE TABLE IF NOT EXISTS chat_memory_consolidation_sources (
                guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,fact TEXT NOT NULL,
                round_key TEXT NOT NULL,message_id INTEGER NOT NULL,channel_id INTEGER NOT NULL,
                quote TEXT NOT NULL,observed_at REAL NOT NULL,source_channels TEXT NOT NULL,
                PRIMARY KEY(guild_id,user_id,fact,round_key,message_id)
            );
            CREATE TABLE IF NOT EXISTS chat_memory_consolidation_blocks (
                guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,fact_hash TEXT NOT NULL,
                term_hashes TEXT NOT NULL,negative INTEGER NOT NULL,
                blocked_at REAL NOT NULL,expires_at REAL NOT NULL,
                PRIMARY KEY(guild_id,user_id,fact_hash)
            );
        ''')

    @staticmethod
    def _visible(channels,*,guild=None,member=None,destination=None,allowed_source_ids=None):
        if allowed_source_ids is not None:return bool(channels) and set(channels)<=set(allowed_source_ids)
        return guild is not None and member is not None and can_use_sources(guild,channels,destination=destination,member=member)

    def candidates(self,guild_id,user_id,documents,*,guild=None,member=None,destination=None,
                   allowed_source_ids=None,limit=3):
        if (guild is not None and getattr(guild,'id',None)!=guild_id
                or member is not None and getattr(member,'id',None)!=user_id):return []
        supports=[];seen=set();seen_originals=set();now=self.clock()
        blocks=self._blocks(guild_id,user_id)
        for document in documents:
            if (document.guild_id!=guild_id or document.user_id!=user_id or document.expires_at<=now
                    or document.kind!='conversation' or not self._visible(document.source_channel_ids,
                       guild=guild,member=member,destination=destination,allowed_source_ids=allowed_source_ids)):
                continue
            round_key=document.source_key.split(':')[0]
            originals=[(s.channel_id,s.message_id,s.evidence) for s in document.sources
                       if s.role=='user' and s.author_id==user_id and s.message_id>0]
            if not originals:
                # Old chunks are usable only when the explicit user segment is
                # complete. A trailing partial quote cannot become a new fact.
                text=document.text
                if (document.source_key.endswith(':0') and text.startswith('使用者當時說：')
                        and _BOT_REPLY_BOUNDARY.search(text)):
                    raw=_BOT_REPLY_BOUNDARY.split(text.split('使用者當時說：',1)[1],maxsplit=1)[0]
                    anchor=next((s for s in document.sources if s.message_id>0),None)
                    if anchor:originals=[(anchor.channel_id,anchor.message_id,raw)]
            for channel,message,raw in originals:
                if not isinstance(raw,str) or _sensitive(raw):continue
                original_key=(round_key,channel,message,raw)
                if original_key in seen_originals:continue
                seen_originals.add(original_key)
                for match in _CLAUSE.finditer(raw):
                    quote=match.group().strip(' ，,。；;\t')
                    if not 3<=len(quote)<=160:continue
                    probe=dict(action='save',fact=quote,evidence=quote,subject='self',speech_act='statement',confidence='high')
                    if not validate_candidate(probe,raw):continue
                    if _blocked(quote,document.observed_at,blocks) or self.personal_memory.confidence.blocked(guild_id,user_id,quote):continue
                    key=(round_key,quote)
                    if key in seen:continue
                    seen.add(key)
                    supports.append(ConsolidationSupport(document.id,document.content_hash,round_key,channel,message,
                        quote,document.observed_at,tuple(document.source_channel_ids),raw))
        groups=[]
        for support in sorted(supports,key=lambda s:s.observed_at,reverse=True):
            group=next((g for g in groups if _similar(g[0].quote,support.quote)),None)
            if group is None:groups.append([support])
            elif support.round_key not in {s.round_key for s in group}:group.append(support)
        results=[]
        existing=[entry.fact for entry in self.personal_memory.entries(guild_id,user_id)]
        for group in groups:
            group=sorted(group,key=lambda s:s.observed_at,reverse=True)[:3]
            important=bool(_IMPORTANT.search(group[0].quote)) and not _TEMPORARY.search(group[0].quote)
            span=max(s.observed_at for s in group)-min(s.observed_at for s in group)
            days={int((s.observed_at+8*3600)//86400) for s in group}
            repeated=len(group)>=2 and (span>=3600 or len(days)>=2) and bool(_STABLE.search(group[0].quote))
            if not important and not repeated:continue
            if any(_similar(group[0].quote,fact) for fact in existing):continue
            # Do not promote the old side of an explicit positive/negative change.
            terms=_terms(group[0].quote)
            if any(s.observed_at>group[0].observed_at and bool(_NEGATIVE.search(s.quote))!=bool(_NEGATIVE.search(group[0].quote))
                   and len(terms&_terms(s.quote))>=min(2,len(terms)) for s in supports):continue
            eligible='repeated' if repeated else 'important'
            digest=sha256(json.dumps([(s.round_key,s.message_id,s.quote,s.content_hash) for s in group],ensure_ascii=False).encode()).hexdigest()[:24]
            results.append(ConsolidationCandidate(digest,guild_id,user_id,eligible,tuple(group)))
        return sorted(results,key=lambda c:(c.eligibility=='important',max(s.observed_at for s in c.supports)),reverse=True)[:max(0,min(3,limit))]

    def apply(self,guild_id,user_id,update,*,candidates,revision,index_epoch,current_index_epoch,
              active_documents=None,validate_document=None,guild=None,member=None,destination=None,
              allowed_source_ids=None):
        if (guild is not None and getattr(guild,'id',None)!=guild_id
                or member is not None and getattr(member,'id',None)!=user_id):return False
        self.purge()
        if (not isinstance(update,dict) or current_index_epoch!=index_epoch
                or self.personal_memory.revision(guild_id,user_id)!=revision):return False
        fact=clean_text(update.get('fact'),MEMORY_LENGTH);reason=clean_text(update.get('reason'),REASON_LENGTH)
        priority=update.get('priority');evidence=update.get('evidence')
        candidate=next((c for c in candidates if c.candidate_id==update.get('candidate_id') and c.guild_id==guild_id and c.user_id==user_id),None)
        if (candidate is None or not fact or not reason or _sensitive(fact+reason)
                or self.personal_memory.confidence.blocked(guild_id,user_id,fact)
                or type(priority) is not int or priority not in {2,3} or update.get('confidence')!='high'
                or not isinstance(evidence,list) or not 1<=len(evidence)<=3):return False
        if priority==3 and candidate.eligibility!='important' and not any(_IMPORTANT.search(s.quote) for s in candidate.supports):return False
        if not (active_documents is not None or validate_document is not None):return False
        selected=[]
        for item in evidence:
            if not isinstance(item,dict) or type(item.get('message_id')) is not int or not isinstance(item.get('quote'),str):return False
            support=next((s for s in candidate.supports if s.message_id==item['message_id'] and s.quote==item['quote']),None)
            if support is None:return False
            if (_blocked(support.quote,support.observed_at,self._blocks(guild_id,user_id))
                    or self.personal_memory.confidence.blocked(guild_id,user_id,support.quote)):return False
            document=active_documents.get(support.document_id) if active_documents is not None else validate_document(support.document_id)
            if (document is None or document.guild_id!=guild_id or document.user_id!=user_id
                    or document.content_hash!=support.content_hash or document.expires_at<=self.clock()
                    or not self._visible(support.source_channels,guild=guild,member=member,destination=destination,
                                         allowed_source_ids=allowed_source_ids)):
                return False
            probe=dict(action='save',fact=fact,evidence=support.quote,subject='self',speech_act='statement',confidence='high')
            if not validate_candidate(probe,support.source_text):return False
            selected.append(support)
        rounds={s.round_key for s in selected}
        if candidate.eligibility=='repeated' and len(rounds)<2:return False
        if candidate.eligibility=='important' and not any(_IMPORTANT.search(s.quote) and not _TEMPORARY.search(s.quote) for s in selected):return False
        if not _terms(fact) or len(_terms(fact)&set().union(*(_terms(s.quote) for s in selected)))<min(2,len(_terms(fact))):return False
        if set(re.findall(r'\d+',fact))-set(re.findall(r'\d+',' '.join(s.quote for s in selected))):return False
        entries=self.personal_memory.entries(guild_id,user_id)
        if any(entry.fact==fact or _similar(entry.fact,fact) for entry in entries):return False
        if self.connection.execute('SELECT 1 FROM chat_memory_consolidations WHERE guild_id=? AND user_id=? AND candidate_id=?',
                                   (guild_id,user_id,candidate.candidate_id)).fetchone():return False
        with self.connection:
            if self.personal_memory.revision(guild_id,user_id)!=revision:return False
            self.personal_memory._write(guild_id,user_id,fact,priority,reason,False)
            score = 85 if len(rounds) >= 2 else 75
            self.personal_memory.confidence.assess(guild_id,user_id,fact,score,"本人自述與跨輪原文整理")
            self.personal_memory._prune(guild_id,user_id)
            entry=next((e for e in self.personal_memory.entries(guild_id,user_id) if e.fact==fact),None)
            if entry is None:return False
            self.personal_memory._bump(guild_id,user_id)
            self.connection.execute('INSERT INTO chat_memory_consolidations VALUES (?,?,?,?,?,?,?)',
                (guild_id,user_id,fact,candidate.candidate_id,candidate.eligibility,self.clock(),entry.expires_at))
            for support in selected:
                self.connection.execute('INSERT OR IGNORE INTO chat_memory_consolidation_sources VALUES (?,?,?,?,?,?,?,?,?)',
                    (guild_id,user_id,fact,support.round_key,support.message_id,support.channel_id,support.quote,
                     support.observed_at,json.dumps(support.source_channels)))
        return True

    def sources(self,guild_id,user_id,fact):
        names=('round_key','message_id','channel_id','quote','observed_at','source_channels')
        result=[]
        for row in self.connection.execute('SELECT round_key,message_id,channel_id,quote,observed_at,source_channels '
            'FROM chat_memory_consolidation_sources WHERE guild_id=? AND user_id=? AND fact=? ORDER BY observed_at',
            (guild_id,user_id,fact)):
            item=dict(zip(names,row));item['source_channels']=json.loads(item['source_channels']);result.append(item)
        return result

    def source_channels(self,guild_id,user_id,fact):
        return sorted({channel for source in self.sources(guild_id,user_id,fact) for channel in source['source_channels']})

    def valid_candidates(self,candidates,*,active_documents=None,validate_document=None,
                         guild=None,member=None,destination=None,allowed_source_ids=None):
        """Revalidate every supplied candidate before sending/writing model results."""
        if active_documents is None and validate_document is None:return not candidates
        for candidate in candidates:
            if (guild is not None and getattr(guild,'id',None)!=candidate.guild_id
                    or member is not None and getattr(member,'id',None)!=candidate.user_id):return False
            for support in candidate.supports:
                doc=(active_documents.get(support.document_id) if active_documents is not None
                     else validate_document(support.document_id))
                if (doc is None or doc.guild_id!=candidate.guild_id or doc.user_id!=candidate.user_id
                        or doc.content_hash!=support.content_hash or doc.expires_at<=self.clock()
                        or not self._visible(support.source_channels,guild=guild,member=member,
                                            destination=destination,allowed_source_ids=allowed_source_ids)):
                    return False
        return True

    def reconcile(self):
        self.purge()

    def visible_entries(self,guild_id,user_id,*,guild=None,member=None,destination=None,allowed_source_ids=None):
        if (guild is not None and getattr(guild,'id',None)!=guild_id
                or member is not None and getattr(member,'id',None)!=user_id):return []
        result=[]
        for entry in self.personal_memory.entries(guild_id,user_id):
            if self.personal_memory.confidence.details(guild_id,user_id,entry.fact)["status"] in {"rejected", "doubtful"}:
                continue
            marker=self.connection.execute('SELECT 1 FROM chat_memory_consolidations WHERE guild_id=? AND user_id=? AND fact=?',
                                           (guild_id,user_id,entry.fact)).fetchone()
            if not marker or entry.pinned:
                result.append(entry);continue
            sources=self.sources(guild_id,user_id,entry.fact)
            if sources and all(self._visible(s['source_channels'],guild=guild,member=member,destination=destination,
                                             allowed_source_ids=allowed_source_ids) for s in sources):result.append(entry)
        return result

    def clear(self,guild_id,user_id):
        with self.connection:
            self.connection.execute('DELETE FROM chat_memory_consolidation_sources WHERE guild_id=? AND user_id=?',(guild_id,user_id))
            self.connection.execute('DELETE FROM chat_memory_consolidations WHERE guild_id=? AND user_id=?',(guild_id,user_id))
            self.connection.execute('DELETE FROM chat_memory_consolidation_blocks WHERE guild_id=? AND user_id=?',(guild_id,user_id))

    def _blocks(self,guild_id,user_id):
        result=[]
        for tokens,negative,blocked_at in self.connection.execute('SELECT term_hashes,negative,blocked_at '
            'FROM chat_memory_consolidation_blocks WHERE guild_id=? AND user_id=? AND expires_at>?',
            (guild_id,user_id,self.clock())):
            try:result.append((set(json.loads(tokens)),negative,blocked_at))
            except (ValueError,TypeError):continue
        return result

    def forget(self,guild_id,user_id,fact):
        """Remember a deletion boundary without retaining the forgotten fact text."""
        fact=clean_text(fact,MEMORY_LENGTH)
        if not fact or type(guild_id) is not int or type(user_id) is not int or min(guild_id,user_id)<=0:
            return False
        terms=_term_hashes(fact)
        if not terms:return False
        negative=int(bool(_NEGATIVE.search(fact)))
        digest=sha256(json.dumps([negative,sorted(terms)]).encode()).hexdigest()
        now=self.clock()
        with self.connection:
            self.connection.execute('INSERT INTO chat_memory_consolidation_blocks VALUES (?,?,?,?,?,?,?) '
                'ON CONFLICT(guild_id,user_id,fact_hash) DO UPDATE SET blocked_at=excluded.blocked_at,expires_at=excluded.expires_at',
                (guild_id,user_id,digest,json.dumps(sorted(terms)),negative,now,now+180*86400))
        return True

    def purge(self):
        with self.connection:
            self.connection.execute('DELETE FROM chat_memory_consolidation_blocks WHERE expires_at<=?',(self.clock(),))
            for guild,user,fact in self.connection.execute('SELECT guild_id,user_id,fact FROM chat_memory_consolidations').fetchall():
                entry=next((e for e in self.personal_memory.entries(guild,user) if e.fact==fact),None)
                if entry is None or entry.pinned:
                    self.connection.execute('DELETE FROM chat_memory_consolidation_sources WHERE guild_id=? AND user_id=? AND fact=?',(guild,user,fact))
                    self.connection.execute('DELETE FROM chat_memory_consolidations WHERE guild_id=? AND user_id=? AND fact=?',(guild,user,fact))
                else:
                    self.connection.execute('UPDATE chat_memory_consolidations SET expires_at=? WHERE guild_id=? AND user_id=? AND fact=?',
                                            (entry.expires_at,guild,user,fact))
