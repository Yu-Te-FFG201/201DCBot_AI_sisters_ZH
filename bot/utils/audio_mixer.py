from __future__ import annotations

from dataclasses import dataclass
import threading
from typing import Callable

import discord


PCM_FRAME_BYTES = 3840


@dataclass
class OverlaySource:
    source: discord.AudioSource
    after: Callable[[], None] | None = None


class MixingAudioSource(discord.AudioSource):
    def __init__(self, primary: discord.AudioSource) -> None:
        self.primary = primary
        self.overlays: list[OverlaySource] = []
        self.primary_done = False
        self.finished = False
        self._lock = threading.RLock()

    def is_opus(self) -> bool:
        return False

    def add_overlay(
        self,
        source: discord.AudioSource,
        after: Callable[[], None] | None = None,
    ) -> bool:
        with self._lock:
            if self.finished:
                return False
            self.overlays.append(OverlaySource(source=source, after=after))
            return True

    def read(self) -> bytes:
        with self._lock:
            return self._read()

    def _read(self) -> bytes:
        primary_frame = b""
        if not self.primary_done:
            primary_frame = self.primary.read()
            if not primary_frame:
                self.primary_done = True

        frames = [self._pad_frame(primary_frame)]
        active_overlays: list[OverlaySource] = []

        for overlay in self.overlays:
            overlay_frame = overlay.source.read()
            if overlay_frame:
                frames.append(self._pad_frame(overlay_frame))
                active_overlays.append(overlay)
                continue

            overlay.source.cleanup()
            if overlay.after:
                overlay.after()

        self.overlays = active_overlays

        if self.primary_done and not self.overlays:
            self.finished = True
            return b""

        return self._mix_frames(frames)

    def cleanup(self) -> None:
        with self._lock:
            self._cleanup()

    def _cleanup(self) -> None:
        self.finished = True
        self.primary.cleanup()
        for overlay in self.overlays:
            overlay.source.cleanup()
            if overlay.after:
                overlay.after()
        self.overlays.clear()

    @staticmethod
    def _pad_frame(frame: bytes) -> bytes:
        if len(frame) >= PCM_FRAME_BYTES:
            return frame[:PCM_FRAME_BYTES]
        return frame + (b"\x00" * (PCM_FRAME_BYTES - len(frame)))

    @staticmethod
    def _mix_frames(frames: list[bytes]) -> bytes:
        mixed = bytearray(PCM_FRAME_BYTES)
        for index in range(0, PCM_FRAME_BYTES, 2):
            sample = 0
            for frame in frames:
                sample += int.from_bytes(frame[index : index + 2], "little", signed=True)
            sample = max(-32768, min(32767, sample))
            mixed[index : index + 2] = sample.to_bytes(2, "little", signed=True)
        return bytes(mixed)
