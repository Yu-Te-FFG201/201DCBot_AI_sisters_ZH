"""Durable, source-scoped memory documents and versioned local embeddings.

All SQLite work stays on the owner's event-loop thread. ``rank_documents`` is
pure and can run on a worker after ``candidates`` has filtered permissions.
"""
from __future__ import annotations

from array import array
from dataclasses import dataclass, field
from hashlib import sha256
import json
from math import isfinite, sqrt
import re
import sqlite3
import sys
from time import time

from bot.services.source_visibility import can_use_sources
from bot.services.shared_experiences import _sensitive


CONVERSATION_DAYS = 7
MAX_DOCUMENTS_PER_USER = 2000
MAX_DOCUMENT_CHARS = 2400
MAX_EVIDENCE_SOURCES = 8
MAX_RECALL_CHARS = 1200
MAX_RECALL_RESULTS = 3
_KINDS = {'conversation', 'experience'}
_WORDS = re.compile(r'[a-z0-9_]+|[\u3400-\u9fff]+')
_COMMON = {'之前','上次','昨天','今天','明天','後來','剛剛','記得','我們','你們','事情',
           '什麼','怎麼','現在','這個','那個','可以','已經','一下','一起','是不是','還有',
           '喜歡','問題','排查','處理','正常','知道','結果','怎樣','記憶','經歷'}


def _positive(value):
    return type(value) is int and value > 0


def _terms(text):
    result = set()
    for word in _WORDS.findall(text.casefold()):
        if word.isascii(): result.add(word)
        else: result.update(word[i:i+2] for i in range(len(word)-1))
    return result-_COMMON


def _vector(value):
    try:
        values = tuple(float(v) for v in value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not 1 <= len(values) <= 4096 or not all(isfinite(v) for v in values):
        return None
    norm = sqrt(sum(v*v for v in values))
    if not isfinite(norm) or norm <= 1e-12:
        return None
    return tuple(v/norm for v in values)


def _pack(values):
    packed = array('f', values)
    if sys.byteorder != 'little': packed.byteswap()
    return packed.tobytes()


def _unpack(data, dimensions):
    if type(dimensions) is not int or not 1<=dimensions<=4096 or not isinstance(data, bytes) or len(data) != dimensions*4:
        return None
    packed = array('f')
    packed.frombytes(data)
    if sys.byteorder != 'little': packed.byteswap()
    if not all(isfinite(v) for v in packed):
        return None
    return tuple(packed)


@dataclass(frozen=True)
class MemorySource:
    channel_id: int
    message_id: int
    evidence: str
    author_id: int = 0
    role: str = 'user'


@dataclass(frozen=True)
class MemoryDocument:
    id: int
    guild_id: int
    user_id: int
    kind: str
    source_key: str
    text: str
    observed_at: float
    updated_at: float
    expires_at: float
    content_hash: str
    sources: tuple[MemorySource, ...]
    embedding_model: str | None = None
    vector: tuple[float, ...] | None = field(default=None, repr=False)

    @property
    def source_channel_ids(self):
        return tuple(sorted({source.channel_id for source in self.sources}))

    @property
    def source_message_ids(self):
        return tuple(source.message_id for source in self.sources)

    def search_text(self):
        return self.text

    def as_context(self):
        display_sources = sorted(self.sources, key=lambda source: not source.message_id)
        return dict(memory_document_id=self.id,kind=self.kind,text=self.text[:320],
                    observed_at=self.observed_at,expires_at=self.expires_at,
                    sources=[dict(channel_id=s.channel_id,message_id=s.message_id,
                                  author_id=s.author_id,role=s.role) for s in display_sources[:4]])


def rank_documents(documents, query, *, query_vector=None, model_id=None,
                   semantic_scores=None, limit=MAX_RECALL_RESULTS,
                   max_chars=MAX_RECALL_CHARS, now=None):
    """Rank already-authorized candidates; never access SQLite or an embedder."""
    if not isinstance(query,str) or not query.strip(): return []
    now = time() if now is None else now
    query_terms = _terms(query)
    vector = _vector(query_vector) if query_vector is not None else None
    ranked = []
    for document in documents:
        if document.expires_at <= now: continue
        overlap = len(query_terms & _terms(document.text))
        score = None
        if (vector is not None and model_id is not None and document.embedding_model == model_id
                and document.vector is not None and len(document.vector) == len(vector)):
            score = sum(a*b for a,b in zip(vector,document.vector))
        elif semantic_scores is not None:
            score = semantic_scores.get(document.text)
        has_semantic = isinstance(score,(int,float)) and isfinite(score)
        if not has_semantic:score=0.
        # In a durable corpus, one generic shared word is not enough evidence.
        if has_semantic:
            if score < .45 and overlap < 2:continue
            if score < .62 and not overlap:continue
        elif overlap < 2 and not (overlap==1 and len(query_terms)==1):
            continue
        relevance = .75*score+.25*min(1.,overlap/3)
        ranked.append((relevance,document.observed_at,document.id,document))
    selected,remaining = [], min(MAX_RECALL_CHARS,max(0,int(max_chars)))
    seen_rounds=set()
    for _,_,_,document in sorted(ranked,reverse=True):
        round_key=(document.kind,document.source_key.split(':')[0])
        if round_key in seen_rounds:continue
        # Prompt excerpts are bounded, while the database keeps original evidence.
        cost = len(document.text[:320])+100
        if cost > remaining: continue
        selected.append(document);remaining -= cost;seen_rounds.add(round_key)
        if len(selected) >= min(MAX_RECALL_RESULTS,max(0,int(limit))): break
    return selected if limit > 0 else []


class PersistentMemoryIndex:
    def __init__(self, connection: sqlite3.Connection, *, clock=time):
        self.connection,self.clock = connection,clock
        connection.executescript('''
            CREATE TABLE IF NOT EXISTS semantic_memory_documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,kind TEXT NOT NULL,
                source_key TEXT NOT NULL,text TEXT NOT NULL,observed_at REAL NOT NULL,
                updated_at REAL NOT NULL,expires_at REAL NOT NULL,content_hash TEXT NOT NULL,
                UNIQUE(guild_id,user_id,kind,source_key)
            );
            CREATE INDEX IF NOT EXISTS semantic_memory_scope
                ON semantic_memory_documents(guild_id,user_id,expires_at);
            CREATE TABLE IF NOT EXISTS semantic_memory_sources (
                document_id INTEGER NOT NULL,channel_id INTEGER NOT NULL,message_id INTEGER NOT NULL,
                evidence TEXT NOT NULL,author_id INTEGER NOT NULL,role TEXT NOT NULL,
                PRIMARY KEY(document_id,channel_id,message_id)
            );
            CREATE TABLE IF NOT EXISTS semantic_memory_vectors (
                document_id INTEGER PRIMARY KEY,content_hash TEXT NOT NULL,model_id TEXT NOT NULL,
                dimensions INTEGER NOT NULL,vector BLOB NOT NULL,updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS semantic_memory_scopes (
                guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,epoch INTEGER NOT NULL,
                conversation_cutoff REAL NOT NULL,experience_cutoff REAL NOT NULL,
                PRIMARY KEY(guild_id,user_id)
            );
        ''')

    def epoch(self,guild_id,user_id):
        row=self.connection.execute('SELECT epoch FROM semantic_memory_scopes WHERE guild_id=? AND user_id=?',
                                    (guild_id,user_id)).fetchone()
        return row[0] if row else 0

    def blocked_before(self,guild_id,user_id,kind):
        if kind not in _KINDS:raise ValueError('Unknown memory document kind')
        column='conversation_cutoff' if kind=='conversation' else 'experience_cutoff'
        row=self.connection.execute('SELECT '+column+' FROM semantic_memory_scopes WHERE guild_id=? AND user_id=?',
                                    (guild_id,user_id)).fetchone()
        return row[0] if row else 0.

    def _document(self,row):
        sources = tuple(MemorySource(*r) for r in self.connection.execute(
            'SELECT channel_id,message_id,evidence,author_id,role FROM semantic_memory_sources '
            'WHERE document_id=? ORDER BY channel_id,message_id',(row[0],)))
        embedding = self.connection.execute(
            'SELECT model_id,dimensions,vector FROM semantic_memory_vectors WHERE document_id=? AND content_hash=?',
            (row[0],row[9]),).fetchone()
        model,vector = None,None
        if embedding:
            model,dimensions,data = embedding
            vector = _unpack(data,dimensions)
            if vector is None: model=None
        return MemoryDocument(*row,sources,model,vector)

    def get(self,document_id,*,guild_id=None,user_id=None):
        row=self.connection.execute('SELECT * FROM semantic_memory_documents WHERE id=? AND expires_at>?',
                                    (document_id,self.clock())).fetchone()
        if row is None or (guild_id is not None and row[1]!=guild_id) or (user_id is not None and row[2]!=user_id):
            return None
        return self._document(row)

    def upsert(self,guild_id,user_id,kind,source_key,text,*,sources,observed_at=None,expires_at=None):
        now=self.clock()
        observed_at=now if observed_at is None else observed_at
        expires_at=observed_at+CONVERSATION_DAYS*86400 if expires_at is None and kind=='conversation' else expires_at
        if (not _positive(guild_id) or not _positive(user_id) or kind not in _KINDS
                or not isinstance(source_key,str) or not 0<len(source_key)<=128
                or not isinstance(text,str) or not 0<len(text.strip())<=MAX_DOCUMENT_CHARS
                or _sensitive(text) or not isinstance(observed_at,(int,float))
                or not isinstance(expires_at,(int,float)) or not isfinite(observed_at) or not isfinite(expires_at)
                or observed_at>now+300 or expires_at<=now or expires_at<=observed_at): return None
        if observed_at <= self.blocked_before(guild_id,user_id,kind):return None
        if kind=='conversation':expires_at=min(expires_at,observed_at+CONVERSATION_DAYS*86400)
        if not isinstance(sources,(list,tuple)) or not sources:return None
        cleaned={}
        for source in sources:
            if isinstance(source,MemorySource):source=source.__dict__
            if not isinstance(source,dict):return None
            channel_id=source.get('channel_id');message_id=source.get('message_id',source.get('source_message_id'))
            evidence=source.get('evidence',source.get('text'));author_id=source.get('author_id',0)
            role=source.get('role','user')
            valid_message = _positive(message_id) or (role=='context' and type(message_id) is int and message_id==0)
            if (not _positive(channel_id) or not valid_message or type(author_id) is not int or author_id<0
                    or not isinstance(evidence,str) or not 0<len(evidence.strip())<=2400 or _sensitive(evidence)
                    or role not in {'user','model','context'}):return None
            cleaned[(channel_id,message_id)]=MemorySource(channel_id,message_id,evidence.strip(),author_id,role)
        # Permission-only rows apply even when a document has reached its citation budget.
        if sum(source.message_id > 0 for source in cleaned.values()) > MAX_EVIDENCE_SOURCES:
            return None
        text=text.strip();sources=tuple(cleaned[key] for key in sorted(cleaned))
        digest=sha256(json.dumps([self.epoch(guild_id,user_id),text,[s.__dict__ for s in sources]],ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        scope=(guild_id,user_id,kind,source_key)
        old=self.connection.execute('SELECT * FROM semantic_memory_documents WHERE guild_id=? AND user_id=? AND kind=? AND source_key=?',scope).fetchone()
        if old and old[8]<=now:
            # Backfills/repeated calls must not resurrect already expired source material.
            return None
        if old and observed_at<old[6]:return self._document(old)
        if old and old[9]==digest:
            # A document is not a freshness signal. Same-content replay cannot extend TTL.
            if expires_at < old[8]:
                with self.connection:self.connection.execute('UPDATE semantic_memory_documents SET expires_at=? WHERE id=?',(expires_at,old[0]))
                return self.get(old[0],guild_id=guild_id,user_id=user_id)
            return self._document(old)
        with self.connection:
            if old:
                document_id=old[0]
                self.connection.execute('UPDATE semantic_memory_documents SET text=?,observed_at=?,updated_at=?,expires_at=?,content_hash=? WHERE id=?',
                                        (text,observed_at,now,expires_at,digest,document_id))
                self.connection.execute('DELETE FROM semantic_memory_sources WHERE document_id=?',(document_id,))
                self.connection.execute('DELETE FROM semantic_memory_vectors WHERE document_id=?',(document_id,))
            else:
                document_id=self.connection.execute('INSERT INTO semantic_memory_documents(guild_id,user_id,kind,source_key,text,observed_at,updated_at,expires_at,content_hash) VALUES (?,?,?,?,?,?,?,?,?)',
                    (*scope,text,observed_at,now,expires_at,digest)).lastrowid
            self.connection.executemany('INSERT INTO semantic_memory_sources VALUES (?,?,?,?,?,?)',
                [(document_id,s.channel_id,s.message_id,s.evidence,s.author_id,s.role) for s in sources])
            excess=[r[0] for r in self.connection.execute('SELECT id FROM semantic_memory_documents WHERE guild_id=? AND user_id=? ORDER BY observed_at DESC,id DESC LIMIT -1 OFFSET ?',
                                                        (guild_id,user_id,MAX_DOCUMENTS_PER_USER))]
            self._delete(excess)
        return self.get(document_id,guild_id=guild_id,user_id=user_id)

    def set_embedding(self,document_id,content_hash,model_id,vector):
        values=_vector(vector)
        if values is None or not isinstance(model_id,str) or not 0<len(model_id)<=128:return False
        row=self.connection.execute('SELECT content_hash,expires_at FROM semantic_memory_documents WHERE id=?',(document_id,)).fetchone()
        if row is None or row[0]!=content_hash or row[1]<=self.clock():return False
        with self.connection:
            self.connection.execute('INSERT INTO semantic_memory_vectors VALUES (?,?,?,?,?,?) ON CONFLICT(document_id) DO UPDATE SET content_hash=excluded.content_hash,model_id=excluded.model_id,dimensions=excluded.dimensions,vector=excluded.vector,updated_at=excluded.updated_at',
                                    (document_id,content_hash,model_id,len(values),_pack(values),self.clock()))
        return True

    def candidates(self,guild_id,user_id,*,guild=None,member=None,destination=None,allowed_source_ids=None,limit=MAX_DOCUMENTS_PER_USER):
        allowed=set(allowed_source_ids) if allowed_source_ids is not None else None
        if allowed is None and (guild is None or member is None or getattr(guild,'id',None)!=guild_id or getattr(member,'id',None)!=user_id):return []
        rows=self.connection.execute('SELECT * FROM semantic_memory_documents WHERE guild_id=? AND user_id=? AND expires_at>? ORDER BY observed_at DESC,id DESC',
                                     (guild_id,user_id,self.clock())).fetchall()
        result=[]
        for row in rows:
            document=self._document(row)
            channels=document.source_channel_ids
            if not channels:continue
            if allowed is not None:
                if not set(channels)<=allowed:continue
            elif not can_use_sources(guild,channels,destination=destination,member=member):continue
            result.append(document)
            if len(result)>=max(0,min(MAX_DOCUMENTS_PER_USER,limit)):break
        return result if limit>0 else []

    @staticmethod
    def pending_embeddings(documents,model_id):
        return [document for document in documents if document.embedding_model!=model_id or document.vector is None]

    def retrieve(self,guild_id,user_id,query,*,query_vector=None,model_id=None,semantic_scores=None,limit=3,max_chars=1200,**visibility):
        documents=self.candidates(guild_id,user_id,**visibility)
        return rank_documents(documents,query,query_vector=query_vector,model_id=model_id,
                              semantic_scores=semantic_scores,limit=limit,max_chars=max_chars,now=self.clock())

    def _delete(self,document_ids):
        for document_id in document_ids:
            self.connection.execute('DELETE FROM semantic_memory_vectors WHERE document_id=?',(document_id,))
            self.connection.execute('DELETE FROM semantic_memory_sources WHERE document_id=?',(document_id,))
            self.connection.execute('DELETE FROM semantic_memory_documents WHERE id=?',(document_id,))

    def remove(self,guild_id,user_id,kind,source_key):
        with self.connection:
            ids=[r[0] for r in self.connection.execute('SELECT id FROM semantic_memory_documents WHERE guild_id=? AND user_id=? AND kind=? AND source_key=?',(guild_id,user_id,kind,source_key))]
            self._delete(ids)
        return len(ids)

    def clear(self,guild_id,user_id,*,kinds=None,cutoff=None):
        kinds=_KINDS if kinds is None else set(kinds)
        if not kinds or not kinds <= _KINDS:raise ValueError('Unknown memory document kind')
        cutoff=self.clock() if cutoff is None else cutoff
        if not isinstance(cutoff,(int,float)) or not isfinite(cutoff) or cutoff>self.clock()+300:
            raise ValueError('Invalid memory clear cutoff')
        with self.connection:
            ids=[r[0] for r in self.connection.execute('SELECT id,kind FROM semantic_memory_documents WHERE guild_id=? AND user_id=?',(guild_id,user_id)) if r[1] in kinds]
            self._delete(ids)
            self.connection.execute('''INSERT INTO semantic_memory_scopes VALUES (?,?,1,?,?)
                ON CONFLICT(guild_id,user_id) DO UPDATE SET epoch=epoch+1,
                conversation_cutoff=MAX(conversation_cutoff,excluded.conversation_cutoff),
                experience_cutoff=MAX(experience_cutoff,excluded.experience_cutoff)''',
                (guild_id,user_id,cutoff if 'conversation' in kinds else 0.,cutoff if 'experience' in kinds else 0.))
        return len(ids)

    def remove_source_prefix(self,guild_id,user_id,kind,prefix):
        if kind not in _KINDS or not isinstance(prefix,str) or not prefix:raise ValueError('Invalid document prefix')
        with self.connection:
            ids=[r[0] for r in self.connection.execute('SELECT id,source_key FROM semantic_memory_documents WHERE guild_id=? AND user_id=? AND kind=?',
                                                     (guild_id,user_id,kind)) if r[1].startswith(prefix)]
            self._delete(ids)
        return len(ids)

    def reconcile(self,guild_id,user_id,kind,active_source_keys):
        active=set(active_source_keys)
        with self.connection:
            ids=[r[0] for r in self.connection.execute('SELECT id,source_key FROM semantic_memory_documents WHERE guild_id=? AND user_id=? AND kind=?',(guild_id,user_id,kind)) if r[1] not in active]
            self._delete(ids)
        return len(ids)

    def purge(self):
        with self.connection:
            ids=[r[0] for r in self.connection.execute('SELECT id FROM semantic_memory_documents WHERE expires_at<=?',(self.clock(),))]
            self._delete(ids)
        return len(ids)
