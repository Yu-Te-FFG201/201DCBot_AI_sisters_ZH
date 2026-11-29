"""Resolve the current application services without caching reloadable Cogs."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from bot.application.music import MusicApplication
    from bot.application.speech import SpeechApplication
    from bot.services.speech_captions import CaptionPipeline


class ServiceNotReady(RuntimeError):
    pass


class BotApplications:
    def __init__(self, music_bot, voice_bot):
        self.music_bot = music_bot
        self.voice_bot = voice_bot

    def music(self) -> MusicApplication:
        cog = self.music_bot.get_cog('Music')
        if cog is None or not hasattr(cog, 'application'):
            raise ServiceNotReady('音樂模組尚未就緒。')
        return cog.application

    def speech(self) -> SpeechApplication:
        cog = self.voice_bot.get_cog('TextToSpeech')
        if cog is None or not hasattr(cog, 'application'):
            raise ServiceNotReady('TTS 模組尚未就緒。')
        return cog.application

    def captions(self) -> CaptionPipeline:
        cog = self.voice_bot.get_cog('SpeechCaptions')
        if not cog:
            raise ServiceNotReady('字幕服務尚未就緒。')
        return cog.pipeline
