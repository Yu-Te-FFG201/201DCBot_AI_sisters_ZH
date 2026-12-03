import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from bot.runtime.media_tools import find_ffmpeg


class MediaToolsTest(unittest.TestCase):
    def test_bundled_binary_takes_precedence_over_system(self):
        name = 'ffmpeg.exe' if os.name == 'nt' else 'ffmpeg'
        with TemporaryDirectory(prefix='DC Sounder ') as directory:
            root = Path(directory).resolve()
            bundled = root / 'media-tools' / name
            bundled.parent.mkdir()
            bundled.touch(mode=0o755)
            with patch.object(sys, 'frozen', True, create=True), \
                 patch.object(sys, 'executable', str(root / 'DC-Sounder')), \
                 patch.dict(os.environ, {'PATH': ''}):
                self.assertEqual(find_ffmpeg(), str(bundled))

    def test_source_uses_system_path(self):
        with patch.object(sys, 'frozen', False, create=True), \
             patch('bot.runtime.media_tools.shutil.which', return_value='/system/ffmpeg') as which:
            self.assertEqual(find_ffmpeg(), '/system/ffmpeg')
            which.assert_called_once_with('ffmpeg')


if __name__ == '__main__':
    unittest.main()
