"""Exaggerated spoken spelling: pronunciation -> accent -> common characters.

This never changes the TTS engine. Research, approximations, and deliberate
style exceptions are documented in docs/taiwan-guoyu-experiment.md.
"""
from __future__ import annotations

from functools import lru_cache
import re


# User-requested spellings, not general phonological rules. In particular,
# ce4 -> chou4 and guo2 -> gou3 must not affect all homophones of 測 and 國.
STYLE_PHRASES: dict[str, str] = {
    "國語": "狗乙", "国语": "狗乙",
    "發音": "花因", "发音": "花因",
    "測試": "臭素", "测试": "臭素",
}
_STYLE = re.compile("|".join(re.escape(key) for key in sorted(STYLE_PHRASES, key=len, reverse=True)))
_PROTECTED = re.compile(
    r"```[\s\S]*?(?:```|\Z)|`[^`\n]*`|https?://[^\s<>`]+|www\.[^\s<>`]+|<[^>]+>",
    re.IGNORECASE,
)
_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U0002fa1f]+")
_SYLLABLE = re.compile(r"([a-zv]+)([1-5])\Z")

# Reviewed common spellings, not a full-Unicode reverse dictionary. Exact
# tones only: if there is no suitable character, keep the source character.
SPELLINGS: dict[str, str] = dict(item.split("=") for item in """
an1=安 an3=俺 an4=暗
hu1=呼 hu2=湖 hu3=虎 hu4=戶
hua1=花 hua2=華 hua4=化
huan1=歡 huan2=環 huan3=緩 huan4=幻
huang1=荒 huang2=黃 huang3=謊
hui1=灰 hui2=回 hui3=毀 hui4=慧
hun1=婚 hun2=魂 hun4=混
hong1=轟 hong2=紅 hong4=鬨
hou1=齁 hou2=猴 hou3=吼 hou4=後
gou1=溝 gou3=狗 gou4=夠
kou1=摳 kou3=口 kou4=扣
dou1=兜 dou3=抖 dou4=豆
tou1=偷 tou2=頭 tou4=透
lou2=樓 lou4=漏
zou1=鄒 zou3=走 zou4=奏
cou4=湊 sou1=搜 sou4=嗽
zu1=租 zu2=足 zu3=祖
cu1=粗 cu4=醋
su1=蘇 su2=俗 su4=素
za2=雜 ze2=責
zai1=災 zai3=宰 zai4=在 zei2=賊
zao1=遭 zao2=鑿 zao3=早 zao4=造
zan4=讚 zen3=怎
zang1=髒 zang4=葬 zeng1=增 zeng4=贈
zong1=宗 zong3=總 zong4=粽
zui3=嘴 zui4=最 zun1=尊
cai1=猜 cai2=才 cai3=採 cai4=菜
cao1=操 cao2=曹 cao3=草
can1=餐 can2=殘 can3=慘 can4=燦
cang1=倉 ceng2=層 ceng4=蹭
cong1=蔥 cong2=叢
cui1=催 cui4=脆
cun1=村 cun2=存 cun4=寸
cuan4=竄 ca1=擦 ce4=冊
sa1=撒 sa3=灑 sa4=薩 sai1=腮 sai4=賽
sao1=騷 sao3=掃 san1=三 san3=傘 san4=散
sen1=森 sang1=桑 sang3=嗓 sang4=喪 seng1=僧
song1=松 song3=聳 song4=送
sui1=雖 sui2=隨 sui3=髓 sui4=歲
sun1=孫 sun3=筍 suan1=酸 suan4=蒜
yi1=衣 yi2=移 yi3=乙 yi4=意
ye1=椰 ye2=爺 ye3=野 ye4=葉
yan1=煙 yan2=言 yan3=眼 yan4=燕
yin1=因 yin2=銀 yin3=引 yin4=印
ji1=雞 ji2=急 ji3=己 ji4=記
jie1=街 jie2=節 jie3=姐 jie4=借
jian1=尖 jian3=剪 jian4=見
jin1=金 jin3=緊 jin4=近
qi1=七 qi2=齊 qi3=起 qi4=氣
qie3=且 qie4=妾
qian1=千 qian2=錢 qian3=淺 qian4=欠
qin1=親 qin2=琴 qin3=寢 qin4=沁
xi1=西 xi2=席 xi3=喜 xi4=戲
xie1=些 xie2=鞋 xie3=寫 xie4=謝
xian1=仙 xian2=閒 xian3=險 xian4=線
xin1=心 xin4=信
ni2=泥 ni3=你 ni4=逆 nie1=捏 nie4=聶
li2=梨 li3=里 li4=力 lie4=列
""".split())

_F_SYLLABLES = {
    "fa": "hua", "fan": "huan", "fang": "huang", "fei": "hui",
    "fen": "hun", "feng": "hong", "fo": "hou", "fou": "hou", "fu": "hu",
}
_UNROUNDED = {
    "yu": "yi", "yue": "ye", "yuan": "yan", "yun": "yin",
    "nv": "ni", "nve": "nie", "lv": "li", "lve": "lie",
    **{initial + ending: initial + replacement
       for initial in "jqx" for ending, replacement in
       (("u", "i"), ("ue", "ie"), ("uan", "ian"), ("un", "in"))},
}


@lru_cache(maxsize=1)
def _pronunciation_tools():
    # Missing optional-feature dependencies must not break the normal TTS Cog.
    try:
        from opencc import OpenCC
        from pypinyin import Style, lazy_pinyin
    except ImportError as exc:
        raise RuntimeError("缺少近音字轉換套件，請安裝 requirements.txt 後再試。") from exc
    return OpenCC("t2s"), lazy_pinyin, Style.TONE3


def _accent_syllable(reading: str) -> str:
    match = _SYLLABLE.fullmatch(reading)
    if match is None:
        return reading
    syllable, tone = match.groups()
    if syllable in _F_SYLLABLES:
        syllable = _F_SYLLABLES[syllable]
    elif syllable in _UNROUNDED:
        syllable = _UNROUNDED[syllable]
    elif syllable == "wan":
        # Limit 灣 -> 安 to this final rather than deleting every w.
        syllable = "an"
    else:
        if syllable in {"zhi", "zi", "chi", "ci", "shi", "si"}:
            syllable = {"z": "zu", "c": "cu", "s": "su"}[syllable[0]]
        elif syllable.startswith(("zh", "ch", "sh")):
            syllable = syllable[0] + syllable[2:]
        if syllable.endswith("uo"):
            # These consonant+/o/ sounds lack ordinary Mandarin spellings;
            # /ou/ is an explicit approximation for the existing TTS engine.
            syllable = syllable[:-2] + "ou"
    return syllable + tone


@lru_cache(maxsize=2048)
def _source_readings(character: str) -> tuple[str, ...]:
    from pypinyin import Style, pinyin
    readings = pinyin(character, style=Style.TONE3, heteronym=True,
                      neutral_tone_with_five=True)[0]
    return tuple(readings)


def _convert_han(text: str) -> str:
    converter, lazy_pinyin, tone_style = _pronunciation_tools()
    # The phrase dictionary mostly uses simplified characters. Convert only
    # the lookup copy: 銀行/行長/重新/音樂 need context, not per-character guesses.
    lookup = converter.convert(text)
    if len(lookup) != len(text):
        return text
    readings = lazy_pinyin(lookup, style=tone_style, neutral_tone_with_five=True,
                           errors=lambda value: list(value))
    if len(readings) != len(text):
        return text
    # Simplification merges distinct readings, e.g. 發/髮 -> 发. A phrase
    # reading must still be possible for the actual original character.
    for index, (original, simplified) in enumerate(zip(text, lookup)):
        if original != simplified:
            possible = _source_readings(original)
            if readings[index] not in possible:
                readings[index] = possible[0]

    def convert_range(start: int, end: int) -> str:
        converted = []
        for character, reading in zip(text[start:end], readings[start:end]):
            accented = _accent_syllable(reading)
            converted.append(SPELLINGS.get(accented, character) if accented != reading else character)
        return "".join(converted)

    parts: list[str] = []
    start = 0
    for match in _STYLE.finditer(text):
        parts.append(convert_range(start, match.start()))
        parts.append(STYLE_PHRASES[match.group()])
        start = match.end()
    parts.append(convert_range(start, len(text)))
    return "".join(parts)


def taiwan_guoyu_reading(text: str) -> str:
    """Return a one-pass accent spelling, preserving non-Chinese tokens."""
    parts: list[str] = []
    start = 0
    for match in _PROTECTED.finditer(text):
        parts.append(_HAN.sub(lambda run: _convert_han(run.group()), text[start:match.start()]))
        parts.append(match.group())
        start = match.end()
    parts.append(_HAN.sub(lambda run: _convert_han(run.group()), text[start:]))
    return "".join(parts)
