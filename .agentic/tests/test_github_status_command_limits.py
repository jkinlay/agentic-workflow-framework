"""Bound complete status inventories before Windows CreateProcessW launches."""
import json
import subprocess
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '.agentic/lib'))

from agentic import ValidationError
from agentic.installer import CODEOWNERS, CONFIG, INSTALLED, PROVENANCE, managed
from agentic.providers import github_status as status
from agentic.providers.github_status import (WINDOWS_COMMAND_LINE_LIMIT,
                                              WINDOWS_COMMAND_LINE_SAFETY_MARGIN)
from source_only import skip_unless_source_repo


def command_units(command):
    return len(subprocess.list2cmdline(command).encode('utf-16-le')) // 2 + 1


class WindowsStatusInventoryTests(unittest.TestCase):
    def observation(self):
        observation = status.Observation.__new__(status.Observation)
        observation.root = ROOT
        observation.git_exe = 'git.exe'
        observation.deadline = status.time.monotonic() + 60
        observation.total = 0
        return observation

    def read_paths(self, observation, prefix, paths, margin=WINDOWS_COMMAND_LINE_SAFETY_MARGIN):
        seen = []
        launches = []
        case = self

        class Process:
            returncode = 0

            def __init__(self, command, *, stdin, stdout, stderr, env):
                units = command_units(command)
                case.assertLessEqual(units, WINDOWS_COMMAND_LINE_LIMIT - margin)
                launches.append(units)
                split = command.index('--')
                case.assertEqual(tuple(command[split-len(prefix):split]), prefix)
                batch = command[split+1:]
                case.assertTrue(batch)
                seen.extend(batch)
                stdout.write(b''.join(path.encode('utf-8') + b'\0' for path in batch))

            def poll(self):
                return 0

        with patch.object(status.subprocess, 'Popen', Process):
            raw = observation.git(*prefix, '--', *paths)
        self.assertEqual(seen, list(paths))
        self.assertEqual(raw, b''.join(path.encode('utf-8') + b'\0' for path in paths))
        self.assertEqual(observation.total, len(raw))
        return launches

    def test_large_status_path_reads_bound_every_launch_and_retain_every_path(self):
        paths = tuple('.agentic/tests/standards 測\U0001f600-' + str(index) + '.py'
                      for index in range(1600))
        for prefix in (('ls-tree', '-z', 'HEAD'), ('ls-files', '--stage', '-z'),
                       ('ls-files', '--eol', '-z'), ('check-attr', '-z', 'filter')):
            with self.subTest(prefix=prefix):
                launches = self.read_paths(self.observation(), prefix, paths)
                self.assertGreater(len(launches), 1)

    def test_single_oversized_argument_is_refused_before_launch(self):
        with patch.object(status.subprocess, 'Popen') as launch:
            with self.assertRaisesRegex(ValidationError, 'command line'):
                self.observation().git('ls-tree', '-z', 'HEAD', '--', 'x' * 32768)
            launch.assert_not_called()

    def test_split_status_read_retains_original_output_limit(self):
        class Process:
            returncode = 0

            def __init__(self, command, *, stdin, stdout, stderr, env):
                stdout.write(b'x' * (status.MAX_BYTES // 2 + 1))

            def poll(self):
                return 0

        paths = tuple('standards/' + str(index) + '-' + 'x' * 100 for index in range(400))
        with patch.object(status.subprocess, 'Popen', Process):
            with self.assertRaisesRegex(ValidationError, 'output exceeds limit'):
                self.observation().git('ls-tree', '-z', 'HEAD', '--', *paths)

    @skip_unless_source_repo()
    def test_current_installed_inventory_and_doubled_inventory_keep_launch_margin(self):
        # Mirror complete_receipt/installed_bytes, including project-owned metadata.
        manifest = json.loads((ROOT / 'MANIFEST.json').read_text(encoding='utf-8'))
        paths = (INSTALLED, CONFIG, PROVENANCE, *(path for path in manifest['files']
                 if managed(path) and path not in (CONFIG, PROVENANCE, CODEOWNERS)), CODEOWNERS)
        prefix = ('ls-tree', '-z', 'HEAD')
        for factor in (1, 2):
            with self.subTest(inventory_factor=factor):
                observation = self.observation()
                # The inventory comes from the manifest; all Git launches are mocked.
                command = [observation.git_exe, '--no-replace-objects', '-c',
                           'core.fsmonitor=false', '-c', 'core.hooksPath=' + status.os.devnull,
                           '-C', str(ROOT), *prefix, '--', *(paths * factor)]
                units = command_units(command)
                launches = self.read_paths(observation, prefix, paths * factor)
                if factor == 2:
                    self.assertGreater(units, WINDOWS_COMMAND_LINE_LIMIT)
                    self.assertGreater(len(launches), 1)
                print(f'Inventory x{factor}: paths={len(paths) * factor}, '
                      f'unbatched_utf16_units={units}, launches={launches}, '
                      f'minimum_margin={WINDOWS_COMMAND_LINE_LIMIT - max(launches)}')


if __name__ == '__main__':
    unittest.main()
