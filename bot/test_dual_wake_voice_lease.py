"""Wake output leases protect the actual sister client without holding others."""
import asyncio
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from bot.cogs.tts import TextToSpeech
from bot.runtime.tasks import BackgroundTasks
from bot.utils.voice_connection import ensure_voice_channel, voice_wake_active


class WakeVoiceLeaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.channel = NS(id=10)
        self.voice = NS(channel=self.channel, move_to=AsyncMock(),
                        is_playing=lambda: False, is_paused=lambda: False,
                        disconnect=AsyncMock())
        self.guild = NS(id=1, voice_client=self.voice)
        self.channel.guild = self.guild
        self.output = NS(get_cog=lambda _: None, get_guild=lambda _: self.guild)
        self.leased = True
        self.controller = NS(
            has_active_in_voice_channel=Mock(return_value=True),
            has_active_output_for=Mock(side_effect=lambda bot, guild, channel:
                self.leased and bot is self.output and (guild, channel) == (1, 10)))
        self.receiver = NS(get_cog=lambda name: self.controller if name == 'VoiceWake' else None)
        self.output.twin_router = NS(bots={'i401': self.receiver, 'u2501': self.output})
        self.tts = TextToSpeech.__new__(TextToSpeech)
        self.tts.bot = self.output
        self.tts.auto_tts_users = {}
        self.tts.idle_tasks = {}
        self.tts.background = BackgroundTasks('test-dual-wake-lease')
        self.addAsyncCleanup(self.tts.background.close)

    async def test_receiver_keeps_its_own_session_without_peer_lookup(self):
        bot = NS(get_cog=lambda name: self.controller if name == 'VoiceWake' else None)
        self.assertTrue(voice_wake_active(bot, 1, 10))
        self.controller.has_active_in_voice_channel.assert_called_once_with(1, 10)
        self.controller.has_active_output_for.assert_not_called()

    async def test_peer_holds_only_registered_output_bot_scope(self):
        self.assertTrue(voice_wake_active(self.output, 1, 10))
        self.assertFalse(voice_wake_active(self.output, 1, 11))
        self.assertFalse(voice_wake_active(self.output, 2, 10))
        stranger = NS(get_cog=lambda _: None, twin_router=self.output.twin_router)
        self.assertFalse(voice_wake_active(stranger, 1, 10))

    async def test_no_router_or_no_controller_is_not_a_lease(self):
        self.assertFalse(voice_wake_active(NS(get_cog=lambda _: None), 1, 10))
        self.output.twin_router.bots.clear()
        self.assertFalse(voice_wake_active(self.output, 1, 10))

    async def test_output_cannot_be_moved_while_its_wake_session_is_active(self):
        destination = NS(id=20, guild=self.guild)
        with self.assertRaisesRegex(RuntimeError, 'voicewake'):
            await ensure_voice_channel(self.output, destination)
        self.voice.move_to.assert_not_awaited()

    async def test_other_channel_does_not_block_existing_movement(self):
        self.voice.channel = NS(id=11)
        destination = NS(id=20, guild=self.guild)
        self.assertIs(await ensure_voice_channel(self.output, destination), self.voice)
        self.voice.move_to.assert_awaited_once_with(destination)

    async def test_stopped_session_restores_movement(self):
        self.leased = False
        destination = NS(id=20, guild=self.guild)
        await ensure_voice_channel(self.output, destination)
        self.voice.move_to.assert_awaited_once_with(destination)

    async def test_preexisting_other_channel_is_never_moved_by_allow_move_false(self):
        destination = NS(id=20, guild=self.guild)
        with self.assertRaisesRegex(RuntimeError, '另一個語音頻道'):
            await ensure_voice_channel(self.output, destination, allow_move=False)
        self.voice.move_to.assert_not_awaited()

    async def test_tts_idle_timer_holds_output_until_controller_stops(self):
        self.assertTrue(self.tts.has_auto_tts_in_voice_channel(1, 10))
        self.assertFalse(self.tts.has_auto_tts_in_voice_channel(1, 11))
        self.tts.schedule_idle_disconnect(self.guild)
        self.assertFalse(self.tts.idle_tasks)
        with patch('bot.cogs.tts.asyncio.sleep', new=AsyncMock()):
            await self.tts._disconnect_after_idle(1, None)
        self.voice.disconnect.assert_not_awaited()
        self.leased = False
        self.assertFalse(self.tts.has_auto_tts_in_voice_channel(1, 10))
        with patch('bot.cogs.tts.asyncio.sleep', new=AsyncMock()):
            self.tts.schedule_idle_disconnect(self.guild)
            await self.tts.idle_tasks[1]
        self.voice.disconnect.assert_awaited_once_with()


if __name__ == '__main__':
    unittest.main()
