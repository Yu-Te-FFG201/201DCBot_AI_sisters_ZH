"""Source-backed, scoped recollections, proposed in the existing model response."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import sqlite3
from time import time
import unicodedata

from bot.services.chat_config import AUTO_MEMORY_SENSITIVE
from bot.services.source_visibility import can_use_sources
from bot.services.interaction_memory import INTERACTION_SCHEMA, INTERACTION_INSTRUCTION, parse_interaction, describe_interaction


EXPERIENCE_DAYS = 30
EXPERIENCE_LIMIT = 50
EXPERIENCE_SCHEMA = {
    "type": ["object", "null"], "properties": {
        "experience_id": {"type": ["integer", "null"]},
        "topic": {"type": "string", "maxLength": 80},
        "summary": {"type": "string", "maxLength": 300},
        "status": {"type": "string", "enum": ["ongoing", "resolved", "cancelled"]},
        "participants": {"type": "array", "maxItems": 6, "items": {"type": "integer"}},
        "source_message_ids": {"type": "array", "maxItems": 4, "items": {"type": "integer"}},
        "evidence": {"type": "string", "maxLength": 160},
        "interaction": INTERACTION_SCHEMA,
    }, "required": ["experience_id", "topic", "summary", "status", "participants", "source_message_ids", "evidence"],
}
EXPERIENCE_INSTRUCTION = (
    "\nexperience_update 平常填 null。有值得接續的共同經歷或實質進展時，才提一筆短記錄："
    "topic 是可辨識的同一話題；summary 記實際發生什麼、互動與目前結果，不複製閒聊、不臆測感情或事實。"
    "可記共同排錯、一起完成的事、值得留念的互動；一般招呼、一次吐槽、無新進展的重複追問不必保存。"
    "已有同件經歷時填提供的 experience_id，保留最新結果，不另造重複故事。"
    "evidence 必須逐字摘錄最後一則真人的原話；問句可提供進展線索，但不能把詢問當成已發生的事。"
    "source_message_ids 只選這次提供且確實支持摘要的訊息 ID，最多四個，當前訊息由程式補上；"
    "participants 只填這些來源可確認的真人 ID，不把別人或 Bot 的話當本人的偏好。"
    "歷史可用來串起經過，但每個新增細節都要有提供的原文支持，不得補寫沒讀到的過程。"
    "status 是 ongoing、resolved 或 cancelled；不記密碼、聯絡資訊及敏感個資。"
) + INTERACTION_INSTRUCTION
_TERMS = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]+")
_COMMON_TERMS = {'什麼','怎麼','現在','之前','後來','記得','你們','我們','這個','那個','事情',
                 '上次','昨天','今天','明天','可以','還是','不是','一下','一起','已經'}
_CREDENTIAL = re.compile(
    r'AIza[\w-]{20,}|(?:sk-|ghp_|github_pat_|xox[baprs]-)[\w-]{16,}|'
    r'[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{20,}|'
    r'[A-Za-z0-9.!#$%&\x27*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|'
    r'(?<!\d)(?:\+?886[- ]?9|09)\d(?:[- ]?\d){7}(?!\d)'
)
_TECHNICAL_KEY_STATUS = re.compile(
    r'(?:API[ -]?)?(?:金鑰|API[ -]?key)(?:池|輪換|備援|冷卻|失效|無效|權限不足|已(?:暫時)?冷卻)',
    re.IGNORECASE,
)


def _sensitive(text):
    # A status such as "金鑰冷卻" is useful provenance, not a credential.
    return bool(_CREDENTIAL.search(text) or AUTO_MEMORY_SENSITIVE.search(_TECHNICAL_KEY_STATUS.sub('',text)))


def _clean(value, maximum):
    if not isinstance(value, str):
        return ""
    value = " ".join(value.split())
    return value if 0 < len(value) <= maximum else ""


def _key(text):
    return unicodedata.normalize("NFKC", text).casefold().strip()


def _terms(text):
    result = set()
    for word in _TERMS.findall(_key(text)):
        if word.isascii():
            result.add(word)
        elif len(word) == 1:
            result.add(word)
        else:
            result.update(word[n:n+2] for n in range(len(word)-1))
    return result-_COMMON_TERMS


@dataclass(frozen=True)
class Experience:
    id: int
    guild_id: int
    user_id: int
    topic: str
    summary: str
    status: str
    participants: tuple[int, ...]
    source_message_id: int
    source_channel_id: int
    created_at: float
    updated_at: float
    expires_at: float
    source_channel_ids: tuple[int, ...]
    source_message_ids: tuple[int, ...]
    interaction: dict | None = None

    def search_text(self):
        return self.topic+'。'+self.summary + ('。互動暫定解讀：'+describe_interaction(self.interaction, bot_name=None)+'。原話：'+'；'.join(step['quote'] for step in self.interaction['steps']) if self.interaction else '')

    def as_context(self):
        references=list(self.source_message_ids)
        if len(references)>4:
            references=[references[0],*references[-3:]]
        return {
            "experience_id": self.id, "topic": self.topic, "summary": self.summary,
            "status": self.status, "participants": [self.user_id,*[p for p in self.participants if p!=self.user_id][:5]],
            "updated_at": self.updated_at, "source_channel_id": self.source_channel_id,
            "source_message_ids": references,
            **({"interaction": self.interaction} if self.interaction else {}),
        }


class SharedExperiences:
    def __init__(self, connection: sqlite3.Connection, *, clock=time):
        self.connection, self.clock = connection, clock
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS shared_experiences (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                topic TEXT NOT NULL, topic_key TEXT NOT NULL, summary TEXT NOT NULL,
                status TEXT NOT NULL, participants TEXT NOT NULL,
                source_message_id INTEGER NOT NULL, source_channel_id INTEGER NOT NULL,
                created_at REAL NOT NULL, updated_at REAL NOT NULL, expires_at REAL NOT NULL,
                UNIQUE(guild_id,user_id,topic_key)
            );
            CREATE INDEX IF NOT EXISTS shared_experiences_member
                ON shared_experiences(guild_id,user_id,updated_at);
            CREATE TABLE IF NOT EXISTS shared_experience_sources (
                experience_id INTEGER NOT NULL, source_message_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL, author_id INTEGER NOT NULL,
                is_bot INTEGER NOT NULL, kind TEXT NOT NULL, evidence TEXT NOT NULL,
                recorded_at REAL NOT NULL, display_message_id INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(experience_id,source_message_id)
            );
            CREATE TABLE IF NOT EXISTS shared_experience_interactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                experience_id INTEGER NOT NULL, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                source_message_id INTEGER NOT NULL, target TEXT NOT NULL, intent TEXT NOT NULL,
                outcome TEXT NOT NULL, response_hint TEXT NOT NULL, steps TEXT NOT NULL,
                recorded_at REAL NOT NULL, UNIQUE(experience_id,source_message_id)
            );
            CREATE INDEX IF NOT EXISTS shared_interactions_experience
                ON shared_experience_interactions(experience_id,source_message_id);
            CREATE TABLE IF NOT EXISTS shared_experience_versions (
                guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                revision INTEGER NOT NULL, source_message_id INTEGER NOT NULL,
                PRIMARY KEY(guild_id,user_id)
            );
        """)
        columns={r[1] for r in connection.execute('PRAGMA table_info(shared_experience_sources)')}
        if 'display_message_id' not in columns:
            with connection:
                connection.execute('ALTER TABLE shared_experience_sources ADD COLUMN display_message_id INTEGER NOT NULL DEFAULT 0')

    def revision(self, guild_id, user_id):
        row = self.connection.execute(
            "SELECT revision FROM shared_experience_versions WHERE guild_id=? AND user_id=?",
            (guild_id,user_id),
        ).fetchone()
        return row[0] if row else 0

    def _sources(self, experience_id):
        return self.connection.execute(
            "SELECT source_message_id,channel_id,author_id,is_bot,kind,evidence,recorded_at,display_message_id "
            "FROM shared_experience_sources WHERE experience_id=? ORDER BY source_message_id",
            (experience_id,),
        ).fetchall()

    def entries(self, guild_id, user_id):
        rows = self.connection.execute(
            "SELECT id,guild_id,user_id,topic,summary,status,participants,source_message_id,"
            "source_channel_id,created_at,updated_at,expires_at FROM shared_experiences "
            "WHERE guild_id=? AND user_id=? AND expires_at>? ORDER BY updated_at DESC,id DESC",
            (guild_id,user_id,self.clock()),
        ).fetchall()
        # Row layout intentionally mirrors Experience except the two derived source lists.
        result=[]
        for row in rows:
            sources=self._sources(row[0])
            result.append(Experience(*row[:6],tuple(json.loads(row[6])),*row[7:],
                                     tuple(sorted({s[1] for s in sources})),tuple(s[0] for s in sources),
                                     self._latest_interaction(row[0])))
        return result

    def sources(self, experience_id, *, guild_id, user_id):
        owned = self.connection.execute(
            "SELECT 1 FROM shared_experiences WHERE id=? AND guild_id=? AND user_id=? AND expires_at>?",
            (experience_id,guild_id,user_id,self.clock()),
        ).fetchone()
        if not owned:
            return []
        names = ("source_message_id","channel_id","author_id","is_bot","kind","evidence","recorded_at","display_message_id")
        return [dict(zip(names,row)) for row in self._sources(experience_id)]

    def _latest_interaction(self, experience_id):
        row = self.connection.execute(
            'SELECT target,intent,outcome,response_hint,steps FROM shared_experience_interactions '
            'WHERE experience_id=? ORDER BY source_message_id DESC LIMIT 1', (experience_id,)).fetchone()
        if row is None:
            return None
        return dict(zip(('target','intent','outcome','response_hint','steps'),(*row[:4],json.loads(row[4]))))

    def interaction_history(self, experience_id, *, guild_id, user_id):
        # Inspection has the same ownership/expiry boundary as original sources.
        if not self.connection.execute(
            'SELECT 1 FROM shared_experiences WHERE id=? AND guild_id=? AND user_id=? AND expires_at>?',
            (experience_id,guild_id,user_id,self.clock())).fetchone():
            return []
        rows = self.connection.execute(
            'SELECT source_message_id,target,intent,outcome,response_hint,steps,recorded_at '
            'FROM shared_experience_interactions WHERE experience_id=? AND guild_id=? AND user_id=? '
            'ORDER BY source_message_id DESC LIMIT 8',(experience_id,guild_id,user_id)).fetchall()
        return [dict(source_message_id=r[0],target=r[1],intent=r[2],outcome=r[3],response_hint=r[4],
                     steps=json.loads(r[5]),recorded_at=r[6]) for r in rows]

    def retrieve(self, guild_id, user_id, query, *, allowed_source_ids=None,
                 guild=None, member=None, destination=None, semantic_history=None, semantic_scores=None, limit=3):
        allowed = set(allowed_source_ids) if allowed_source_ids is not None else None
        candidates=[]
        for entry in self.entries(guild_id,user_id):
            if not entry.source_channel_ids:
                continue
            if allowed is not None:
                if not set(entry.source_channel_ids) <= allowed:
                    continue
            elif guild is not None and member is not None:
                if getattr(guild,'id',None)!=guild_id or getattr(member,'id',None)!=user_id:
                    continue
                if not can_use_sources(guild,entry.source_channel_ids,destination=destination,member=member):
                    continue
            else:
                continue  # A missing visibility decision must never expose memory.
            candidates.append(entry)
        if not query.strip() or not candidates:
            return []
        passages={entry.id:entry.search_text() for entry in candidates}
        scores=semantic_scores or {}
        if semantic_history is not None:
            try:
                scores=semantic_history.scores(query,list(passages.values()))
            except Exception:
                scores={}  # Local keyword fallback, never another network request.
        terms=_terms(query)
        ranked=[]
        for entry in candidates:
            passage=passages[entry.id]
            overlap=len(terms & _terms(passage))
            exact = len(_key(entry.topic))>=2 and _key(entry.topic) in _key(query)
            semantic=float(scores.get(passage,0.))
            # Cosine threshold is conservative for a small BGE zh candidate set.
            if not exact and not overlap and semantic < .65:
                continue
            rank=(int(exact), .7*semantic+.3*min(1.,overlap/3), entry.updated_at)
            ranked.append((rank,entry))
        return [entry for _,entry in sorted(ranked,key=lambda item:item[0],reverse=True)[:max(0,min(3,limit))]]

    def apply(self, guild_id, user_id, update, *, revision, source_id, source_channel_id,
              source_text, visible_candidates=(), allowed_evidence=None, bot_user_id=None):
        if not isinstance(update,dict) or type(source_id) is not int or source_id<=0:
            return False
        topic=_clean(update.get('topic'),80)
        summary=_clean(update.get('summary'),300)
        evidence=update.get('evidence')
        status=update.get('status')
        if (not topic or not summary or status not in {'ongoing','resolved','cancelled'}
                or not isinstance(evidence,str) or not evidence.strip() or len(evidence)>160
                or evidence not in source_text or _sensitive(topic+summary+evidence)):
            return False
        old_version=self.connection.execute(
            'SELECT revision,source_message_id FROM shared_experience_versions WHERE guild_id=? AND user_id=?',
            (guild_id,user_id),
        ).fetchone()
        if revision != (old_version[0] if old_version else 0) or (old_version and source_id<=old_version[1]):
            return False
        refs=update.get('source_message_ids',[])
        participants=update.get('participants',[])
        if (not isinstance(refs,list) or len(refs)>4 or any(type(i) is not int or i<=0 for i in refs)
                or not isinstance(participants,list) or len(participants)>6
                or any(type(i) is not int or i<=0 for i in participants)):
            return False
        wanted_id=update.get('experience_id')
        if wanted_id is not None and (type(wanted_id) is not int or wanted_id<=0):
            return False
        visible_ids={e.id if isinstance(e,Experience) else e for e in visible_candidates}
        existing={entry.id:entry for entry in self.entries(guild_id,user_id)}
        target=existing.get(wanted_id) if wanted_id is not None else next(
            (e for e in existing.values() if _key(e.topic)==_key(topic)),None)
        if wanted_id is not None and (target is None or wanted_id not in visible_ids):
            return False
        if target is not None and target.id not in visible_ids and set(target.source_channel_ids)!={source_channel_id}:
            return False
        # Every referenced record must come from the caller's already-filtered source map
        # or from an explicitly supplied visible experience. Never trust invented model IDs.
        verified={}
        for ident,record in (allowed_evidence or {}).items():
            if (type(ident) is int and ident>0 and isinstance(record,dict)
                    and type(record.get('channel_id')) is int and record['channel_id']>0
                    and type(record.get('author_id')) is int and record['author_id']>0
                    and isinstance(record.get('text'),str)):
                verified[ident]=record
        for candidate_id in visible_ids:
            if candidate_id not in existing:
                continue
            for record in self.sources(candidate_id,guild_id=guild_id,user_id=user_id):
                verified.setdefault(record['source_message_id'],dict(channel_id=record['channel_id'],
                    author_id=record['author_id'],text=record['evidence'],is_bot=bool(record['is_bot']),kind=record['kind'],
                    created_at=record['recorded_at'],display_message_id=record['display_message_id']))
        current=verified.get(source_id,{})
        verified[source_id]=dict(current,channel_id=source_channel_id,author_id=user_id,text=source_text if update.get('interaction') is not None else evidence,raw_text=source_text,is_bot=False,
                                 kind=current.get('kind','current'))
        if any(ident not in verified or not verified[ident]['text'].strip() for ident in refs):
            return False
        try:
            interaction = parse_interaction(update.get('interaction'), sources=verified,
                current_source_id=source_id, current_user_id=user_id, bot_user_id=bot_user_id)
        except ValueError:
            return False
        step_ids = [step['source_message_id'] for step in interaction['steps']] if interaction else []
        referenced=list(dict.fromkeys([source_id,*refs,*step_ids]))
        if len(referenced)>5 or (interaction and _sensitive(json.dumps(interaction,ensure_ascii=False))):
            return False
        for ident in referenced:
            if not _clean(verified[ident]['text'],1200) or _sensitive(verified[ident]['text']):
                return False
        # Historic evidence supports context, not an excuse to store another person's fact.
        people={user_id}|{verified[i]['author_id'] for i in referenced if not verified[i].get('is_bot',False)}
        if not set(participants)<=people:
            return False
        people={user_id,*participants}
        if target:
            if (_key(summary)==_key(target.summary) and status==target.status
                    and people<=set(target.participants)
                    and (interaction is None or interaction == target.interaction)):
                return False  # Repeating the same result is not a new episode update.
            people.update(target.participants)
        now=self.clock()
        with self.connection:
            # Expired same-topic rows must not prevent a new episode; erase their evidence too.
            expired=[r[0] for r in self.connection.execute(
                'SELECT id FROM shared_experiences WHERE guild_id=? AND user_id=? AND expires_at<=?',
                (guild_id,user_id,now))]
            self._delete_ids(expired)
            if target:
                self.connection.execute('''UPDATE shared_experiences SET summary=?,status=?,participants=?,
                    source_message_id=?,source_channel_id=?,updated_at=?,expires_at=? WHERE id=?''',
                    (summary,status,json.dumps(sorted(people)),source_id,source_channel_id,now,now+EXPERIENCE_DAYS*86400,target.id))
                experience_id=target.id
            else:
                experience_id=self.connection.execute('''INSERT INTO shared_experiences
                    (guild_id,user_id,topic,topic_key,summary,status,participants,source_message_id,source_channel_id,
                     created_at,updated_at,expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (guild_id,user_id,topic,_key(topic),summary,status,json.dumps(sorted(people)),source_id,
                     source_channel_id,now,now,now+EXPERIENCE_DAYS*86400)).lastrowid
            for ident in referenced:
                record=verified[ident]
                text=(_clean(record['text'],1200) if interaction else evidence) if ident==source_id else _clean(record.get('raw_text') or record['text'],1200)
                if not text:
                    continue
                observed=record.get('created_at',now)
                if not isinstance(observed,(float,int)) or observed>now+300:
                    observed=now
                display=0 if record.get('kind')=='command' else ident
                if type(record.get('display_message_id')) is int and record['display_message_id']>0:
                    display=record['display_message_id']
                self.connection.execute('''INSERT OR IGNORE INTO shared_experience_sources
                    VALUES (?,?,?,?,?,?,?,?,?)''',(experience_id,ident,record['channel_id'],record['author_id'],
                    int(bool(record.get('is_bot',False))),str(record.get('kind','message'))[:30],text,observed,display))
            if interaction:
                self.connection.execute(
                    'INSERT INTO shared_experience_interactions '
                    '(experience_id,guild_id,user_id,source_message_id,target,intent,outcome,response_hint,steps,recorded_at) '
                    'VALUES (?,?,?,?,?,?,?,?,?,?)',
                    (experience_id,guild_id,user_id,source_id,interaction['target'],interaction['intent'],
                     interaction['outcome'],interaction['response_hint'],json.dumps(interaction['steps'],ensure_ascii=False),now))
                self.connection.execute(
                    'DELETE FROM shared_experience_interactions WHERE experience_id=? AND id NOT IN '
                    '(SELECT id FROM shared_experience_interactions WHERE experience_id=? ORDER BY source_message_id DESC LIMIT 8)',
                    (experience_id,experience_id))
            self.connection.execute('''INSERT INTO shared_experience_versions VALUES (?,?,?,?)
                ON CONFLICT(guild_id,user_id) DO UPDATE SET revision=excluded.revision,source_message_id=excluded.source_message_id''',
                (guild_id,user_id,revision+1,source_id))
            obsolete=[r[0] for r in self.connection.execute(
                'SELECT id FROM shared_experiences WHERE guild_id=? AND user_id=? '
                'ORDER BY updated_at DESC,id DESC LIMIT -1 OFFSET ?', (guild_id,user_id,EXPERIENCE_LIMIT))]
            self._delete_ids(obsolete)
        return True

    def _delete_ids(self, ids):
        for ident in ids:
            self.connection.execute('DELETE FROM shared_experience_interactions WHERE experience_id=?',(ident,))
            self.connection.execute('DELETE FROM shared_experience_sources WHERE experience_id=?',(ident,))
            self.connection.execute('DELETE FROM shared_experiences WHERE id=?',(ident,))

    def purge(self):
        with self.connection:
            self._delete_ids([r[0] for r in self.connection.execute('SELECT id FROM shared_experiences WHERE expires_at<=?',
                                                                 (self.clock(),))])

    def clear(self, guild_id, user_id):
        with self.connection:
            self._delete_ids([r[0] for r in self.connection.execute('SELECT id FROM shared_experiences WHERE guild_id=? AND user_id=?',
                                                                 (guild_id,user_id))])
            old=self.connection.execute('SELECT revision,source_message_id FROM shared_experience_versions WHERE guild_id=? AND user_id=?',
                                        (guild_id,user_id)).fetchone()
            self.connection.execute('INSERT OR REPLACE INTO shared_experience_versions VALUES (?,?,?,?)',
                                    (guild_id,user_id,(old[0] if old else 0)+1,old[1] if old else 0))

    def register_source_message(self, guild_id, source_id, actual_reply_id):
        """A slash interaction snowflake is not a jumpable message; attach its actual reply."""
        if type(actual_reply_id) is not int or actual_reply_id<=0:
            return
        with self.connection:
            self.connection.execute('''UPDATE shared_experience_sources SET display_message_id=?
                WHERE source_message_id=? AND kind='command' AND experience_id IN
                (SELECT id FROM shared_experiences WHERE guild_id=?)''',
                (actual_reply_id,source_id,guild_id))
