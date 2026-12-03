from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from bot.desktop_settings import Profile, SettingsError, validate


class DesktopChatKeysTest(unittest.TestCase):
    def test_single_provider_keys_are_private_and_sufficient(self):
        for key, flag, env_var in (
            ('openai_key', 'openai_configured', 'OPENAI_API_KEY'),
            ('deepseek_key', 'deepseek_configured', 'DEEPSEEK_API_KEY'),
        ):
            with self.subTest(provider=key), TemporaryDirectory() as folder:
                profile = Profile(Path(folder))
                profile.save(validate({'music_token':'music', 'voice_token':'voice', 'ai':True,
                                       key:'fixture-key'}, profile.read()))
                self.assertTrue(profile.public()[flag])
                self.assertNotIn(key, profile.public())
                self.assertEqual(profile.worker_environment()[env_var], 'fixture-key')
                self.assertEqual(profile.worker_environment()['GEMINI_API_KEYS'], '')
                profile.save(validate({'ai':False}, profile.read()))
                self.assertEqual(profile.worker_environment()[env_var], '')
                self.assertTrue(profile.public()[flag])
                profile.save(validate({key:'', 'ai':True}, profile.read()))
                self.assertFalse(profile.public()[flag])
                with self.assertRaises(SettingsError):
                    profile.worker_environment()

    def test_existing_gemini_profile_loads_with_no_new_keys(self):
        value = validate({'music_token':'music', 'voice_token':'voice', 'gemini':['fixture-gemini']}, {})
        self.assertEqual(value['gemini'], ['fixture-gemini'])
        self.assertEqual(value['openai_key'], '')
        self.assertEqual(value['deepseek_key'], '')
