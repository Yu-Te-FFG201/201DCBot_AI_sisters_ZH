import unittest

from bot.services.ambiguous_target import has_ambiguous_personal_insult


class AmbiguousPersonalInsultTests(unittest.TestCase):
    def test_detects_unnamed_people_described_with_personal_insults(self):
        for text in (
            '到底是哪個白痴放錯了道具？',
            '哪位智障又亂改了？',
            '那個笨蛋是誰啊？',
            '他根本就是個白癡',
            '他好白痴喔',
            '那個人到底是不是笨蛋啊？',
            '她們簡直就是蠢貨。',
            '他這個混蛋拿走東西了',
        ):
            with self.subTest(text=text):
                self.assertTrue(has_ambiguous_personal_insult(text))

    def test_leaves_context_free_exclamations_and_technical_criticism_alone(self):
        for text in (
            '白痴喔',
            '靠，又卡了！',
            '這個白癡介面要怎麼改？',
            '那個白癡介面要怎麼改？',
            '那個白癡 API 為什麼一直回 400？',
            '這個設定有點笨蛋',
            '他說測試很白癡，設定又壞了',
            '我在查哪個智障人士的輔具申請規定適用',
            '你知道哪位群友整理了道具嗎？',
        ):
            with self.subTest(text=text):
                self.assertFalse(has_ambiguous_personal_insult(text))

    def test_requires_same_person_and_does_not_match_self_or_negation(self):
        for text in (
            '他沒出聲。那次是我太笨蛋了',
            '他做完了；我是白痴嗎？',
            '他不是白痴，不要亂罵',
            '他們叫我白痴',
            '其實那個白癡就是我啦！',
            '那個笨蛋是我本人。',
        ):
            with self.subTest(text=text):
                self.assertFalse(has_ambiguous_personal_insult(text))

    def test_ignores_copied_quotes_but_checks_the_speakers_own_words(self):
        for text in (
            '有人說「哪個笨蛋寫的？」',
            '他引了『哪個白癡』這句',
            '> 哪個智障又弄壞了？\n這是上一則訊息的原文。',
            '>>> 有人貼了這段對話\n他是個白癡',
            '```\n哪個笨蛋弄壞的？\n```',
            '把 `那個笨蛋` 當搜尋字詞',
        ):
            with self.subTest(text=text):
                self.assertFalse(has_ambiguous_personal_insult(text))
        self.assertTrue(has_ambiguous_personal_insult('> 剛才看到一台機器\n那個人根本就是個白痴。'))
