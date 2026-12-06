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
    def test_same_account_host_temp_enumeration_is_not_contained(self):
        # Roots prevent accidental sharing, not deliberate same-account discovery.
        from agentic.safeio import run_bounded
        home = pool._private_parent()
        done = run_bounded([sys.executable, '-B', '-c',
            'import os,sys; assert sys.argv[1] in os.listdir(sys.argv[2])',
            home.name, str(home.parent)], cwd=home, timeout=30)
        self.assertEqual(0, done.returncode, done.stderr.decode())

    def test_private_root_keeps_identity_and_delete_sharing_pins(self):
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

    def test_pooled_roots_support_installer_and_verifier_ancestor_pinning(self):
        # M140b: installer and published 1.9.5 use readable ancestor pins.
        from agentic.safeio import run_bounded
        source = Path(tempfile.gettempdir()) / ('awf271-pin-' + uuid.uuid4().hex[:8])
        source.mkdir()
        (source / 'sentinel').write_text('pinned', encoding='utf-8')
        code = """
import importlib.util, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from agentic.safeio import Tree
spec = importlib.util.spec_from_file_location('portable_installer', sys.argv[2])
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)
root = Path.cwd()
publication = installer.Publication()
with publication.stack:
    publication.pin(root)
    with Tree(root) as tree:
        tree.check_parents()
        assert tree.read('sentinel') == b'pinned'
"""
        for jobs in (2, 3):
            def execute(index, cancelled):
                home, _, target, environment, interpreter = pool.prepare_child(
                    source, source, None, index, os.environ, cancelled, sys.executable)
                done = run_bounded([str(interpreter), '-B', '-c', code,
                    str(ROOT / '.agentic/lib'),
                    str(ROOT / 'global/awf-portable/scripts/install_skill.py')],
                    cwd=target, env=environment, timeout=30, cancel_event=cancelled)
                self.assertEqual(0, done.returncode, done.stderr.decode())
                return home
            with self.subTest(jobs=jobs), pool.shard_results(jobs, jobs, execute) as results:
                self.assertEqual(jobs, len(set(results)))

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




class PoolToolConfigurationTests(unittest.TestCase):
    def work(self):
        home = Path(tempfile.gettempdir()) / ('awf271-config-' + uuid.uuid4().hex[:8])
        home.mkdir()
        return home

    def test_pip_configuration_cannot_route_sibling_logs_or_install_paths(self):
        from agentic.safeio import run_bounded
        source = self.work()
        shared = source / 'shared.log'
        config = source / 'pip.ini'
        config.write_text('[global]\nlog = ' + str(shared) + '\n'
                          'cache-dir = ' + str(source / 'cache') + '\n'
                          'target = ' + str(source / 'target') + '\n', encoding='utf-8')
        supplied = {**os.environ, 'PIP_CONFIG_FILE': str(config)}
        for key in tuple(supplied):
            if key.upper() == 'PIP_LOG':
                supplied.pop(key)
        logs = []
        for index in range(2):
            home, _, target, environment, interpreter = pool.prepare_child(
                source, source, None, index, supplied, None, sys.executable)
            self.assertEqual(os.devnull, environment['PIP_CONFIG_FILE'])
            self.assertEqual(str(home / 'evidence/pip.log'), environment['PIP_LOG'])
            code = """
import os
from pathlib import Path
from pip._internal.commands import create_command
command = create_command('install')
options, _ = command.parse_args([])
assert options.log == os.environ['PIP_LOG'], options.log
assert options.cache_dir == os.environ['PIP_CACHE_DIR'], options.cache_dir
assert options.target_dir is None, options.target_dir
# Exercise pip's actual logging setup, without installing or accessing a network.
from pip._internal.utils.logging import setup_logging
setup_logging(verbosity=0, no_color=True, user_log_file=options.log)
import logging
logging.getLogger('pip').info('private child log')
assert Path(options.log).is_file()
"""
            done = run_bounded([str(interpreter), '-B', '-c', code], cwd=target,
                               env=environment, timeout=30)
            self.assertEqual(0, done.returncode, done.stderr.decode())
            logs.append(Path(environment['PIP_LOG']))
        self.assertNotEqual(*logs)
        self.assertTrue(all('private child log' in log.read_text() for log in logs))
        self.assertFalse(shared.exists())
        self.assertFalse((source / 'cache').exists())
        self.assertFalse((source / 'target').exists())
        self.assertEqual(str(config), supplied['PIP_CONFIG_FILE'])

    def test_coverage_and_pytest_configuration_and_options_are_private(self):
        source = self.work()
        config = source / 'shared.rc'
        config.write_text('[run]\ndata_file = shared.coverage\n', encoding='utf-8')
        supplied = {**os.environ, 'COVERAGE_RCFILE': str(config),
                    'COVERAGE_PROCESS_START': str(config),
                    'PYTEST_ADDOPTS': '--basetemp=shared -o cache_dir=shared --log-file=shared',
                    'PYTEST_PLUGINS': 'shared_plugin', 'PYTEST_DEBUG_TEMPROOT': str(source)}
        home, _, _, environment, _ = pool.prepare_child(
            source, source, None, 0, supplied, None, sys.executable)
        self.assertEqual(b'', Path(environment['COVERAGE_RCFILE']).read_bytes())
        self.assertEqual(os.devnull, environment['COVERAGE_RCFILE'])
        self.assertEqual(os.devnull, environment['COVERAGE_PROCESS_START'])
        import shlex
        self.assertEqual(['-c', os.devnull, '-o',
                          'cache_dir=' + str(home / 'cache/pytest')],
                         shlex.split(environment['PYTEST_ADDOPTS']))
        self.assertEqual(b'', Path(os.devnull).read_bytes())
        self.assertNotIn('PYTEST_PLUGINS', environment)
        self.assertEqual(str(home / 't'), environment['PYTEST_DEBUG_TEMPROOT'])
        self.assertEqual('--basetemp=shared -o cache_dir=shared --log-file=shared',
                         supplied['PYTEST_ADDOPTS'])

    def test_git_config_writable_routes_are_refused_before_allocation(self):
        # Probe admission mappings only: never launch with Git overrides.
        for supplied in ({'GIT_CONFIG_GLOBAL': 'shared.cfg'},
                         {'GIT_CONFIG_SYSTEM': 'shared.cfg'},
                         {'GIT_CONFIG_GLOBAL': 'shared.cfg', 'git_config_global': os.devnull},
                         {'GIT_CONFIG_PARAMETERS': "'include.path=shared.cfg'"},
                         {'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'include.path',
                          'GIT_CONFIG_VALUE_0': 'shared.cfg'}):
            with self.subTest(supplied=supplied), \
                    mock.patch.object(pool, '_private_parent') as allocate, \
                    mock.patch.object(pool, 'run_bounded') as launch:
                with self.assertRaisesRegex(ValueError, 'inherited Git configuration'):
                    pool.prepare_child(ROOT, ROOT, None, 0, supplied, None, sys.executable)
                allocate.assert_not_called()
                launch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
