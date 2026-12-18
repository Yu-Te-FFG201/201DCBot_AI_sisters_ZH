"""Music use cases shared by Discord commands, chat actions and HTTP."""
from __future__ import annotations
from collections import deque
import discord
from bot.utils.audio_mixer import MixingAudioSource

class MusicApplication:
    def __init__(self, music, *, default_volume, track_factory):
        self.music = music
        self.default_volume = default_volume
        self.track_factory = track_factory

    def append_track(self, guild, track):
        state = self.music.get_state(guild)
        panels = getattr(self.music, 'panels', None)
        if panels is not None:
            panels.resume(guild)
        state.queue.append(track)
        return state

    async def start_if_idle(self, guild, channel, voice_client):
        state = self.music.get_state(guild)
        if state.current is None:
            if not voice_client.is_playing() and not voice_client.is_paused():
                await self.music.play_next(guild, channel)
            else:
                self.music.schedule_start_retry(guild, channel)

    def stop(self, guild, channel) -> bool:
        state = self.music.get_state(guild)
        state.queue.clear()
        state.current = None
        state.skip_repeat_once = False
        self.music.cancel_start_retry(guild)
        voice_client = guild.voice_client
        playing = bool(voice_client and (voice_client.is_playing() or voice_client.is_paused()))
        if playing:
            voice_client.stop()
        self.music.schedule_idle_disconnect(guild, channel)
        return playing

    def skip_playing(self, guild) -> bool:
        voice_client = guild.voice_client
        if voice_client and (voice_client.is_playing() or voice_client.is_paused()):
            self.music.get_state(guild).skip_repeat_once = True
            voice_client.stop()
            return True
        return False

    def get_volume(self, guild: discord.Guild | None) -> float:
        if guild is None:
            return self.default_volume
        return self.music.guild_volumes.get(guild.id, self.default_volume)

    def queue_count(self, guild: discord.Guild) -> int:
        state = self.music.get_state(guild)
        return len(state.queue) + (1 if state.current else 0)

    def snapshot(self, guild: discord.Guild) -> dict[str, object]:
        state = self.music.get_state(guild)
        voice_client = guild.voice_client
        if voice_client and voice_client.is_paused() and state.current:
            playback_state = "paused"
        elif voice_client and voice_client.is_playing() and state.current:
            playback_state = "playing"
        elif state.current:
            playback_state = "loading"
        else:
            playback_state = "idle"

        current = None
        if state.current:
            current = {
                "title": state.current.info.title,
                "url": state.current.info.webpage_url,
                "requested_by": state.current.requested_by,
            }

        return {
            "playback_state": playback_state,
            "volume": round(self.music.get_volume(guild) * 100),
            "repeat_current": state.repeat_current,
            "current": current,
            "queue": [
                {
                    "index": index,
                    "id": track.id,
                    "title": track.info.title,
                    "url": track.info.webpage_url,
                    "requested_by": track.requested_by,
                }
                for index, track in enumerate(state.queue)
            ],
            "queue_count": self.music.queue_count(guild),
        }

    def set_volume(self, guild: discord.Guild, percent: int) -> None:
        if percent < 0 or percent > 100:
            raise ValueError("Volume must be between 0 and 100.")

        volume = percent / 100
        self.music.guild_volumes[guild.id] = volume
        voice_client = guild.voice_client
        if voice_client and isinstance(voice_client.source, discord.PCMVolumeTransformer):
            voice_client.source.volume = volume
        elif voice_client and isinstance(voice_client.source, MixingAudioSource):
            primary = voice_client.source.primary
            if isinstance(primary, discord.PCMVolumeTransformer):
                primary.volume = volume

    async def enqueue(
        self,
        guild: discord.Guild,
        channel: discord.abc.Messageable,
        query: str,
        requested_by: str,
    ) -> dict[str, object]:
        voice_client = guild.voice_client
        if not voice_client or not voice_client.is_connected():
            raise RuntimeError("The bot is not connected to this voice channel.")

        self.music.cancel_idle_disconnect(guild)
        info = await self.music.resolver.resolve(query)
        self.append_track(guild, self.track_factory(info=info, requested_by=requested_by))
        await self.start_if_idle(guild, channel, voice_client)
        return self.music.status_for_web(guild)

    async def control(
        self,
        guild: discord.Guild,
        channel: discord.abc.Messageable,
        action: str,
    ) -> dict[str, object]:
        state = self.music.get_state(guild)
        voice_client = guild.voice_client
        if not voice_client or not voice_client.is_connected():
            raise RuntimeError("The bot is not connected to this voice channel.")

        if action == "toggle":
            if voice_client.is_paused() and state.current:
                self.music.cancel_idle_disconnect(guild)
                voice_client.resume()
            elif voice_client.is_playing() and state.current:
                voice_client.pause()
            elif state.queue:
                if voice_client.is_playing():
                    self.music.schedule_start_retry(guild, channel)
                else:
                    self.music.cancel_idle_disconnect(guild)
                    await self.music.play_next(guild, channel)
        elif action == "repeat":
            state.repeat_current = not state.repeat_current
        elif action == "skip":
            if state.current and (voice_client.is_playing() or voice_client.is_paused()):
                state.skip_repeat_once = True
                voice_client.stop()
            elif state.queue and not voice_client.is_playing():
                await self.music.play_next(guild, channel)
        elif action == "stop":
            self.stop(guild, channel)
        else:
            raise ValueError("Unknown music control action.")

        return self.music.status_for_web(guild)

    async def edit_queue(
        self,
        guild: discord.Guild,
        channel: discord.abc.Messageable,
        item_id: str,
        action: str,
    ) -> dict[str, object]:
        state = self.music.get_state(guild)
        voice_client = guild.voice_client
        if not voice_client or not voice_client.is_connected():
            raise RuntimeError("The bot is not connected to this voice channel.")

        tracks = list(state.queue)
        index = next((i for i, track in enumerate(tracks) if track.id == item_id), None)
        if index is None:
            raise IndexError("The selected queue item no longer exists.")

        track = tracks.pop(index)
        state.queue = deque(tracks)
        if action == "remove":
            panels = getattr(self.music, 'panels', None)
            if panels is not None and state.current is None and not state.queue:
                panels.finish(guild)
            return self.music.status_for_web(guild)
        if action != "play_now":
            raise ValueError("Unknown queue action.")

        state.queue.appendleft(track)
        self.music.cancel_idle_disconnect(guild)
        if state.current is not None:
            state.skip_repeat_once = True
            if voice_client.is_playing() or voice_client.is_paused():
                voice_client.stop()
            else:
                await self.music.play_next(guild, channel)
        elif voice_client.is_playing() or voice_client.is_paused():
            self.music.schedule_start_retry(guild, channel)
        else:
            await self.music.play_next(guild, channel)
        return self.music.status_for_web(guild)
