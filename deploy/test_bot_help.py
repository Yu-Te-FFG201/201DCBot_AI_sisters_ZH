import re
from types import SimpleNamespace
import unittest

from bot.cogs.captions import SpeechCaptions
from bot.cogs.gemini_chat import GeminiChat
from bot.cogs.help import Help, help_embed
from bot.cogs.moderation import Moderation
from bot.cogs.music import Music
from bot.cogs.translate import Translate
from bot.cogs.tts import TextToSpeech


def command_names(*cogs):
    hybrid = {command.app_command.name
              for cog in cogs for command in cog.__cog_commands__
              if getattr(command, 'app_command', None) is not None}
    return hybrid | {command.name for cog in cogs for command in cog.__cog_app_commands__}


class HelpTest(unittest.TestCase):
    def test_each_role_lists_its_registered_commands(self):
        for role, base in (
            ('voice-service', (TextToSpeech, SpeechCaptions, Translate, Help)),
            ('music-management', (Music, Moderation, Help)),
        ):
            for ai in (False, True):
                with self.subTest(role=role, ai=ai):
                    cogs = base + ((GeminiChat,) if ai else ())
                    if ai and role == 'music-management':
                        cogs += (TextToSpeech,)
                    names = command_names(*cogs)
                    bot = SimpleNamespace(service_role=role, tree=SimpleNamespace(
                        get_command=lambda name: name if name in names else None))
                    embed = help_embed(bot)
                    sections = '\n'.join(field.value for field in embed.fields)
                    listed = set(re.findall(r'^`/(\w+)', sections, re.MULTILINE)) | {'help'}
                    self.assertEqual(listed, names)
                    self.assertEqual('尚未啟用 AI 聊天' in [field.name for field in embed.fields], not ai)
                    self.assertEqual('/chatwatch action:start' in sections, ai)
                    self.assertLessEqual(len(embed), 6000)
                    self.assertTrue(all(len(field.value) <= 1024 for field in embed.fields))
