import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from bot.application.speech import SpeechApplication
from bot.cogs.tts import TextToSpeech
from bot.desktop import Launcher, application
from bot.desktop_settings import Profile, SettingsError, validate
from bot.services.chat_identity import I401, U2501
from bot.services.tts_service import TTSService, hub_model_for


MODELS = [
    {'id': 'v-voice', 'name': '語音一', 'online': True},
    {'id': 'v-music', 'name': '語音二', 'online': True},
    {'id': 'offline', 'name': '暫停模型', 'online': False},
]


class DesktopHubModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_check_draft_models_without_saving_or_exposing_secrets(self):
        requests = []

        async def models(request):
            requests.append(request.headers.get('Authorization'))
            if requests[-1] != 'Bearer fixture-key':
                raise web.HTTPUnauthorized()
            return web.json_response({'data': [{**entry, 'internal': 'private'} for entry in MODELS]})

        hub = web.Application()
        hub.router.add_get('/v1/models', models)
        with TemporaryDirectory() as folder:
            profile = Profile(Path(folder))
            profile.save(validate({'hub_url': 'https://old.example', 'hub_key': 'old-key'}, profile.read()))
            before = profile.path.read_bytes()
            launcher = Launcher(profile)
            async with TestServer(hub) as server, TestClient(TestServer(application(launcher))) as client:
                headers = {'Authorization': 'Bearer '+launcher.key,
                           'Origin': str(client.make_url('/').origin())}
                url = str(server.make_url('/')).rstrip('/')
                path = '/api/actions/verify-hub'
                rejected = await client.post(path, json={'hub_url': url}, headers=headers)
                self.assertEqual(rejected.status, 400)
                self.assertFalse(requests)
                response = await client.post(path, json={'hub_url': url, 'hub_key': 'fixture-key'}, headers=headers)
                self.assertEqual(await response.json(), {'models': 3, 'choices': MODELS})
                self.assertEqual(requests, ['Bearer fixture-key'])
            self.assertEqual(profile.path.read_bytes(), before)

    async def test_profile_runs_independent_default_models_and_keeps_explicit_override(self):
        with TemporaryDirectory() as folder:
            profile = Profile(Path(folder))
            profile.save(validate({'tts': 'hub', 'hub_url': 'https://hub.example', 'hub_key': 'fixture-key',
                                   'music_token': 'music', 'voice_token': 'voice',
                                   'hub_voice_model': 'v-voice', 'hub_music_model': 'v-music'}, profile.read()))
            self.assertNotIn('hub_key', profile.public())
            with patch.dict(os.environ, profile.worker_environment()):
                tts = TTSService(NS(tts_backend='gpt-sovits'), Path(folder)/'audio')
                tts._gpt_sovits_profile = Mock(return_value=NS(text_lang='zh'))
                tts.synthesize_model = AsyncMock()
                for identity, expected in ((I401, 'v-voice'), (U2501, 'v-music')):
                    await tts.synthesize('你好', identity.voice_profile)
                    tts.synthesize_model.assert_awaited_with('你好', expected, 'zh')
                    cog = NS(bot=NS(chat_identity=identity), tts=NS(list_hub_models=AsyncMock(return_value=MODELS)),
                             _set_auto_tts=AsyncMock())
                    ctx = NS(reply=AsyncMock())
                    for command in (TextToSpeech.tauto_command, TextToSpeech.trtauto_command):
                        await command.callback(cog, ctx)
                        self.assertEqual(cog._set_auto_tts.await_args.args[1], expected)
                speech = NS(tts=tts, _sanitize_tts_text=lambda text: text, cancel_idle_disconnect=Mock(),
                            _play_audio_path=Mock(), bot=NS(chat_identity=I401))
                await SpeechApplication(speech).generate_and_play(NS(channel=None), None, None, '你好', model='manual')
                tts.synthesize_model.assert_awaited_with('你好', 'manual', None)

            profile.save(validate({'tts': 'edge'}, profile.read()))
            with patch.dict(os.environ, profile.worker_environment()):
                self.assertEqual(os.getenv('TTS_GATEWAY_PRIMARY_MODEL'), '')
                self.assertEqual(hub_model_for('primary'), 'murasame')
                self.assertEqual(hub_model_for('secondary'), 'kayoko')
            self.assertEqual(profile.public()['hub_voice_model'], 'v-voice')

    def test_rejects_malformed_model_id(self):
        for value in (None, {}, 'bad\nmodel', ' padded ', 'x' * 101):
            with self.subTest(value=value), self.assertRaises(SettingsError):
                validate({'hub_music_model': value}, {})
