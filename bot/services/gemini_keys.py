"""Gemini key selection with persistent, project-aware backoff."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from hashlib import sha256
import os
import re
from time import time
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class KeySpec:
    secret: str = field(repr=False)
    group: str = 'shared'

    @property
    def id(self):
        return sha256(self.secret.encode()).hexdigest()[:24]


def load_key_specs(env=None):
    env = os.environ if env is None else env
    raw = env.get('GEMINI_API_KEYS', '').strip() or env.get('GEMINI_API_KEY', '').strip()
    keys = re.split(r'[,;\s]+', raw) if raw else []
    groups_raw = env.get('GEMINI_API_KEY_GROUPS', '').strip()
    groups = re.split(r'[,;\s]+', groups_raw) if groups_raw else ['shared'] * len(keys)
    if len(groups) != len(keys) or any(not re.fullmatch(r'[A-Za-z0-9_-]{1,40}', g) for g in groups):
        raise ValueError('GEMINI_API_KEY_GROUPS must match the key count and use short alphanumeric group names')
    unique = {}
    for secret, group in zip(keys, groups):
        if secret in unique and unique[secret].group != group:
            raise ValueError('A Gemini key cannot belong to multiple quota groups')
        unique[secret] = KeySpec(secret, group)
    return list(unique.values())


class KeyPoolUnavailable(ValueError):
    """Safe user-facing message; never includes credentials."""


class GeminiKeyPool:
    def __init__(self, connection, specs, *, clock=time, allow_empty=False):
        self.connection, self.clock = connection, clock
        specs = [KeySpec(specs)] if isinstance(specs, str) else specs
        self.specs = list({s.id:s for s in specs if s.secret.strip()}.values())
        if not self.specs and not allow_empty:
            raise ValueError('No Gemini API keys configured')
        connection.executescript('''
            CREATE TABLE IF NOT EXISTS gemini_key_state (
                key_id TEXT PRIMARY KEY, cooldown_until REAL NOT NULL DEFAULT 0,
                disabled INTEGER NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0,
                reason TEXT NOT NULL DEFAULT '', last_selected REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS gemini_key_groups (
                group_id TEXT PRIMARY KEY, cooldown_until REAL NOT NULL, reason TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS gemini_key_requests (
                request_id INTEGER PRIMARY KEY, key_id TEXT NOT NULL, group_id TEXT NOT NULL,
                status INTEGER, error TEXT
            );
        ''')
        with connection:
            for spec in self.specs:
                connection.execute('INSERT OR IGNORE INTO gemini_key_state(key_id) VALUES (?)', (spec.id,))

    def snapshot(self):
        now = self.clock()
        rows = []
        for index, spec in enumerate(self.specs, 1):
            until, disabled, failures, reason, selected = self.connection.execute(
                'SELECT cooldown_until,disabled,failures,reason,last_selected FROM gemini_key_state WHERE key_id=?',
                (spec.id,),
            ).fetchone()
            group = self.connection.execute('SELECT cooldown_until,reason FROM gemini_key_groups WHERE group_id=?',
                                            (spec.group,)).fetchone()
            if group and group[0] > until and not disabled:
                until, reason = group
            state = 'disabled' if disabled else 'cooldown' if until > now else 'available'
            rows.append(dict(name=f'Key {index}', group=spec.group, state=state,
                             remaining=max(0, int(until-now+0.999)), reason=reason,
                             failures=failures, last_selected=selected))
        return rows

    def choose(self, excluded=()):
        if not self.specs:
            raise KeyPoolUnavailable('Gemini 尚未設定金鑰；本次沒有發送請求。')
        rows = self.snapshot()
        available = [i for i,r in enumerate(rows) if r['state']=='available' and self.specs[i].id not in excluded]
        if not available:
            waits = [r['remaining'] for r in rows if r['state']=='cooldown']
            if waits:
                raise KeyPoolUnavailable(f'Gemini 金鑰池正在冷卻，約 {min(waits)} 秒後可再試；本次沒有發送請求。')
            raise KeyPoolUnavailable('Gemini 金鑰目前皆已停用，請管理者檢查金鑰與 API 權限；本次沒有發送請求。')
        index = min(available, key=lambda i: (rows[i]['last_selected'], i))
        spec = self.specs[index]
        with self.connection:
            # Monotonic tie-break also works when several batches start in the same clock tick.
            selected = max(self.clock(), max(r['last_selected'] for r in rows)+0.000001)
            self.connection.execute('UPDATE gemini_key_state SET last_selected=? WHERE key_id=?', (selected,spec.id))
        return spec

    def reserve(self, request_id, spec):
        with self.connection:
            self.connection.execute('DELETE FROM gemini_key_requests WHERE request_id NOT IN (SELECT id FROM requests)')
            self.connection.execute('INSERT INTO gemini_key_requests(request_id,key_id,group_id) VALUES (?,?,?)',
                                    (request_id,spec.id,spec.group))

    def finish(self, request_id, spec, response=None, *, network=False):
        now = self.clock()
        status = response.status_code if response is not None else None
        failures = self.connection.execute('SELECT failures FROM gemini_key_state WHERE key_id=?',(spec.id,)).fetchone()[0]
        reason, delay, disabled = '', 0, False
        payload = {}
        if response is not None and status >= 400:
            try: payload = response.json()
            except (ValueError, UnicodeError): pass
        invalid = False
        details = payload.get('error', {}).get('details', []) if isinstance(payload,dict) and isinstance(payload.get('error'),dict) else []
        if not isinstance(details,list): details=[]
        invalid = any(isinstance(d,dict) and d.get('reason') in {'API_KEY_INVALID','API_KEY_EXPIRED'} for d in details)
        if status in {401,403} or invalid:
            reason, disabled = ('invalid_key' if status==401 or invalid else 'permission'), True
        elif status == 429:
            reason, delay = 'rate_limit', self.retry_delay(response, details, now, failures)
        elif network or (status is not None and (status>=500 or status in {408,409})):
            reason, delay = ('network' if network else 'server'), min(300, 30 * 2**min(failures,4))
        elif status is not None and status >= 400:
            reason = 'request'  # A bad prompt/model is not repaired by cycling keys.
        with self.connection:
            self.connection.execute('UPDATE gemini_key_requests SET status=?,error=? WHERE request_id=?',
                                    (status,reason or None,request_id))
            if disabled or delay:
                self.connection.execute('''UPDATE gemini_key_state SET cooldown_until=MAX(cooldown_until,?),
                    disabled=MAX(disabled,?),failures=failures+1,reason=? WHERE key_id=?''',
                    (now+delay if delay else 0,int(disabled),reason,spec.id))
                if status == 429:
                    self.connection.execute('''INSERT INTO gemini_key_groups VALUES (?,?,?)
                        ON CONFLICT(group_id) DO UPDATE SET cooldown_until=MAX(cooldown_until,excluded.cooldown_until),
                        reason=excluded.reason''',(spec.group,now+delay,reason))
            elif status is not None and status < 400:
                # A late successful response must not clear a concurrent failure's cooldown.
                self.connection.execute('''UPDATE gemini_key_state SET failures=0,reason=''
                    WHERE key_id=? AND disabled=0 AND cooldown_until<=?''',(spec.id,now))
        return reason

    @staticmethod
    def retry_delay(response, details, now, failures):
        hints = []
        header = response.headers.get('Retry-After','')
        try: hints.append(float(header))
        except ValueError:
            try: hints.append(parsedate_to_datetime(header).timestamp()-now)
            except (ValueError,TypeError,OverflowError): pass
        for detail in details:
            if isinstance(detail,dict):
                delay=detail.get('retryDelay','')
                if isinstance(delay,str) and re.fullmatch(r'\d+(?:\.\d+)?s',delay): hints.append(float(delay[:-1]))
        # Daily limits reset at midnight Pacific; do not probe them every minute.
        if any('perday' in str(d).lower() or 'per_day' in str(d).lower() for d in details):
            local = datetime.fromtimestamp(now,ZoneInfo('America/Los_Angeles'))
            midnight = (local+timedelta(days=1)).replace(hour=0,minute=0,second=0,microsecond=0)
            hints.append(midnight.timestamp()-now+1)
        delay = max(hints) if hints else min(3600,60*2**min(failures,6))
        return max(1,min(86400,delay))

    def status_lines(self):
        rows = self.snapshot()
        counts = {state:sum(r['state']==state for r in rows) for state in ['available','cooldown','disabled']}
        lines = [f"金鑰池：可用 {counts['available']}／冷卻 {counts['cooldown']}／停用 {counts['disabled']}（共 {len(rows)} 把）"]
        reasons={'rate_limit':'額度限制','invalid_key':'金鑰無效','permission':'權限不足','network':'連線異常','server':'服務異常'}
        for row in rows[:10]:
            state = '可用' if row['state']=='available' else f"冷卻 {row['remaining']} 秒" if row['state']=='cooldown' else '停用'
            reason = reasons.get(row['reason'],'') if row['state']!='available' else ''
            lines.append(f"• {row['name']} · {row['group']}：{state}"+(f'（{reason}）' if reason else ''))
        if len(rows)>10: lines.append(f'另有 {len(rows)-10} 把；上方統計包含全部金鑰。')
        return lines
