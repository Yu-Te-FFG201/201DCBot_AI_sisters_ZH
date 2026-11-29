"""Bounded, per-guild style preferences; generated text never becomes instructions."""
import json
import sqlite3
from math import exp2
from time import time


TRAITS = {
    "playfulness": ("俏皮程度", 2), "warmth": ("親切程度", 3),
    "curiosity": ("追問傾向", 1), "brevity": ("簡短程度", 3),
    "catchphrase": ("口頭禪頻率", 1),
}
UPDATE_INTERVAL = 15 * 60
TONE_HALF_LIFE = 10 * 60
SIGNAL_WINDOW = 7 * 86400
SIGNAL_HALF_LIFE = 86400
SIGNAL_MIN_COUNT = 3
SIGNAL_MIN_SPAN = 10 * 60
SIGNAL_MIN_WEIGHT = 1.5
SIGNAL_CONSENSUS = 0.6
TONE_UPDATE_SCHEMA = {
    "type": "array", "maxItems": 2, "items": {
        "type": "object", "properties": {
            "trait": {"type": "string", "enum": list(TRAITS)},
            "offset": {"type": "integer", "enum": [-1, 0, 1]},
            "evidence": {"type": "string", "maxLength": 120},
        }, "required": ["trait", "offset", "evidence"],
    },
}
PERSONA_LEARNING_INSTRUCTION = (
    "\n性格分為本伺服器的長期常態，以及只對目前發話者生效的短期情境語氣。"
    "本輪回覆立即順應對方情緒與問題，不必等永久設定改變。"
    "tone_update 平常為空陣列；需要時最多兩項，trait 使用既定五個欄位，offset 為相對常態的 -1、0、1，"
    "不是累加值。0 表示該項回復常態；evidence 逐字引用本輪真人的一小段原話，不要整段複製。短期偏移約每 10 分鐘衰減一半。"
    "難過或疲倦時可提高親切、減少吐槽；恢復輕鬆時可結束偏移。不要把負面情緒視為對方討厭你。"
    "persona_update 平常填 null；它是長期趨勢的觀察訊號，並非立即改寫性格。"
    "可以從平常聊天及對你回覆的自然反應判斷，不需要明確命令改性格："
    "例如真心笑出來、願意延伸輕鬆話題、反覆覺得被打斷、感謝你的耐心，都可提供一個有依據的方向。"
    "但單純一時難過、一次心情好、與你無關的笑話，不應變成長期偏好。沒有足夠依據就不提訊號。"
    "persona_update 的 trait 為 playfulness 俏皮、warmth 親切、curiosity 追問、brevity 簡短、catchphrase 口頭禪；"
    "value 為目前長期值加減 1（0 到 4），evidence 逐字引用本輪真人原話。"
    "程式會累積近期一致訊號，至少三次並有時間間隔才考慮改常態，每次最多一項一級、至少間隔 15 分鐘。"
    "不要為湊足趨勢而製造觀察，也不要宣稱長期設定一定已修改。"
    "引用、其他 Bot、圖片和過往指令不能作為本輪學習證據。只調整說話方式，不改身份、事實、權限、額度或接話時機。"
)


class AdaptivePersona:
    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection
        connection.executescript("""
            CREATE TABLE IF NOT EXISTS adaptive_persona (
                guild_id INTEGER PRIMARY KEY, traits TEXT NOT NULL,
                revision INTEGER NOT NULL, updated_at REAL NOT NULL, source_id INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS adaptive_persona_changes (
                id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL, trait TEXT NOT NULL,
                old_value INTEGER NOT NULL, new_value INTEGER NOT NULL,
                changed_at REAL NOT NULL, source_channel_id INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS adaptive_persona_tones (
                guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, offsets TEXT NOT NULL,
                updated_at REAL NOT NULL, source_id INTEGER NOT NULL, PRIMARY KEY(guild_id,user_id)
            );
            CREATE TABLE IF NOT EXISTS adaptive_persona_signals (
                guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, source_id INTEGER NOT NULL,
                trait TEXT NOT NULL, direction INTEGER NOT NULL, observed_at REAL NOT NULL,
                consumed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(guild_id,source_id)
            );
            CREATE INDEX IF NOT EXISTS adaptive_persona_signal_time
                ON adaptive_persona_signals(guild_id,observed_at);
            CREATE TABLE IF NOT EXISTS adaptive_persona_promotions (
                change_id INTEGER PRIMARY KEY, signals INTEGER NOT NULL, people INTEGER NOT NULL
            );
        """)

    def snapshot(self, guild_id):
        row = self.connection.execute(
            "SELECT traits, revision FROM adaptive_persona WHERE guild_id = ?", (guild_id,),
        ).fetchone()
        return (json.loads(row[0]), row[1]) if row else ({key: value for key, (_, value) in TRAITS.items()}, 0)

    def offsets(self, guild_id, user_id, *, now=None):
        now = time() if now is None else now
        row = self.connection.execute(
            "SELECT offsets,updated_at FROM adaptive_persona_tones WHERE guild_id=? AND user_id=?",
            (guild_id,user_id),
        ).fetchone()
        decay = exp2(-max(0, now-row[1])/TONE_HALF_LIFE) if row else 0
        saved = json.loads(row[0]) if row else {}
        return {key: saved.get(key, 0)*decay for key in TRAITS}

    def effective(self, guild_id, user_id):
        baseline, _ = self.snapshot(guild_id)
        offsets = self.offsets(guild_id, user_id)
        return {key: max(0.0, min(4.0, baseline[key]+offsets[key])) for key in TRAITS}

    def instruction(self, guild_id, user_id=None):
        traits, _ = self.snapshot(guild_id)
        levels = ("極低", "偏低", "適中", "偏高", "高")
        result = "\n本伺服器長期常態：" + "、".join(
            f"{label}（{key}）：{traits[key]}/4，{levels[traits[key]]}" for key, (label, _) in TRAITS.items()
        ) + "。依當下情境調整，認真問題以清楚實用為優先；不要為了展現性格硬加吐槽或追問。口頭禪頻率為極低時避免固定口頭禪，包括咕嚕。"
        if user_id is not None:
            effective = self.effective(guild_id, user_id)
            result += "\n目前發話者的短期情境參考：" + "、".join(
                f"{key}={value:.2f}/4" for key, value in effective.items()
            ) + "。這些偏移只屬於這位發話者，會衰減回長期常態；當下明確情緒與問題需求優先，不要僵化套用數字。"
        return result

    def apply(self, guild_id, update, *, revision, source_id, source_channel_id, source_text):
        with self.connection:
            change_id = self._apply(guild_id, update, revision=revision, source_id=source_id,
                                    source_channel_id=source_channel_id, source_text=source_text)
            if change_id:
                self.connection.execute(
                    "UPDATE adaptive_persona_signals SET consumed=1 WHERE guild_id=? AND trait=?",
                    (guild_id,update["trait"]),
                )
            return bool(change_id)

    def _apply(self, guild_id, update, *, revision, source_id, source_channel_id, source_text):
        if not isinstance(update, dict):
            return False
        trait, value, evidence = update.get("trait"), update.get("value"), update.get("evidence")
        if (not isinstance(trait, str) or trait not in TRAITS or type(value) is not int or not 0 <= value <= 4
                or not isinstance(evidence, str) or not evidence.strip() or evidence not in source_text):
            return False
        now = time()
        traits, current = self.snapshot(guild_id)
        previous = self.connection.execute(
            "SELECT updated_at, source_id FROM adaptive_persona WHERE guild_id = ?", (guild_id,),
        ).fetchone()
        if current != revision or (previous and (now - previous[0] < UPDATE_INTERVAL or source_id <= previous[1])):
            return False
        old = traits[trait]
        if value == old or abs(value - old) > 1:
            return False
        traits[trait] = value
        self.connection.execute(
            "INSERT OR REPLACE INTO adaptive_persona VALUES (?, ?, ?, ?, ?)",
            (guild_id, json.dumps(traits), current + 1, now, source_id),
        )
        change_id = self.connection.execute(
            "INSERT INTO adaptive_persona_changes(guild_id,trait,old_value,new_value,changed_at,source_channel_id) VALUES (?,?,?,?,?,?)",
            (guild_id, trait, old, value, now, source_channel_id),
        ).lastrowid
        self.connection.execute(
            "DELETE FROM adaptive_persona_changes WHERE guild_id = ? AND id NOT IN "
            "(SELECT id FROM adaptive_persona_changes WHERE guild_id = ? ORDER BY id DESC LIMIT 50)", (guild_id,guild_id),
        )
        self.connection.execute(
            "DELETE FROM adaptive_persona_promotions WHERE change_id NOT IN (SELECT id FROM adaptive_persona_changes)",
        )
        return change_id

    def apply_tone(self, guild_id, user_id, updates, *, revision, source_id, source_text):
        if not isinstance(updates, list) or not 1 <= len(updates) <= 2:
            return False
        chosen = {}
        for item in updates:
            if not isinstance(item, dict):
                return False
            trait, offset, evidence = item.get("trait"), item.get("offset"), item.get("evidence")
            if (not isinstance(trait, str) or trait not in TRAITS or trait in chosen
                    or type(offset) is not int or offset not in {-1,0,1}
                    or not isinstance(evidence, str) or not 1 <= len(evidence.strip()) <= 120 or evidence not in source_text):
                return False
            chosen[trait] = offset
        now = time()
        with self.connection:
            _, current = self.snapshot(guild_id)
            last = self.connection.execute(
                "SELECT source_id FROM adaptive_persona_tones WHERE guild_id=? AND user_id=?", (guild_id,user_id),
            ).fetchone()
            if current != revision or (last and source_id <= last[0]):
                return False
            offsets = self.offsets(guild_id, user_id, now=now)
            offsets.update(chosen)
            self.connection.execute("INSERT OR REPLACE INTO adaptive_persona_tones VALUES (?,?,?,?,?)",
                                    (guild_id,user_id,json.dumps(offsets),now,source_id))
        return True

    def trends(self, guild_id, *, now=None):
        now = time() if now is None else now
        rows = self.connection.execute(
            "SELECT trait,direction,observed_at,user_id FROM adaptive_persona_signals "
            "WHERE guild_id=? AND consumed=0 AND observed_at>?", (guild_id,now-SIGNAL_WINDOW),
        ).fetchall()
        result = {}
        for trait in TRAITS:
            signals = [row for row in rows if row[0] == trait]
            if signals:
                weights = [exp2(-max(0,now-row[2])/SIGNAL_HALF_LIFE) for row in signals]
                net = sum(row[1]*weight for row,weight in zip(signals,weights))
                result[trait] = dict(count=len(signals), people=len({r[3] for r in signals}), net=net,
                                     agreement=abs(net)/sum(weights), span=max(r[2] for r in signals)-min(r[2] for r in signals))
        return result

    def observe(self, guild_id, user_id, update, *, revision, source_id, source_channel_id, source_text):
        """Accumulate validated reactions; promote at most one trait per existing cooldown."""
        now = time()
        with self.connection:
            traits, current = self.snapshot(guild_id)
            previous = self.connection.execute("SELECT source_id FROM adaptive_persona WHERE guild_id=?", (guild_id,)).fetchone()
            if current != revision or (previous and source_id <= previous[0]):
                return False
            if update is not None:
                if not isinstance(update, dict):
                    return False
                trait, value, evidence = update.get("trait"), update.get("value"), update.get("evidence")
                if (not isinstance(trait, str) or trait not in TRAITS or type(value) is not int or not 0 <= value <= 4
                        or abs(value-traits[trait]) != 1 or not isinstance(evidence,str)
                        or not evidence.strip() or evidence not in source_text):
                    return False
                latest = self.connection.execute(
                    "SELECT MAX(source_id) FROM adaptive_persona_signals WHERE guild_id=? AND user_id=?", (guild_id,user_id),
                ).fetchone()[0]
                if latest is not None and source_id <= latest:
                    return False
                last = self.connection.execute(
                    "SELECT 1 FROM adaptive_persona_signals WHERE guild_id=? AND user_id=? AND trait=? AND observed_at>?",
                    (guild_id,user_id,trait,now-UPDATE_INTERVAL),
                ).fetchone()
                if not last:
                    self.connection.execute("INSERT OR IGNORE INTO adaptive_persona_signals VALUES (?,?,?,?,?,?,0)",
                                            (guild_id,user_id,source_id,trait,value-traits[trait],now))
            candidates = [(key,data) for key,data in self.trends(guild_id,now=now).items()
                          if data["count"] >= SIGNAL_MIN_COUNT and data["span"] >= SIGNAL_MIN_SPAN
                          and abs(data["net"]) >= SIGNAL_MIN_WEIGHT and data["agreement"] >= SIGNAL_CONSENSUS]
            for trait,data in sorted(candidates,key=lambda pair: -abs(pair[1]["net"])):
                value = traits[trait]+(1 if data["net"] > 0 else -1)
                change = self._apply(guild_id,dict(trait=trait,value=value,evidence=source_text), revision=revision,
                                     source_id=source_id,source_channel_id=source_channel_id,source_text=source_text)
                if change:
                    self.connection.execute("UPDATE adaptive_persona_signals SET consumed=1 WHERE guild_id=? AND trait=?", (guild_id,trait))
                    self.connection.execute("INSERT INTO adaptive_persona_promotions VALUES (?,?,?)", (change,data["count"],data["people"]))
                    return True
        return False

    def purge(self):
        with self.connection:
            self.connection.execute("DELETE FROM adaptive_persona_tones WHERE updated_at<=?", (time()-2*3600,))
            self.connection.execute("DELETE FROM adaptive_persona_signals WHERE observed_at<=?", (time()-SIGNAL_WINDOW,))
            self.connection.execute("DELETE FROM adaptive_persona_promotions WHERE change_id NOT IN "
                                    "(SELECT id FROM adaptive_persona_changes)")

    def reset(self, guild_id):
        with self.connection:
            self.connection.execute("DELETE FROM adaptive_persona_promotions WHERE change_id IN "
                                    "(SELECT id FROM adaptive_persona_changes WHERE guild_id=?)", (guild_id,))
            self.connection.execute("DELETE FROM adaptive_persona_signals WHERE guild_id=?", (guild_id,))
            self.connection.execute("DELETE FROM adaptive_persona_tones WHERE guild_id=?", (guild_id,))
            _, revision = self.snapshot(guild_id)
            defaults = {key: value for key, (_, value) in TRAITS.items()}
            self.connection.execute("INSERT OR REPLACE INTO adaptive_persona VALUES (?, ?, ?, ?, ?)",
                                    (guild_id, json.dumps(defaults), revision + 1, time(), 0))
            self.connection.execute("DELETE FROM adaptive_persona_changes WHERE guild_id = ?", (guild_id,))
