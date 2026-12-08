"""Recognize narrowly scoped personal insults in one unaddressed turn."""

import re


_QUOTED_TEXT = re.compile(
    r'```[\s\S]*?(?:```|\Z)|^[ \t]*>>>[ \t]+[\s\S]*|^[ \t]*>[ \t]+[^\r\n]*|'
    r'`[^`\r\n]*`|「[^」]*」|『[^』]*』|“[^”]*”|‘[^’]*’|"[^"\r\n]*"',
    re.MULTILINE,
)
_SPACE = r'[ \t　]*'
_PERSON_LABEL = (
    r'(?:白[痴癡]|笨蛋|智障|蠢[貨货]|混蛋|王八蛋)'
    r'(?![ \t　]*(?:人士|患者|學[生童]|学[生童]|兒童|儿童|輔具|辅具|服務|服务|一詞|一词|這個詞|这个词|'
    r'介面|界面|設[定計]|设[定计]|按鈕|按钮|程式(?![員员])|系統|系统|[Aa][Pp][Ii]))'
)
_UNNAMED = r'(?:[哪那](?:一)?[個个位]|某[個个位])'
_SELF_IDENTIFIED = (
    r'(?:就|其實|其实)?是我(?:們|们|本人)?'
    r'(?:[啊啦喔哦吧嘛呀呢耶])?(?=$|[\s，,。！？!?；;、])'
)
_INDEFINITE_LABEL = re.compile(rf'{_UNNAMED}{_SPACE}{_PERSON_LABEL}(?!{_SPACE}{_SELF_IDENTIFIED})')
_THIRD_PERSON = r'(?:(?<![其吉])[他她](?:們|们)?|[那哪](?:一)?[個个位](?:人|傢伙|家伙))'
_MODIFIERS = rf'(?:(?:到底|簡直|简直|根本|真的|真|實在|实在|好像){_SPACE}){{0,2}}'
_DESCRIPTION = r'(?:就是|是不是|是|算是|像是|很|太|好|有點|有点|這[個个]|这[個个])'
_UNNAMED_DESCRIPTION = re.compile(
    rf'{_THIRD_PERSON}{_SPACE}{_MODIFIERS}{_DESCRIPTION}{_SPACE}(?:(?:一)?[個个]{_SPACE})?{_PERSON_LABEL}'
)


def has_ambiguous_personal_insult(text: str) -> bool:
    """Match a personal label attached to an unnamed third party in authored text."""
    authored = _QUOTED_TEXT.sub('\n', text)
    return bool(_INDEFINITE_LABEL.search(authored) or _UNNAMED_DESCRIPTION.search(authored))
