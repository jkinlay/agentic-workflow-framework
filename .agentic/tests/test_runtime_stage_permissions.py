"""AWF-299: private published stages under permissive process umasks."""
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

import test_provision_runtime as provision_tests
from agentic import ValidationError


class StagePermissionTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows permission normalization is a no-op')
    def test_windows_stage_permissions_do_not_use_posix_mutations(self):
        from agentic.runtime_reuse import secure_runtime_permissions
        with patch('agentic.runtime_reuse.Tree', side_effect=AssertionError('POSIX mutation on Windows')):
            secure_runtime_permissions(Path('unused-stage'))

    @unittest.skipUnless(os.name == 'posix', 'POSIX stage permission contract')
    def test_normalization_preserves_bytes_and_other_mode_bits_without_following_lib64(self):
        from agentic.runtime_reuse import secure_runtime_permissions
        with tempfile.TemporaryDirectory() as raw:
            stage = Path(raw) / 'stage'
            (stage / 'lib').mkdir(parents=True)
            (stage / 'empty').mkdir()
            (stage / 'lib/module.py').write_bytes(b'unchanged module')
            (stage / 'python').write_bytes(b'unchanged executable')
            (stage / 'lib64').symlink_to('lib', target_is_directory=True)
            modes = {'.': 0o777, 'lib': 0o775, 'empty': 0o773,
                     'lib/module.py': 0o666, 'python': 0o777}
            for relative, mode in modes.items():
                (stage / relative).chmod(mode)
            def alias_identity():
                info = (stage / 'lib64').lstat()
                return info.st_dev, info.st_ino, info.st_mode, info.st_mtime_ns, info.st_ctime_ns
            alias = alias_identity()
            secure_runtime_permissions(stage)
            self.assertEqual({relative: mode & ~0o022 for relative, mode in modes.items()},
                             {relative: stat.S_IMODE((stage / relative).stat().st_mode) for relative in modes})
            self.assertEqual(b'unchanged module', (stage / 'lib/module.py').read_bytes())
            self.assertEqual(b'unchanged executable', (stage / 'python').read_bytes())
            self.assertEqual(alias, alias_identity())
            self.assertEqual('lib', os.readlink(stage / 'lib64'))

    @unittest.skipUnless(os.name == 'posix', 'POSIX stage permission contract')
    def test_unsafe_entries_refuse_before_any_permission_mutation(self):
        from agentic.runtime_reuse import secure_runtime_permissions
        for fault in ('symlink', 'hardlink', 'fifo'):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as raw:
                stage = Path(raw) / 'stage'
                stage.mkdir()
                owner = Path(raw) / 'owner'
                owner.write_bytes(b'owner data')
                owner.chmod(0o666)
                leaf = stage / 'foreign'
                if fault == 'symlink':
                    leaf.symlink_to(owner)
                elif fault == 'hardlink':
                    os.link(owner, leaf)
                else:
                    os.mkfifo(leaf)
                with patch('os.fchmod', side_effect=AssertionError('premature permission mutation')):
                    with self.assertRaises(ValidationError):
                        secure_runtime_permissions(stage)
                self.assertEqual(b'owner data', owner.read_bytes())
                self.assertEqual(0o666, stat.S_IMODE(owner.stat().st_mode))


class ProvisionPermissionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        provision_tests.CloneRuntimeTests.setUpClass()
        cls.addClassCleanup(provision_tests.CloneRuntimeTests.doClassCleanups)

    def setUp(self):
        self.fixture = provision_tests.CloneRuntimeTests('runTest')
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_security_step_precedes_validation_and_only_receives_fresh_stages(self):
        from agentic import adoption_config as adoption, runtime_reuse
        f = self.fixture
        final = f.root / '.agentic/.venv'
        secured = []
        original_validate = adoption._validate_runtime
        def secure(stage):
            self.assertNotEqual(final, stage)
            self.assertTrue(stage.name.startswith('.venv.staging-'))
            self.assertTrue(stage.is_dir())
            secured.append(stage)
            return original_secure(stage)
        def validate(interpreter, *args):
            self.assertTrue(secured)
            self.assertTrue(interpreter.is_relative_to(secured[-1]) or interpreter.is_relative_to(final))
            return original_validate(interpreter, *args)
        original_secure = getattr(runtime_reuse, 'secure_runtime_permissions', None)
        with patch.object(runtime_reuse, 'secure_runtime_permissions', side_effect=secure) as normalize, \
                patch.object(adoption, '_validate_runtime', side_effect=validate):
            first = adoption.ensure_installed_runtime(f.root, wheelhouse=f.wheelhouse, runtime_only=True)
            second = adoption.ensure_installed_runtime(f.root, wheelhouse=f.wheelhouse, runtime_only=True)
        self.assertEqual('REPLACED', first['status'])
        self.assertEqual('REUSED', second['status'])
        self.assertEqual(2, normalize.call_count)
        self.assertEqual(2, len(set(secured)))

    @unittest.skipUnless(os.name == 'posix', 'POSIX real-builder umask contract')
    def test_real_builder_umasks_reuse_and_post_publication_writes_force_replacement(self):
        f = self.fixture
        for mask in (0o002, 0o022):
            with self.subTest(umask=oct(mask)):
                previous = os.umask(mask)
                try:
                    first = f.provision()
                    self.assertEqual(0, first.returncode, first.stderr)
                    runtime = f.root / '.agentic/.venv'
                    def assert_secure():
                        for path in (runtime, *runtime.rglob('*')):
                            if not path.is_symlink():
                                self.assertEqual(0, stat.S_IMODE(path.stat().st_mode) & 0o022, str(path))
                    assert_secure()
                    identity = runtime.stat().st_ino
                    repeat = f.provision()
                    self.assertEqual(0, repeat.returncode, repeat.stderr)
                    self.assertIn('Decision: REUSED', repeat.stdout)
                    self.assertEqual(identity, runtime.stat().st_ino)
                    for relative in ('.', 'bin', 'pyvenv.cfg'):
                        for writable in (0o020, 0o002):
                            with self.subTest(relative=relative, writable=oct(writable)):
                                target = runtime / relative
                                target.chmod(stat.S_IMODE(target.stat().st_mode) | writable)
                                identity = runtime.stat().st_ino
                                replaced = f.provision()
                                self.assertEqual(0, replaced.returncode, replaced.stderr)
                                self.assertIn('Decision: REPLACED: Runtime has group- or world-writable', replaced.stdout)
                                self.assertNotEqual(identity, runtime.stat().st_ino)
                                assert_secure()
                finally:
                    os.umask(previous)


if __name__ == '__main__':
    unittest.main()
