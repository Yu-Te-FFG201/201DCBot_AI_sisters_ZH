"""Exercise production update logic without Discord, network, or real screen sessions."""
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import sqlite3
import subprocess
import sys
import unittest


UPDATER = Path(__file__).with_name('update_public.sh')
DRIVER = r'''
set -euo pipefail
PROJECT_DIR="$1"
source "$2"
read_public_release() { echo v0.1.2; }
fetch_public_release() { :; }
session_exists() { [[ -f "$PROJECT_DIR/running" ]]; }
stop_bot() { echo stop >>"$PROJECT_DIR/events"; rm -- "$PROJECT_DIR/running"; }
start_bot() {
    [[ "${DC_SOUNDER_SKIP_AUX_START:-0}" == 1 ]] || return 1
    echo start >>"$PROJECT_DIR/events"
    touch "$PROJECT_DIR/running"
}
update_failed="$3"
wait_updated_bot() {
    [[ "$update_failed" != fail || "$(git rev-parse HEAD)" == "$OLD_VERSION" ]]
}
shift 3
update_public "$@"
'''


class PublicUpdateTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)/'DC_sounder'
        self.root.mkdir()
        self.git('init', '-b', 'main')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.invalid')
        self.git('config', 'core.autocrlf', 'input')
        self.write('.gitignore', '.env\ndata/\nrunning\nevents\n')
        self.write('README.md', 'old release\n')
        self.write('bot/app.py', 'VERSION = 1\n')
        self.write('bot/site.py', 'SITE = 0\n')
        self.write('bot/obsolete.py', 'OLD = True\n')
        self.write('bot/preflight.py', 'from pathlib import Path\nassert Path(".env").read_text() == "TOKEN=fixture\\n"\n')
        self.git('add', '-A')
        self.git('commit', '-m', 'old')
        self.old = self.git('rev-parse', 'HEAD')
        self.git('switch', '-c', 'upstream')
        self.write('README.md', 'new release\n')
        self.write('bot/app.py', 'VERSION = 2\n')
        self.write('bot/new.py', 'NEW = True\n')
        self.git('rm', 'bot/obsolete.py')
        self.git('add', '-A')
        self.set_target()
        self.git('switch', 'main')
        self.write('.env', 'TOKEN=fixture\n')
        self.write('README.md', 'private runbook\n')
        self.write('bot/site.py', 'SITE = 123\n')
        # Real Windows-style line endings should not count as a local code edit.
        (self.root/'bot/app.py').write_bytes(b'VERSION = 1\r\n')
        (self.root/'running').touch()
        self.db = self.root/'data/chat.sqlite3'
        self.db.parent.mkdir()
        with sqlite3.connect(self.db) as conn:
            conn.execute('CREATE TABLE memory (name TEXT)')
            conn.execute('INSERT INTO memory VALUES (?)', ('fixture',))
        self.db_bytes = self.db.read_bytes()
        python = self.root/'.venv/bin/python'
        python.parent.mkdir(parents=True)
        python.symlink_to(sys.executable)

    def write(self, name, text):
        path = self.root/name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def git(self, *args):
        return subprocess.check_output(['git', *args], cwd=self.root,
                                       stderr=subprocess.PIPE, text=True).strip()

    def set_target(self):
        self.git('commit', '-m', 'new')
        self.new = self.git('rev-parse', 'HEAD')
        self.git('tag', '-f', 'v0.1.2', self.new)
        self.git('update-ref', 'refs/remotes/origin/main', self.new)

    def update(self, *args, fail=False):
        return subprocess.run(['bash','-c',DRIVER,'BOT_start.sh',str(self.root),
                               str(UPDATER), 'fail' if fail else 'ok', *args],
                              env={**os.environ, 'OLD_VERSION':self.old},
                              cwd=self.root, capture_output=True, text=True, timeout=20)

    def events(self):
        path = self.root/'events'
        return path.read_text().splitlines() if path.exists() else []

    def assert_private(self):
        self.assertEqual((self.root/'.env').read_text(), 'TOKEN=fixture\n')
        self.assertEqual(self.db.read_bytes(), self.db_bytes)
        self.assertEqual((self.root/'bot/site.py').read_text(), 'SITE = 123\n')
        self.assertEqual((self.root/'README.md').read_text(), 'private runbook\n')

    def test_check_does_not_apply_update_or_stop(self):
        result = self.update('--check')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git('rev-parse','HEAD'), self.old)
        self.assertEqual(self.events(), [])
        self.assert_private()

    def test_apply_preserves_local_files_and_backs_up_db(self):
        result = self.update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git('rev-parse','HEAD'), self.new)
        self.assertEqual(self.events(), ['stop', 'start'])
        self.assert_private()
        backups = list(self.root.parent.glob('DC_sounder_backups/*/data/chat.sqlite3'))
        self.assertEqual(len(backups), 1)
        with sqlite3.connect(backups[0]) as conn:
            self.assertEqual(conn.execute('SELECT * FROM memory').fetchall(), [('fixture',)])

    def test_failed_start_restores_only_update_paths(self):
        result = self.update(fail=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.git('rev-parse','HEAD'), self.old, result.stdout + result.stderr)
        self.assertEqual(self.events(), ['stop', 'start', 'stop', 'start'])
        self.assertFalse((self.root/'bot/new.py').exists())
        self.assertTrue((self.root/'bot/obsolete.py').is_file())
        self.assert_private()

    def test_conflicting_local_code_and_untracked_file_abort_without_stop(self):
        self.write('bot/app.py', 'VERSION = 55\n')
        self.assertNotEqual(self.update().returncode, 0)
        self.git('restore', 'bot/app.py')
        self.write('bot/new.py', 'PRIVATE = True\n')
        self.assertNotEqual(self.update().returncode, 0)
        self.assertEqual((self.root/'bot/new.py').read_text(), 'PRIVATE = True\n')
        self.assertEqual(self.events(), [])
        self.assert_private()

    def test_previously_stopped_stays_stopped(self):
        (self.root/'running').unlink()
        result = self.update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.events(), [])
        self.assert_private()

    def test_checkout_on_public_main_ahead_of_release_is_not_downgraded(self):
        self.git('restore', '--', 'README.md', 'bot/app.py', 'bot/site.py')
        self.git('merge', '--ff-only', 'upstream')
        self.git('tag', '-f', 'v0.1.2', self.old)
        result = self.update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.new)
        self.assertEqual(self.events(), [])


if __name__ == '__main__':
    unittest.main()
