"""Manifest-only installation and pre-slice upgrade of dormant standards support."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'scripts'), str(ROOT / 'scripts/tests'),
                str(ROOT / '.agentic/lib')]
from agentic.child_process import child_env
from agentic.installer import install, verify_installed
from build_release import ROUTING, ROUTING_SOURCE, SOURCE_CONFIGS, render_manifests
from awf314_upgrade_fixture import (FIXTURE, GATES, MAIN_GATES, MAIN_GATES_SHA256,
                                    load_overlay)
from generate_prompts import render_prompts
from installed_self_test_fixture import prepare_project
from release_hygiene import count_words
from test_awf238_installed_document_links import installed_document_links


MODULES = ('coding_standards', 'coding_standards_policy',
           'coding_standards_schema', 'coding_standards_snapshot', 'coding_standards_host',
           'coding_standards_git')
PROMPTS = ('.agentic/prompts/amendment.md', '.agentic/prompts/critic.md',
           '.agentic/prompts/specialist-reviewer.md',
           '.agentic/review-loop/critic-prompt.md',
           '.agentic/review-loop/first-draft-worker-prompt.md',
           '.agentic/review-loop/worker-prompt.md',
           '.agentic/templates/critic-report.md')
HISTORY = ('2e7690fa287eef7fa2aa68a37a596010eb7bdab0e41b05b56888d09fdcab7f81',
           '968197430fae9119d3e070088dcf6ef87548b112fc68601dbd0bbe711ca7332f',
           '97444b33f215cc55423eb0e24ce7448351ec84b399ac85fa4862da0b357953af')


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def materialize_pre_slice(destination):
    """Check every current member, then undo only AWF-314's installed changes."""
    overlay, before = load_overlay(ROOT)
    manifest = json.loads((ROOT / 'MANIFEST.json').read_bytes())
    members = manifest['files']
    touched = set(overlay['added']) | set(before)
    if not touched <= set(members):
        raise AssertionError('Pre-slice fixture needs regenerating: ' +
                             ', '.join(sorted(touched - set(members))))
    destination.mkdir()
    files = {}
    for relative, expected in members.items():
        # Both a checkout and a logical release archive are supported. Always
        # check current bytes, including removed/replaced members, before undo.
        source = ROUTING_SOURCE if relative == ROUTING else SOURCE_CONFIGS.get(relative, relative)
        path = ROOT / source
        data = (path if path.is_file() else ROOT / relative).read_bytes()
        if digest(data) != expected:
            raise AssertionError('Pre-slice member integrity mismatch: ' + relative)
        if relative in overlay['added']:
            continue
        data = before.get(relative, data)
        files[relative] = digest(data)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    machine, advisory = render_manifests(files, manifest['template_version'])
    (destination / 'MANIFEST.json').write_bytes(machine)
    (destination / 'MANIFEST.md').write_bytes(advisory)
    return json.loads(machine)


# These probes run with -I in the target venv. Only the target's library/tests
# are added to sys.path; no checkout modules or ambient site packages are used.
PROBE_SETUP = '''
import importlib, json, sys
from pathlib import Path
root = Path.cwd().resolve()
sys.path[:0] = [str(root / '.agentic/lib'), str(root / '.agentic/tests')]
'''
IMPORT_PROBE = '''
for name in ('coding_standards', 'coding_standards_policy',
             'coding_standards_schema', 'coding_standards_snapshot', 'coding_standards_host',
             'coding_standards_git'):
    importlib.import_module('agentic.' + name)
from agentic.coding_standards_schema import schema_catalog
assert schema_catalog()
origins = {name: str(Path(module.__file__).resolve().relative_to(root))
           for name, module in sys.modules.items()
           if name == 'agentic' or name.startswith('agentic.')}
print(json.dumps(origins, sort_keys=True))
'''
LEGACY_PROBE = '''
from importlib.abc import MetaPathFinder
from unittest.mock import patch
import uuid

attempts = []
class DenyPolicy(MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == 'agentic.coding_standards_policy':
            attempts.append(fullname)
            raise AssertionError('Inactive path imported optional policy')
sys.meta_path.insert(0, DenyPolicy())
assert 'agentic.coding_standards_policy' not in sys.modules
from agentic import gates, review_loop, review_first_draft
from agentic.canonical import canonical
from agentic.lifecycle import definition
import test_review_policy as native
from test_review_loop import FakeDriver

report = dict(candidate={}, verdict='APPROVE', reviewed_files=['src/a.py'],
              findings=[], summary='Reviewed')
receipt = dict(outcome='CHANGED', changes=[dict(path='src/a.py', action='modified')],
               tested_tree='a'*40, ignored_untracked=[], summary='Validated')
output = dict(review=review_loop.validate_review(report, {}, [], ['src/a.py']),
              worker=review_first_draft.validate_worker_receipt(receipt,
                  allowed_paths=['src/a.py']))
native.Fixture.setUpClass()
item = native.Fixture(methodName='runTest')
item.setUp()
try:
    native.bind_review_admission(item.bundle)
    registry = native.bind_production_posting_fixture(item.config, item.bundle)
    with patch('uuid.uuid4', return_value=uuid.UUID('12345678-1234-4234-9234-123456789abc')):
        gate = gates.evaluate(item.config, definition(), item.bundle, item.contracts,
                              native.NOW, posting_collector_registry=registry)
    assert gate['conclusion'] == 'READY_FOR_OWNER_AUTHORIZATION', gate
    output['gate'] = gate
finally:
    item.doCleanups()

# Same external store path, clock and entropy before and after the upgrade.
# Preserve complete state and Markdown bytes, without stripping dynamic fields.
store = review_loop.LoopStore(sys.argv[1])
try:
    config = dict(key='12:7', repository='fixture/project', config_hash='f'*64,
                  max_amendment_cycles=3, max_ci_wait_ticks=2, max_agent_runs=10)
    driver = FakeDriver()
    with patch.object(review_loop, 'now_text', return_value=native.NOW), \\
         patch('uuid.uuid4', return_value=uuid.UUID('12345678-1234-4234-9234-123456789abc')):
        review_loop.enroll(store, config, driver.snapshot())
        output['cycle'] = []
        for unused in range(4):
            state = review_loop.tick(store, config, driver)
            output['cycle'].append([state, Path(state['status_report_path']).read_text(encoding='utf-8')])
finally:
    store.close()
assert not attempts, attempts
assert 'agentic.coding_standards_policy' not in sys.modules
output['policy_import_attempts'] = attempts
print(canonical(output).decode('utf-8'))
'''


class PreSliceFixtureTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.gettempdir()) / ('awf314-fixture-' + uuid.uuid4().hex)
        self.work.mkdir()
        self.addCleanup(shutil.rmtree, self.work)

    def test_gate_before_bytes_match_comparison_main(self):
        unused, before = load_overlay(ROOT)
        main_gates = (ROOT / MAIN_GATES).read_bytes()
        self.assertEqual(MAIN_GATES_SHA256, digest(main_gates))
        self.assertEqual(main_gates, before[GATES])

    def test_pre_slice_fixture_reconstructs_every_member_without_git(self):
        destination = self.work / 'source'
        with patch('subprocess.run', side_effect=AssertionError('Unexpected Git read')):
            manifest = materialize_pre_slice(destination)
        overlay, before = load_overlay(ROOT)
        current = json.loads((ROOT / 'MANIFEST.json').read_bytes())['files']
        expected = set(current) - set(overlay['added'])
        self.assertEqual(expected, set(manifest['files']))
        self.assertEqual(expected | {'MANIFEST.json', 'MANIFEST.md'},
                         {path.relative_to(destination).as_posix()
                          for path in destination.rglob('*') if path.is_file()})
        for relative in overlay['added']:
            self.assertFalse((destination / relative).exists(), relative)
        for relative, data in before.items():
            self.assertEqual(data, (destination / relative).read_bytes())
        self.assertFalse((destination / '.git').exists())
        for relative, expected in manifest['files'].items():
            with self.subTest(path=relative):
                self.assertEqual(expected, digest((destination / relative).read_bytes()))

    def test_corrupt_fixture_or_reused_source_fails_closed(self):
        read_bytes = Path.read_bytes
        paths = (ROOT / FIXTURE, ROOT / '.agentic/lib/agentic/gates.py',
                 ROOT / 'README.md')
        for index, corrupt_path in enumerate(paths):
            def corrupt(path):
                raw = read_bytes(path)
                return bytes([raw[0] ^ 1]) + raw[1:] if path == corrupt_path else raw

            with self.subTest(path=corrupt_path.relative_to(ROOT)), \
                    patch.object(Path, 'read_bytes', corrupt), \
                    patch('subprocess.run', side_effect=AssertionError('Unexpected Git read')), \
                    self.assertRaisesRegex(AssertionError, 'Pre-slice (?:.*integrity mismatch|fixture needs regenerating)'):
                materialize_pre_slice(self.work / str(index))

    def test_unrelated_main_change_and_new_member_are_preserved(self):
        read_bytes = Path.read_bytes
        current = json.loads(read_bytes(ROOT / 'MANIFEST.json'))
        unrelated = '.agentic/lib/agentic/authorization.py'
        added = '.agentic/upgrade-fixture-unrelated.txt'
        data = read_bytes(ROOT / unrelated) + b'\n# unrelated main change\n'
        current['files'][unrelated] = digest(data)
        current['files'][added] = digest(b'unrelated member\n')

        def changed(path):
            if path == ROOT / 'MANIFEST.json':
                return json.dumps(current).encode('utf-8')
            if path == ROOT / unrelated:
                return data
            if path == ROOT / added:
                return b'unrelated member\n'
            return read_bytes(path)

        with patch.object(Path, 'read_bytes', changed), \
                patch('subprocess.run', side_effect=AssertionError('Unexpected Git read')):
            manifest = materialize_pre_slice(self.work / 'main-change')
            self.assertEqual(data, (self.work / 'main-change' / unrelated).read_bytes())
            self.assertEqual(b'unrelated member\n',
                             (self.work / 'main-change' / added).read_bytes())
        overlay, unused = load_overlay(ROOT)
        self.assertEqual(set(current['files']) - set(overlay['added']), set(manifest['files']))

    def test_overlapping_main_edit_names_conflict_and_regeneration(self):
        read_bytes = Path.read_bytes
        overlay, unused = load_overlay(ROOT)
        for relative in overlay['modified']:
            def changed(path):
                raw = read_bytes(path)
                return raw + b'\n# overlapping change\n' if path == ROOT / relative else raw

            with self.subTest(path=relative), patch.object(Path, 'read_bytes', changed), \
                    patch('subprocess.run', side_effect=AssertionError('Unexpected Git read')), \
                    self.assertRaisesRegex(AssertionError,
                        'Pre-slice fixture needs regenerating: ' + relative.replace('.', r'\.')):
                materialize_pre_slice(self.work / 'conflict')

    def test_release_archive_uses_digest_checked_logical_configuration(self):
        is_file = Path.is_file
        source_configs = {ROOT / source for source in SOURCE_CONFIGS.values()}

        def archive_file(path):
            return False if path in source_configs else is_file(path)

        with patch.object(Path, 'is_file', archive_file), \
                patch('subprocess.run', side_effect=AssertionError('Unexpected Git read')):
            manifest = materialize_pre_slice(self.work / 'archive')
        for relative in SOURCE_CONFIGS:
            self.assertEqual(manifest['files'][relative],
                             digest((self.work / 'archive' / relative).read_bytes()))


class InstalledStandardsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Inherit the caller's TEMP spelling and permissions, including 8.3 roots.
        cls.work = Path(tempfile.gettempdir()) / ('awf314-install-' + uuid.uuid4().hex)
        cls.work.mkdir()
        cls.addClassCleanup(shutil.rmtree, cls.work)
        cls.env = child_env()
        cls.project = cls.work / 'installed'
        cls.python = prepare_project(ROOT, cls.project, run=subprocess.run, env=cls.env)
        cls.manifest = json.loads((ROOT / 'MANIFEST.json').read_bytes())

    def probe(self, project, python, code, *arguments):
        result = subprocess.run([str(python), '-B', '-I', '-c', PROBE_SETUP + code,
                                 *map(str, arguments)], cwd=project, env=self.env,
                                capture_output=True, text=True, timeout=180)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        return result.stdout

    def test_installed_members_match_release_and_receipt_digests(self):
        receipt = json.loads((self.project / '.agentic/installed-manifest.json').read_bytes())
        expected = {'.agentic/lib/agentic/' + name + '.py' for name in MODULES}
        expected.update(path.relative_to(ROOT).as_posix()
                        for path in (ROOT / '.agentic/tests').glob('test_awf314_*.py'))
        expected.update('.agentic/tests/fixtures/history/blobs/' + name for name in HISTORY)
        expected.update('.agentic/review-loop/' + kind + '-result.standards.schema.json'
                        for kind in ('critic', 'worker', 'first-draft-worker'))
        expected.update('.agentic/tests/fixtures/history/blobs/' + name for name in (
            '0c84e0acb0ee5ddbf2243a578868eb310ad0ada1e2769525efb3cd4a232f2f0c',
            '15b6e4ae4d318eb0c7dfbfb385c7272a777b3c6ac496a210c5e02eebe85f61b7',
            'b4d72f6c8ae7f81a54dd1b0e2349fe26f206c141831bec09c6eecb39e3565713',
            'cb6f0e3c2a57810b62a627492216a3d5a0739f0d159cb389b36007f8fcaffe9a',
            'cef8098bf249fc7c1880648173015c26f2628925e4e8083bb8caa27507139ed7',
            'd054e0c23663f5eeb0d4e186a8d4b1567103b779e0b1739dd7a885b29f3f3368'))
        expected.update(PROMPTS)
        expected.add('.agentic/docs/coding-standards.md')
        self.assertEqual(9, len(list((ROOT / '.agentic/tests').glob('test_awf314_*.py'))))
        for relative in sorted(expected):
            with self.subTest(path=relative):
                self.assertIn(relative, self.manifest['files'])
                actual = digest((self.project / relative).read_bytes())
                self.assertEqual(self.manifest['files'][relative], actual)
                self.assertEqual(receipt['immutable_files'][relative], actual)
        for path in HISTORY:
            self.assertEqual(path, digest((self.project /
                '.agentic/tests/fixtures/history/blobs' / path).read_bytes()))
        # Source acceptance harnesses and global skill bundles are release-only;
        # the installer intentionally projects .agentic content into adopters.
        self.assertIn('scripts/tests/' + Path(__file__).name, self.manifest['files'])
        self.assertFalse((self.project / 'scripts').exists())
        for relative in ('global/awf/references/workflow.md',
                         'global/awf-portable/references/workflow.md'):
            self.assertEqual(self.manifest['files'][relative], digest((ROOT / relative).read_bytes()))
        self.assertFalse((self.project / 'global').exists())
        self.assertEqual(digest((ROOT / 'MANIFEST.json').read_bytes()),
                         receipt['source_manifest_sha256'])
        verify_installed(self.project)

    def test_installed_import_closure(self):
        origins = json.loads(self.probe(self.project, self.python, IMPORT_PROBE))
        for name in MODULES:
            self.assertIn('agentic.' + name, origins)
        self.assertTrue(all(Path(path).parts[:2] == ('.agentic', 'lib')
                            for path in origins.values()), origins)

    def test_installed_links_word_budget_and_generated_prompts(self):
        documents = ('.agentic/docs/coding-standards.md', *PROMPTS)
        installed = json.loads((self.project / '.agentic/installed-manifest.json').read_bytes())
        projection = {'files': installed['immutable_files']}
        # The shared link checker derives directories from all installed members.
        # Check the actual install, so a source-only target cannot mask a failure.
        result = installed_document_links(self.project, projection)
        self.assertGreater(result['relative_targets'], 0)
        self.assertEqual([], result['broken'], '\n'.join(result['broken']))
        for relative in documents:
            self.assertTrue((self.project / relative).is_file(), relative)
        self.assertLessEqual(count_words((self.project / documents[0]).read_text(encoding='utf-8')), 800)
        rendered = render_prompts(ROOT)
        for relative in PROMPTS[:3]:
            text = (self.project / relative).read_text(encoding='utf-8')
            self.assertEqual(rendered[Path(relative).name], text)
            self.assertLessEqual(count_words(text), 350)

    def test_real_pre_slice_upgrade_preserves_absence_config_and_legacy_outputs(self):
        source = self.work / 'pre-slice-source'
        old_manifest = materialize_pre_slice(source)
        project = self.work / 'upgraded'
        python = prepare_project(source, project, run=subprocess.run, env=self.env)
        self.assertEqual(old_manifest['files']['.agentic/lib/agentic/gates.py'],
                         digest((project / '.agentic/lib/agentic/gates.py').read_bytes()))
        config_paths = ('.agentic/PROJECT_CONFIG.yaml', 'OPERATING_CONFIG.yaml',
                        '.agentic/routing.yaml', '.github/CODEOWNERS', 'AGENTS.md')
        before = {path: (project / path).read_bytes() for path in config_paths}
        self.assertNotIn('coding_standards_file', json.loads(before[config_paths[0]]))
        store = self.work / 'legacy-loop'
        expected = self.probe(project, python, LEGACY_PROBE, store)
        self.assertEqual(4, len(json.loads(expected)['cycle']))
        self.assertEqual([], json.loads(expected)['policy_import_attempts'])
        shutil.rmtree(store)
        pin = digest((ROOT / 'MANIFEST.json').read_bytes())
        install(ROOT, project, pin, mode='upgrade', discover=False)
        self.assertEqual(before, {path: (project / path).read_bytes() for path in config_paths})
        self.assertNotIn('coding_standards_file', json.loads((project / config_paths[0]).read_bytes()))
        self.assertEqual(expected, self.probe(project, python, LEGACY_PROBE, store))
        verify_installed(project)


if __name__ == '__main__':
    unittest.main()
