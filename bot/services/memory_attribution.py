"""Conservative attribution for personal facts, including omitted-subject Chinese."""
from __future__ import annotations

import re

from bot.services.chat_config import AUTO_MEMORY_SENSITIVE, AUTO_MEMORY_UNCERTAIN
from bot.services.personal_memory import MEMORY_LENGTH


MEMORY_ATTRIBUTION_PROPERTIES = {
    "subject": {"type": "string", "enum": ["self", "other", "unknown"]},
    "speech_act": {"type": "string", "enum": ["statement", "question", "quote", "hypothetical"]},
    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
}
MEMORY_ATTRIBUTION_REQUIRED = list(MEMORY_ATTRIBUTION_PROPERTIES)
MEMORY_ATTRIBUTION_INSTRUCTION = (
    "\n每筆 memories 另填 subject（self 本人／other 別人／unknown 不明）、"
    "speech_act（statement 自述／question 問句／quote 引用／hypothetical 假設）與 confidence（high／medium／low）。"
    "新增個人記憶只接受 self、statement、high，且 evidence 必須逐字來自本輪。"
    "台灣口語常省略我：『平常都喝無糖』『最愛茄子蛋』『最近在學 Python』可明確視為本人自述；"
    "不可把『他平常喝無糖』『我朋友喜歡』『你記得我喜歡什麼？』『假如我喜歡』『我說他喜歡』當本人的新事實。"
    "不要裁掉原句的他人主詞、引號或疑問／假設條件來湊證據。歸屬不明就不要儲存。"
    "rank／delete 沿用已提供記憶，不據此新增內容；rank 審核可信度時填逐字 evidence 及 confidence，明確本人確認填 self／statement，矛盾或疑點填 low／medium。"
)

_CLAUSE_BOUNDARY = re.compile(r"[\n。！？!?；;，,]")
_SENTENCE_BOUNDARY = re.compile(r"[\n。！？!?；;]")
_QUOTED = re.compile(r'「[^」]*」|『[^』]*』|“[^”]*”|‘[^’]*’|"[^"\n]*"|\x27[^\x27\n]*\x27|`[^`]*`', re.S)
_NO_SAVE = re.compile(r"(?:不要|不用|別)(?:幫我)?(?:記|存)|不(?:想|要)被記|忘掉這")
_OTHER = re.compile(
    r"(?:我(?:的)?(?:朋友|同事|家人|室友|爸|媽|哥|姊|姐|弟|妹|老婆|老公|男友|女友)|"
    r"(?<![吉其利])他(?:們)?|她(?:們)?|它(?:們)?|其他人|對方|別人|人家|群友|大家|你(?:們)?)"
)
_META_QUESTION = re.compile(r"你(?:還)?記得|記不記得|還記得|知道我|我(?:最)?(?:喜歡|愛)(?:的)?什麼|是否|是不是|有沒有|嗎(?:[呀啊呢吧～~]*)$")
_REPORTED = re.compile(r"(?:轉述|引用|例如|比方|假如|假設|如果|開玩笑|聽說)|(?:他|她|別人|朋友|同事|群友|小明|小美).{0,8}(?:說|表示|覺得)")
_SELF_HEAD = re.compile(
    r"^(?:(?:其實|嗯|嗯嗯|對|是啊|沒錯|但是|不過|但|至於|另外|順帶一提)[：:、\s]*)*"
    r"(?:(?:平常|通常|最近|目前|以前|現在|去年|今年|一直以來|從小|這陣子|上個月)[\s]*)?我"
)
_OMITTED_HEAD = re.compile(
    r"^(?:(?:其實|嗯|嗯嗯|對|是啊|沒錯|但是|不過|但|另外|順帶一提)[：:、\s]*)*"
    r"(?:平常|通常|一向|總是|一直都|最愛|喜歡|偏好|愛喝|愛吃|不愛|不喜歡|討厭|習慣|"
    r"最近(?:開始|都|在)|目前(?:都|在)|這陣子(?:都|在)|正在(?:學|練)|"
    r"去年(?:完成|開始)|今年(?:完成|開始)|現在(?:改|都))"
)
_CALL_PREFIX = re.compile(r"^\s*(?:<@!?\d+>|[@＠]?(?:[iI][\s\-－]*)?401)[\s，,、。.!！?？:：~～]*")


def _inherited_report(source, start):
    """A newline after 'someone said:' does not turn their words into self-talk."""
    prefix = source[:start]
    if '\n' not in prefix:
        return False
    previous_lines = [line.strip() for line in prefix.rsplit('\n',1)[0].splitlines() if line.strip()]
    if not previous_lines:
        return False
    previous = previous_lines[-1]
    if previous.endswith(('。','！','!','？','?','；',';')):
        return False
    if previous.endswith(('：',':')):
        return previous.rstrip('：: ') not in {'我','本人','自己'}
    return bool(_OTHER.search(previous) or _REPORTED.search(previous))


def _contexts(source: str, start: int, end: int):
    """Keep omitted prefixes and trailing punctuation that a model may crop away."""
    sentence_start = 0
    clause_start = 0
    for boundary in _SENTENCE_BOUNDARY.finditer(source, 0, start):
        sentence_start = boundary.end()
    for boundary in _CLAUSE_BOUNDARY.finditer(source, 0, start):
        clause_start = boundary.end()
    boundary = _SENTENCE_BOUNDARY.search(source, end)
    sentence_end = boundary.end() if boundary else len(source)
    clause_end_match = _CLAUSE_BOUNDARY.search(source, end)
    clause_end = clause_end_match.end() if clause_end_match else len(source)
    return source[sentence_start:sentence_end], source[clause_start:clause_end]


def validate_candidate(item: object, source_text: str) -> bool:
    """Validate a save proposal; rank/delete remain the existing store's concern.

    New omitted-subject proposals need all three high-confidence model labels AND
    a local self-description pattern. Older payloads stay compatible only with an
    explicit first-person statement. Labels never override quotes or attribution.
    """
    if not isinstance(item, dict) or item.get("action") != "save" or not isinstance(source_text, str):
        return False
    fact, evidence = item.get("fact"), item.get("evidence")
    if (not isinstance(fact, str) or not 0 < len(fact.strip()) <= MEMORY_LENGTH
            or not isinstance(evidence, str) or not 0 < len(evidence.strip()) <= 320):
        return False
    evidence = evidence.strip()
    if (evidence not in source_text or AUTO_MEMORY_UNCERTAIN.search(evidence)
            or AUTO_MEMORY_SENSITIVE.search(evidence + fact) or _NO_SAVE.search(source_text)):
        return False
    present = [name in item for name in MEMORY_ATTRIBUTION_REQUIRED]
    labelled = any(present)
    if labelled and (not all(present) or item["subject"] != "self"
                     or item["speech_act"] != "statement" or item["confidence"] != "high"):
        return False
    quoted = [(match.start(), match.end()) for match in _QUOTED.finditer(source_text)]
    for occurrence in re.finditer(re.escape(evidence), source_text):
        start, end = occurrence.span()
        if any(start < qend and end > qstart for qstart, qend in quoted):
            continue
        if _inherited_report(source_text,start):
            continue
        sentence, clause = _contexts(source_text, start, end)
        sentence = _CALL_PREFIX.sub("", sentence).strip()
        clause = _CALL_PREFIX.sub("", clause).strip(" \t，,。!！；;、")
        if (AUTO_MEMORY_UNCERTAIN.search(sentence) or _META_QUESTION.search(sentence)
                or _REPORTED.search(clause) or _OTHER.search(clause)):
            continue
        if _SELF_HEAD.match(clause):
            return True
        # An omitted subject can inherit someone else's subject from an earlier
        # comma-separated clause, so require no other speaker in that sentence.
        if labelled and not _OTHER.search(sentence) and not _REPORTED.search(sentence) and _OMITTED_HEAD.match(clause):
            return True
    return False
