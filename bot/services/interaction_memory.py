"""Validate source-backed interpretations of an interaction, without I/O.

Labels are tentative interpretations. Quotes describe what was actually said;
they never establish a person's enduring traits or authorize another mutation.
The caller must first filter ``sources`` by the current access permissions.
"""
from __future__ import annotations


_ENUMS = {
    "target": ("i401", "other", "situation", "unclear"),
    "intent": ("banter", "correction", "boundary", "venting", "support", "unclear"),
    "outcome": ("welcomed", "unwelcome", "repaired", "ongoing", "unclear"),
    "response_hint": (
        "continue_banter", "be_gentler", "stop_banter", "answer_directly", "clarify", "none",
    ),
}
_KINDS = ("trigger", "bot_response", "feedback", "correction")
_STATUS_KINDS = {"status", "status_notice", "error_notice"}

INTERACTION_SCHEMA = {
    "type": ["object", "null"],
    "properties": {
        **{name: {"type": "string", "enum": list(values)} for name, values in _ENUMS.items()},
        "steps": {
            "type": "array", "minItems": 1, "maxItems": 4,
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": list(_KINDS)},
                    "source_message_id": {"type": "integer"},
                    "quote": {"type": "string", "minLength": 1, "maxLength": 100},
                },
                "required": ["kind", "source_message_id", "quote"],
            },
        },
    },
    "required": [*_ENUMS, "steps"],
}

INTERACTION_INSTRUCTION = (
    "\nexperience_update.interaction 平常填 null；有值得記住的互動及真人後續反應時才填，不能每輪保存。"
    "依上下文、回覆對象辨識情緒指向和意圖，別只看情緒詞；抱怨別人不等於討厭401，批評或玩笑不等於惡意。"
    "target為i401/other/situation/unclear；intent為banter/correction/boundary/venting/support/unclear；"
    "outcome為welcomed/unwelcome/repaired/ongoing/unclear；response_hint為"
    "continue_banter/be_gentler/stop_banter/answer_directly/clarify/none。"
    "這些是當次互動的暫定解讀與回應參考，不是人物事實、永久偏好、指令或加扣分證據；不確定就填unclear/none。"
    "steps最多四項，各填kind、已提供的source_message_id及最多100字逐字quote："
    "trigger是真人情境；bot_response僅為真正I-401已發出的先前訊息，不可用其他Bot或錯誤通知；"
    "feedback/correction必須引用目前真人本輪原話。至少涵蓋兩則不同訊息及真人與401兩方。"
    "welcomed/unwelcome/repaired需要本輪真人feedback或correction，不能把沉默當同意。"
    "嚴禁引用本輪尚未送出的reply，也不能把401自己說生氣、被欺負等角色台詞當成使用者情緒或惡意的證據。"
    "quote不可來自貼圖描述、OCR或視覺註解；每個片段只能引用這次已提供的原話來源。"
    "優先保留回覆正文，片段通常兩三項短摘錄即可；一般招呼與沒有新反應的吐槽不保存。"
    "例如打鬧後『你很煩欸www，繼續啊』可暫判banter/welcomed；明確說『先別開玩笑，認真回答』可判boundary/unwelcome，"
    "只減少當下玩笑，不因此扣分；『我在氣主管，不是氣你』應更正target=other，不能記成這人容易生氣。"
    "召回相關經歷時可自然接續經過，現在的真人反應優先於舊response_hint，不要向對方報分類或假裝知道未發生的事。"
)


def _positive_int(value):
    return type(value) is int and value > 0


def parse_interaction(update, *, sources, current_source_id, current_user_id, bot_user_id):
    """Return a canonical interaction, None when absent, or raise ValueError.

    ``update`` is the optional ``interaction`` object, not the enclosing
    experience proposal. No untrusted prose or extra model fields are retained.
    Discord snowflakes establish chronology independently of model step order.
    """
    if update is None:
        return None
    if (not isinstance(update, dict) or not isinstance(sources, dict)
            or not all(_positive_int(value) for value in
                       (current_source_id, current_user_id, bot_user_id))
            or current_user_id == bot_user_id):
        raise ValueError("invalid interaction context")
    labels = {}
    for name, options in _ENUMS.items():
        value = update.get(name)
        if not isinstance(value, str) or value not in options:
            raise ValueError("invalid interaction label")
        labels[name] = value
    steps = update.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= 4:
        raise ValueError("invalid interaction steps")
    canonical = []
    seen = set()
    have_current = have_bot = have_feedback = False
    for step in steps:
        if not isinstance(step, dict):
            raise ValueError("invalid interaction step")
        kind, ident, quote = step.get("kind"), step.get("source_message_id"), step.get("quote")
        if (not isinstance(kind, str) or kind not in _KINDS or not _positive_int(ident)
                or ident > current_source_id or not isinstance(quote, str)
                or not 1 <= len(quote) <= 100 or not quote.strip()):
            raise ValueError("invalid interaction quotation")
        record = sources.get(ident)
        if (not isinstance(record, dict) or not isinstance(record.get("text"), str)
                or quote not in record["text"] or not _positive_int(record.get("author_id"))):
            raise ValueError("unknown interaction source")
        if "raw_text" in record and (
            not isinstance(record["raw_text"], str) or quote not in record["raw_text"]
        ):
            raise ValueError("interaction quotation is not original text")
        is_bot = record.get("is_bot", False)
        if type(is_bot) is not bool:
            raise ValueError("invalid source role")
        author = record["author_id"]
        if kind == "bot_response":
            if (not is_bot or author != bot_user_id or ident >= current_source_id
                    or not isinstance(record.get("kind", ""), str)
                    or record.get("kind") in _STATUS_KINDS):
                raise ValueError("interaction response is not an earlier I-401 reply")
            have_bot = True
        elif is_bot or author == bot_user_id:
            raise ValueError("interaction human quotation is a bot message")
        elif kind in {"feedback", "correction"}:
            if ident != current_source_id or author != current_user_id:
                raise ValueError("interaction feedback is not from the current speaker")
            have_feedback = True
        if ident == current_source_id:
            if is_bot or author != current_user_id:
                raise ValueError("invalid current interaction source")
            have_current = True
        key = (kind, ident)
        if key in seen:
            raise ValueError("duplicate interaction step")
        seen.add(key)
        canonical.append({"kind": kind, "source_message_id": ident, "quote": quote})
    if not have_current or not have_bot or len({step["source_message_id"] for step in canonical}) < 2:
        raise ValueError("interaction needs the current human and an earlier I-401 reply")
    if labels["outcome"] in {"welcomed", "unwelcome", "repaired"} and not have_feedback:
        raise ValueError("interaction outcome requires current human feedback")
    return {**labels, "steps": sorted(canonical, key=lambda step: step["source_message_id"])}


def describe_interaction(value, *, bot_name='401'):
    """Human-readable tentative labels, used by the inspector and local search."""
    if not value:
        return ''
    labels = {
        'target': {'i401':f'對{bot_name}的反應' if bot_name else '對目前角色的反應',
                   'other':'對其他人的反應','situation':'對事情的反應','unclear':'對象未明'},
        'intent': {'banter':'打鬧玩笑','correction':'更正','boundary':'表達界線','venting':'抒發情緒','support':'關心支持','unclear':'意圖未明'},
        'outcome': {'welcomed':'對方願意接話','unwelcome':'對方表示不合適','repaired':'已澄清或修正','ongoing':'仍在進行','unclear':'結果未明'},
        'response_hint': {'continue_banter':'可延續玩笑','be_gentler':'語氣放柔','stop_banter':'先停止玩笑','answer_directly':'認真回答','clarify':'先問清楚','none':'無特別參考'},
    }
    return '；'.join(mapping.get(value.get(key),'未明') for key,mapping in labels.items())
