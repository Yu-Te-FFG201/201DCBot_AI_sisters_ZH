import unittest
from unittest.mock import patch

from pypinyin import Style, lazy_pinyin

from bot.services.taiwan_guoyu import SPELLINGS, _accent_syllable, _pronunciation_tools, taiwan_guoyu_reading


class TaiwanGuoyuReadingTests(unittest.TestCase):
    def test_requested_reading_and_sentence(self):
        self.assertEqual(taiwan_guoyu_reading("台灣國語"), "台安狗乙")
        self.assertEqual(taiwan_guoyu_reading("台灣國語發音測試"), "台安狗乙花因臭素")
        self.assertEqual(taiwan_guoyu_reading("我說的是臺灣國語，你知道嗎？"),
                         "我搜的素臺安狗乙，你租道嗎？")

    def test_long_phrases_and_unmapped_text(self):
        self.assertEqual(taiwan_guoyu_reading("是不是老師？Hello 123！"),
                         "素不素老蘇？Hello 123！")
        self.assertEqual(taiwan_guoyu_reading(""), "")

    def test_phonological_rules_generalize_beyond_style_phrases(self):
        self.assertEqual(taiwan_guoyu_reading("發花反返房飛風福"), "花花緩緩黃灰轟湖")
        self.assertEqual(taiwan_guoyu_reading("女人去學校吃飯"), "你人氣鞋校粗幻")
        self.assertEqual(taiwan_guoyu_reading("女呂雨語玉居舉句區去取序"), "你里乙乙意雞己記七氣起戲")

    def test_same_syllables_in_other_words_are_not_phrase_specific(self):
        # More dictionary substitutions for the original example cannot pass.
        self.assertEqual(taiwan_guoyu_reading("試示事市"), "素素素素")
        self.assertEqual(taiwan_guoyu_reading("詩師獅失"), "蘇蘇蘇蘇")
        self.assertEqual(taiwan_guoyu_reading("於魚雨玉"), "移移乙意")
        self.assertEqual(taiwan_guoyu_reading("發罰法髮"), "花華法化")

    def test_style_exceptions_do_not_leak_to_all_homophones(self):
        self.assertEqual(taiwan_guoyu_reading("測試策略冊子國家"), "臭素策列冊子國家")

    def test_traditional_phrase_readings_keep_context(self):
        self.assertEqual(taiwan_guoyu_reading("銀行行長重新發行音樂"), "銀行行長叢新花行音葉")
        self.assertEqual(taiwan_guoyu_reading("银行行长重新发行音乐"), "银行行长叢新花行音葉")

    def test_only_changed_syllables_are_respelt_and_tones_are_kept(self):
        self.assertEqual(taiwan_guoyu_reading("你好我好天氣很好"), "你好我好天氣很好")
        self.assertEqual(taiwan_guoyu_reading("詩時史試字此自"), "蘇俗史素字此自")
        self.assertEqual(taiwan_guoyu_reading("帽子桌子"), "帽子鄒子")
        for reading, character in SPELLINGS.items():
            with self.subTest(reading=reading, character=character):
                self.assertEqual(lazy_pinyin(character, style=Style.TONE3), [reading])

    def test_rules_run_once_not_back_into_accent_rules(self):
        self.assertEqual(_accent_syllable("fa1"), "hua1")
        self.assertEqual(_accent_syllable("hua1"), "hua1")
        self.assertEqual(taiwan_guoyu_reading("發話說國語"), "花話搜狗乙")

    def test_protected_tokens_are_not_rewritten(self):
        text = "https://example.org/台灣 <a:台灣:123> <@123> `台灣國語` 說"
        self.assertEqual(taiwan_guoyu_reading(text),
                         "https://example.org/台灣 <a:台灣:123> <@123> `台灣國語` 搜")

    def test_fenced_code_emoji_latin_and_unknown_characters_are_preserved(self):
        text = "```py\n台灣國語發音測試\n``` 👩‍💻 abc123 日本語 あいう \U0002fa1f"
        result = taiwan_guoyu_reading(text)
        self.assertTrue(result.startswith("```py\n台灣國語發音測試\n``` 👩‍💻 abc123 "))
        self.assertTrue(result.endswith(" あいう \U0002fa1f"))

    def test_unavailable_dependency_fails_only_when_feature_used(self):
        _pronunciation_tools.cache_clear()
        self.addCleanup(_pronunciation_tools.cache_clear)
        with patch.dict("sys.modules", {"pypinyin": None}):
            self.assertEqual(taiwan_guoyu_reading("Hello 123"), "Hello 123")
            with self.assertRaisesRegex(RuntimeError, "requirements.txt"):
                taiwan_guoyu_reading("台灣國語")


if __name__ == "__main__":
    unittest.main()
