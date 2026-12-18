"""Discord speech controls, persistent mute policy and cancellable TTS tasks."""
from __future__ import annotations
import logging
from re import Match
from threading import Event as SpeechCancelEvent
from time import time
from weakref import WeakKeyDictionary
import discord
from bot.services.chat_config import SPEECH_MUTE_SECONDS
from bot.services.chat_identity import get_identity
from bot.services.source_visibility import can_use_sources
from bot.runtime.tasks import BackgroundTasks

LOGGER = logging.getLogger(__name__)

class ChatSpeechButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"(?P<identity>i401|u2501):speech:(?P<channel_id>[0-9]+):(?P<action>mute|play)",
):
    def __init__(self, channel_id: int, action: str, identity_key: str = "i401") -> None:
        self.channel_id = channel_id
        self.action = action
        self.identity_key = identity_key
        muting = action == "mute"
        super().__init__(discord.ui.Button(
            label="靜音" if muting else "放送",
            emoji="🔇" if muting else "🔊",
            style=discord.ButtonStyle.secondary if muting else discord.ButtonStyle.primary,
            custom_id=f"{identity_key}:speech:{channel_id}:{action}",
            row=0,
        ))

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match: Match[str]):
        return cls(int(match["channel_id"]), match["action"], match["identity"])

    async def callback(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        channel = guild.get_channel(self.channel_id) if guild else None
        cog = interaction.client.get_cog("GeminiChat")
        identity = get_identity(interaction.client)
        if (not isinstance(channel, discord.VoiceChannel) or cog is None
                or self.identity_key != identity.key):
            await interaction.response.send_message("這個語音控制面板目前無法使用。", ephemeral=True)
            return
        muted = self.action == "mute"
        cog.set_speech_muted(self.channel_id, muted)
        status = "已靜音；一般聊天維持靜音。" if muted else "已恢復放送。"
        await interaction.response.send_message(f"{identity.name} 在 {channel.mention} {status}", ephemeral=True)


class ChatSpeechView(discord.ui.View):
    def __init__(
        self, requester: discord.Member, voice_channel: discord.VoiceChannel, model: str | None = None,
        *, identity_key: str = "i401",
    ) -> None:
        super().__init__(timeout=None)
        self.requester = requester
        self.voice_channel = voice_channel
        self.model = model
        self.tempo = 1.0
        self.cancelled = SpeechCancelEvent()
        self.identity_key = identity_key


class ChatSpeech:
    def __init__(self, chat, *, clock=time):
        self.chat = chat
        self.clock = clock
        self.background = BackgroundTasks('chat-speech')
        self.tasks = self.background.tasks
        self.events = WeakKeyDictionary()
        self.broadcast_channels = set()

    def cancel(self):
        self.background.cancel()

    async def close(self):
        for event in self.events:
            event.set()
        await self.background.close()

    def view(self, member: discord.User | discord.Member) -> ChatSpeechView | None:
        if not isinstance(member, discord.Member) or not member.voice:
            return None
        voice_channel = member.voice.channel
        if not isinstance(voice_channel, discord.VoiceChannel):
            return None
        connected = member.guild.voice_client
        if connected and connected.channel != voice_channel:
            return None
        invite = self.chat.voice_invites.get(member.guild.id)
        model = invite.tts_model if invite and invite.ready and invite.channel_id == voice_channel.id else None
        return ChatSpeechView(member, voice_channel, model,
                              identity_key=get_identity(getattr(self.chat, 'bot', None)).key)

    def muted(self, channel_id: int, *, voice_trigger=False) -> bool:
        explicitly_muted = self.chat.state.execute(
            "SELECT 1 FROM speech_mutes WHERE channel_id = ? AND expires_at > ?", (channel_id, self.clock()),
        ).fetchone() is not None
        return explicitly_muted or (not voice_trigger and channel_id not in self.broadcast_channels)

    def set_muted(self, channel_id: int, muted: bool) -> None:
        now = self.clock()
        with self.chat.state:
            self.chat.state.execute("DELETE FROM speech_mutes WHERE expires_at <= ? OR channel_id = ?", (now, channel_id))
            if muted:
                self.chat.state.execute("INSERT INTO speech_mutes VALUES (?, ?)", (channel_id, now + SPEECH_MUTE_SECONDS))
        if muted:
            self.broadcast_channels.discard(channel_id)
            for event, voice_channel_id in list(self.events.items()):
                if voice_channel_id == channel_id:
                    event.set()
        else:
            self.broadcast_channels.add(channel_id)

    def start(self, view: ChatSpeechView | None, channel: discord.abc.Messageable, text: str) -> None:
        if self.background.closing or view is None or self.muted(view.voice_channel.id):
            return
        self.events[view.cancelled] = view.voice_channel.id
        self.background.create(self.chat.speak(view, channel, text), name='speak')

    async def speak(self, view: ChatSpeechView, channel: discord.abc.Messageable, text: str) -> None:
        if not can_use_sources(
            view.requester.guild, {channel.id}, destination=view.voice_channel, member=view.requester,
        ):
            LOGGER.info("Skipped chat TTS because source visibility differs from voice channel")
            return
        if view.cancelled.is_set() or self.muted(view.voice_channel.id):
            return
        tts = self.chat.bot.get_cog("TextToSpeech")
        if tts is None:
            return
        try:
            tempo = getattr(view, 'tempo', 1.0)
            await tts.speak_from_chat(
                view.requester, view.voice_channel, channel, text, view.cancelled, model=view.model,
                **({'tempo': tempo} if tempo != 1.0 else {}),
            )
        except (RuntimeError, discord.DiscordException, OSError, TimeoutError) as exc:
            LOGGER.warning("%s chat TTS failed: %s", get_identity(self.chat.bot).name, type(exc).__name__)

