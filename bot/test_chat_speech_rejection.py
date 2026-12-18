"""An AI chat mute leaves user speech and wake cues on the shared audio path."""
from pathlib import Path
import sqlite3
import tempfile
from threading import Event
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from bot.application.speech import SpeechApplication
from bot.runtime.tasks import BackgroundTasks
from bot.services.chat_speech import ChatSpeech
from bot.utils.audio_mixer import MixingAudioSource


class Silence:
    def __init__(self):
        self.blocked = set()
        self.revision = 0

    def is_blocked(self, guild_id, channel_id):
        return channel_id in self.blocked

    def generation(self, guild_id, channel_id):
        return self.revision


class Frames:
    def __init__(self, value):
        self.frame = value.to_bytes(2, 'little', signed=True) * 1920
        self.cleaned = False

    def read(self):
        return self.frame

    def cleanup(self):
        self.cleaned = True


class SpeechRejectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.silence = Silence()
        self.guild = NS(id=1)
        self.channel = NS(id=10)
        self.voice = NS(channel=NS(id=100), guild=self.guild,
                        is_playing=lambda: hasattr(self.voice, 'source'), is_paused=lambda: False)
        self.voice.play = lambda source: setattr(self.voice, 'source', source)
        self.speech = NS(
            background=BackgroundTasks('rejection-test'),
            bot=NS(channel_silence=self.silence, settings=NS(ffmpeg_executable='ffmpeg'), loop=Mock()),
            _sanitize_tts_text=lambda value: value, cancel_idle_disconnect=Mock(),
            schedule_idle_disconnect=Mock(), tts=NS(synthesize=AsyncMock()),
        )
        self.application = SpeechApplication(self.speech)
        self.speech._generate_and_play = self.application.generate_and_play
        self.speech._play_audio_path = self.application.play_audio
        self.addAsyncCleanup(self.speech.background.close)

    def audio(self, name='speech.wav'):
        result = Path(self.directory.name) / name
        result.touch()
        return result

    def chat_policy(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE speech_mutes(channel_id INTEGER PRIMARY KEY, expires_at REAL)')
        policy = ChatSpeech(NS(state=db, speak=AsyncMock(), bot=self.speech.bot))
        self.addAsyncCleanup(policy.close)
        return policy

    async def test_default_chat_mute_allows_voice_trigger_and_manual_broadcast(self):
        policy = self.chat_policy()
        self.assertTrue(policy.muted(100))
        self.assertFalse(policy.muted(100, voice_trigger=True))
        policy.set_muted(100, False)
        self.assertFalse(policy.muted(100))
        self.assertTrue(policy.muted(101))
        policy.set_muted(100, True)
        self.assertTrue(policy.muted(100))
        self.assertTrue(policy.muted(100, voice_trigger=True))

    async def test_user_audio_synthesizes_and_plays_during_proactive_pause(self):
        self.silence.blocked = {10, 100}
        audio = self.audio()
        self.speech.tts.synthesize.return_value = audio
        user_audio = Frames(1000)
        with patch('bot.application.speech.discord.FFmpegPCMAudio', return_value=user_audio):
            self.assertTrue(await self.application.speak(self.voice, self.guild, self.channel, '使用者朗讀'))
            self.assertEqual(self.voice.source.read(), user_audio.frame)
        self.voice.source.cleanup()

    async def test_same_queue_chat_mute_stops_chat_audio_and_preserves_user_audio(self):
        policy = self.chat_policy()
        music, ai, user = Frames(100), Frames(1000), Frames(2000)
        self.voice.source = MixingAudioSource(music)
        chat_cancel = Event()
        policy.events[chat_cancel] = 100
        ai_done, user_done = Mock(), Mock()
        self.speech.tts.synthesize.side_effect = [self.audio('bot.wav'), self.audio('user.wav')]

        await self.application.speak(self.voice, self.guild, self.channel, '聊天朗讀',
                                     cancelled=chat_cancel, on_finished=ai_done)
        await self.application.speak(self.voice, self.guild, self.channel, '使用者朗讀',
                                     on_finished=user_done)
        with patch('bot.application.speech.discord.FFmpegPCMAudio', side_effect=[ai, user]):
            self.assertEqual(self.voice.source.read(), Frames(1100).frame)
            policy.set_muted(100, True)
            self.silence.blocked = {10, 100}
            self.assertEqual(self.voice.source.read(), Frames(2100).frame)
        ai_done.assert_called_once()
        user_done.assert_not_called()
        self.assertTrue(ai.cleaned)
        self.assertFalse(music.cleaned)
        self.voice.source.cleanup()
        user_done.assert_called_once()

    async def test_wake_cue_and_cached_user_audio_ignore_proactive_pause(self):
        self.silence.blocked = {100}
        with patch('bot.application.speech.discord.FFmpegPCMAudio',
                   side_effect=[Frames(300), Frames(400)]):
            self.assertTrue(await self.application.play_cue(self.voice, self.audio('cue.wav'), cancelled=Event()))
            self.assertEqual(self.voice.source.read(), Frames(300).frame)
            self.voice.source.cleanup()
            del self.voice.source
            path = self.audio('preset.wav')
            await self.application.play_cached(self.voice, path)
            self.assertEqual(self.voice.source.read(), Frames(400).frame)
            self.voice.source.cleanup()
            self.assertTrue(path.exists())
