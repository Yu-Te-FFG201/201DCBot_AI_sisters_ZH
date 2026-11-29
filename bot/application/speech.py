"""Shared speech generation/playback; resources remain owned by the Cog."""
from __future__ import annotations
import contextlib
from pathlib import Path
from threading import Event
import discord
from bot.services.tts_service import HUB_TEXT_LIMIT, VoiceProfile
from bot.services.chat_identity import get_identity
from bot.utils.audio_mixer import MixingAudioSource
from bot.utils.speech_turns import SpeechActivity, SpeechQueueSource

class SpeechApplication:
    def __init__(self, speech):
        self.speech = speech

    async def speak(
        self,
        voice_client: discord.VoiceClient,
        guild: discord.Guild | None,
        channel: discord.abc.Messageable | None,
        text: str,
        voice_profile: VoiceProfile | None = None,
        model: str | None = None,
        text_lang: str | None = None,
        *,
        cancelled: Event | None = None,
        voice_member: discord.Member | None = None,
    ) -> None:
        await self.speech.background.create(
            self.speech._generate_and_play(
                voice_client, guild, channel, text, voice_profile, model, text_lang,
                cancelled=cancelled, voice_member=voice_member,
            ),
            name='generate', report_errors=False,
        )

    async def generate_and_play(
        self,
        voice_client: discord.VoiceClient,
        guild: discord.Guild | None,
        channel: discord.abc.Messageable | None,
        text: str,
        voice_profile: VoiceProfile | None = None,
        model: str | None = None,
        text_lang: str | None = None,
        *,
        cancelled: Event | None = None,
        voice_member: discord.Member | None = None,
    ) -> None:
        text = self.speech._sanitize_tts_text(text)
        if not text:
            raise RuntimeError("沒有可朗讀的文字。")

        if hasattr(voice_client, "ensure_speech_monitor"):
            await voice_client.ensure_speech_monitor()
        voice_channel = voice_client.channel
        self.speech.cancel_idle_disconnect(guild)
        if model == "google-tts":
            audio_path = await self.speech.tts.synthesize_google(text, text_lang or "zh")
        elif model:
            if voice_member is not None:
                text = text[:HUB_TEXT_LIMIT]
            audio_path = await self.speech.tts.synthesize_model(text, model, text_lang)
        else:
            profile = voice_profile or get_identity(getattr(self.speech, "bot", None)).voice_profile
            audio_path = await self.speech.tts.synthesize(text, profile)
        if cancelled is not None and (
            cancelled.is_set()
            or voice_client.channel != voice_channel
            or voice_client.is_paused()
            or (voice_client.is_playing() and not isinstance(voice_client.source, MixingAudioSource))
            or (voice_member is not None and (
                not voice_member.voice or voice_member.voice.channel != voice_channel
            ))
        ):
            with contextlib.suppress(OSError):
                audio_path.unlink()
            return
        self.speech._play_audio_path(voice_client, guild, channel, audio_path, cancelled=cancelled)

    async def play_cached(
        self,
        voice_client: discord.VoiceClient,
        audio_path: Path,
    ) -> None:
        if self.speech.background.closing:
            raise RuntimeError("語音服務正在關閉，請稍後再試。")
        if hasattr(voice_client, "ensure_speech_monitor"):
            await voice_client.ensure_speech_monitor()
        if self.speech.background.closing:
            raise RuntimeError("語音服務正在關閉，請稍後再試。")
        self.speech.cancel_idle_disconnect(voice_client.guild)
        self.speech._play_audio_path(
            voice_client,
            voice_client.guild,
            None,
            audio_path,
            delete_after=False,
        )

    def play_audio(
        self,
        voice_client: discord.VoiceClient,
        guild: discord.Guild | None,
        channel: discord.abc.Messageable | None,
        audio_path: Path,
        delete_after: bool = True,
        *,
        cancelled: Event | None = None,
    ) -> None:
        def create_source():
            return discord.FFmpegPCMAudio(
                str(audio_path),
                executable=self.speech.bot.settings.ffmpeg_executable,  # type: ignore[attr-defined]
            )

        def cleanup(error: Exception | None) -> None:
            if delete_after:
                with contextlib.suppress(OSError):
                    audio_path.unlink()
            self.speech.bot.loop.call_soon_threadsafe(
                self.speech.schedule_idle_disconnect,
                guild,
                channel,
            )

        queue = getattr(voice_client, "_tts_speech_queue", None)
        if queue is not None and not (voice_client.is_playing() or voice_client.is_paused()):
            queue.cleanup()
            queue = None
        if queue is not None:
            try:
                if queue.enqueue(create_source, lambda: cleanup(None), cancelled=cancelled):
                    return
            except RuntimeError:
                cleanup(None)
                raise

        activity = getattr(voice_client, "speech_activity", None) or SpeechActivity()
        queue = SpeechQueueSource(activity)
        queue.enqueue(create_source, lambda: cleanup(None), cancelled=cancelled)
        voice_client._tts_speech_queue = queue

        if voice_client.is_playing() and isinstance(voice_client.source, MixingAudioSource):
            if voice_client.source.add_overlay(queue):
                return

        if voice_client.is_playing() or voice_client.is_paused():
            stop_playing = getattr(voice_client, "stop_playing", voice_client.stop)
            stop_playing()

        mixer = MixingAudioSource(queue)
        try:
            voice_client.play(mixer)
        except Exception:
            mixer.cleanup()
            raise
