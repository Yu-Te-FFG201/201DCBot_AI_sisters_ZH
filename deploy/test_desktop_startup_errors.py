from codecs import BOM_UTF8
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

import discord

from bot.desktop import Launcher, open_worker_log
from bot.desktop_settings import Profile
from bot.main import start_bot
from bot.runtime.startup_errors import MissingMessageContentIntent


class StartupErrorsTest(unittest.IsolatedAsyncioTestCase):
    async def test_status_identifies_bot_and_does_not_keep_stale_error(self):
        with TemporaryDirectory() as directory:
            launcher = Launcher(Profile(Path(directory)))
            for role, code in [('music', 20), ('voice', 21)]:
                bot = SimpleNamespace(start=AsyncMock(side_effect=discord.PrivilegedIntentsRequired(None)))
                with self.assertRaises(MissingMessageContentIntent) as raised:
                    await start_bot(bot, 'unused', role, role=role)
                self.assertEqual(raised.exception.exit_code, code)
                launcher.worker = SimpleNamespace(returncode=code)
                state = await launcher.status()
                self.assertEqual(state['state'], 'failed')
                self.assertEqual(state['error'], {'code': 'message_content_intent', 'bot': role})
            launcher.worker = SimpleNamespace(returncode=1)
            self.assertEqual((await launcher.status())['state'], 'failed')
            self.assertNotIn('error', await launcher.status())
            launcher.worker = None
            self.assertNotIn('error', await launcher.status())

    def test_legacy_log_is_preserved_and_worker_writes_utf8(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            logs = root/'logs'
            logs.mkdir()
            legacy = '舊的日誌'.encode('gbk')
            log = logs/'bot.log'
            log.write_bytes(legacy)
            script = (
                "from bot import desktop\n"
                "async def denied():\n"
                "    raise desktop.MissingMessageContentIntent('voice', '語音服務 Bot')\n"
                "desktop.run_worker = denied\n"
                "raise SystemExit(desktop.main(['--worker']))\n"
            )
            with open_worker_log(logs) as output:
                result = subprocess.run(
                    [sys.executable, '-c', script], stdout=output, stderr=output,
                    env=dict(os.environ, PYTHONIOENCODING='gbk', DC_SOUNDER_PROFILE_DIR=str(root)),
                    timeout=15,
                )
            self.assertEqual(result.returncode, 21)
            self.assertIn('語音服務 Bot 缺少 Discord 特權 Intent', log.read_text(encoding='utf-8-sig'))
            with open_worker_log(logs) as output:
                output.write(b'new session\n')
            self.assertEqual(log.read_bytes().count(BOM_UTF8), 1)
            self.assertTrue(log.read_bytes().endswith(b'new session\n'))
            self.assertEqual([p.read_bytes() for p in logs.glob('bot.pre-utf8-*.log')], [legacy])


if __name__ == '__main__':
    unittest.main()
