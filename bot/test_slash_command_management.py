import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord

from bot.cogs.captions import CaptionConsent, SpeechCaptions
from bot.cogs.gemini_chat import GeminiChat, bot_maintainer
from bot.cogs.music import Music, GuildMusicState, QueuedTrack
from bot.cogs.help import help_embed
from bot.cogs.tts import TextToSpeech


class SlashManagementTests(unittest.IsolatedAsyncioTestCase):
    async def test_single_slash_entries_and_owner_checks(self):
        commands = {cmd.name: cmd for cog in (GeminiChat, TextToSpeech, SpeechCaptions)
                    for cmd in cog.__cog_app_commands__}
        self.assertTrue(all(isinstance(cmd, discord.app_commands.Command) for cmd in commands.values()))
        expected = {
            "memory": {"list", "save", "clear", "recent", "events", "open", "timeline", "episode",
                       "forget", "persona", "history", "reset", "people", "experiences", "semantic"},
            "ai": {"model", "model_auto", "model_openai", "model_gemini", "model_deepseek",
                   "quota", "stickers", "stickers_pending", "stickers_learn", "stickers_correct",
                   "stickers_meaning", "stickers_forget", "watch", "watch_start", "watch_stop",
                   "watch_judge_active", "watch_judge_shadow", "watch_judge_off"},
            "caption": {"start", "stop", "group", "groupstop"},
            "tauto": {"start", "translate", "stop", "status"},
        }
        for name, actions in expected.items():
            with self.subTest(name=name):
                action = commands[name].parameters[0]
                self.assertEqual(action.name, "action")
                self.assertTrue(action.required)
                self.assertEqual({choice.value for choice in action.choices}, actions)
        self.assertIsNone(TextToSpeech.tauto_command.app_command)
        self.assertIsNone(TextToSpeech.trtauto_command.app_command)
        for allowed in (False, True):
            interaction = NS(client=NS(is_owner=AsyncMock(return_value=allowed)), user=NS(id=1))
            self.assertEqual(await bot_maintainer(interaction), allowed)

    async def test_memory_dispatch_requires_confirmation_and_owner(self):
        cog = NS(memory_commands=NS(dispatch=AsyncMock()))
        interaction = NS(client=NS(is_owner=AsyncMock(return_value=False)), user=NS(id=1),
                         response=NS(send_message=AsyncMock()))
        run = GeminiChat.chatmemory.callback
        for action in ("forget", "reset", "semantic", "persona_reset"):
            await run(cog, interaction, action)
        cog.memory_commands.dispatch.assert_not_awaited()
        await run(cog, interaction, "reset", confirm=True)
        cog.memory_commands.dispatch.assert_awaited_once_with(
            interaction, "persona_reset", text=None, page=1, event_id=None)
        interaction.client.is_owner.return_value = True
        await run(cog, interaction, "semantic", page=2)
        cog.memory_commands.dispatch.assert_awaited_with(
            interaction, "semantic", text=None, page=2, event_id=None)

    async def test_tauto_dispatch_preserves_defaults_and_model(self):
        cog = NS(auto_start=AsyncMock(), auto_translate=AsyncMock(), auto_stop=AsyncMock(),
                 auto_status=AsyncMock())
        interaction = NS(response=NS(send_message=AsyncMock()))
        run = TextToSpeech.auto_command.callback
        await run(cog, interaction, "start", mode="voice-a", accent="taiwan-guoyu")
        cog.auto_start.assert_awaited_once_with(interaction, "voice-a", "zh", "taiwan-guoyu")
        await run(cog, interaction, "translate")
        cog.auto_translate.assert_awaited_once_with(interaction, "on", "zh-TW")
        await run(cog, interaction, "translate", mode="voice-b", language="ja")
        cog.auto_translate.assert_awaited_with(interaction, "voice-b", "ja")
        await run(cog, interaction, "start", language="ja")
        self.assertEqual(cog.auto_start.await_count, 1)
        await run(cog, interaction, "stop")
        await run(cog, interaction, "status")
        cog.auto_stop.assert_awaited_once_with(interaction)
        cog.auto_status.assert_awaited_once_with(interaction)

    async def test_caption_dispatch_preserves_targets_and_requires_group_first_user(self):
        cog = NS(transnow=AsyncMock(), transstop=AsyncMock(), transgroup=AsyncMock(), transgroupstop=AsyncMock())
        interaction = NS(response=NS(send_message=AsyncMock()))
        first, second = NS(id=1), NS(id=2)
        run = SpeechCaptions.caption_command.callback
        await run(cog, interaction, "start", language="ja")
        cog.transnow.assert_awaited_once_with(interaction, None, "ja")
        await run(cog, interaction, "group", user=first, user2=second, language="en")
        cog.transgroup.assert_awaited_once_with(interaction, first, second, None, None, "en")
        await run(cog, interaction, "group", user2=second)
        self.assertEqual(cog.transgroup.await_count, 1)
        await run(cog, interaction, "stop", user=first)
        cog.transstop.assert_awaited_once_with(interaction, first)
        await run(cog, interaction, "groupstop")
        cog.transgroupstop.assert_awaited_once_with(interaction)

    async def test_ai_dispatch_and_quota_permission(self):
        cog = NS(chatmodel=AsyncMock(), chatwatch=AsyncMock(), chatstickers=AsyncMock(), geminiquota=AsyncMock())
        interaction = NS(client=NS(is_owner=AsyncMock(return_value=False)), user=NS(id=1),
                         response=NS(send_message=AsyncMock()))
        run = GeminiChat.ai_command.callback
        await run(cog, interaction, "model_openai")
        cog.chatmodel.assert_awaited_once_with(interaction, "openai")
        await run(cog, interaction, "watch_judge_shadow")
        cog.chatwatch.assert_awaited_once_with(interaction, "judge", "shadow")
        await run(cog, interaction, "stickers_correct", "123", "sticker", "修正", 2)
        cog.chatstickers.assert_awaited_once_with(interaction, "correct", "123", "sticker", "修正", 2)
        await run(cog, interaction, "quota")
        cog.geminiquota.assert_not_awaited()
        self.assertIn("維運者", interaction.response.send_message.await_args.args[0])
        interaction.client.is_owner.return_value = True
        await run(cog, interaction, "quota")
        cog.geminiquota.assert_awaited_once_with(interaction)

    async def test_help_shows_current_command_names_and_permissions(self):
        names = {"help", "tr", "memory", "ai", "caption", "tauto"}
        bot = NS(service_role="voice-service", tree=NS(get_command=lambda name: name if name in names else None),
                 get_cog=lambda name: NS(language_options=lambda: {"ja": "日文"}) if name == "Translate" else None)
        ordinary = help_embed(bot, permissions=discord.Permissions.none())
        manager = help_embed(bot, permissions=discord.Permissions.all(), maintainer=True)
        ordinary_text = "\n".join(field.value for field in ordinary.fields)
        manager_text = "\n".join(field.value for field in manager.fields)
        self.assertIn("`ja` - 日文", ordinary_text)
        self.assertIn("/memory action:recent", ordinary_text)
        self.assertNotIn("/ai action:quota", ordinary_text)
        self.assertIn("/ai action:quota", manager_text)
        self.assertIn("/caption action:group", manager_text)
        self.assertIn("/tauto action:translate", manager_text)
        self.assertIn("/memory action:semantic", manager_text)
        self.assertNotIn("/memory action:semantic", ordinary_text)
        for obsolete in ("/chatmemory", "/trtauto", "/transnow", "/trhelp", "/memory recent", "/caption group", "/tauto start"):
            self.assertNotIn(obsolete, manager_text)

    async def test_consent_requires_every_participant_and_rejection_is_final(self):
        def interaction(ident):
            return NS(user=NS(id=ident), response=NS(send_message=AsyncMock()))
        view = CaptionConsent({1, 2})
        self.assertFalse(await view.interaction_check(interaction(3)))
        await view.accept.callback(interaction(1))
        self.assertFalse(view.approved)
        self.assertFalse(await view.interaction_check(interaction(1)))
        await view.decline.callback(interaction(2))
        await view.accept.callback(interaction(2))
        self.assertFalse(view.approved)
        view = CaptionConsent({1, 2})
        await view.accept.callback(interaction(1))
        await view.accept.callback(interaction(2))
        self.assertTrue(view.approved)

    async def test_music_controls_require_same_channel_and_destructive_permissions(self):
        channel = NS(id=10, permissions_for=lambda member: discord.Permissions(manage_channels=member.manager))
        guild = NS(id=1, voice_client=NS(channel=channel))
        cog = Music.__new__(Music)
        cog.get_state = Mock(return_value=GuildMusicState(current=QueuedTrack(info=None, requested_by="owner", requester_id=1)))
        def member(ident, voice_channel=channel, manager=False, roles=()):
            return NS(id=ident, voice=NS(channel=voice_channel), manager=manager, roles=roles)
        self.assertFalse(cog.can_control(guild, member(1, NS(id=11)), destructive=True))
        self.assertFalse(cog.can_control(guild, member(2), destructive=True))
        self.assertTrue(cog.can_control(guild, member(2)))
        self.assertTrue(cog.can_control(guild, member(1), destructive=True))
        self.assertTrue(cog.can_control(guild, member(2, manager=True), destructive=True))
        self.assertTrue(cog.can_control(guild, member(2, roles=[NS(name="DJ")]), destructive=True))
