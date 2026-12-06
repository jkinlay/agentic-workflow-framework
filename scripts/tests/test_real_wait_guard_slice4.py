"""AWF-270 slice-four injections; source probes never execute their waits."""
import json
import unittest
import warnings

import test_real_wait_guard as guard


class SliceFourTests(unittest.TestCase):
    def assert_forms(self, probes, expected):
        for source in probes:
            with self.subTest(source=source):
                self.assertIn(expected, [row['form'] for row in guard.wait_calls(source)])

    def test_poll_objects_with_positive_timeouts(self):
        for factory, method, arguments in (
            ('poll', 'poll', '1000'),
            ('epoll', 'poll', '1'),
            ('devpoll', 'poll', '1000'),
            ('kqueue', 'control', '[], 1, 1'),
        ):
            probes = (
                f'import select\nselect.{factory}().{method}({arguments})',
                f'import select as io\npoller=io.{factory}()\npoller.{method}({arguments})',
                f'from select import {factory} as make\npoller=make()\nwait=poller.{method}\nwait({arguments})',
                f'import select\npoller=select.{factory}()\npoller.{method}(timeout=1)',
            )
            self.assert_forms(probes, 'select.' + factory + '.' + method)

    def test_socket_default_timeout_is_inherited(self):
        for operation in ('sock.recv(1)', 'sock.accept()', 'sock.connect(address)',
                          'other=sock\nother.recv(1)', 'read=sock.recv\nread(1)'):
            self.assert_forms((
                'import socket\nsocket.setdefaulttimeout(1)\nsock=socket.socket()\n' + operation,
                'import socket as net\nnet.setdefaulttimeout(1)\nsock,peer=net.socketpair()\n' + operation,
                'from socket import setdefaulttimeout as limit, socket as make\nlimit(1)\nsock=make()\n' + operation,
            ), 'socket.timeout-operation')

    def test_inert_literals_are_not_child_programs(self):
        probes = (
            "print('import time; time.sleep(1)')",
            "self.assertEqual('import time; time.sleep(1)', actual)",
            "import ast\nast.parse('import time; time.sleep(1)')",
            "unknown(code='import time; time.sleep(1)')",
            "code='import time; time.sleep(1)'\nhelper(source=code)",
            "def helper(source):\n print(source)\nhelper('import time; time.sleep(1)')",
            "helper('python -c \"import time; time.sleep(1)\"')",
            "helper(source='sleep 1')",
            "print(['python', '-c', 'import time; time.sleep(1)'])",
            "import subprocess\nsubprocess.run(['echo', 'import time; time.sleep(1)'])",
            "import subprocess\nsubprocess.run('import time; time.sleep(1)')",
            "import subprocess\nsubprocess.run(['python', '-c', 'print(1)', 'import time; time.sleep(1)'])",
        )
        for source in probes:
            with self.subTest(source=source):
                self.assertEqual([], guard.wait_calls(source))

    def test_guard_fixture_rows_are_removed(self):
        document = json.loads(guard.ALLOWLIST.read_text(encoding='utf-8'))
        fixture_modules = (
            'scripts/tests/test_real_wait_guard.py',
            'scripts/tests/test_real_wait_guard_slice2.py',
            'scripts/tests/test_real_wait_guard_slice3.py',
            'scripts/tests/test_real_wait_guard_slice4.py',
        )
        self.assertEqual([], [row for row in document['BASELINE'] if row['path'] in fixture_modules])

    def test_execution_sinks_and_resolved_helper_flows(self):
        probes = (
            "exec('import time; time.sleep(1)')",
            "import subprocess\nsubprocess.run(['python', '-c', 'import time; time.sleep(1)'])",
            "import subprocess as sp\nlaunch=sp.Popen\ncode='import time; time.sleep(1)'\nlaunch([sys.executable, '-c', code])",
            "from agentic.safeio import run_bounded as launch\nlaunch([sys.executable, '-c', 'import time; time.sleep(1)'])",
            "import subprocess\ndef helper(source):\n subprocess.run(['python', '-c', source])\nhelper('import time; time.sleep(1)')",
            "def helper(*, source):\n exec(source)\nhelper(source='import time; time.sleep(1)')",
            "def inner(program):\n exec(program)\ndef outer(source):\n inner(source)\nouter('import time; time.sleep(1)')",
            "import subprocess\nclass Runner:\n def child(self, program):\n  subprocess.run(['python', '-c', program])\nrunner=Runner()\nrunner.child('import time; time.sleep(1)')",
            "import subprocess\ndef helper(argv):\n subprocess.run(argv)\nhelper(['python', '-c', 'import time; time.sleep(1)'])",
            'import subprocess\nsubprocess.run("python -c \'import time; time.sleep(1)\'", shell=True)',
            "import release_self_test as release\nrelease.run_child([sys.executable, '-c', 'import time; time.sleep(1)'])",
        )
        self.assert_forms(probes, 'time.sleep')
        self.assert_forms((
            "import os\nos.system('sleep 1')",
            "import subprocess\ndef helper(command):\n subprocess.run(command, shell=True)\nhelper('sleep 1')",
        ), 'shell.sleep')

    def test_exact_fixture_exemption_keeps_executable_statements(self):
        source = ("import time\ntime.sleep(1)\ndef assert_probes(source):\n exec(source)\n"
                  "assert_probes('import time; time.sleep(2)')")
        for path in guard.FIXTURE_MODULES:
            with self.subTest(path=path):
                rows = guard.wait_calls(source, module_path=path)
                self.assertEqual(['time.sleep'], [row['form'] for row in rows])
                self.assertEqual('time.sleep(1)', rows[0]['call'])
                self.assertEqual(2, len(guard.wait_calls(
                    "import time\ntime.sleep(1)\nexec('import time; time.sleep(2)')", module_path=path)))
        rows = guard.wait_calls(source, module_path='scripts/tests/test_real_wait_guard_neighbor.py')
        self.assertEqual(2, len(rows))

    def test_default_timeout_fingerprint_retains_value(self):
        rows = [guard.wait_calls('import socket\nsocket.setdefaulttimeout(' + str(value)
                                + ')\nsock=socket.socket()\nsock.recv(1)') for value in (1, 2)]
        self.assertTrue(all(rows))
        self.assertNotEqual(rows[0][0]['fingerprint'], rows[1][0]['fingerprint'])

    def test_returned_argv_and_source_fragments_reach_sinks(self):
        self.assert_forms((
            "import subprocess\ndef command(source):\n return [sys.executable, '-c', source]\nsubprocess.run(command('import time; time.sleep(1)'))",
            "import subprocess\ncode=prefix+'import time; time.sleep(1)'\nsubprocess.run([sys.executable,'-c',code])",
        ), 'time.sleep')
        self.assertEqual([], guard.wait_calls(
            "import subprocess\ndef cycle():\n return cycle()\nsubprocess.run(cycle())"))

    def test_nonblocking_poll_and_socket_defaults(self):
        probes = (
            'import select\nselect.poll().poll(0)',
            'import select\nselect.epoll().poll(0)',
            'import select\nselect.devpoll().poll(0)',
            'import select\nselect.kqueue().control([], 1, 0)',
            'import select\nselect.poll().poll()',
            'import socket\nsocket.setdefaulttimeout(0)\nsock=socket.socket()\nsock.recv(1)',
            'import socket\nsocket.setdefaulttimeout(None)\nsock=socket.socket()\nsock.recv(1)',
            'import socket\nsock=socket.socket()\nsocket.setdefaulttimeout(1)\nsock.recv(1)',
            'import socket\nsocket.setdefaulttimeout(1)\nsocket.setdefaulttimeout(None)\nsock=socket.socket()\nsock.recv(1)',
            'import socket\nsocket.setdefaulttimeout(1)\nsock=socket.socket()\nsock.settimeout(0)\nsock.recv(1)',
            'import socket\ndef unrelated():\n socket.setdefaulttimeout(1)\ndef work():\n sock=socket.socket()\n sock.recv(1)',
        )
        for source in probes:
            with self.subTest(source=source):
                self.assertEqual([], guard.wait_calls(source))

    def test_argv_forwarding_reaches_nested_execution_sink(self):
        source = 'import subprocess\nsubprocess.run([sys.executable,\'-c\',"import subprocess,sys; subprocess.run([sys.executable,\'-c\',*sys.argv[1:]])",\'import time; time.sleep(1)\'])'
        self.assert_forms((source,), 'time.sleep')


    def test_full_inventory_emits_no_warnings(self):
        scanned = []
        with warnings.catch_warnings(record=True) as observed:
            warnings.simplefilter('error')
            rows = guard.inventory(guard.ROOT, scanned_roots=scanned)
        self.assertEqual([], observed)
        self.assertEqual(set(guard.TEST_ROOTS), set(scanned))
        document = json.loads(guard.ALLOWLIST.read_text(encoding='utf-8'))
        self.assertEqual({'unreviewed': [], 'stale': []},
                         guard.compare(rows, guard.reviewed_rows(document)))

    def test_invalid_escape_child_literals_retain_waits(self):
        program = r"import time; marker='\q'; time.sleep(1)"
        probes = (
            f'exec({program!r})',
            f"import subprocess\nsubprocess.run(['python', '-c', {program!r}])",
            f"run_bounded([sys.executable, '-c', {program!r}])",
            f"def helper(source):\n exec(source)\nhelper({program!r})",
        )
        with warnings.catch_warnings(record=True) as observed:
            warnings.simplefilter('error')
            self.assert_forms(probes, 'time.sleep')
        self.assertEqual([], observed)


if __name__ == '__main__':
    unittest.main()
