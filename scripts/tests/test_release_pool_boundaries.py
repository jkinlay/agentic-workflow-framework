from pathlib import Path
import os
import sys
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


if __name__ == '__main__':
    unittest.main()
