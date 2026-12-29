"""The hand-run upload to Google Drive: what it offers, and the rclone command it runs."""
import contextlib
import importlib.machinery
import importlib.util
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / 'deploy/tools/todrive'
loader = importlib.machinery.SourceFileLoader('todrive', str(SCRIPT))
todrive = importlib.util.module_from_spec(importlib.util.spec_from_loader('todrive', loader))
with mock.patch('sys.dont_write_bytecode', True):
    loader.exec_module(todrive)


class ToDriveTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.downloads = self.root / 'complete'
        self.downloads.mkdir()
        config = self.root / 'config'
        config.mkdir()
        (config / 'rclone.conf').touch()
        self.commands = []
        for name, value in (('DOWNLOADS', self.downloads), ('CONFIG', config)):
            patch = mock.patch.object(todrive, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def add(self, path, age):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('x')
        os.utime(path, (1_000_000 - age,) * 2)
        return path

    def run_tool(self, *args, code=0):
        def run(command, **_):
            self.commands.append(command)
            return mock.Mock(returncode=code)
        with mock.patch.object(todrive.subprocess, 'run', run), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            todrive.main(list(args))

    def test_offers_finished_downloads_newest_first_without_the_apps_own(self):
        old = self.add(self.downloads / 'old.epub', 50)
        new = self.add(self.downloads / 'new.epub', 1)
        direct = self.add(self.downloads / 'prowlarr/direct.epub', 20)
        self.add(self.downloads / 'sonarr/episode.mkv', 0)
        self.assertEqual(todrive.choices(self.downloads), [new, direct, old])

    def test_another_folder_is_offered_whole(self):
        self.add(self.root / 'other/sonarr/file', 0)
        self.assertEqual([e.name for e in todrive.choices(self.root / 'other')], ['sonarr'])

    def test_uploads_to_the_default_or_a_chosen_folder(self):
        book = self.add(self.downloads / 'a, "b": c.epub', 0)
        self.run_tool(str(book))
        self.run_tool('--to', '/Books/Spanish/', str(book))
        self.assertIn('gdrive:MartinFlix/a, "b": c.epub', self.commands[0])
        self.assertIn('gdrive:Books/Spanish/a, "b": c.epub', self.commands[1])

    def test_a_folder_name_with_commas_and_quotes_is_mounted_read_only(self):
        book = self.add(self.downloads / 'x, "y"/book.epub', 0)
        self.run_tool(str(book))
        source = str(book.parent).replace('"', '""')
        self.assertIn(f'type=bind,"src={source}",dst=/source,readonly', self.commands[0])

    def test_a_failed_upload_ends_with_an_error(self):
        book = self.add(self.downloads / 'book.epub', 0)
        with self.assertRaises(SystemExit) as raised:
            self.run_tool(str(book), code=1)
        self.assertIn('todrive setup', str(raised.exception))

    def test_needs_the_sign_in_first(self):
        (todrive.CONFIG / 'rclone.conf').unlink()
        with self.assertRaises(SystemExit) as raised:
            self.run_tool('book.epub')
        self.assertIn('todrive setup', str(raised.exception))
        self.assertEqual(self.commands, [])

    def test_can_only_see_its_own_files_on_drive(self):
        self.assertEqual(todrive.client_config('id', 'secret')['gdrive']['scope'], 'drive.file')


if __name__ == '__main__':
    unittest.main()
