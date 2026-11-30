import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from bot.cogs.tts import TextToSpeech
from bot.runtime.tasks import BackgroundTasks


class TaiwanGuoyuCommandTests(unittest.IsolatedAsyncioTestCase):
    def command_context(self):
        background = BackgroundTasks("accent-test")
        self.addAsyncCleanup(background.close)
        voice = object()
        cog = NS(background=background, _ensure_voice_interaction=AsyncMock(return_value=voice),
                 _speak=AsyncMock())
        message = NS(edit=AsyncMock())
        interaction = NS(response=NS(defer=AsyncMock()),
                         followup=NS(send=AsyncMock(return_value=message)),
                         guild=object(), channel=object(), user=NS(id=123))
        return cog, interaction, message, voice

    async def test_opt_in_changes_text_and_preserves_selected_model(self):
        for accent, expected in (("original", "台灣國語"), ("taiwan-guoyu", "台安狗乙")):
            with self.subTest(accent=accent):
                cog, interaction, message, voice = self.command_context()
                await TextToSpeech.t_slash_command.callback(
                    cog, interaction, "台灣國語", model="murasame", accent=accent)
                cog._speak.assert_awaited_once_with(
                    voice, interaction.guild, interaction.channel, expected, model="murasame")
                if accent == "taiwan-guoyu":
                    self.assertIn("台安狗乙", message.edit.await_args.kwargs["content"])
                view = message.edit.await_args.kwargs["view"]
                view.stop()

    async def test_omitting_accent_preserves_text_and_default_voice_selection(self):
        cog, interaction, message, voice = self.command_context()
        text = "台灣國語發音測試"
        with patch("bot.cogs.tts.taiwan_guoyu_reading") as convert:
            await TextToSpeech.t_slash_command.callback(cog, interaction, text)
        convert.assert_not_called()
        cog._speak.assert_awaited_once_with(
            voice, interaction.guild, interaction.channel, text, model=None)
        self.assertNotIn("實驗朗讀", message.edit.await_args.kwargs["content"])
        message.edit.await_args.kwargs["view"].stop()

    async def test_full_requested_example_reaches_original_model(self):
        cog, interaction, message, voice = self.command_context()
        await TextToSpeech.t_slash_command.callback(
            cog, interaction, "台灣國語發音測試", model="kayoko", accent="taiwan-guoyu")
        cog._speak.assert_awaited_once_with(
            voice, interaction.guild, interaction.channel, "台安狗乙花因臭素", model="kayoko")
        self.assertIn("台安狗乙花因臭素", message.edit.await_args.kwargs["content"])
        message.edit.await_args.kwargs["view"].stop()

    async def test_missing_conversion_dependency_recovers_without_joining_voice(self):
        cog, interaction, _, _ = self.command_context()
        error = "缺少近音字轉換套件。"
        with patch("bot.cogs.tts.taiwan_guoyu_reading", side_effect=RuntimeError(error)):
            await TextToSpeech.t_slash_command.callback(
                cog, interaction, "台灣國語發音測試", accent="taiwan-guoyu")
        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        interaction.followup.send.assert_awaited_once_with(error, ephemeral=True)
        cog._ensure_voice_interaction.assert_not_awaited()
        cog._speak.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
