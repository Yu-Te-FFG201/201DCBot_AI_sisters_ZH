"""Alias records stay permission-scoped in the private people command."""
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from bot.cogs.chat_memory import MemoryCommands
from bot.services.person_identity import PersonIdentity


class PersonAliasDisplayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        self.identities = PersonIdentity(db)
        self.source = SimpleNamespace(id=10, overwrites={})
        self.destination = SimpleNamespace(id=20, overwrites={})
        self.member = SimpleNamespace(id=5, bot=False)
        bot = SimpleNamespace(id=6)
        channels = {self.source.id: self.source, self.destination.id: self.destination}
        self.guild = SimpleNamespace(id=1, me=bot, default_role=SimpleNamespace(id=0),
                                     get_channel_or_thread=channels.get)
        self.denied = set()
        self.source.permissions_for = lambda member: SimpleNamespace(view_channel=member.id not in self.denied)
        self.destination.permissions_for = lambda member: SimpleNamespace(view_channel=True)
        source = SimpleNamespace(guild=self.guild, channel=self.source, author=self.member, id=120,
                                 content='隊友就是 Example_User', webhook_id=None)
        self.assertEqual(self.identities.remember_alias(source, alias='隊友', target_id=42,
                                                       target_name='Example_User', reference_message_id=110), 'saved')
        intro = SimpleNamespace(guild=self.guild, channel=self.destination, author=self.member, id=100)
        self.assertTrue(self.identities.observe(intro, '這是舊稱呼', {
            'reply_references': [dict(author_id=23, author_bot=False, message_id=90)],
        }))
        self.command = MemoryCommands(SimpleNamespace(identities=self.identities, shared_people=object()))

    async def people(self):
        response = SimpleNamespace(send_message=AsyncMock())
        interaction = SimpleNamespace(guild=self.guild, guild_id=self.guild.id, channel=self.destination,
                                      user=self.member, response=response)
        await self.command.dispatch(interaction, 'people')
        response.send_message.assert_awaited_once()
        return response.send_message.await_args

    async def test_shows_shared_alias_and_legacy_name_with_source_links(self):
        sent = await self.people()
        body = sent.args[0]
        self.assertTrue(sent.kwargs['ephemeral'])
        self.assertEqual(sent.kwargs['allowed_mentions'].to_dict()['parse'], [])
        self.assertIn('兩姊妹共用', body)
        self.assertIn('稱呼「隊友」→ Example\\_User · Discord ID `42`', body)
        self.assertIn('https://discord.com/channels/1/10/120', body)
        self.assertIn('舊稱呼 · Discord ID `23`', body)
        self.assertIn('https://discord.com/channels/1/20/100', body)

    async def test_hides_alias_after_member_loses_source_visibility(self):
        self.denied.add(self.member.id)
        body = (await self.people()).args[0]
        self.assertNotIn('隊友', body)
        self.assertNotIn('https://discord.com/channels/1/10/120', body)
        self.assertIn('舊稱呼', body)
