"""Pure dormant reader checks; these do not authenticate accepted policy."""
from contextlib import ExitStack
from dataclasses import FrozenInstanceError
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import traceback
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from agentic import ValidationError
from agentic import coding_standards as standards


PATH = 'docs/CODING_STANDARDS.md'
KEY = 'coding_standards_file'


class CodingStandardsTests(unittest.TestCase):
    def refusal(self, suffix, function, *args, path=PATH):
        with self.assertRaises(ValidationError) as caught:
            function(*args)
        error = caught.exception
        self.assertEqual('CODING_STANDARDS_' + suffix, error.code)
        self.assertEqual(path, error.path)
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)
        return error

    def test_configured_path_missing_null_and_exact_string(self):
        for config in ({}, {KEY: None}, {'unrelated': 'retained'}):
            before = dict(config)
            self.assertIsNone(standards.configured_path(config))
            self.assertEqual(before, config)
        for path in (PATH, 'Standards/rules é.md', 'x' * 512):
            config = {KEY: path}
            self.assertIs(path, standards.configured_path(config))
            self.assertEqual({KEY: path}, config)

    def test_configured_path_rejects_wrong_types(self):
        for config in (None, False, True, 0, [], (), '', PATH):
            with self.subTest(config=config):
                self.refusal('INVALID_PATH', standards.configured_path, config, path=None)
        for value in (False, True, 0, 1, [], {}, (), b'rules.md'):
            with self.subTest(value=value):
                self.refusal('INVALID_PATH', standards.configured_path, {KEY: value}, path=None)
        self.refusal('INVALID_PATH', standards.configured_path, {KEY: '../rules'}, path='../rules')

    def test_unsafe_and_managed_path_table(self):
        unsafe = ['', 'x' * 513, '/', '/rules', './rules', '../rules', 'x/../rules',
                  'x/./rules', 'x//rules', 'rules/', 'C' + ':/rules', 'C' + ':rules',
                  '//host/share', '\\\\host\\share', 'x\\rules', 'rules:stream',
                  'rules.', 'rules ', 'x/rules.', 'x/rules ', '.git/rules',
                  'x/.GiT/rules', '.GIT', 'AGENTS.md', 'agents.MD',
                  '.agentic/rules.md', '.AGENTIC/rules.md', '.agentic',
                  '.github/CODEOWNERS', '.GitHub/codeowners',
                  '.github/PULL_REQUEST_TEMPLATE.md', '.GitHub/pull_request_template.MD',
                  'OPERATING_CONFIG.yaml', 'operating_config.YAML', '.gitignore',
                  '.GitIgnore', '.agentic-install', '.AGENTIC-INSTALL/lock',
                  '.agentic-state/rules', '.AGENTIC-BACKUP/rules']
        unsafe += [f'x/{device}{extension}' for device in
                   ['CON', 'PRN', 'AUX', 'NUL'] +
                   [f'{prefix}{number}' for prefix in ('COM', 'LPT') for number in range(1, 10)]
                   for extension in ('', '.md')]
        unsafe += ['rules' + character + '.md' for character in '<>"|?*:\\' +
                   ''.join(chr(number) for number in range(32)) + '\x7f']
        for path in unsafe:
            with self.subTest(path=path):
                self.refusal('INVALID_PATH', standards.validate_path, path, path=path)
        for value in (None, True, 1, [], {}, b'rules'):
            self.refusal('INVALID_PATH', standards.validate_path, value, path=None)
        for path in (PATH, 'x/AGENTS.md', 'docs/.gitignore', '.github/standards.md',
                     'rules..md', 'conifer.md', 'com10.md', '标准.md', 'x' * 512):
            self.assertIs(path, standards.validate_path(path))

    def test_mode_table(self):
        for mode in ('100755', '120000', '160000', '040000', '100664', '0100644',
                     '100644\n', '', 100644, None, True, b'100644'):
            with self.subTest(mode=mode):
                self.refusal('NONREGULAR', standards.inspect_blob, PATH, mode, b'valid')
        self.assertEqual(PATH, standards.inspect_blob(PATH, '100644', b'valid').path)

    def test_raw_byte_type_and_empty(self):
        class ByteSubclass(bytes):
            pass
        for raw in (None, '', 'valid', bytearray(b'valid'), memoryview(b'valid'),
                    ByteSubclass(b'valid'), [], 1, b''):
            self.refusal('INVALID', standards.inspect_blob, PATH, '100644', raw)

    def test_byte_boundaries(self):
        for size in (1, 32767, 32768):
            result = standards.inspect_blob(PATH, '100644', b'x' * size)
            self.assertEqual(size, result.byte_count)
            self.assertEqual(1, result.word_count)
        self.refusal('TOO_LARGE', standards.inspect_blob, PATH, '100644', b'x' * 32769)

    def test_word_boundaries(self):
        for count in (1, 3999, 4000):
            raw = b' '.join([b'x'] * count)
            self.assertEqual(count, standards.inspect_blob(PATH, '100644', raw).word_count)
        self.refusal('TOO_LARGE', standards.inspect_blob, PATH, '100644', b'x ' * 4001)
        for raw in (b' ', b'\t\r\n', '\u2003\u00a0'.encode()):
            self.refusal('INVALID', standards.inspect_blob, PATH, '100644', raw)
        self.assertEqual(3, standards.inspect_blob(PATH, '100644', 'a\u2003b\u00a0c'.encode()).word_count)

    def test_utf8_multibyte_boundaries(self):
        for size in (32767, 32768):
            raw = ('é' * (size // 2) + ('x' if size % 2 else '')).encode()
            self.assertEqual(size, standards.inspect_blob(PATH, '100644', raw).byte_count)
        self.refusal('TOO_LARGE', standards.inspect_blob, PATH, '100644', ('é' * 16384 + 'x').encode())
        for count in (3999, 4000):
            self.assertEqual(count, standards.inspect_blob(PATH, '100644', ('é ' * count).encode()).word_count)
        self.refusal('TOO_LARGE', standards.inspect_blob, PATH, '100644', ('é ' * 4001).encode())

    def test_encoding_controls_bom_and_lfs(self):
        invalid = [b'\xef\xbb\xbfvalid', b'x\xef\xbb\xbfy', b'\xff', b'\xc3', b'\xc0\xaf',
                   b'version https://git-lfs.github.com/spec/v1\n',
                   b'version https://git-lfs.github.com/spec/v1\r\noid sha256:abc\nsize 1\n']
        invalid += [b'x' + bytes([number]) + b'y' for number in range(32) if number not in (9, 10, 13)]
        invalid += [b'x\x7fy']
        for raw in invalid:
            with self.subTest(raw=raw):
                self.refusal('INVALID', standards.inspect_blob, PATH, '100644', raw)
        for raw in (b'x\ty\rz\nw', b'Use version https://git-lfs.github.com/spec/v1',
                    b'version https://git-lfs.github.com/spec/v10', b'\nversion https://git-lfs.github.com/spec/v1'):
            self.assertEqual(raw, standards.inspect_blob(PATH, '100644', raw).raw)

    def test_crlf_and_raw_sha256_preserved(self):
        raw = 'Rules\r\nUse é.\r\n'.encode()
        result = standards.inspect_blob(PATH, '100644', raw)
        self.assertIs(raw, result.raw)
        self.assertEqual(raw.decode(), result.text)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), result.content_sha256)
        self.assertEqual(len(raw), result.byte_count)
        self.assertEqual(3, result.word_count)

    def test_standard_is_frozen(self):
        result = standards.inspect_blob(PATH, '100644', b'rules')
        for name in ('path', 'raw', 'text', 'content_sha256', 'byte_count', 'word_count'):
            with self.assertRaises(FrozenInstanceError):
                setattr(result, name, None)

    def test_exception_has_no_owner_contents(self):
        secret = b'OWNER-CONTENT-DO-NOT-ECHO'
        for raw in (secret + b'\xff', secret + b'\x00', b'\xef\xbb\xbf' + secret,
                    secret * 2000):
            error = self.refusal('TOO_LARGE' if len(raw) > 32768 else 'INVALID',
                                 standards.inspect_blob, PATH, '100644', raw)
            rendered = ''.join(traceback.format_exception(type(error), error, error.__traceback__))
            for diagnostic in (str(error), repr(error), repr(vars(error)), rendered):
                self.assertNotIn(secret.decode(), diagnostic)
                self.assertNotIn('UnicodeDecodeError', diagnostic)

    def test_rejected_absolute_path_diagnostic_does_not_disclose_value(self):
        value = 'C' + ':/private-owner/DIAGNOSTIC_MARKER/rules.md'
        error = self.refusal('INVALID_PATH', standards.configured_path,
                             {KEY: value}, path=value)
        for diagnostic in (str(error), repr(error)):
            self.assertLessEqual(len(diagnostic), 160)
            self.assertNotIn('private-owner', diagnostic)
            self.assertNotIn('DIAGNOSTIC_MARKER', diagnostic)
            self.assertIn('drive-qualified path value', diagnostic)

    def test_rejected_oversized_path_diagnostic_is_bounded(self):
        value = 'DIAGNOSTIC_MARKER' + 'x' * 100000
        self.assertEqual(100017, len(value))
        error = self.refusal('INVALID_PATH', standards.configured_path,
                             {KEY: value}, path=value)
        for diagnostic in (str(error), repr(error)):
            self.assertLessEqual(len(diagnostic), 160)
            self.assertNotIn('DIAGNOSTIC_MARKER', diagnostic)
            self.assertIn('oversized path value', diagnostic)

    def test_unsafe_path_diagnostics_describe_kinds_without_values(self):
        cases = (
            ('/private/DIAGNOSTIC_MARKER', 'absolute path value'),
            ('//DIAGNOSTIC_MARKER/share', 'network path value'),
            ('\\\\DIAGNOSTIC_MARKER\\share', 'network path value'),
            ('~/DIAGNOSTIC_MARKER', 'home path value'),
            ('~owner/DIAGNOSTIC_MARKER', 'home path value'),
            ('docs/DIAGNOSTIC_MARKER\n.md', 'control-character path value'),
            ('docs/DIAGNOSTIC_MARKER\x7f.md', 'control-character path value'),
        )
        for value, kind in cases:
            with self.subTest(kind=kind):
                error = standards.CodingStandardsError('CODING_STANDARDS_INVALID_PATH', value)
                for diagnostic in (str(error), repr(error)):
                    self.assertLessEqual(len(diagnostic), 160)
                    self.assertNotIn('DIAGNOSTIC_MARKER', diagnostic)
                    self.assertIn(kind, diagnostic)

    def test_all_refusal_diagnostics_have_fixed_short_bound(self):
        for value in (None, PATH, 'x' * 512):
            for suffix in ('INVALID_PATH', 'NONREGULAR', 'INVALID', 'TOO_LARGE'):
                error = standards.CodingStandardsError('CODING_STANDARDS_' + suffix, value)
                self.assertLessEqual(len(str(error)), 128)
                self.assertLessEqual(len(repr(error)), 160)
                if value is not None:
                    self.assertNotIn(value, str(error))

    def test_ordered_refusals(self):
        self.refusal('INVALID_PATH', standards.inspect_blob, '../x', '120000', b'\xff' * 32769, path='../x')
        self.refusal('NONREGULAR', standards.inspect_blob, PATH, '120000', b'\xff' * 32769)
        self.refusal('INVALID', standards.inspect_blob, PATH, '100644', bytearray(b'x' * 32769))
        self.refusal('TOO_LARGE', standards.inspect_blob, PATH, '100644', b'\xff' * 32769)
        self.refusal('INVALID', standards.inspect_blob, PATH, '100644', b'x ' * 4001 + b'\x00')

    def test_all_decision_table_combinations(self):
        state = standards.AcceptedState
        admission = standards.Admission
        for accepted in state:
            for proposed in (None, PATH):
                for sticky in (False, True):
                    expected = (admission.REQUIRE_ACCEPTED if accepted is state.ENABLED else
                                admission.LEGACY if accepted is state.DISABLED else
                                admission.REQUIRE_ACCEPTED if proposed is not None or sticky else
                                admission.LEGACY_UNOBSERVED)
                    with self.subTest(accepted=accepted, proposed=proposed, sticky=sticky):
                        self.assertIs(expected, standards.decide_mode(proposed, accepted, sticky))
        self.assertEqual({'UNOBSERVED', 'DISABLED', 'ENABLED'}, {s.name for s in state})
        self.assertEqual({'LEGACY', 'LEGACY_UNOBSERVED', 'REQUIRE_ACCEPTED'}, {a.name for a in admission})
        for invalid in ('ENABLED', None, True, 1):
            with self.assertRaises(ValidationError):
                standards.decide_mode(None, invalid, False)
        for invalid in (None, 0, 1, 'false'):
            with self.assertRaises(ValidationError):
                standards.decide_mode(None, state.UNOBSERVED, invalid)

    def test_first_enrollment_uses_accepted_disabled(self):
        self.assertIs(standards.Admission.LEGACY, standards.decide_mode(PATH, standards.AcceptedState.DISABLED, False))
        self.assertIs(standards.Admission.REQUIRE_ACCEPTED, standards.decide_mode(None, standards.AcceptedState.ENABLED, False))
        self.assertIs(standards.Admission.REQUIRE_ACCEPTED, standards.decide_mode(None, standards.AcceptedState.UNOBSERVED, True))
        self.assertIs(standards.Admission.LEGACY, standards.decide_mode(None, standards.AcceptedState.DISABLED, True))

    def test_api_calls_perform_no_io(self):
        targets = ['builtins.open', 'io.open', 'os.open', 'os.stat', 'os.lstat',
                   'os.listdir', 'os.scandir', 'os.mkdir', 'os.getenv',
                   'subprocess.Popen', 'socket.socket', 'time.time', 'time.monotonic',
                   'pathlib.Path.open', 'pathlib.Path.read_bytes', 'pathlib.Path.read_text']
        with ExitStack() as stack:
            for target in targets:
                stack.enter_context(mock.patch(target, side_effect=AssertionError(target)))
            stack.enter_context(mock.patch.object(os, 'environ', None))
            self.assertEqual(PATH, standards.configured_path({KEY: PATH}))
            self.assertIsNone(standards.configured_path({}))
            self.assertEqual(PATH, standards.validate_path(PATH))
            standards.inspect_blob(PATH, '100644', b'rules')
            self.refusal('INVALID_PATH', standards.validate_path, '../rules', path='../rules')
            self.refusal('INVALID', standards.inspect_blob, PATH, '100644', b'\xff')
            for accepted in standards.AcceptedState:
                standards.decide_mode(None, accepted, False)

    def test_import_creates_nothing(self):
        script = '''
import sys
sys.path.insert(0, sys.argv[1])
def guard(event, args):
    if event == 'open':
        mode, flags = args[1:3]
        if (isinstance(mode, str) and any(c in mode for c in 'wax+')) or (flags & 0x703):
            raise AssertionError('import attempted write')
    if event in ('os.mkdir', 'os.remove', 'os.rename', 'os.rmdir', 'subprocess.Popen', 'socket.connect'):
        raise AssertionError(event)
sys.addaudithook(guard)
import agentic.coding_standards
'''
        result = subprocess.run([sys.executable, '-B', '-c', script,
                                 str(Path(__file__).resolve().parents[1] / 'lib')],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual('', result.stdout)


if __name__ == '__main__':
    unittest.main()
