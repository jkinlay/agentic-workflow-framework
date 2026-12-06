"""AWF-270 round-two regressions; all wait probes are inspected as source."""
import json
import unittest

import test_real_wait_guard as guard


class RoundTwoTests(unittest.TestCase):
    def assert_probes(self, probes, form):
        for source in probes:
            with self.subTest(source=source):
                self.assertIn(form, [row['form'] for row in guard.wait_calls(source)])

    def test_dynamic_time_imports(self):
        probes = (
            "import importlib\nimportlib.import_module('time').sleep(1)",
            "__import__('time').sleep(1)",
            "import importlib as il\nt=il.import_module('time')\ns=t.sleep\ns(1)",
            "from importlib import import_module as load\nload('time').sleep(1)",
            "load=__import__\nt=load('time')\nt.sleep(1)",
        )
        self.assert_probes(probes, 'time.sleep')

    def test_timed_select(self):
        probes = (
            'import select\nselect.select([], [], [], 1)',
            'import select as io\nwait=io.select\nwait([], [], [], timeout=1)',
            'from select import select as wait\nwait([], [], [], timeout)',
        )
        self.assert_probes(probes, 'select.select')

    def test_timed_selectors(self):
        probes = (
            'import selectors\ns=selectors.DefaultSelector()\ns.select(1)',
            'import selectors as io\ns=io.SelectSelector()\nwait=s.select\nwait(timeout=1)',
            'def work(selector):\n selector.select(timeout=1)',
        )
        self.assert_probes(probes, 'selectors.select')

    def test_socket_timeout_then_blocking_operation(self):
        probes = tuple(
            'import socket\nleft,right=socket.socketpair()\nleft.settimeout(1)\n' + operation
            for operation in ('left.recv(1)', 'left.accept()', 'left.connect(address)',
                              'other=left\nother.recv(1)', 'read=left.recv\nread(1)'))
        self.assert_probes(probes, 'socket.timeout-operation')

    def test_socket_timeout_identity_and_nonblocking_operations(self):
        probes = (
            'import signal\nsignal.pause()',
            'import socket\nleft,right=socket.socketpair()\nleft.settimeout(1)\nright.recv(1)',
            'import socket\ns=socket.socket()\ns.recv(1)\ns.settimeout(1)',
            'import socket\ns=socket.socket()\ns.settimeout(0)\ns.recv(1)',
            'import socket\ns=socket.socket()\ns.settimeout(None)\ns.recv(1)',
            'import select\nselect.select([], [], [], 0)',
            'import selectors\ns=selectors.DefaultSelector()\ns.select(0)',
        )
        for source in probes:
            with self.subTest(source=source):
                self.assertEqual([], guard.wait_calls(source))

    def test_socket_allowance_binds_timeout_value(self):
        probes = tuple('import socket\ns=socket.socket()\ns.settimeout(' + str(value) + ')\ns.recv(1)'
                       for value in (1, 2))
        rows = [guard.wait_calls(source) for source in probes]
        self.assertTrue(all(rows))
        self.assertNotEqual(rows[0][0]['fingerprint'], rows[1][0]['fingerprint'])

    def test_socket_same_line_and_timeout_setter_alias(self):
        probes = ('import socket\ns=socket.socket(); s.settimeout(1); s.recv(1)',
                  'import socket\ns=socket.socket()\nset_limit=s.settimeout\nset_limit(1)\ns.recv(1)')
        self.assert_probes(probes, 'socket.timeout-operation')

    def test_non_python_literals_do_not_abort_inventory(self):
        probes = ("helper('\\ud800')", "helper('\\x00')")
        for source in probes:
            with self.subTest(source=source):
                self.assertEqual([], guard.wait_calls(source))

    def test_literal_shell_sleeps(self):
        probes = (
            "import os\nos.system('sleep 1')",
            "import subprocess\nsubprocess.run('sleep 1', shell=True)",
            "import subprocess\nsubprocess.Popen(['sleep', '1'])",
            "import subprocess\nsubprocess.run(['sh', '-c', 'sleep 1'])",
            "import os as native\nrun=native.system\nrun('echo ready; sleep 1')",
        )
        self.assert_probes(probes, 'shell.sleep')
        probes = ("import os\nos.system('timeout 1')",
                  "import subprocess\nsubprocess.call('timeout /T 1 /NOBREAK', shell=True)")
        self.assert_probes(probes, 'shell.timeout')
        probes = ("import os\nos.system('Start-Sleep -Seconds 1')",
                  "import subprocess\nsubprocess.run(['powershell', '-Command', 'Start-Sleep -Milliseconds 10'])")
        self.assert_probes(probes, 'shell.Start-Sleep')

    def test_shell_zero_and_non_source_strings(self):
        probes = ("helper('sleep 0')", "helper('echo sleep 1')", "helper('ordinary text')",
                  "helper('timeout 0')", "helper('Start-Sleep -Seconds 0')")
        for source in probes:
            with self.subTest(source=source):
                self.assertEqual([], guard.wait_calls(source))

    def test_shell_launch_wrappers(self):
        probes = ("import os\nos.system('powershell -Command \"Start-Sleep -Seconds 1\"')",
                  "import subprocess\nsubprocess.run('pwsh -Command Start-Sleep -Seconds 1')")
        self.assert_probes(probes, 'shell.Start-Sleep')
        probes = ("import os\nos.system('cmd /c timeout 1')",
                  "import subprocess\nsubprocess.run(['cmd', '/c', 'timeout', '1'])")
        self.assert_probes(probes, 'shell.timeout')
        probes = ("import os\nos.system('/bin/sleep 1')",)
        self.assert_probes(probes, 'shell.sleep')

    def test_unresolved_helpers_do_not_execute_literals(self):
        probes = (
            "release.run_child([python, '-c', 'import time; time.sleep(30)'])",
            "self.capture_child(parent, 'import time; time.sleep(20)', timeout=.2)",
            "unknown(code='import time; time.sleep(1)')",
            "code='import time; time.sleep(1)'\nhelper(source=code)",
            "helper('python -c \"import time; time.sleep(1)\"')",
            "helper('other_helper(\"import time; time.sleep(1)\")')",
        )
        for source in probes:
            with self.subTest(source=source):
                self.assertEqual([], guard.wait_calls(source))
        probes = ("helper(source='sleep 1')", "code='sleep 1'\nhelper(code)")
        for source in probes:
            with self.subTest(source=source):
                self.assertEqual([], guard.wait_calls(source))

    def test_existing_helpers_have_sealed_baseline_rows(self):
        document = json.loads(guard.ALLOWLIST.read_text(encoding='utf-8'))
        for path, line in (('scripts/tests/test_release_self_test.py', 288),
                           ('scripts/tests/test_installed_self_test.py', 361)):
            with self.subTest(path=path):
                rows = [row for row in document['BASELINE'] if row['path'] == path and row['line'] == line]
                self.assertTrue(rows)
                self.assertTrue(all(guard.review_identity('BASELINE', row) in guard.BASELINE_SEAL for row in rows))


if __name__ == '__main__':
    unittest.main()
