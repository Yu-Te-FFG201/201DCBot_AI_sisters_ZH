"""Persistence and visibility contracts for names bound to Discord IDs."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest

from bot.services.chat_types import EventRequest
from bot.services.shared_people import SharedPersonStore


class PersonAliasStorageTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / 'shared.sqlite3'
        self.store = SharedPersonStore(path)
        self.peer = SharedPersonStore(path)
        self.addCleanup(self.store.close)
        self.addCleanup(self.peer.close)
        self.viewable = {10: True, 20: True}
        self.channels = {
            channel_id: NS(id=channel_id, overwrites={},
                           permissions_for=lambda viewer, key=channel_id: NS(view_channel=self.viewable[key]))
            for channel_id in self.viewable
        }
        self.member = NS(id=7, bot=False)
        self.guild = NS(id=1, me=NS(id=99), default_role=NS(id=1),
                        get_channel_or_thread=self.channels.get)

    def source(self, message_id=100, channel_id=10, guild=None):
        return NS(id=message_id, channel=self.channels[channel_id], guild=guild or self.guild,
                  author=self.member, content='學姐就是 Rei，給我寫進長期記憶！')

    def remember(self, source=None, *, store=None, alias='學姐', target_id=8, name='Rei', reference=50):
        return (store or self.store).person.remember_alias(
            source or self.source(), alias=alias, target_id=target_id, target_name=name,
            reference_message_id=reference)

    def request(self, text, persona=7):
        return EventRequest(1, 10, 110, text, [], False, persona_user_id=persona)

    def test_read_back_after_commit_from_either_bot_and_preserve_first_source(self):
        self.assertEqual(self.remember(), 'saved')
        self.assertEqual(self.remember(store=self.peer, reference=49), 'saved')
        rows = self.peer.person.visible_aliases(self.guild, destination=self.channels[10], member=self.member)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0].alias, rows[0].target_name, rows[0].target_id, rows[0].source_message_id,
                          rows[0].reference_message_id), ('學姐', 'Rei', 8, 100, 50))

    def test_alias_and_exact_verified_name_recall_the_same_id_without_changing_legacy_names(self):
        refs = {'reply_references': [{'author_id': 8, 'author_bot': False, 'message_id': 50}]}
        self.assertTrue(self.store.person.observe(self.source(75), '這是Mori', refs))
        self.assertEqual(self.remember(), 'saved')
        self.assertEqual(self.peer.person.visible(self.guild)[0][:2], (8, 'Mori'))
        for text in ('學姐是誰', 'REI?', 'Ｒｅｉ最近好嗎'):
            request = self.request(text)
            context = self.peer.person.bind(request, self.guild, self.member)
            self.assertIn('"alias": "學姐"', context)
            self.assertIn('"discord_id": 8', context)
            self.assertIn('"name": "Rei"', context)
            self.assertEqual(request.identity_channels, [10])
            self.assertTrue(self.peer.person.valid(request, self.guild, self.member))
        self.assertEqual(self.peer.person.bind(self.request('XrEiXP'), self.guild, self.member), '')

    def test_normalized_alias_cannot_be_taken_by_another_discord_id(self):
        self.assertEqual(self.remember(alias='Senpai'), 'saved')
        self.assertEqual(self.remember(self.source(200), alias='Ｓｅｎｐａｉ', target_id=9), 'conflict')
        self.assertEqual([entry.target_id for entry in self.peer.person.visible_aliases(self.guild)], [8])
        guild2 = NS(id=2, me=self.guild.me, default_role=self.guild.default_role,
                    get_channel_or_thread=self.channels.get)
        self.assertEqual(self.remember(self.source(200, guild=guild2), alias='Senpai', target_id=9), 'saved')
        self.assertEqual([entry.target_id for entry in self.peer.person.visible_aliases(guild2)], [9])

    def test_newer_source_invalidates_pending_alias_context_and_does_not_reveal_old_source(self):
        self.assertEqual(self.remember(), 'saved')
        request = self.request('學姐是誰')
        self.peer.person.bind(request, self.guild, self.member)
        self.assertTrue(self.peer.person.valid(request, self.guild, self.member))

        self.assertEqual(self.remember(self.source(200, 20), name='ReiNew'), 'saved')
        self.assertFalse(self.peer.person.valid(request, self.guild, self.member))
        self.assertEqual(self.peer.person.visible_aliases(self.guild)[0].target_name, 'ReiNew')
        self.viewable[20] = False
        self.assertEqual(self.peer.person.visible_aliases(self.guild), [])
        self.assertEqual(self.remember(self.source(210), target_id=9), 'unavailable')

    def test_reused_discord_event_keeps_its_original_claim_after_a_later_confirmation(self):
        self.assertEqual(self.remember(), 'saved')
        self.assertEqual(self.remember(self.source(200)), 'saved')
        self.assertEqual(self.remember(alias='前輩', target_id=9), 'unavailable')
        result = self.peer.person.visible_aliases(self.guild)
        self.assertEqual([(entry.alias, entry.source_message_id) for entry in result], [('學姐', 200)])

    def test_failed_or_unverified_write_never_reads_as_saved(self):
        self.assertEqual(self.remember(reference=0), 'unavailable')
        self.assertEqual(self.remember(reference=101), 'unavailable')
        self.store.db.executescript("""
            CREATE TRIGGER suppress_alias AFTER INSERT ON chat_person_aliases
            BEGIN DELETE FROM chat_person_aliases; END;
        """)
        self.assertEqual(self.remember(), 'unavailable')
        self.assertEqual(self.peer.person.visible_aliases(self.guild), [])
