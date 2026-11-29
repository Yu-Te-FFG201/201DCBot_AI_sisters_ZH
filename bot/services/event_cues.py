"""Recognize explicit group event facts without spending a model request."""

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Literal, TypedDict


class EventCues(TypedDict, total=False):
    title: str
    time: str
    place: str
    status: Literal["cancelled", "completed"]
    correction: bool
    new_session: bool


_NUMBER = r"(?:[0-9]{1,2}|[零〇一二兩三四五六七八九十]{1,3})"
_DATE = (
    r"(?:(?:下下|下|本|這|今|上)?(?:禮拜|星期|[週周])[一二三四五六日天1-7]"
    r"|這[週周]末|週末|周末|今天|明天|後天|今晚|明晚"
    r"|[0-9]{4}[-/][0-9]{1,2}[-/][0-9]{1,2}|[0-9]{1,2}[/][0-9]{1,2}"
    rf"|{_NUMBER}月{_NUMBER}[日號])"
)
_DAYPART = r"(?:凌晨|清晨|早上|上午|中午|午後|下午|傍晚|晚上|晚間|夜間)"
_CLOCK = rf"(?:[0-2]?[0-9][:：][0-5][0-9]|{_NUMBER}[點時](?:半|鐘|{_NUMBER}分)?)"
_TIME = re.compile(rf"(?:(?:{_DATE}\s*)?(?:{_DAYPART}\s*)?{_CLOCK}|{_DATE})")
_TIME_PARTS = re.compile(rf"(?P<date>{_DATE})?\s*(?P<daypart>{_DAYPART})?\s*(?P<clock>{_CLOCK})?")
_EVENT = re.compile(r"開團|團練|練團|排練|聚餐|桌遊|會議|開會|聚會|開黑")
_CORRECTION = re.compile(r"改(?:到|成|為|在)|(?:提早到|提前到|延後到|延後至|延到|挪到|移到|換到|更正)")
_TIME_LABEL = re.compile(r"(?:開團|集合|出發|活動|團練|排練|聚餐|桌遊|會議)?時間\s*(?:是|為|定在|訂在|[：:]|改)")
_PLACE_LABEL = re.compile(
    r"(?:集合地點|集合點|開團地點|碰頭地點|出發地點|活動地點|聚餐地點|會議地點|(?<![哪何])地點|場地)"
    r"\s*(?:改(?:到|成|為|在)|換到|更正為|是|在|為|訂在|定在|[：:])\s*(.+)"
)
_PLACE_BEFORE_ACTION = re.compile(r"(?:改到|改成|改在|換到|移到|在|到)\s*([^：:]+?)\s*(?:集合|碰頭|會合)")
_PLACE_AFTER_ACTION = re.compile(r"(?:集合|碰頭|會合)\s*(?:改到|改成|換到|在|到)\s*(.+)")
_VENUE_SUFFIX = r"(?:橋|車站|公園|碼頭|廣場|門口|出口|教室|語音房|大廳|餐廳|包廂|頻道|場館|操場|入口|市集|書店|茶館|酒吧)"
_MOVED_PLACE = re.compile(
    rf"(?:改到|改成|改為|改在|換到|移到)\s*(.+?{_VENUE_SUFFIX})\s*[喔哦囉啦]?$"
)
_BARE_VENUE = re.compile(
    rf"^([^：:]+?{_VENUE_SUFFIX})\s*(?:集合|碰頭|會合)\s*[喔哦囉啦]?$"
)
_TENTATIVE = re.compile(
    r"可能|也許|或許|應該|大概|暫定|沒確定|不確定|未確定|還沒|還未|再看看|我猜|"
    r"要不要|可不可以|能不能|可以嗎|好不好|是不是|請問|哪裡|哪邊|在哪|幾點|何時|"
    r"不一定|如果|假如|假設|能改|可改|想改|建議|提議|打算|要改|原本|本來|例如|比方|待定|未定|"
    r"(?:不用|不應|不能|不會|不想|不要|別|勿|沒辦法|尚未|並未)(?:再|先)?(?:改|換|移|挪|延|提早|提前)|"
    r"[嗎嘛吧]$"
)
_SENTENCE = re.compile(r"[^。！？!?；;\n]+[！？!?]?")
_CLAUSE_SEPARATOR = re.compile(r"[，,、]+")
_EVENT_ALIASES = {"練團": "團練", "開會": "會議"}
_CANCELLATION = re.compile(
    r"(?:^|宣布|正式|決定|確定|已經|已)取消"
    r"|取消(?:了|掉)?(?:大家)?(?:不用來|不用集合|不用等|不用去了)?[喔哦囉啦]?$"
)
_NEGATED_CANCELLATION = re.compile(r"不(?:會|用|要|想)?取消|沒(?:有)?取消|未取消|別取消|勿取消")
_GENERIC_EVENT = re.compile(r"集合|活動|行程")
_COMPLETION = re.compile(
    r"^\s*(?:(?:都|也)\s*)?(?:(?:已經|已|正式|順利)\s*)?"
    r"(?:結束|完成|打完|散場)(?:了|啦|囉|喔|哦)?(?:\s*$|\s*[（(])"
)
_PRIVATE = re.compile(
    r"私[訊信聊]|私下|保密|(?:不要|不能|請勿|別)公開|密碼|驗證碼|住址|個資|電話(?:號碼|是|[：:])|api\s*key",
    re.IGNORECASE,
)


def merge_event_time(previous: str, update: str) -> str:
    """Inherit an unchanged date/daypart when only the clock is corrected."""
    old = _TIME_PARTS.fullmatch(previous.strip())
    new = _TIME_PARTS.fullmatch(update.strip())
    if not old or not new or new["date"] or not new["clock"]:
        return update
    daypart = new["daypart"]
    if not daypart and not re.search(r"[:：]", new["clock"]):
        daypart = old["daypart"]
    return f"{old['date'] or ''}{daypart or ''}{new['clock']}"


def extract_event_cues(text: str) -> EventCues | None:
    """Return literal event fields from definite statements, including bare corrections."""
    if _PRIVATE.search(text):
        return None
    result: EventCues = {"correction": False}
    titles: set[str] = set()
    for sentence in _SENTENCE.findall(text):
        if sentence.rstrip().endswith(("？", "?")):
            continue
        saw_event = False
        for raw_clause in _CLAUSE_SEPARATOR.split(sentence.rstrip("！!")):
            clause = raw_clause.strip()
            if not clause or _TENTATIVE.search(clause):
                continue
            correction = _CORRECTION.search(clause)
            event = _EVENT.search(clause)
            subject = event or _GENERIC_EVENT.search(clause)
            bare_following_time = saw_event and _TIME.fullmatch(clause.rstrip("喔哦囉啦").strip())
            saw_event = saw_event or bool(event)
            if "取消" in clause:
                if subject and (
                    _CANCELLATION.search(clause) and not _NEGATED_CANCELLATION.search(clause)
                ):
                    result["status"] = "cancelled"
                    result["correction"] = True
                    if event:
                        title = event.group()
                        titles.add(_EVENT_ALIASES.get(title, title))
                continue
            if subject and _COMPLETION.search(clause[subject.end():]):
                result["status"] = "completed"
                result["correction"] = True
                if event:
                    title = event.group()
                    titles.add(_EVENT_ALIASES.get(title, title))
                continue
            time_label = _TIME_LABEL.search(clause)
            if event or time_label or correction or bare_following_time:
                time_start = correction.end() if correction else time_label.end() if time_label else 0
                clock = _TIME.search(clause, time_start)
                if clock:
                    literal = clock.group().strip()
                    result["time"] = merge_event_time(result.get("time", ""), literal) if correction else literal
            venue = (
                _PLACE_LABEL.search(clause) or _PLACE_BEFORE_ACTION.search(clause)
                or _PLACE_AFTER_ACTION.search(clause) or _MOVED_PLACE.search(clause) or _BARE_VENUE.search(clause)
            )
            if venue:
                place = venue[1].strip().rstrip("喔唷哦囉啦").strip()
                if place.endswith(("集合", "碰頭")):
                    place = place[:-2].rstrip()
                if (
                    1 <= len(place) <= 60 and not _TIME.search(place)
                    and not _CORRECTION.search(place) and not place.startswith(("http", "@", "<@"))
                ):
                    result["place"] = place
            if event:
                title = event.group()
                titles.add(_EVENT_ALIASES.get(title, title))
            if correction:
                result["correction"] = True
    if len(titles) > 1 or not any(field in result for field in ("time", "place", "status")):
        return None
    if titles:
        result["title"] = next(iter(titles))
    if explicit_new_session(text):
        result["new_session"] = True
    if "status" in result:
        result.pop("time", None)
        result.pop("place", None)
    return result


_NEW_SESSION = re.compile(r"另(?:外)?(?:再)?(?:開|辦|安排|一(?:場|團))|新(?:的|一)?(?:場|團|活動)|下一(?:場|團)|再(?:開|辦|約|揪)(?:一(?:場|團))?")


def explicit_new_session(text: str) -> bool:
    """Only affirmative source text may distinguish a new session, not model guesses."""
    if _PRIVATE.search(text) or re.search(r'轉述|他說|她說|聽說|引用|[「」『』“”"]',text):
        return False
    return any(_NEW_SESSION.search(clause) and not _TENTATIVE.search(clause)
               and not re.search(r'(?:不(?:是|會|用|要|想|能|再)?|沒(?:有)?(?:要)?|別|勿|取消|並非).{0,12}(?:另|新|開|辦|約|揪)',clause)
               and not clause.rstrip().endswith(('?', '？'))
               for clause in _SENTENCE.findall(text))


def event_date_from_text(value: str, timestamp: float) -> str:
    """Resolve supported explicit dates using the source message's Taipei day.

    Legacy rows are never retrospectively dated; unsupported/ambiguous text stays empty.
    """
    day = datetime.fromtimestamp(timestamp, ZoneInfo('Asia/Taipei')).date()
    full = re.search(r'(?<![0-9])([0-9]{4})[-/]([0-9]{1,2})[-/]([0-9]{1,2})(?![0-9])', value)
    try:
        if full:
            return day.replace(year=int(full[1]), month=int(full[2]), day=int(full[3])).isoformat()
        short = re.search(r'(?<![0-9])([0-9]{1,2})(?:/|月)([0-9]{1,2})(?:[日號])?(?![0-9])', value)
        if short:
            return day.replace(month=int(short[1]), day=int(short[2])).isoformat()
    except ValueError:
        return ''
    for word, offset in [('後天',2),('明天',1),('明晚',1),('今天',0),('今晚',0)]:
        if word in value:
            return (day+timedelta(days=offset)).isoformat()
    weekly = re.search(r'(下下|下|本|這|今|上)?(?:禮拜|星期|[週周])([一二三四五六日天1-7])',value)
    if weekly:
        weekday = '一二三四五六日'.find(weekly[2])
        if weekly[2] == '天': weekday = 6
        if weekday < 0: weekday = int(weekly[2])-1
        if weekly[1]:
            week = {'下下':2,'下':1,'本':0,'這':0,'今':0,'上':-1}[weekly[1]]
            delta = weekday-day.weekday()+7*week
        else:
            delta = (weekday-day.weekday())%7
        return (day+timedelta(days=delta)).isoformat()
    return ''


def event_date_reference(text: str, timestamp: float) -> str:
    """Use a single source-mentioned date as an instance discriminator only."""
    dates={date for match in _TIME.finditer(text)
           if (date:=event_date_from_text(match.group(),timestamp))}
    return next(iter(dates)) if len(dates)==1 else ''
