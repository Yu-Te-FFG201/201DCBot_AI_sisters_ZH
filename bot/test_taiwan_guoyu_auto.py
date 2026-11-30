import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from bot.cogs.tts import AutoTTSState, TextToSpeech


class TaiwanGuoyuAutoTests(unittest.IsolatedAsyncioTestCase):
    async def test_selected_accent_reaches_subscription_setup(self):
        cog = NS(bot=NS(), tts=NS(), _set_auto_tts=AsyncMock())
        ctx = NS(reply=AsyncMock())
        await TextToSpeech.tauto_command.callback(
            cog, ctx, mode="google-tts", accent="taiwan-guoyu")
        self.assertEqual(cog._set_auto_tts.await_args.kwargs, {"accent": "taiwan-guoyu"})
        self.assertEqual(cog._set_auto_tts.await_args.args[1], "google-tts")

    async def test_state_stores_accent_and_default_is_original(self):
        cog = NS(auto_tts_users={}, cancel_idle_disconnect=Mock())
        member = Mock()
        member.id = 7
        member.voice = NS(channel=NS(id=3))
        ctx = NS(author=member, guild=NS(id=1), channel=NS(id=2), reply=AsyncMock())
        with patch("bot.cogs.tts.ensure_voice", AsyncMock()), patch("bot.cogs.tts.discord.Member", Mock):
            await TextToSpeech._set_auto_tts(cog, ctx, "murasame", "voice", "zh", "中英",
                                           accent="taiwan-guoyu")
        self.assertEqual(cog.auto_tts_users[7].accent, "taiwan-guoyu")
        self.assertEqual(AutoTTSState(1, 2, 3, "murasame", "zh").accent, "original")

    async def test_each_message_uses_selected_accent_and_keeps_model(self):
        for accent, expected in (("original", "台灣國語發音測試"),
                                 ("taiwan-guoyu", "台安狗乙花因臭素")):
            cog = NS(_speak=AsyncMock())
            message = NS(guild=object(), channel=object(), reply=AsyncMock())
            voice = object()
            await TextToSpeech._auto_speak_message(
                cog, voice, message, "台灣國語發音測試", "kayoko", "zh", None, accent)
            cog._speak.assert_awaited_once_with(voice, message.guild, message.channel,
                                              expected, model="kayoko", text_lang="zh")

    async def test_off_does_not_require_converter_and_invalid_accent_rejected(self):
        cog = NS(_disable_auto_tts=AsyncMock(), _set_auto_tts=AsyncMock())
        ctx = NS(reply=AsyncMock())
        with patch("bot.cogs.tts.taiwan_guoyu_reading", side_effect=RuntimeError("missing")):
            await TextToSpeech.tauto_command.callback(cog, ctx, mode="off", accent="taiwan-guoyu")
            cog._disable_auto_tts.assert_awaited_once_with(ctx)
            await TextToSpeech.tauto_command.callback(cog, ctx, accent="invalid")
            self.assertIn("accent", ctx.reply.await_args.args[0])
            await TextToSpeech.tauto_command.callback(cog, ctx, accent="taiwan-guoyu")
            ctx.reply.assert_awaited_with("missing")
        cog._set_auto_tts.assert_not_awaited()
