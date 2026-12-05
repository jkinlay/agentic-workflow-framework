"""Slice-five polling, inherited socket timeout and callable factory probes."""
import unittest

import test_real_wait_guard as guard


class SliceFiveTests(unittest.TestCase):
    def assert_forms(self, source, expected):
        self.assertCountEqual(expected, [row['form'] for row in guard.wait_calls(source)])

    def test_for_polling_reads_clocks_inside_unittest_assertions(self):
        for clock in ('monotonic', 'time', 'perf_counter'):
            for check in ('self.assertLess(clock(), deadline)',
                          'self.assertTrue(clock() < deadline)',
                          'check(clock(), deadline)'):
                source = (f'from time import {clock} as clock\n'
                          'deadline=clock()+1\nfor _ in range(1000000):\n'
                          ' if self.ready(): break\n ' + check)
                with self.subTest(clock=clock, check=check):
                    self.assert_forms(source, ['polling-loop'])

    def test_for_polling_reads_clock_in_body_assignment(self):
        for clock in ('monotonic', 'time', 'perf_counter'):
            source = (f'import time\ndeadline=time.{clock}()+1\n'
                      'for _ in range(1000000):\n if self.ready(): break\n'
                      f' now=time.{clock}()\n self.assertLess(now, deadline)')
            with self.subTest(clock=clock):
                self.assert_forms(source, ['polling-loop'])
        self.assert_forms('for _ in range(4):\n self.assertTrue(self.ready())', [])
        self.assert_forms('import time\nfor sample in range(4):\n'
                          ' started=time.monotonic()\n run(sample)\n'
                          ' self.assertLess(time.monotonic()-started, 1)', [])

    def test_module_socket_default_reaches_test_functions(self):
        for creation in ('sock=net.socket()', 'sock,peer=net.socketpair()'):
            for operation in ('sock.recv(1)', 'sock.accept()', 'sock.connect(address)',
                              'other=sock\n other.recv(1)', 'read=sock.recv\n read(1)'):
                source = ('import socket as net\nnet.setdefaulttimeout(1)\n'
                          'def test_socket():\n ' + creation + '\n ' + operation)
                with self.subTest(creation=creation, operation=operation):
                    self.assert_forms(source, ['socket.timeout-operation'])

    def test_module_socket_default_and_local_overrides(self):
        source = ('from socket import setdefaulttimeout as limit, socket as make\n'
                  'limit(1)\ndef test_socket():\n sock=make()\n sock.recv(1)')
        self.assert_forms(source, ['socket.timeout-operation'])
        self.assert_forms(source.replace('limit(1)\ndef', 'def') + '\nlimit(1)',
                          ['socket.timeout-operation'])
        for setup in ('limit(0)', 'limit(None)'):
            self.assert_forms(source.replace('limit(1)', setup), [])
            self.assert_forms(source.replace(' sock=make()', ' ' + setup + '\n sock=make()'), [])
        for setup in ('sock.settimeout(0)', 'sock.settimeout(None)'):
            self.assert_forms(source.replace(' sock.recv(1)', ' ' + setup + '\n sock.recv(1)'), [])
        self.assert_forms('import socket\ndef unrelated():\n socket.setdefaulttimeout(1)\n'
                          'def test_socket():\n sock=socket.socket()\n sock.recv(1)', [])

    def test_local_alias_factories_return_sleep_callables(self):
        probes = (
            'import time\ndef get_sleep():\n return time.sleep\nget_sleep()(1)',
            'from time import sleep as pause\ndef get_sleep():\n return pause\nget_sleep()(1)',
            'import time\ndef get_sleep():\n return time.sleep\nfactory=get_sleep\nfactory()(1)',
            'import time\ndef get_sleep():\n return time.sleep\npause=get_sleep()\npause(1)',
        )
        for source in probes:
            with self.subTest(source=source):
                self.assert_forms(source, ['time.sleep'])
        self.assert_forms('import time\ndef get_sleep():\n return time.sleep\nget_sleep()', [])
        self.assert_forms('def cycle():\n return cycle()\ncycle()(1)', [])


if __name__ == '__main__':
    unittest.main()
