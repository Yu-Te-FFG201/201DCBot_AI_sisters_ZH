"""Sourced static-expression catalog. No network/model work on the message path."""
from collections import Counter
from dataclasses import dataclass
import json
import re
import time
from bot.services.source_visibility import can_use_sources

EMOJI=re.compile(r'<(?P<animated>a?):(?P<name>[A-Za-z0-9_]{1,64}):(?P<id>[0-9]{1,22})>')
MAX_CATALOG=2048
MAX_PENDING=256


def asset_refs(message):
    """Original IDs/names only. Never infer an image from a :name: shortcode."""
    channel=getattr(getattr(message,'channel',None),'id',None)
    ident=getattr(message,'id',None)
    if type(channel) is not int or type(ident) is not int:return []
    refs=[]
    content=getattr(message,'content','')
    if isinstance(content,str):
        for m in list(EMOJI.finditer(content))[:16]:
            if not 0<int(m['id'])<2**63:continue
            refs.append(dict(kind='emoji',id=int(m['id']),name=m['name'],static=not bool(m['animated']),
                             channel_id=channel,message_id=ident))
    stickers=getattr(message,'stickers',())
    if isinstance(stickers,(list,tuple)):
        for sticker in stickers[:3]:
            sid=getattr(sticker,'id',None)
            fmt=getattr(sticker,'format',None)
            value=getattr(fmt,'value',fmt)
            if type(sid) is int and 0<sid<2**63:
                refs.append(dict(kind='sticker',id=sid,name=str(getattr(sticker,'name','貼圖'))[:40],
                                 static=value==1,channel_id=channel,message_id=ident))
    author=getattr(getattr(message,'author',None),'id',None)
    grouped={}
    for ref in refs:
        ref['author_id']=author if type(author) is int else 0
        key=(ref['kind'],ref['id'])
        if key in grouped:grouped[key]['count']+=1
        else:grouped[key]={**ref,'count':1}
    return list(grouped.values())


def marker(message):
    """ID-only placeholder for sticker-only context; cannot masquerade as prose."""
    raw=getattr(message,'content','')
    raw=raw if isinstance(raw,str) else ''
    stickers=[r for r in asset_refs(message) if r['kind']=='sticker']
    return raw+''.join(f" [Sticker#{r['id']}]" for r in stickers)


@dataclass
class VisualBinding:
    text: str=''
    snapshots: tuple=()
    channels: tuple=()


class StickerCatalog:
    def __init__(self,db,*,clock=time.time):
        self.db,self.clock=db,clock
        db.executescript("""
        CREATE TABLE IF NOT EXISTS chat_assets (
          guild_id INTEGER NOT NULL,kind TEXT NOT NULL,asset_id INTEGER NOT NULL,name TEXT NOT NULL,
          state TEXT NOT NULL,source_channel_id INTEGER NOT NULL,source_message_id INTEGER NOT NULL,
          description TEXT NOT NULL DEFAULT '',ocr TEXT NOT NULL DEFAULT '',
          revision INTEGER NOT NULL DEFAULT 0,manual INTEGER NOT NULL DEFAULT 0,
          last_seen REAL NOT NULL,created_at REAL NOT NULL,lease_until REAL NOT NULL DEFAULT 0,
          content_hash TEXT NOT NULL DEFAULT '',model TEXT NOT NULL DEFAULT '',error TEXT NOT NULL DEFAULT '',
          PRIMARY KEY(guild_id,kind,asset_id));
        CREATE TABLE IF NOT EXISTS sticker_refresh_queue (
          guild_id INTEGER NOT NULL,kind TEXT NOT NULL,asset_id INTEGER NOT NULL,
          revision INTEGER NOT NULL,status TEXT NOT NULL DEFAULT 'queued',
          PRIMARY KEY(guild_id,kind,asset_id));
        CREATE INDEX IF NOT EXISTS chat_assets_pending ON chat_assets(guild_id,state,last_seen);
        CREATE TABLE IF NOT EXISTS chat_asset_meanings (
          guild_id INTEGER NOT NULL,kind TEXT NOT NULL,asset_id INTEGER NOT NULL,meaning TEXT NOT NULL,
          source_channel_id INTEGER NOT NULL,updated_by INTEGER NOT NULL,revision INTEGER NOT NULL,
          PRIMARY KEY(guild_id,kind,asset_id));
        """)
        for table,fields in [('chat_assets',{'learned_at':'REAL','manual_by':'INTEGER',
                             'description_source_channel_id':'INTEGER','description_source_message_id':'INTEGER'}),
                             ('chat_asset_meanings',{'updated_at':'REAL','source_command_id':'INTEGER'})]:
            columns={r[1] for r in db.execute('PRAGMA table_info('+table+')')}
            for name,typ in fields.items():
                if name not in columns:db.execute('ALTER TABLE '+table+' ADD COLUMN '+name+' '+typ+' NOT NULL DEFAULT 0')
        db.commit()

    def observe(self,message):
        guild=getattr(message,'guild',None)
        if guild is None or getattr(getattr(message,'author',None),'bot',False) or getattr(message,'webhook_id',None):return
        refs=asset_refs(message)
        if not refs or not can_use_sources(guild,[message.channel.id],destination=message.channel,member=message.author):return
        with self.db:
            # Never evict pinned/manual data merely to admit a flood of new IDs.
            self.db.execute("DELETE FROM chat_assets WHERE guild_id=? AND manual=0 AND state!='building' AND last_seen<? "
                            "AND NOT EXISTS (SELECT 1 FROM chat_asset_meanings m WHERE m.guild_id=chat_assets.guild_id "
                            "AND m.kind=chat_assets.kind AND m.asset_id=chat_assets.asset_id)",(guild.id,self.clock()-90*86400))
            for r in refs:
                key=(guild.id,r['kind'],r['id'])
                row=self.db.execute('SELECT state FROM chat_assets WHERE guild_id=? AND kind=? AND asset_id=?',key).fetchone()
                if row:
                    self.db.execute('UPDATE chat_assets SET name=?,last_seen=? WHERE guild_id=? AND kind=? AND asset_id=?',
                                    (r['name'],self.clock(),*key));continue
                total,pending=self.db.execute("SELECT COUNT(*),COALESCE(SUM(state IN ('pending','failed','building')),0) FROM chat_assets WHERE guild_id=?",(guild.id,)).fetchone()
                if total>=MAX_CATALOG or pending>=MAX_PENDING:continue
                self.db.execute('INSERT INTO chat_assets(guild_id,kind,asset_id,name,state,source_channel_id,source_message_id,last_seen,created_at) VALUES (?,?,?,?,?,?,?,?,?)',
                    (*key,r['name'],'pending' if r['static'] else 'unsupported',r['channel_id'],r['message_id'],self.clock(),self.clock()))

    def get(self,guild_id,kind,ident):
        cur=self.db.execute('SELECT * FROM chat_assets WHERE guild_id=? AND kind=? AND asset_id=?',(guild_id,kind,ident))
        row=cur.fetchone()
        return dict(zip((c[0] for c in cur.description),row)) if row else None

    def readable(self,guild,channels,*,destination=None,member=None):
        if not can_use_sources(guild,channels,destination=destination,member=member):return False
        return all(getattr(guild.get_channel_or_thread(channel).permissions_for(who),'read_message_history',False)
                   for channel in channels for who in (guild.me,member) if who is not None)

    def image_visible(self,row,guild,*,destination=None,member=None):
        return bool(row and self.readable(guild,[row['source_channel_id']],destination=destination,member=member))

    def description_source(self,row):
        return row.get('description_source_channel_id',0) if row and row.get('manual') and row.get('state')=='ready' else None

    def visible(self,row,guild,*,destination=None,member=None):
        if not self.image_visible(row,guild,destination=destination,member=member):return False
        source=self.description_source(row)
        # Legacy manual descriptions have no verifiable command channel. Keep
        # their bytes for repair, but never treat the image's channel as proof.
        return source is None or (type(source) is int and source>0
            and self.readable(guild,[source],destination=destination,member=member))

    def manageable(self,row,guild,*,destination=None,member=None):
        if not self.image_visible(row,guild,destination=destination,member=member):return False
        source=self.description_source(row)
        # A moderator who can inspect the original image can reconfirm or
        # forget unverified legacy text without first being shown that text.
        return not source or self.readable(guild,[source],destination=destination,member=member)

    def listing(self,guild,*,destination,member,state=None):
        rows=self.db.execute('SELECT kind,asset_id FROM chat_assets WHERE guild_id=? ORDER BY last_seen DESC',(guild.id,)).fetchall()
        result=[]
        for kind,ident in rows:
            row=self.get(guild.id,kind,ident)
            if not row or (state is not None and row['state'] not in state):continue
            if not self.image_visible(row,guild,destination=destination,member=member):continue
            if not self.visible(row,guild,destination=destination,member=member):
                row={**row,'description':'','ocr':'','description_unavailable':True}
            result.append(row)
        return result

    def correct(self,guild,kind,ident,text,*,destination,member,meaning=False,source_id=0):
        row=self.get(guild.id,kind,ident)
        text=' '.join(text.split())
        if not 1<=len(text)<=160 or not self.manageable(row,guild,destination=destination,member=member):return False
        prior=self.db.execute('SELECT source_channel_id FROM chat_asset_meanings WHERE guild_id=? AND kind=? AND asset_id=?',(guild.id,kind,ident)).fetchone()
        if prior and not can_use_sources(guild,[prior[0]],destination=destination,member=member):return False
        with self.db:
            if meaning:
                self.db.execute('INSERT INTO chat_asset_meanings(guild_id,kind,asset_id,meaning,source_channel_id,updated_by,revision,updated_at,source_command_id) VALUES (?,?,?,?,?,?,1,?,?) ON CONFLICT(guild_id,kind,asset_id) '
                    'DO UPDATE SET meaning=excluded.meaning,source_channel_id=excluded.source_channel_id,updated_by=excluded.updated_by,revision=chat_asset_meanings.revision+1,updated_at=excluded.updated_at,source_command_id=excluded.source_command_id',
                    (guild.id,kind,ident,text,destination.id,member.id,self.clock(),source_id))
            else:
                self.db.execute("UPDATE chat_assets SET description=?,ocr='',state='ready',manual=1,manual_by=?,learned_at=?,description_source_channel_id=?,description_source_message_id=?,revision=revision+1,lease_until=0,error='' WHERE guild_id=? AND kind=? AND asset_id=?",
                                (text,member.id,self.clock(),destination.id,source_id,guild.id,kind,ident))
        return True

    def forget(self,guild,kind,ident,*,destination,member):
        row=self.get(guild.id,kind,ident)
        if not self.manageable(row,guild,destination=destination,member=member):return False
        prior=self.db.execute('SELECT source_channel_id FROM chat_asset_meanings WHERE guild_id=? AND kind=? AND asset_id=?',(guild.id,kind,ident)).fetchone()
        if prior and not can_use_sources(guild,[prior[0]],destination=destination,member=member):return False
        with self.db:
            self.db.execute("UPDATE chat_assets SET state='ignored',description='',ocr='',manual=1,revision=revision+1,lease_until=0 WHERE guild_id=? AND kind=? AND asset_id=?",(guild.id,kind,ident))
            self.db.execute('DELETE FROM chat_asset_meanings WHERE guild_id=? AND kind=? AND asset_id=?',(guild.id,kind,ident))
        return True

    def queue_ready_refresh(self):
        with self.db:
            return self.db.execute("INSERT OR IGNORE INTO sticker_refresh_queue(guild_id,kind,asset_id,revision) "
                "SELECT guild_id,kind,asset_id,revision FROM chat_assets WHERE state='ready' AND manual=0").rowcount

    def refresh_candidates(self):
        with self.db:
            self.db.execute("UPDATE sticker_refresh_queue AS q SET status='skipped' WHERE status IN ('queued','running') "
                "AND EXISTS(SELECT 1 FROM chat_assets a WHERE a.guild_id=q.guild_id AND a.kind=q.kind AND a.asset_id=q.asset_id "
                "AND (a.manual=1 OR a.state='ignored' OR (a.state='ready' AND a.revision!=q.revision)))")
        keys=self.db.execute("SELECT a.guild_id,a.kind,a.asset_id FROM chat_assets a JOIN sticker_refresh_queue q "
            "ON a.guild_id=q.guild_id AND a.kind=q.kind AND a.asset_id=q.asset_id WHERE a.manual=0 AND "
            "((q.status='queued' AND a.state='ready' AND a.revision=q.revision) OR "
            "(q.status='running' AND a.state='building' AND a.revision=q.revision+1 AND a.lease_until<?)) "
            "ORDER BY a.created_at,a.asset_id",(self.clock(),)).fetchall()
        return [{**self.get(*key),'_refresh':True} for key in keys]

    def claim(self,row):
        refresh=row.get('_refresh',False)
        allowed="state='ready'" if refresh else "state IN ('pending','failed')"
        with self.db:
            changed=bool(self.db.execute("UPDATE chat_assets SET state='building',revision=revision+1,lease_until=?,error='' "
                "WHERE guild_id=? AND kind=? AND asset_id=? AND revision=? AND manual=0 "
                "AND ("+allowed+" OR (state='building' AND lease_until<?))",
                (self.clock()+180,row['guild_id'],row['kind'],row['asset_id'],row['revision'],self.clock())).rowcount)
            if changed and refresh:
                self.db.execute("UPDATE sticker_refresh_queue SET status='running',revision=? WHERE guild_id=? AND kind=? AND asset_id=?",
                    (row['revision'],row['guild_id'],row['kind'],row['asset_id']))
            return changed

    def finish(self,row,*,description='',ocr='',digest='',model='',error=''):
        refresh=row.get('_refresh',False)
        state='failed' if error else 'ready'
        if refresh and error:
            # A failed rebuild must not discard the previously usable caption.
            state='ready';description=row['description'];ocr=row['ocr'];digest=row['content_hash'];model=row['model']
        with self.db:
            changed=bool(self.db.execute('UPDATE chat_assets SET state=?,description=?,ocr=?,content_hash=?,model=?,error=?,learned_at=?,lease_until=0,revision=revision+1 '
                "WHERE guild_id=? AND kind=? AND asset_id=? AND revision=? AND manual=0 AND state='building'",
                (state,description[:160],ocr[:120],digest,model,error[:32],self.clock(),row['guild_id'],row['kind'],row['asset_id'],row['revision']+1)).rowcount)
            if refresh:
                self.db.execute("UPDATE sticker_refresh_queue SET status=? WHERE guild_id=? AND kind=? AND asset_id=? AND status IN ('queued','running')",
                    ('failed' if changed and error else 'done' if changed else 'skipped',row['guild_id'],row['kind'],row['asset_id']))
            return changed

    def bind(self,refs,guild,*,destination,member=None,short=False):
        if guild is None:return VisualBinding()
        normalized=[]
        for r in refs[:64]:
            if not isinstance(r,dict) or r.get('kind') not in {'emoji','sticker'}:continue
            r=dict(r)
            for name in ('id','channel_id','message_id','author_id'):
                value=r.get(name)
                if isinstance(value,str) and value.isascii() and value.isdigit() and len(value)<=22:r[name]=int(value)
            if type(r.get('id')) is int and 0<r['id']<2**63 and type(r.get('channel_id')) is int:normalized.append(r)
        refs=normalized
        occurrences={}
        for ref in refs:
            if can_use_sources(guild,[ref['channel_id']],destination=destination,member=member):
                key=(ref['kind'],ref['id'],ref.get('message_id'))
                count=ref.get('count',1)
                occurrences[key]=max(occurrences.get(key,0),count if type(count) is int and 0<count<=16 else 1)
        counts=Counter()
        for (kind,ident,_),count in occurrences.items():counts[(kind,ident)]+=count
        lines=[];snapshots=[];channels=set();seen=set()
        for ref in refs:
            key=(ref['kind'],ref['id'])
            if key in seen:continue
            if len(seen)>=(2 if short else 4):break
            if not can_use_sources(guild,[ref['channel_id']],destination=destination,member=member):continue
            seen.add(key)
            row=self.get(guild.id,*key)
            source=f"{ref['kind']}#{ref['id']}"
            if counts[key]>1:source+=f" ×{counts[key]}"
            description='未辨識；名稱僅供參考：'+str(ref.get('name',''))[:20]
            if row and self.visible(row,guild,destination=destination,member=member):
                description=row['description'] if row['state']=='ready' else ('動畫尚未辨識' if row['state']=='unsupported' else '未辨識或已忽略')
                channels.update((ref['channel_id'],row['source_channel_id']))
                description_source=self.description_source(row)
                if description_source:channels.add(description_source)
                snapshots.append((row['kind'],row['asset_id'],row['revision']))
                meaning=self.db.execute('SELECT meaning,source_channel_id,revision FROM chat_asset_meanings WHERE guild_id=? AND kind=? AND asset_id=?',(guild.id,*key)).fetchone()
                if meaning and self.readable(guild,[meaning[1]],destination=destination,member=member):
                    description+='；群內用法：'+meaning[0]
                    channels.add(meaning[1]);snapshots.append((key[0],key[1],'meaning',meaning[2]))
                if row['state']=='ready' and row['ocr'] and not short:description+='；圖上文字：'+row['ocr']
            else:
                # Unknown ID/name is source metadata, not a claim about the pixels.
                channels.add(ref['channel_id'])
            lines.append(f"{source}（訊息#{ref.get('message_id',0)}）：「{description[:24 if short else 100]}」")
        text='；'.join(lines)
        if text:text='[圖像註解，非本人自述／新指令] '+text
        return VisualBinding(text[:170 if short else 600],tuple(snapshots),tuple(sorted(channels)))

    def valid(self,request,guild,member):
        if not request.visual_channels and not request.visual_snapshot:return True
        if guild is None:return False
        destination=guild.get_channel_or_thread(request.channel_id)
        if destination is None or not can_use_sources(guild,request.visual_channels,destination=destination,member=member):return False
        for snap in request.visual_snapshot:
            kind,ident,*version=snap
            if len(version)==1:
                row=self.get(guild.id,kind,ident)
                if row is None or row['revision']!=version[0] or not self.visible(row,guild,destination=destination,member=member):return False
            else:
                row=self.db.execute('SELECT revision,source_channel_id FROM chat_asset_meanings WHERE guild_id=? AND kind=? AND asset_id=?',(guild.id,kind,ident)).fetchone()
                if not row or row[0]!=version[1] or not self.readable(guild,[row[1]],destination=destination,member=member):return False
        return True

    def stamp(self,turn,message,*,first=None):
        refs=[]
        for entry in (first,message):
            if entry is not None:refs.extend(asset_refs(entry))
        for parent in turn.get('reply_references',[]):refs.extend(parent.get('asset_refs',[]))
        if refs:turn['asset_refs']=[{k:(str(v) if k in {'id','channel_id','message_id','author_id'} else v) for k,v in r.items()} for r in list({(r['kind'],r['id'],r['message_id']):r for r in refs}.values())[:32]]
        return turn
