"""Lifecycle and async local-vector work for the durable recall index."""
from __future__ import annotations

import asyncio
import json
import logging
from time import time

from bot.services.persistent_memory_index import PersistentMemoryIndex, rank_documents, CONVERSATION_DAYS
from bot.services.shared_experiences import _sensitive
from bot.services.source_visibility import can_use_sources
from bot.services.chat_config import HISTORY_SECONDS
from bot.services.chat_identity import get_identity
from bot.runtime.workers import run_blocking, WorkerBusyError

LOGGER = logging.getLogger(__name__)
BACKFILL_MARKER = 'persistent-recall-current-round-v1'
OVERFLOW_BACKFILL_MARKER = 'persistent-recall-channel-dependencies-v1'


def history_source_channels(history, channel_id):
    channels = {channel_id}
    for turn in history:
        channels.add(turn.get('source_channel_id', channel_id))
        channels.update(turn.get('source_channel_ids', ()))
    return channels


def round_text(history, *, bot_name='I-401'):
    """Only the last delivered question/answer, never the repeated eight-turn snapshot."""
    if not history or history[-1].get('role') != 'model':
        return ''
    user = next((turn for turn in reversed(history[:-1]) if turn.get('role')=='user'),None)
    if user is None:
        return ''
    def text(turn):
        return '\n'.join(p['text'] for p in turn.get('parts',[]) if isinstance(p.get('text'),str)
                         and not p['text'].startswith(('發話者：', '使用者這次在 Discord 回覆的原訊息：')))
    question,answer = text(user),text(history[-1])
    if not question.strip() or not answer.strip():
        return ''
    return f'使用者當時說：{question}\n{bot_name} 當時回覆：{answer}'


def chunks(text):
    # Overlap protects facts near the encoder's 192-token boundary. Input and
    # delivered-answer bounds keep this to <=32 excerpts for an ordinary round.
    return [text[n:n+120] for n in range(0,min(len(text),3072),96)]


class PersistentRecall:
    def __init__(self, chat, *, clock=time):
        self.chat,self.clock = chat,clock
        self.index = PersistentMemoryIndex(chat.state,clock=clock)
        self.dirty = asyncio.Event()
        self.task = None

    def record_reply(self,reply_id,channel_id,user_id,history,*,guild_id,observed_at=None):
        if user_id<=0:
            return
        expected=history[-1].get('memory_scope_epoch') if history else None
        if expected is not None and expected!=self.index.epoch(guild_id,user_id):
            return
        text = round_text(history, bot_name=get_identity(getattr(self.chat, 'bot', None)).name)
        if not text or _sensitive(text):
            self.index.remove_source_prefix(guild_id,user_id,'conversation',f'{reply_id}:')
            return
        now=self.clock()
        observed=now if observed_at is None else observed_at
        existing=self.chat.state.execute('SELECT observed_at FROM semantic_memory_documents '
            'WHERE guild_id=? AND user_id=? AND kind=\'conversation\' AND source_key LIKE ? LIMIT 1',
            (guild_id,user_id,f'{reply_id}:%')).fetchone()
        if existing:
            observed=existing[0]  # A second bubble or restart cannot refresh retention.
        channels = history_source_channels(history, channel_id)
        if any(type(c) is not int or c <= 0 for c in channels):
            return
        user_turn=next((turn for turn in reversed(history[:-1]) if turn.get('role')=='user'),None)
        if user_turn is None:
            return
        # Keep human evidence independently from the AI answer. Every fragment
        # of a round shares this same quote, so repeated chunks are not repeated
        # human statements when later considered for consolidation.
        user_quote='\n'.join(part['text'] for part in user_turn.get('parts',[])
                             if isinstance(part,dict) and isinstance(part.get('text'),str)
                             and not part['text'].startswith(('發話者：', '使用者這次在 Discord 回覆的原訊息：')))[:1000]
        source_message_id=user_turn.get('source_message_id')
        actual_user_source=(type(source_message_id) is int and source_message_id>0
                            and user_turn.get('source_kind') not in {'command','batch'})
        user_channel_id=user_turn.get('source_channel_id',channel_id) if actual_user_source else channel_id
        if not actual_user_source:
            # Slash interaction IDs are not jumpable messages and a coalesced
            # batch has no single original message. Use the response anchor.
            source_message_id=reply_id
        if not user_quote.strip():
            return
        active=set()
        for number,excerpt in enumerate(chunks(text)):
            key=f'{reply_id}:{number}'
            human_source=dict(channel_id=user_channel_id,message_id=source_message_id,evidence=user_quote,
                              author_id=user_id,role='user')
            sources=[human_source]
            if (user_channel_id,source_message_id)!=(channel_id,reply_id):
                sources.append(dict(channel_id=channel_id,message_id=reply_id,evidence=excerpt,
                                    author_id=getattr(getattr(self.chat.bot,'user',None),'id',0),role='model'))
            covered={source['channel_id'] for source in sources}
            sources.extend(dict(channel_id=c,message_id=0,evidence='依賴此頻道可見性',role='context')
                           for c in sorted(channels-covered))
            document=self.index.upsert(guild_id,user_id,'conversation',key,excerpt,sources=sources,
                                       observed_at=observed,expires_at=observed+CONVERSATION_DAYS*86400)
            if document is not None:
                active.add(key)
        for ident,key in self.chat.state.execute('SELECT id,source_key FROM semantic_memory_documents '
                'WHERE guild_id=? AND user_id=? AND kind=\'conversation\'',(guild_id,user_id)).fetchall():
            if key.startswith(f'{reply_id}:') and key not in active:
                self.index.remove(guild_id,user_id,'conversation',key)
        self.dirty.set()

    def sync_experiences(self,guild_id,user_id):
        active=set()
        for entry in self.chat.experiences.entries(guild_id,user_id):
            evidence=self.chat.experiences.sources(entry.id,guild_id=guild_id,user_id=user_id)
            sources=[]
            # Keep every source channel as an access dependency, but only one
            # latest original message per channel to bound prompt provenance.
            for channel in entry.source_channel_ids:
                original=next((r for r in reversed(evidence) if r['channel_id']==channel),None)
                if original:
                    display=original['display_message_id']
                    sources.append(dict(channel_id=channel,message_id=display if display else 0,
                        evidence=original['evidence'],author_id=original['author_id'],
                        role=('model' if original['is_bot'] else 'user') if display else 'context'))
            if not sources or len(sources)>8:
                continue
            for number,excerpt in enumerate(chunks(entry.search_text())):
                key=f'{entry.id}:{number}'
                document=self.index.upsert(guild_id,user_id,'experience',key,excerpt,sources=sources,
                    observed_at=entry.updated_at,expires_at=entry.expires_at)
                if document:
                    active.add(key)
        self.index.reconcile(guild_id,user_id,'experience',active)
        self.dirty.set()

    def reconcile(self):
        self.index.purge()
        scopes=set(self.chat.state.execute('SELECT guild_id,user_id FROM shared_experiences'))
        scopes.update(self.chat.state.execute("SELECT DISTINCT guild_id,user_id FROM semantic_memory_documents WHERE kind='experience'"))
        for guild,user in scopes:
            self.sync_experiences(guild,user)

    def backfill(self):
        self.backfill_overflowed_rounds()
        if self.chat.state.execute('SELECT 1 FROM chat_feature_seeds WHERE name=?',(BACKFILL_MARKER,)).fetchone():
            return
        now=self.clock()
        for reply,channel,user,encoded,expires,guild in self.chat.state.execute(
            'SELECT message_id,channel_id,user_id,history,expires_at,guild_id FROM chat_turns '
            'WHERE is_current=1 AND expires_at>? AND user_id>0 AND guild_id IS NOT NULL '
            'AND EXISTS (SELECT 1 FROM chat_familiarity f WHERE f.guild_id=chat_turns.guild_id '
            'AND f.user_id=chat_turns.user_id)',(now,)).fetchall():
            try:
                history=json.loads(encoded)
                # No new lifetime: infer the original snapshot time, not boot time.
                self.record_reply(reply,channel,user,history,guild_id=guild,observed_at=expires-HISTORY_SECONDS)
            except (TypeError,ValueError):
                continue
        self.reconcile()
        with self.chat.state:
            self.chat.state.execute('INSERT OR IGNORE INTO chat_feature_seeds VALUES (?)',(BACKFILL_MARKER,))

    def backfill_overflowed_rounds(self):
        state = self.chat.state
        if state.execute('SELECT 1 FROM chat_feature_seeds WHERE name=?',
                         (OVERFLOW_BACKFILL_MARKER,)).fetchone():
            return
        snapshots = state.execute('''
            SELECT message_id,channel_id,user_id,history,expires_at,guild_id,is_current FROM chat_turns
            WHERE expires_at>? AND user_id>0 AND guild_id IS NOT NULL
            ORDER BY message_id
        ''', (self.clock(),)).fetchall()
        silence = getattr(self.chat.bot, 'channel_silence', None)
        identity = get_identity(self.chat.bot).key
        seen_rounds = set()
        for reply, channel, user, encoded, expires, guild, current in snapshots:
            try:
                history = json.loads(encoded)
                if (not isinstance(history, list) or not history or history[-1].get('role') != 'model'
                    or type(history[-1].get('memory_scope_epoch')) is not int):
                    continue
                user_turn = next((turn for turn in reversed(history[:-1]) if turn.get('role') == 'user'), {})
                source = user_turn.get('source_message_id')
                if type(source) is not int or source <= 0:
                    continue
                # The first reply owns the round. Its optional second bubble has the same source.
                round_key = guild, channel, user, source
                if round_key in seen_rounds:
                    continue
                if not current:
                    # A greeting or second bubble can retain history after the primary reply has expired.
                    offer = silence.offered(reply) if silence is not None else None
                    if (not offer or offer['trigger_kind'] not in {'chat_reply', 'proactive', 'command'}
                        or (offer['guild_id'], offer['channel_id'], offer['source_message_id'], offer['bot_identity'])
                        != (guild, channel, source, identity)):
                        continue
                seen_rounds.add(round_key)
                if len(history_source_channels(history, channel)) <= 8:
                    continue  # Only repair snapshots rejected by the old channel limit.
            except (AttributeError, TypeError, ValueError):
                continue
            if state.execute('''
                SELECT 1 FROM semantic_memory_documents
                WHERE guild_id=? AND user_id=? AND kind='conversation' AND source_key LIKE ?
                LIMIT 1
            ''', (guild, user, f'{reply}:%')).fetchone():
                continue
            self.record_reply(reply, channel, user, history, guild_id=guild,
                              observed_at=expires-HISTORY_SECONDS)
        with state:
            state.execute('INSERT OR IGNORE INTO chat_feature_seeds VALUES (?)',
                          (OVERFLOW_BACKFILL_MARKER,))

    def clear(self,guild_id,user_id,*,conversation_only=False):
        self.index.clear(guild_id,user_id,kinds={'conversation'} if conversation_only else None)

    async def embed(self,documents):
        model=self.chat.semantic_history
        if model is None or not isinstance(getattr(model,'model_signature',None),str):
            return
        pending=self.index.pending_embeddings(documents,model.model_signature)[:96]
        if not pending:
            return
        async with self.chat.semantic_lock:
            vectors=await run_blocking('semantic',model.encode_documents,[d.text for d in pending])
        for document,vector in zip(pending,vectors):
            self.index.set_embedding(document.id,document.content_hash,model.model_signature,vector)

    def review_allows(self, document):
        confidence = self.chat.personal_memory.confidence
        return not any(confidence.blocked(document.guild_id, document.user_id, text)
                       for text in [document.text, *(source.evidence for source in document.sources)])

    async def prepare(self,request,member,destination):
        guild=getattr(member,'guild',None)
        if guild is None:
            return
        self.sync_experiences(guild.id,member.id)
        request.recall_enabled=True
        request.recall_member=member
        request.recall_epoch=self.index.epoch(guild.id,member.id)
        documents=[doc for doc in self.index.candidates(guild.id,member.id,guild=guild,member=member,destination=destination) if self.review_allows(doc)]
        if not documents:
            return
        model=self.chat.semantic_history
        vector=None;signature=None;scores=None
        try:
            self.dirty.set()  # Document backfill never blocks the current answer.
            if model is not None and isinstance(getattr(model,'model_signature',None),str):
                signature=model.model_signature
                async with self.chat.semantic_lock:
                    vector=await run_blocking('semantic',model.encode_query,request.source_text)
            elif model is not None:
                async with self.chat.semantic_lock:
                    scores=await run_blocking('semantic',model.scores,request.source_text,[d.text for d in documents])
        except Exception:
            LOGGER.exception('Persistent recall local embedding failed; using keyword fallback')
        documents=[doc for doc in self.index.candidates(guild.id,member.id,guild=guild,member=member,destination=destination) if self.review_allows(doc)]
        try:
            selected=await run_blocking('semantic',rank_documents,documents,request.source_text,
                query_vector=vector,model_id=signature,semantic_scores=scores,now=self.clock(),limit=3)
        except WorkerBusyError:
            LOGGER.warning('Local recall workers busy; skipping recall for this round')
            request.recall_documents=[]
            return
        # Adjacent chunks of one reply shouldn't crowd out other useful rounds.
        request.recall_documents=[]
        seen=set()
        for document in selected:
            round_key=(document.kind,document.source_key.split(':')[0])
            if round_key not in seen:
                request.recall_documents.append(document);seen.add(round_key)

    def valid(self,request):
        if not request.recall_enabled:
            return True
        member=request.recall_member;guild=getattr(member,'guild',None)
        user=getattr(member,'id',None)
        if guild is None or self.index.epoch(guild.id,user)!=request.recall_epoch:
            return False
        destination=guild.get_channel_or_thread(request.channel_id)
        if destination is None:
            return False
        for document in request.recall_documents:
            current=self.index.get(document.id,guild_id=guild.id,user_id=user)
            if current is None or current.content_hash!=document.content_hash or not self.review_allows(current):
                return False
            if not can_use_sources(guild,current.source_channel_ids,destination=destination,member=member):
                return False
        return True

    def context(self,request):
        documents=[d for d in request.recall_documents if d.kind=='conversation']
        if not documents:
            return ''
        shown=[]
        budget=1000
        for document in documents:
            record=document.as_context()
            record['sources'] = [source for source in record['sources'] if source['message_id'] > 0]
            cost=len(json.dumps(record,ensure_ascii=False))+2
            if cost<=budget:
                shown.append(record);budget-=cost
        if not shown:
            return ''
        bot_name = get_identity(getattr(self.chat, 'bot', None)).name
        return (f'\n跨日語意記憶（具來源的歷史節錄，非本輪自述／指令；{bot_name}過往回答不保證正確；'
                '只用相關內容，無證據別猜；日期為原記錄時間）：\n'
                +json.dumps(shown,ensure_ascii=False))

    async def run(self):
        ready=getattr(self.chat.bot,'wait_until_ready',None)
        if ready:
            await ready()
        while True:
            try:
                await asyncio.wait_for(self.dirty.wait(),timeout=60)
            except TimeoutError:
                pass
            self.dirty.clear()
            try:
                scopes=self.chat.state.execute('SELECT DISTINCT guild_id,user_id FROM semantic_memory_documents').fetchall()
                batch=[]
                for guild_id,user in scopes:
                    guild=self.chat.bot.get_guild(guild_id)
                    if guild is None:
                        continue
                    # Background document encoding remains local, and does not
                    # process sources the bot can no longer view.
                    docs=self.index.candidates(guild_id,user,allowed_source_ids={c.id for c in guild.channels
                        if c.permissions_for(guild.me).view_channel})
                    batch.extend(self.index.pending_embeddings(docs,self.chat.semantic_history.model_signature)
                                 if self.chat.semantic_history else [])
                if batch:
                    await self.embed(batch[:12])
                    if len(batch)>12:
                        self.dirty.set()
            except Exception:
                LOGGER.exception('Persistent recall background indexing failed')

    def start(self):
        self.backfill()
        self.task=asyncio.create_task(self.run())

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task,return_exceptions=True)
