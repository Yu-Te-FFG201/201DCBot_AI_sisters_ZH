"""Per-member relationship scores, separate from interaction frequency."""
import sqlite3
import re
from difflib import SequenceMatcher
from time import time


NEGATIVE_REASONS = {"持續冒犯", "明確惡意冒犯"}
REASONS = ("友善互動", "互相幫助", "持續冒犯", "明確惡意冒犯")


def growth_required(score):
    """Qualifying positive signals needed for the next integer point."""
    if score>=100:return 0
    for upper,required in ((60,1),(75,2),(90,3),(95,5),(100,8)):
        if score<upper:return required

RELATIONSHIP_SCHEMA = {
    "type": ["object", "null"], "properties": {
        "delta": {"type": "integer", "enum": [-1, 1]},
        "reason": {"type": "string", "enum": list(REASONS)},
        "evidence": {"type": "string"},
        "strength": {"type": "string", "enum": ["normal", "important", "severe"]},
    }, "required": ["delta", "reason", "evidence"],
}
RELATIONSHIP_INSTRUCTION = (
    "\nrelationship_update 是與目前發話者的角色相處訊號，平常填 null，不能每輪都加分。"
    "delta=1只表示一次有效正向互動；高分需多次累積，真正分數由程式計算。strength可省略，預設normal；重要互助可用important，只有明確嚴重威脅或惡意羞辱才用severe。一次爭執或重複稱讚只算同一件事，不要重複提案。"
    "具體互相幫助、體諒邊界、真誠關心可提正向；一般招呼、重複稱讚或要求加分不必提案。"
    "delta=-1用於明確針對你的惡意人身羞辱、威脅，或明知你已拒絕仍持續騷擾；"
    "單次但明確惡意可用明確惡意冒犯，不必一直等持續多輪。不確定惡意時填 null。"
    "禁止為了平衡加扣分比例而硬扣。正常批評、指出錯誤、要求改進、意見不同、拒絕、負面情緒、求助不扣分。"
    "例如『你又答錯了，修一下』=null；『笨蛋，這是表情符號啦』這類更正或友善玩笑=null。"
    "『我今天心情很爛』=null；『我就是故意一直辱罵你，讓你難受』可提-1及明確惡意冒犯。"
    "evidence 必須逐字引用目前發話者本輪原話，且是本人直接表達；引用、轉述、圖片、貼圖描述和別人的話都不能評分。"
    "只影響角色語氣，不影響權限、額度、回答品質；不在正常回覆中報分數或討好對方。"
)



class ChatRelationships:
    def __init__(self, connection):
        self.connection = connection
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS chat_relationships (
                guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                score INTEGER NOT NULL CHECK(score BETWEEN 0 AND 100), revision INTEGER NOT NULL,
                updated_at REAL NOT NULL, source_id INTEGER NOT NULL,
                PRIMARY KEY(guild_id,user_id)
            );
            CREATE TABLE IF NOT EXISTS chat_relationship_changes (
                id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                delta INTEGER NOT NULL, reason TEXT NOT NULL, changed_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS chat_relationship_changes_member
                ON chat_relationship_changes(guild_id,user_id,changed_at);
        """)
        columns={r[1] for r in connection.execute('PRAGMA table_info(chat_relationship_changes)')}
        if 'signal_id' not in columns:connection.execute('ALTER TABLE chat_relationship_changes ADD COLUMN signal_id INTEGER')
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS chat_relationship_growth (
                guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,credit INTEGER NOT NULL,
                PRIMARY KEY(guild_id,user_id));
            CREATE TABLE IF NOT EXISTS chat_relationship_signals (
                id INTEGER PRIMARY KEY,guild_id INTEGER NOT NULL,user_id INTEGER NOT NULL,
                source_id INTEGER NOT NULL,proposed_delta INTEGER NOT NULL,reason TEXT NOT NULL,
                outcome TEXT NOT NULL,recorded_at REAL NOT NULL,score_before INTEGER NOT NULL,
                score_after INTEGER NOT NULL,credit_after INTEGER NOT NULL,
                UNIQUE(guild_id,user_id,source_id));
            CREATE INDEX IF NOT EXISTS chat_relationship_signal_member
                ON chat_relationship_signals(guild_id,user_id,recorded_at);
        """)

        # SQLite numeric affinity permits fractional values without rebuilding old tables.
        # Convert old pending credit once, preserving its equivalent score value.
        with connection:
            columns = {r[1] for r in connection.execute('PRAGMA table_info(chat_relationship_signals)')}
            if 'event_text' not in columns:
                connection.execute("ALTER TABLE chat_relationship_signals ADD COLUMN event_text TEXT NOT NULL DEFAULT ''")
            connection.execute("CREATE TABLE IF NOT EXISTS chat_relationship_migrations (version INTEGER PRIMARY KEY)")
            if not connection.execute('SELECT 1 FROM chat_relationship_migrations WHERE version=2').fetchone():
                for guild, user, credit in connection.execute('SELECT guild_id,user_id,credit FROM chat_relationship_growth').fetchall():
                    score = self.profile(guild, user)[0]
                    required = growth_required(score)
                    if required:
                        connection.execute('UPDATE chat_relationships SET score=? WHERE guild_id=? AND user_id=?',
                                           (min(100, score + credit / required), guild, user))
                connection.execute('UPDATE chat_relationship_growth SET credit=0')
                connection.execute('INSERT INTO chat_relationship_migrations VALUES (2)')

    def growth(self,guild_id,user_id):
        score = self.profile(guild_id, user_id)[0]
        required = growth_required(score)
        return round((score - int(score)) * required, 4), required

    def profile(self, guild_id, user_id):
        row = self.connection.execute(
            "SELECT score, revision FROM chat_relationships WHERE guild_id=? AND user_id=?", (guild_id, user_id),
        ).fetchone()
        score, revision = row if row else (50, 0)
        label = "友好" if score >= 65 else "相處融洽" if score >= 55 else "平常相處" if score >= 45 else "需要磨合"
        return score, label, revision

    def apply(self, guild_id, user_id, update, *, revision, source_id, source_text):
        if not isinstance(update,dict):return False
        delta,reason,evidence=update.get('delta'),update.get('reason'),update.get('evidence')
        if (type(delta) is not int or delta not in {-1,1} or reason not in REASONS
                or (delta==-1)!=(reason in NEGATIVE_REASONS)
                or not isinstance(source_text,str) or not isinstance(evidence,str)
                or not evidence.strip() or evidence not in source_text
                or type(source_id) is not int or source_id<=0):return False
        now=time()
        with self.connection:
            if self.connection.execute('SELECT 1 FROM chat_relationship_signals WHERE guild_id=? AND user_id=? AND source_id=?',
                                       (guild_id,user_id,source_id)).fetchone():return False
            score,_,current=self.profile(guild_id,user_id)
            credit,required=self.growth(guild_id,user_id)
            old=self.connection.execute('SELECT updated_at,source_id FROM chat_relationships WHERE guild_id=? AND user_id=?',(guild_id,user_id)).fetchone()
            outcome='accepted_progress'
            if current!=revision or (old and source_id<=old[1]):outcome='stale'
            elif old and now-old[0]<60:outcome='cooldown'
            accepted=('accepted_progress','raised','lowered')
            # Only accepted events participate; ignored repetitions cannot extend the window.
            event_text = re.sub(r"[\W_]+", "", evidence.casefold())[:500]
            recent = self.connection.execute(
                "SELECT proposed_delta,reason,event_text FROM chat_relationship_signals "
                "WHERE guild_id=? AND user_id=? AND recorded_at>? AND outcome IN (?,?,?)",
                (guild_id,user_id,now-300,*accepted)).fetchall()
            if outcome == 'accepted_progress' and any(
                prior_delta == delta and ((delta < 0 and prior_reason == reason) or
                    SequenceMatcher(None, event_text, prior_text).ratio() >= .82)
                for prior_delta, prior_reason, prior_text in recent
            ):
                outcome = 'same_event'
            positive, negative = self.budget_usage(guild_id, user_id, now=now)
            strength = update.get('strength', 'normal')
            if strength not in {'normal', 'important', 'severe'}:
                return False
            if delta > 0:
                weight = 1.0 if strength == 'important' else (.5 if reason == '互相幫助' else .25)
                amount = min(100-score, weight / required if required else 0, max(0,4-positive))
            else:
                weight = 1.0 if strength == 'severe' and reason == '明確惡意冒犯' else (.5 if reason == '持續冒犯' else .25)
                amount = -min(score, weight, max(0,4-negative))
            value=score;new_credit=credit
            if outcome == 'accepted_progress':
                if (delta > 0 and positive >= 4-1e-9) or (delta < 0 and negative >= 4-1e-9):
                    outcome='positive_budget' if delta > 0 else 'negative_budget'
                elif abs(amount) < 1e-9:
                    outcome='at_bound'
                else:
                    value=round(max(0,min(100,score+amount)),8)
                    new_credit=round((value-int(value))*(growth_required(value) or 0),4)
                    outcome='raised' if delta > 0 else 'lowered'
            signal_id=self.connection.execute('INSERT INTO chat_relationship_signals '
                '(guild_id,user_id,source_id,proposed_delta,reason,outcome,recorded_at,score_before,score_after,credit_after) '
                'VALUES (?,?,?,?,?,?,?,?,?,?)',(guild_id,user_id,source_id,delta,reason,outcome,now,score,value,new_credit)).lastrowid
            self.connection.execute('UPDATE chat_relationship_signals SET event_text=? WHERE id=?',(event_text,signal_id))
            if outcome not in accepted:return False
            self.connection.execute('INSERT OR REPLACE INTO chat_relationships VALUES (?,?,?,?,?,?)',
                                    (guild_id,user_id,value,current+1,now,source_id))
            self.connection.execute('INSERT OR REPLACE INTO chat_relationship_growth VALUES (?,?,?)',(guild_id,user_id,new_credit))
            if value!=score:
                self.connection.execute('INSERT INTO chat_relationship_changes(guild_id,user_id,delta,reason,changed_at,signal_id) VALUES (?,?,?,?,?,?)',
                                        (guild_id,user_id,value-score,reason,now,signal_id))
            self.purge()
        return True

    def budget_usage(self, guild_id, user_id, *, now=None):
        now = time() if now is None else now
        return self.connection.execute(
            "SELECT COALESCE(SUM(CASE WHEN delta>0 THEN delta ELSE 0 END),0),"
            "COALESCE(SUM(CASE WHEN delta<0 THEN -delta ELSE 0 END),0) "
            "FROM chat_relationship_changes WHERE guild_id=? AND user_id=? AND changed_at>?",
            (guild_id,user_id,now-86400)).fetchone()

    def signal_history(self,guild_id,user_id):
        return self.connection.execute('SELECT proposed_delta,outcome,recorded_at FROM chat_relationship_signals '
            'WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 5',(guild_id,user_id)).fetchall()

    def history(self, guild_id, user_id):
        return self.connection.execute(
            "SELECT delta,reason,changed_at FROM chat_relationship_changes WHERE guild_id=? AND user_id=? "
            "AND changed_at > ? ORDER BY id DESC LIMIT 5", (guild_id, user_id, time() - 90 * 86400),
        ).fetchall()

    def purge(self):
        with self.connection:
            self.connection.execute("DELETE FROM chat_relationship_changes WHERE changed_at <= ?", (time() - 90 * 86400,))
            self.connection.execute('DELETE FROM chat_relationship_signals WHERE recorded_at<=?',(time()-90*86400,))
            self.connection.execute('DELETE FROM chat_relationship_signals WHERE recorded_at<=? AND id NOT IN (SELECT id FROM chat_relationship_signals ORDER BY id DESC LIMIT 20000)',(time()-86400,))
