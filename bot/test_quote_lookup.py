from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as Stub
import unittest

import discord

from bot.services.quote_lookup import resolve_quote_lookup


class Channel:
    id = 901

    def __init__(self, bot):
        self.guild = Stub(id=900, me=bot, get_channel_or_thread=lambda ident: self if ident == self.id else None)
        self.entries = {}
        self.reads = []
        self.no_history = set()
        self.revoke_during_history = None

    def permissions_for(self, viewer):
        return Stub(view_channel=True, read_message_history=viewer.id not in self.no_history)

    def enter(self, ident, author, text, *, parent=None, ref_channel=None, forwarded=False, at=None):
        timestamp = at or datetime(2025, 4, 15, 19, tzinfo=timezone(timedelta(hours=8))) + timedelta(seconds=ident)
        reference = None if parent is None else Stub(
            message_id=parent, channel_id=ref_channel or self.id, guild_id=self.guild.id,
            type=discord.MessageReferenceType.forward if forwarded else discord.MessageReferenceType.default,
        )
        entry = Stub(id=ident, author=author, content=text, channel=self, guild=self.guild, reference=reference,
                     created_at=timestamp, webhook_id=None)
        self.entries[ident] = entry
        return entry

    async def fetch_message(self, ident):
        self.reads.append(('fetch', ident))
        return self.entries.get(ident)

    async def history(self, *, limit, before=None, after=None, oldest_first):
        self.reads.append(('history', before.id if before else None, after.id if after else None, limit))
        entries = sorted(self.entries.values(), key=lambda entry: entry.id, reverse=not oldest_first)
        eligible = [e for e in entries if (before is None or e.id < before.id) and (after is None or e.id > after.id)]
        for entry in eligible[:limit]:
            yield entry
        if self.revoke_during_history is not None:
            self.no_history.add(self.revoke_during_history)


class QuoteLookupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = Stub(id=401, name='I401', display_name='I-401')
        self.sister = Stub(id=2501, name='U2501', display_name='U-2501')
        self.user = Stub(id=19, name='user', display_name='發問者')
        self.peer = Stub(id=20, name='peer', display_name='群友')
        self.channel = Channel(self.bot)

    def quoted(self, entry, *, ident=100, author=None, parent=None):
        return self.channel.enter(ident, author or self.user, f'記憶庫是否查到這句話：\n\n{entry.content}', parent=parent)

    async def lookup(self, message):
        return await resolve_quote_lookup(message, message.content, self.bot)

    async def test_historical_followup_uses_original_direct_reply_and_both_links(self):
        question = self.channel.enter(10, self.user, '誰替新遊戲命名的？')
        self.channel.enter(11, self.peer, '另一條同時出現的群聊')
        at = datetime(2025, 4, 15, 19, 23, 41, tzinfo=timezone(timedelta(hours=8)))
        original = self.channel.enter(12, self.bot, '提議名稱像早餐店的那位吧。', parent=question.id, at=at)
        self.channel.enter(13, self.user, f'我記得你說「{original.content}」')
        later_question = self.quoted(question)
        old_answer = self.channel.enter(101, self.bot, '有。近期資料找到這句。', parent=later_question.id)
        followup = self.channel.enter(102, self.user, '其中下文是什麼？', parent=old_answer.id)

        result = await self.lookup(followup)

        self.assertEqual(result.source_ids, (question.id, original.id))
        self.assertIn('Discord 直接回覆', result.text)
        self.assertIn('19:23:41', result.text)
        self.assertIn(original.content, result.text)
        self.assertIn('/channels/900/901/10', result.text)
        self.assertIn('/channels/900/901/12', result.text)
        self.assertIn(('history', later_question.id, None, 100), self.channel.reads)

    async def test_wrapped_inquiry_finds_bot_original_and_ignores_embedded_copy(self):
        raw = '早先的 401 原話🤣'
        original = self.channel.enter(10, self.bot, raw)
        self.channel.enter(15, self.user, f'這則引用裡有{raw}，但它出現得更晚')
        query = self.channel.enter(20, self.user, f'是這句\n\n{raw}\n\n是否可以在本輪記憶庫內查詢到')
        result = await self.lookup(query)
        self.assertEqual(result.source_ids, (original.id,))
        self.assertIn('**I-401**', result.text)

    async def test_whole_message_matching_normalizes_unicode_and_reports_ambiguity(self):
        original = self.channel.enter(10, self.user, 'café\n 🧈')
        query = self.channel.enter(20, self.user, '記憶庫是否查到這句話：\n\n「cafe\u0301 🧈」')
        result = await self.lookup(query)
        self.assertEqual(result.source_ids, (original.id,))
        self.assertIn('> café\n>  🧈', result.text)

        another = self.channel.enter(15, self.peer, 'café 🧈')
        result = await self.lookup(query)
        self.assertEqual(result.source_ids, ())
        self.assertIn('多則', result.text)

        query.reference = Stub(message_id=another.id, channel_id=self.channel.id)
        result = await self.lookup(query)
        self.assertEqual(result.source_ids, (another.id,))

    async def test_same_channel_links_work_beyond_the_text_scan_and_cross_channel_is_blocked(self):
        original = self.channel.enter(10, self.peer, '更早的原句')
        direct = self.channel.enter(12, self.bot, '實際回覆', parent=original.id)
        for ident in range(13, 120):
            self.channel.enter(ident, self.peer, f'額外對話 {ident}')
        query = self.channel.enter(129, self.user, '查找這則訊息：https://discord.com/channels/900/901/10')
        answer = self.channel.enter(130, self.bot, '查到原文。', parent=query.id)
        followup = self.channel.enter(131, self.user, '這句的下文呢？', parent=answer.id)
        result = await self.lookup(followup)
        self.assertEqual(result.source_ids, (original.id, direct.id))

        self.channel.reads.clear()
        query = self.channel.enter(132, self.user, '查找這則訊息：https://discord.com/channels/900/999/10')
        result = await self.lookup(query)
        self.assertEqual(result.source_ids, ())
        self.assertEqual(self.channel.reads, [])

    async def test_adjacent_message_is_labeled_and_forward_is_not_a_reply(self):
        original = self.channel.enter(10, self.peer, '原句')
        adjacent = self.channel.enter(11, self.bot, '下一條訊息')
        self.channel.enter(12, self.user, '轉送原句', parent=original.id, forwarded=True)
        query = self.quoted(original)
        answer = self.channel.enter(101, self.bot, '查到原文。', parent=query.id)
        followup = self.channel.enter(102, self.user, '下文是什麼？', parent=answer.id)
        result = await self.lookup(followup)
        self.assertEqual(result.source_ids, (original.id, adjacent.id))
        self.assertIn('時間上下一則文字訊息', result.text)

    async def test_sources_are_not_rendered_if_permissions_are_missing_or_revoked(self):
        original = self.channel.enter(10, self.peer, '因此時不顯示我')
        query = self.quoted(original)
        self.channel.no_history.add(self.user.id)
        result = await self.lookup(query)
        self.assertEqual(result.source_ids, ())
        self.assertEqual(self.channel.reads, [])

        self.channel.no_history.clear()
        self.channel.revoke_during_history = self.user.id
        result = await self.lookup(query)
        self.assertEqual(result.source_ids, ())
        self.assertNotIn(original.content, result.text)

    async def test_verified_followup_reports_deleted_original_or_deleted_query(self):
        original = self.channel.enter(10, self.peer, '這段之後會被刪除')
        query = self.quoted(original)
        answer = self.channel.enter(101, self.bot, (await self.lookup(query)).text, parent=query.id)
        followup = self.channel.enter(102, self.user, '其中下文是什麼？', parent=answer.id)

        del self.channel.entries[original.id]
        result = await self.lookup(followup)
        self.assertEqual(result.source_ids, ())
        self.assertIn('未找到相同的原文', result.text)

        del self.channel.entries[query.id]
        result = await self.lookup(followup)
        self.assertEqual(result.source_ids, ())
        self.assertIn('原句目前無法核對', result.text)

    async def test_unrelated_or_different_user_followup_falls_through(self):
        no_prompt = self.channel.enter(10, self.user, '下一句是什麼？')
        self.assertIsNone(await self.lookup(no_prompt))
        self.assertEqual(self.channel.reads, [])

        query = self.quoted(no_prompt)
        answer = self.channel.enter(101, self.bot, '查到原文。', parent=query.id)
        followup = self.channel.enter(102, self.peer, '其中下文是什麼？', parent=answer.id)
        self.assertIsNone(await self.lookup(followup))

        sister_answer = self.channel.enter(103, self.sister, '查到原文。', parent=query.id)
        followup = self.channel.enter(104, self.user, '其中下文是什麼？', parent=sister_answer.id)
        self.assertIsNone(await self.lookup(followup))
