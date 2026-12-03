import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

from bot.desktop import Launcher, application
from bot.desktop_settings import Profile, SettingsError


AVAILABLE = {'state': 'available', 'version': '0.1.5', 'latest': '0.1.6'}


class DesktopUpdateTest(unittest.IsolatedAsyncioTestCase):
    async def test_verified_update_does_not_start_or_stop_worker(self):
        with TemporaryDirectory() as folder:
            profile = Profile(Path(folder))
            launcher = Launcher(profile)
            launcher.can_install_updates = True
            verified = profile.directory/'updates/0.1.6/DC-Sounder/DC-Sounder'
            finish = asyncio.Event()

            async def prepare(root):
                self.assertEqual(root, profile.directory)
                await finish.wait()
                return verified

            with (
                patch('bot.desktop.check_release', AsyncMock(return_value=AVAILABLE)),
                patch('bot.desktop.prepare_update', side_effect=prepare),
            ):
                async with TestClient(TestServer(application(launcher))) as client:
                    path = '/api/actions/install-update'
                    headers = {'Authorization': 'Bearer '+launcher.key,
                               'Origin': str(client.make_url('/').origin())}
                    response = await client.post('/api/actions/check-update', json={}, headers=headers)
                    self.assertEqual((await response.json())['release'], AVAILABLE)
                    denied = await client.post(path, json={})
                    self.assertEqual(denied.status, 401)
                    launcher.worker = SimpleNamespace(returncode=None)
                    denied = await client.post(path, json={}, headers=headers)
                    self.assertEqual(denied.status, 400)
                    self.assertIsNone(launcher.update_job)
                    launcher.worker = None
                    response = await client.post(path, json={}, headers=headers)
                    self.assertEqual((await response.json())['update_install'], 'installing')
                    with self.assertRaises(SettingsError):
                        await launcher.start()
                    with self.assertRaises(SettingsError):
                        await launcher.install_model()
                    with self.assertRaises(SettingsError):
                        await launcher.install_update()
                    finish.set()
                    await launcher.update_job
                    self.assertTrue(launcher.update_ready.is_set())
                    self.assertEqual(launcher.updated_executable, verified)
                    self.assertEqual((await launcher.status())['update_install'], 'restarting')
                    self.assertIsNone(launcher.worker)

    async def test_failed_download_keeps_launcher_usable_and_source_does_not_install(self):
        with TemporaryDirectory() as folder:
            launcher = Launcher(Profile(Path(folder)))
            launcher.release = AVAILABLE
            launcher.can_install_updates = False
            with self.assertRaises(SettingsError):
                await launcher.install_update()
            launcher.can_install_updates = True
            with (
                patch('bot.desktop.prepare_update', AsyncMock(return_value=None)),
                patch('bot.desktop.check_release', AsyncMock(return_value=AVAILABLE)),
            ):
                await launcher.install_update()
                await launcher.update_job
                self.assertEqual((await launcher.status())['update_install'], 'failed')
                self.assertFalse(launcher.update_ready.is_set())
                launcher.require_no_update_install()
