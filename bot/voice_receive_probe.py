"""Isolated I401 receive test; records statistics, never incoming audio."""
from __future__ import annotations

import argparse
import asyncio
import audioop
import json
import logging
import threading
import time
from collections import Counter
from pathlib import Path

import discord
from discord.ext import voice_recv

from bot.config import load_settings
from bot.services.tts_service import TTSService
from bot.utils.audio_mixer import MixingAudioSource


class TargetStatsSink(voice_recv.AudioSink):
    def __init__(self, user_id: int) -> None:
        super().__init__()
        self.user_id = user_id
        self.lock = threading.Lock()
        self.speakers: Counter[int] = Counter()
        self.frames = 0
        self.pcm_bytes = 0
        self.non_silent_frames = 0
        self.peak = 0
        self.during_playback_frames = 0

    def wants_opus(self) -> bool:
        return False

    def write(self, user, data) -> None:
        with self.lock:
            if user is None:
                return
            self.speakers[user.id] += 1
            if user.id != self.user_id or not data.pcm:
                return
            self.frames += 1
            self.pcm_bytes += len(data.pcm)
            self.peak = max(self.peak, audioop.max(data.pcm, 2))
            if audioop.rms(data.pcm, 2) > 100:
                self.non_silent_frames += 1
                if self.voice_client.is_playing():
                    self.during_playback_frames += 1

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "target_user_id": str(self.user_id),
                "speaker_packet_counts": {str(k): v for k, v in self.speakers.items()},
                "accepted_frames": self.frames,
                "accepted_pcm_bytes": self.pcm_bytes,
                "decoded_audio_seconds": round(self.pcm_bytes / (48000 * 2 * 2), 3),
                "non_silent_frames": self.non_silent_frames,
                "peak_sample": self.peak,
                "non_silent_frames_during_tts": self.during_playback_frames,
                "incoming_audio_saved": False,
            }

    def cleanup(self) -> None:
        pass


async def run_probe(args: argparse.Namespace) -> dict:
    settings = load_settings()
    intents = discord.Intents.default()
    intents.voice_states = True
    client = discord.Client(intents=intents)
    report: dict = {}
    task: asyncio.Task | None = None

    async def inspect() -> None:
        voice_client = None
        audio_path = None
        sink = None
        try:
            report["bot"] = str(client.user)
            if args.list:
                report["channels"] = [
                    {
                        "guild": guild.name,
                        "channel": channel.name,
                        "channel_id": str(channel.id),
                        "members": [
                            {"name": m.display_name, "user_id": str(m.id), "bot": m.bot}
                            for m in channel.members
                        ],
                    }
                    for guild in client.guilds
                    for channel in guild.voice_channels
                    if channel.members
                ]
                return

            channel = client.get_channel(args.channel_id)
            if not isinstance(channel, discord.VoiceChannel):
                raise RuntimeError("Channel is not an accessible voice channel")
            target = next((m for m in channel.members if m.id == args.user_id), None)
            if target is None or target.bot:
                raise RuntimeError("Target human user must be in the selected channel")
            report.update(channel_id=str(channel.id), target_name=target.display_name)
            if args.tts_text:
                audio_path = await asyncio.wait_for(
                    TTSService(settings).synthesize_model(args.tts_text, args.model, "zh"),
                    timeout=90,
                )
            voice_client = await channel.connect(
                cls=voice_recv.VoiceRecvClient, self_deaf=False, timeout=30,
            )
            session = voice_client._connection.dave_session
            report["dave_ready_at_connect"] = bool(session and session.ready)
            report["dave_protocol_at_connect"] = voice_client._connection.dave_protocol_version
            sink = TargetStatsSink(args.user_id)
            receive_errors: list[str] = []

            def receive_done(error) -> None:
                if error:
                    receive_errors.append(str(error))

            voice_client.listen(sink, after=receive_done)
            print("RECEIVE_STARTED: speak now", flush=True)
            playback_error: list[str] = []
            playback_finished = threading.Event()

            def playback_done(error) -> None:
                if error:
                    playback_error.append(str(error))
                playback_finished.set()

            start = time.monotonic()
            played = False
            while time.monotonic() - start < args.seconds:
                if target.voice is None or target.voice.channel != channel:
                    report["target_left"] = True
                    break
                if audio_path and not played and time.monotonic() - start >= 5:
                    voice_client.play(
                        MixingAudioSource(discord.FFmpegPCMAudio(
                            str(audio_path), executable=settings.ffmpeg_executable,
                        )),
                        after=playback_done,
                    )
                    played = True
                    print("TTS_STARTED: keep speaking during playback", flush=True)
                if not voice_client.is_listening():
                    raise RuntimeError("Voice receiver stopped unexpectedly")
                await asyncio.sleep(1)
            report["receive_errors"] = receive_errors
            report["tts_started"] = played
            report["tts_finished"] = playback_finished.is_set()
            report["tts_errors"] = playback_error
            report["dave_ready_at_end"] = bool(session and session.ready)
            report["dave_protocol_at_end"] = voice_client._connection.dave_protocol_version
        except Exception as exc:
            report["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            if voice_client:
                voice_client.stop_listening()
                # stop_playing() leaves receive independent; stop() would stop both.
                voice_client.stop_playing()
                await voice_client.disconnect(force=True)
            if sink:
                report.update(sink.snapshot())
                report["audio_received"] = sink.non_silent_frames > 0
                report["simultaneous_receive_and_tts"] = sink.during_playback_frames > 0
                report["multiple_speakers_seen"] = len(sink.speakers) > 1
            if audio_path:
                audio_path.unlink(missing_ok=True)
            await client.close()

    @client.event
    async def on_ready() -> None:
        nonlocal task
        if task is None:
            task = asyncio.create_task(inspect())

    async with client:
        await client.start(settings.voice_bot_token)
        if task:
            await task
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--channel-id", type=int)
    parser.add_argument("--user-id", type=int)
    parser.add_argument("--seconds", type=int, default=30)
    parser.add_argument("--tts-text")
    parser.add_argument("--model", default="murasame")
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if not args.list and (not args.channel_id or not args.user_id):
        parser.error("--channel-id and --user-id are required unless --list is used")
    if not 5 <= args.seconds <= 120:
        parser.error("--seconds must be between 5 and 120")
    logging.basicConfig(level=logging.INFO)
    result = asyncio.run(asyncio.wait_for(run_probe(args), timeout=args.seconds + 150))
    payload = json.dumps(result, ensure_ascii=False, indent=2)
    print(payload)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(payload + "\n", encoding="utf-8")
    if result.get("error") or (not args.list and not result.get("audio_received")):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
