"""Channel-scoped rejection controls shared by both AI characters."""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from re import Match

import discord

LOGGER = logging.getLogger(__name__)


def silence_service(chat):
    return getattr(getattr(chat, 'bot', None), 'channel_silence', None)


def silence_token(chat, guild_id, channel_id):
    service = silence_service(chat)
    return service.version(guild_id, channel_id) if service is not None else 0


def responses_allowed(chat, guild_id, channel_id, token=None):
    service = silence_service(chat)
    return service is None or (
        not service.is_blocked(guild_id, channel_id)
        and (token is None or service.version(guild_id, channel_id) == token)
    )


async def send_chat_response(chat, send, *args, channel, source_message_id=None,
                             trigger_kind='chat_reply', context_snapshot=None, view=None, **kwargs):
    """Send a plain reply and retain its durable context-menu binding.

    The destination is explicit: a TTS voice channel may differ from the text
    channel where the answer and its rejection button are displayed.
    """
    from bot.services.round_runtime import timed_send
    try:
        reply = await timed_send(send, *args, view=None, **kwargs)
    except discord.HTTPException as exc:
        # A guild sticker can be removed or disabled after the LLM selected it.
        # Discord has explicitly rejected this send, so retry the text once.
        if 'stickers' not in kwargs or exc.status not in (400, 403):
            raise
        kwargs.pop('stickers')
        reply = await timed_send(send, *args, view=None, **kwargs)
    snapshot = dict(context_snapshot or {})
    voice = getattr(view, 'voice_channel', None)
    if type(getattr(voice, 'id', None)) is int:
        snapshot['speech_channel_id'] = voice.id
    register_rejection(chat, reply, source_message_id, trigger_kind, snapshot)
    return reply


def register_rejection(chat, sent_message, source_message_id=None, trigger_kind='proactive',
                       context_snapshot=None):
    service = silence_service(chat)
    if service is None:
        return
    channel = sent_message.channel
    guild = getattr(sent_message, 'guild', None) or getattr(channel, 'guild', None)
    if guild is None:
        return
    snapshot = dict(context_snapshot or {})
    state = getattr(chat, 'state', None)
    if state is not None and source_message_id is not None:
        columns = ('decision', 'reason', 'run_mode', 'policy_version', 'control_outcome',
                   'focus_target', 'focus_anchor_id', 'entry_kind')
        try:
            row = state.execute('SELECT '+','.join(columns)+' FROM chat_local_reply_judgments '
                'WHERE guild_id=? AND channel_id=? AND source_id=?',
                (guild.id, channel.id, source_message_id)).fetchone()
            if row is not None:
                snapshot['judge'] = dict(zip(columns, row))
        except Exception:
            LOGGER.debug('No local judgment snapshot for rejection control', exc_info=True)
    snapshot.setdefault('reply_text', str(getattr(sent_message, 'content', '') or '')[:1900])
    service.offer(sent_message.id, guild.id, channel.id, source_message_id,
                  chat.identity.key, trigger_kind, snapshot)


def speech_channel_id(message, identity_key):
    """Use the voice channel already bound to this reply's original mute control."""
    for row in getattr(message, 'components', ()):
        for item in row.children:
            match = re.fullmatch(r'(i401|u2501):speech:([0-9]+):mute',
                                 getattr(item, 'custom_id', None) or '')
            if match is not None and match[1] == identity_key:
                return int(match[2])
    return None


def offered_voice_channel(message, identity_key, offered):
    snapshot = offered.get('context_snapshot') if offered else None
    bound = snapshot.get('speech_channel_id') if isinstance(snapshot, dict) else None
    return bound if type(bound) is int else speech_channel_id(message, identity_key)


async def message_speech_control(interaction, message, action):
    chat = interaction.client.get_cog('GeminiChat')
    service = silence_service(chat)
    offered = service.offered(message.id) if service else None
    guild = interaction.guild
    identity = chat.identity if chat else None
    if (not guild or not identity or not offered or interaction.user.bot
            or offered['guild_id'] != guild.id or offered['channel_id'] != interaction.channel_id
            or offered['bot_identity'] != identity.key or message.author.id != interaction.client.user.id):
        await interaction.response.send_message('請選擇此機器人的聊天回覆。', ephemeral=True)
        return
    voice = getattr(getattr(interaction.user, 'voice', None), 'channel', None)
    bound = offered_voice_channel(message, identity.key, offered)
    if not isinstance(voice, discord.VoiceChannel) or (bound is not None and voice.id != bound):
        await interaction.response.send_message('請先加入該語音頻道。', ephemeral=True)
        return
    chat.set_speech_muted(voice.id, action == 'mute')
    await interaction.response.send_message('已靜音。' if action == 'mute' else '已恢復放送。', ephemeral=True)


async def reject_conversation(interaction, identity_key, channel_id, *, message=None):
    guild = interaction.guild
    message = message if message is not None else interaction.message
    client = interaction.client
    chat = client.get_cog('GeminiChat')
    service = silence_service(chat) if chat is not None else None
    member = interaction.user
    offered = service.offered(message.id) if service is not None and message is not None else None
    valid = (guild is not None and not getattr(member, 'bot', True)
             and interaction.channel_id == channel_id and offered is not None
             and offered['guild_id'] == guild.id and offered['channel_id'] == channel_id
             and offered['bot_identity'] == identity_key
             and getattr(getattr(message, 'author', None), 'id', None) == getattr(client.user, 'id', None))
    if not valid:
        await interaction.response.send_message('這個接話控制已無法使用。', ephemeral=True)
        return
    # A component interaction in this channel is the member's explicit request.
    # Persist first, before any await; all send paths then observe the new version.
    event = service.activate(interaction.id, message.id, member.id,
                             getattr(member, 'display_name', None) or member.name)
    if event is None:
        await interaction.response.send_message('這個接話控制已無法使用。', ephemeral=True)
        return
    if event.duplicate:
        await interaction.response.defer()
        return
    voice_channel_id = offered_voice_channel(message, identity_key, offered)
    if voice_channel_id is not None and isinstance(guild.get_channel(voice_channel_id), discord.VoiceChannel):
        try:
            chat.set_speech_muted(voice_channel_id, True)
        except (OSError, discord.DiscordException, sqlite3.Error):
            LOGGER.exception('Unable to mute chat reading in voice channel %s', voice_channel_id)
    router = getattr(client, 'twin_router', None)
    peers = list(router.bots.values()) if router is not None else [client]
    for bot in peers:
        cog = bot.get_cog('GeminiChat')
        if cog is None:
            continue
        # Discard pre-click batches. Running work is invalidated by its version.
        for session in list(getattr(cog, 'watch_batches', {})):
            if session[0] == channel_id:
                try:
                    cog.cancel_watch_batch(session)
                except Exception:
                    LOGGER.exception('Unable to cancel one pending batch in channel %s', channel_id)
    name = getattr(member, 'display_name', None) or member.name
    text = f'使用者{name}叫你閉嘴! 401/2501 接下來 5 分鐘不主動參與這個頻道的對話。'
    LOGGER.info('chat_rejection %s', json.dumps({'guild_id': guild.id, 'channel_id': channel_id,
        'user_id': member.id, 'reply_message_id': message.id, 'interaction_id': interaction.id},
        separators=(',', ':')))
    try:
        await interaction.response.send_message(text, allowed_mentions=discord.AllowedMentions.none(), ephemeral=True)
    finally:
        try:
            await message.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException as exc:
            LOGGER.warning('Unable to delete rejected reply %s in channel %s: HTTP %s',
                           message.id, channel_id, exc.status)


class RejectConversationButton(discord.ui.DynamicItem[discord.ui.Button],
    template=r'(?P<identity>i401|u2501):reject-conversation:(?P<channel_id>[0-9]+)'):
    def __init__(self, identity_key, channel_id):
        self.identity_key = identity_key
        self.channel_id = channel_id
        super().__init__(discord.ui.Button(label='不是和你講話!', style=discord.ButtonStyle.danger,
            custom_id=f'{identity_key}:reject-conversation:{channel_id}', row=0))

    @classmethod
    async def from_custom_id(cls, interaction, item, match: Match[str]):
        return cls(match['identity'], int(match['channel_id']))

    async def callback(self, interaction):
        await reject_conversation(interaction, self.identity_key, self.channel_id)
