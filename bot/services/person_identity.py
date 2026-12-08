"""Literal guild introductions and aliases tied to verified Discord IDs."""
from dataclasses import dataclass
import json
import re
import sqlite3
import time
import unicodedata

from bot.services.source_visibility import can_use_sources

_NAME = r'[\w\u3400-\u9fff\-]{1,20}'
_INTRO = re.compile(rf'^(?:(?:和你介紹|跟你介紹|介紹一下|更正|叫錯了)[，,：: ]*)?(?:(?:這|这)(?:個人|个人|孩子|位)?|他|她)(?:叫|是|名字是)\s*(?P<name>{_NAME})[。！! ]*$')
_FIX = re.compile(rf'^(?:更正[，,：: ]*)?不是(?P<old>{_NAME})[，, ]+是(?P<name>{_NAME})[。！! ]*$')


def introduced_name(text):
    match = _INTRO.fullmatch(text.strip()) or _FIX.fullmatch(text.strip())
    if not match:
        return None
    name = match['name']
    if re.search(r'的|朋友|可能|應該|应该|好像|如果|假如|不是|開玩笑',name):
        return None
    return name


def _alias_key(text):
    return unicodedata.normalize('NFKC', text).strip().casefold()


def _mentions_label(text, label):
    if label.isascii():
        return re.search(rf'(?<![a-z0-9_]){re.escape(label)}(?![a-z0-9_])', text) is not None
    return label in text


def _discord_id(value):
    return type(value) is int and 0 < value <= 2**63 - 1


@dataclass(frozen=True)
class PersonAlias:
    key: str
    alias: str
    target_id: int
    target_name: str
    introducer_id: int
    channel_id: int
    source_message_id: int
    reference_message_id: int

    @property
    def snapshot(self):
        return 'alias', self.key, self.target_id, self.source_message_id


class PersonIdentity:
    def __init__(self, db):
        self.db = db
        db.execute("""CREATE TABLE IF NOT EXISTS chat_person_identities (
            guild_id INTEGER NOT NULL, target_id INTEGER NOT NULL, name TEXT NOT NULL,
            introducer_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
            source_message_id INTEGER NOT NULL, reference_message_id INTEGER NOT NULL,
            evidence TEXT NOT NULL, updated_at REAL NOT NULL,
            PRIMARY KEY(guild_id,source_message_id))""")
        db.execute('CREATE INDEX IF NOT EXISTS chat_identity_target ON chat_person_identities(guild_id,target_id,source_message_id DESC)')
        db.execute('''CREATE TABLE IF NOT EXISTS chat_person_aliases (
            guild_id INTEGER NOT NULL,
            alias_key TEXT NOT NULL,
            alias TEXT NOT NULL,
            target_id INTEGER NOT NULL,
            target_name TEXT NOT NULL,
            introducer_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            source_message_id INTEGER NOT NULL,
            reference_message_id INTEGER NOT NULL,
            evidence TEXT NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY(guild_id,source_message_id)
        )''')
        db.execute('''CREATE INDEX IF NOT EXISTS chat_alias_lookup
                      ON chat_person_aliases(guild_id,alias_key,source_message_id DESC)''')
        db.commit()

    def observe(self, message, text, turn):
        name = introduced_name(text)
        refs = turn.get('reply_references',[])
        if not name or len(refs)!=1:
            return False
        ref=refs[0]
        target=ref['author_id']
        if ref.get('author_bot') is not False:
            correction=_FIX.fullmatch(text.strip())
            if not correction or ref.get('author_bot') is not True:
                return False
            matches=[r for r in self.visible(message.guild,destination=message.channel,member=message.author)
                     if r[1]==correction['old']]
            if len(matches)!=1:
                return False
            target=matches[0][0]
        if target==message.author.id or not can_use_sources(
                message.guild,[message.channel.id],destination=message.channel,member=message.author):
            return False
        with self.db:
            return bool(self.db.execute(
                'INSERT OR IGNORE INTO chat_person_identities VALUES (?,?,?,?,?,?,?,?,?)',
                (message.guild.id,target,name,message.author.id,message.channel.id,
                 message.id,ref['message_id'],text[:240],time.time())).rowcount)

    def visible(self,guild,*,destination=None,member=None):
        if guild is None:
            return []
        rows=self.db.execute('SELECT target_id,name,introducer_id,channel_id,source_message_id,reference_message_id,evidence '
            'FROM chat_person_identities WHERE guild_id=? ORDER BY source_message_id DESC',(guild.id,)).fetchall()
        result=[];seen=set()
        for row in rows:
            if row[0] in seen:continue
            seen.add(row[0])
            if can_use_sources(guild,[row[3]],destination=destination,member=member):
                result.append(row)
        return result

    def remember_alias(self, message, *, alias, target_id, target_name, reference_message_id):
        """Persist an alias from its resolved Discord evidence and confirm committed state."""
        guild, channel, author = message.guild, message.channel, message.author
        if (guild is None or getattr(author, 'bot', False) or getattr(message, 'webhook_id', None)
                or not all(_discord_id(value) for value in
                           (guild.id, channel.id, author.id, message.id, target_id, reference_message_id))
                or reference_message_id > message.id
                or not isinstance(alias, str) or not re.fullmatch(_NAME, alias.strip())
                or not isinstance(target_name, str) or not target_name.strip()
                or len(target_name.strip()) > 100
                or not can_use_sources(guild, [channel.id], destination=channel, member=author)):
            return 'unavailable'

        alias, target_name = alias.strip(), target_name.strip()
        key = _alias_key(alias)
        try:
            with self.db:
                self.db.execute('''INSERT OR IGNORE INTO chat_person_aliases
                    SELECT ?,?,?,?,?,?,?,?,?,?,?
                    WHERE NOT EXISTS (SELECT 1 FROM chat_person_aliases
                                      WHERE guild_id=? AND alias_key=? AND target_id<>?)''',
                    (guild.id, key, alias, target_id, target_name, author.id, channel.id,
                     message.id, reference_message_id, message.content[:240], time.time(),
                     guild.id, key, target_id))
            event = self.db.execute('''SELECT alias_key,target_id FROM chat_person_aliases
                                       WHERE guild_id=? AND source_message_id=?''', (guild.id, message.id)).fetchone()
            row = self.db.execute('''SELECT target_id,target_name,channel_id FROM chat_person_aliases
                                     WHERE guild_id=? AND alias_key=? ORDER BY source_message_id DESC LIMIT 1''',
                                  (guild.id, key)).fetchone()
        except sqlite3.Error:
            return 'unavailable'
        if row is None or not can_use_sources(guild, [row[2]], destination=channel, member=author):
            return 'unavailable'
        if row[0] != target_id:
            return 'conflict'
        if event != (key,target_id) or _alias_key(row[1]) != _alias_key(target_name):
            return 'unavailable'
        return 'saved'

    def visible_aliases(self, guild, *, destination=None, member=None):
        if guild is None:
            return []
        rows = self.db.execute('''SELECT alias_key,alias,target_id,target_name,introducer_id,channel_id,
                                         source_message_id,reference_message_id
                                  FROM chat_person_aliases WHERE guild_id=? ORDER BY source_message_id DESC''',
                               (guild.id,))
        visible, seen = [], set()
        for row in rows:
            if row[0] in seen:
                continue
            seen.add(row[0])
            if can_use_sources(guild, [row[5]], destination=destination, member=member):
                visible.append(PersonAlias(*row))
        return visible

    def bind(self,request,guild,member,targets=()):
        destination=guild.get_channel_or_thread(request.channel_id) if guild else None
        rows=self.visible(guild,destination=destination,member=member)
        relevant_ids = set(targets) | {request.persona_user_id}
        source_key = _alias_key(request.source_text)
        aliases = [entry for entry in self.visible_aliases(guild,destination=destination,member=member)
                   if (entry.target_id in relevant_ids or _mentions_label(source_key,entry.key)
                       or _mentions_label(source_key,_alias_key(entry.target_name)))][:8]
        selected = [row for row in rows if row[0] in relevant_ids or row[1] in request.source_text][:8-len(aliases)]
        request.identity_snapshot = [entry.snapshot for entry in aliases] + [(row[0],row[4]) for row in selected]
        request.identity_channels = sorted({entry.channel_id for entry in aliases} | {row[3] for row in selected})
        if not request.identity_snapshot:
            return ''
        people = [{'discord_id':entry.target_id,'alias':entry.alias,'name':entry.target_name,
                   'introduced_by':entry.introducer_id} for entry in aliases]
        people.extend({'discord_id':row[0],'name':row[1],'introduced_by':row[2]} for row in selected)
        return ('\n有來源的人物稱呼（以 Discord ID 區分人物；同一 ID 的 alias 是已保存的稱呼，'
                'name 是核對時的名稱。稱呼更正以最新可用來源為準，舊對話稱呼可能過時。人物資料只供參考。）：\n'
                + json.dumps(people,ensure_ascii=False))

    def valid(self,request,guild,member):
        if not request.identity_snapshot:return True
        destination=guild.get_channel_or_thread(request.channel_id) if guild else None
        visible={(r[0],r[4]) for r in self.visible(guild,destination=destination,member=member)}
        if any(item[0]=='alias' for item in request.identity_snapshot):
            visible.update(entry.snapshot for entry in self.visible_aliases(guild,destination=destination,member=member))
        return all(tuple(item) in visible for item in request.identity_snapshot)
