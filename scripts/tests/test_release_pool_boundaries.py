from pathlib import Path
import os
import sys
import tempfile
from types import SimpleNamespace
import uuid
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'scripts'), str(ROOT / '.agentic/lib')]
import release_shard_pool as pool


class PoolBoundaryTests(unittest.TestCase):
    def test_parent_cannot_be_enumerated_by_normal_child(self):
        from agentic.safeio import run_bounded
        home = pool._private_parent()
        done = run_bounded([sys.executable, '-B', '-c',
            'import os,sys; os.listdir(sys.argv[1])', str(home.parent)],
            cwd=home, timeout=30)
        self.assertNotEqual(0, done.returncode)
        self.assertIn(b'PermissionError', done.stderr)

    def test_nonlistable_parent_keeps_identity_and_delete_sharing_pins(self):
        import ctypes
        from agentic import safeio
        home = pool._private_parent()
        with safeio.Tree(home) as tree:
            tree.check_parents()
            self.assertEqual(home, tree.root)
            if os.name == 'nt':
                handle = safeio.kernel.CreateFileW(str(home.parent), 0x10000, 7, None,
                                                   3, 0x02200000, None)
                error = ctypes.get_last_error()
                if handle != safeio.INVALID_HANDLE:
                    safeio.kernel.CloseHandle(handle)
                self.assertEqual(safeio.INVALID_HANDLE, handle)
                self.assertEqual(32, error)
            with self.assertRaises(PermissionError):
                list(home.parent.iterdir())

    def test_windows_budget_checks_actual_host_and_refuses_before_allocation(self):
        host = Path('C' + ':/' + 'x' * 47)
        length = pool.check_path_budget(ROOT, host, windows=True)
        self.assertLessEqual(length, 259)
        with self.assertRaisesRegex(ValueError, 'Windows path budget.*sequential'):
            pool.check_path_budget(ROOT, Path('C' + ':/' + 'x' * 100), windows=True)
        with mock.patch.object(pool, 'check_path_budget', side_effect=ValueError('budget')), \
                mock.patch.object(pool, '_private_parent') as allocate:
            with self.assertRaisesRegex(ValueError, 'budget'):
                pool.prepare_child(ROOT, ROOT, None, 0, {}, None, sys.executable)
            allocate.assert_not_called()


class PoolEnvironmentCaseTests(unittest.TestCase):
    def prepare_environment(self, supplied, *, windows):
        home = Path(tempfile.gettempdir()) / ('awf271-case-' + uuid.uuid4().hex[:8])
        home.mkdir()
        with mock.patch.object(pool, 'os', SimpleNamespace(name='nt' if windows else 'posix')), \
                mock.patch.object(pool, '_private_parent', return_value=home), \
                mock.patch.object(pool, 'check_path_budget'), \
                mock.patch.object(pool, '_copy_tree'):
            result = pool.prepare_child(home, home, None, 0, supplied, None, sys.executable)
        self.assertEqual(supplied, self.supplied, 'preparation mutated the caller mapping')
        return home, result[3]

    def test_windows_removes_every_case_variant_of_every_writable_name(self):
        locations = {**pool.WRITABLE_LOCATIONS, **pool.OPTIONAL_WRITABLE_LOCATIONS}
        self.supplied = {variant: 'shared-' + variant for key in locations
                         for variant in (key, key.lower(), key.title())}
        self.supplied.update({variant: 'shared-' + variant
                              for key in ('HOMEDRIVE', 'HOMEPATH')
                              for variant in (key, key.lower(), key.title())})
        home, environment = self.prepare_environment(dict(self.supplied), windows=True)
        for key, suffix in locations.items():
            with self.subTest(key=key):
                self.assertEqual([key], [name for name in environment if name.upper() == key])
                self.assertEqual(str(home / suffix), environment[key])

        for key in ('HOMEDRIVE', 'HOMEPATH'):
            self.assertEqual([key], [name for name in environment if name.upper() == key])
        self.assertEqual(str(home / 'profile'),
                         environment['HOMEDRIVE'] + environment['HOMEPATH'])

    def test_windows_selects_optional_locations_without_uppercase_input(self):
        for spelling in (str.lower, str.title):
            self.supplied = {spelling(key): 'shared-' + key
                             for key in pool.OPTIONAL_WRITABLE_LOCATIONS}
            home, environment = self.prepare_environment(dict(self.supplied), windows=True)
            for key, suffix in pool.OPTIONAL_WRITABLE_LOCATIONS.items():
                with self.subTest(spelling=spelling.__name__, key=key):
                    self.assertEqual([key], [name for name in environment if name.upper() == key])
                    self.assertEqual(str(home / suffix), environment[key])

    def test_posix_isolates_exact_names_and_preserves_other_case_spellings(self):
        # These consumers use uppercase names on POSIX; other spellings are distinct.
        locations = {**pool.WRITABLE_LOCATIONS, **pool.OPTIONAL_WRITABLE_LOCATIONS}
        for uppercase in (False, True):
            self.supplied = {variant: 'shared-' + variant for key in locations
                             for variant in ((key, key.lower(), key.title()) if uppercase
                                             else (key.lower(), key.title()))}
            home, environment = self.prepare_environment(dict(self.supplied), windows=False)
            for key, suffix in locations.items():
                with self.subTest(uppercase=uppercase, key=key):
                    if uppercase or key in pool.WRITABLE_LOCATIONS:
                        self.assertEqual(str(home / suffix), environment[key])
                    else:
                        self.assertNotIn(key, environment)
                    for variant in (key.lower(), key.title()):
                        self.assertEqual(self.supplied[variant], environment[variant])


    def test_posix_pip_reads_uppercase_prefix_with_lowercase_option_names(self):
        # pip normalizes the option suffix after accepting its exact PIP_ prefix.
        locations = {key: value for key, value in
                     {**pool.WRITABLE_LOCATIONS, **pool.OPTIONAL_WRITABLE_LOCATIONS}.items()
                     if key.startswith('PIP_')}
        for uppercase in (False, True):
            self.supplied = {key[:4] + key[4:].lower(): 'shared-' + key for key in locations}
            if uppercase:
                self.supplied.update({key: 'shared-upper-' + key for key in locations})
            home, environment = self.prepare_environment(dict(self.supplied), windows=False)
            for key, suffix in locations.items():
                with self.subTest(uppercase=uppercase, key=key):
                    self.assertEqual(str(home / suffix), environment[key])
                    self.assertNotIn(key[:4] + key[4:].lower(), environment)


if __name__ == '__main__':
    unittest.main()
