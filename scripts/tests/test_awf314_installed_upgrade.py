"""Manifest-only installation and pre-slice upgrade of dormant standards support."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'scripts'), str(ROOT / 'scripts/tests'),
                str(ROOT / '.agentic/lib')]
from agentic.child_process import child_env
from agentic.installer import install, verify_installed
from agentic.safeio import Tree
from build_release import release_bytes
from generate_prompts import render_prompts
from installed_self_test_fixture import prepare_project
from release_hygiene import count_words
from test_awf238_installed_document_links import installed_document_links


FIXTURES = Path(__file__).parent / 'fixtures/awf314'
# Raw release manifest at PR 315 head ca131e864ec3944577801651328fe76423f1014c.
# Reconstruct this lane's pre-AWF-314 base; unchanged members must still
# match its manifest. Changed members require frozen, pinned raw Git blobs.
PRE_SLICE_MANIFEST_SHA256 = 'ef68b287f569981d78f1e4cc78dd4fb07b102389e6535843e9980025b2b59ca6'
PRE_SLICE_MANIFEST_BLOB = '970355be71ed822a7f2a63efb6e564cf76a90061'
PRE_SLICE_MANIFEST_LENGTH = 104467
# Every changed member is pinned before use; missing frozen bytes fail closed.
PRE_SLICE_PINS = {
    '.agentic/scripts/review_loop.py': (
        '9e80cc602f5dd37a5395775bb95c901dd31e86349bf705a52cd6eb81164e03b1',
        'fc8103d763b71a3da39a3ff094cd8c80bb7d5909', 14423),
    '.agentic/adapters/reference_controller_adapter.py': (
        'f4636697d5e83969738382cf5f47e9389732bfd9f03448bb7313f9a1ecb2ac76',
        'afe2778938a620b6c5b8bcf5674325a379f274ec', 166432),
    '.agentic/lib/agentic/continuous_controller.py': (
        '7b1de09fc71331308335393854d2059dfb447f225fbf25e7b3ba461053c3224e',
        '3de278663a61446aac5bf8d000df1b9d4314a7dc', 339721),
    '.agentic/lib/agentic/providers/github_review_host.py': (
        'f9ed3006e80f38466a8e96ae8fd8ac8d33630c07d1879e99ed1b8f81cecee70d',
        'c08615dc2f09e8ec58f6a2b037e5b8e8a8076287', 129778),
    '.agentic/lib/agentic/cli.py': (
        'd05ce869d80ee13ed0466c0a164f0a50471917c3c3e550554c3383c18df907c7',
        '5c9e606bf9f0f2110595ffbb3616c98cdcc6276e', 45421),
    '.agentic/lib/agentic/configuration.py': (
        'd7fcad045d74dd50deb62495c7c4dd7a0ceedbf6779982ee241140b06aa3472f',
        '8f627574421394b40cbdb9852f6dd6f38ff34d78', 20957),
    '.agentic/lib/agentic/gates.py': (
        '97444b33f215cc55423eb0e24ce7448351ec84b399ac85fa4862da0b357953af',
        '94d08dabea18070dd596ed86a2817c07c93741d7', 93745),
    '.agentic/lib/agentic/review_first_draft.py': (
        '968197430fae9119d3e070088dcf6ef87548b112fc68601dbd0bbe711ca7332f',
        '6bcb9514ef5940e533e7b5929dff69de99aedf44', 21336),
    '.agentic/lib/agentic/review_loop.py': (
        '2e7690fa287eef7fa2aa68a37a596010eb7bdab0e41b05b56888d09fdcab7f81',
        '54cb9cb00596d0bf40bbbe8af5f50eab9358537c', 49970),
    '.agentic/prompts/amendment.md': (
        '3c4e677a63693f40356b43507c4f2457bf8caeb48db3233f8a38fc8c8ada9d6f',
        'b9280e7e27dd71bedca6a5005a566e7095810ea8', 2563),
    '.agentic/prompts/controller.md': (
        'b3f365bd68a6a059e8b28267486b2335d82ea6d8cb0f41ee7bf3037456afc631',
        '80dbe431d19207d0110f2c8d212ba90da1a552b4', 3200),
    '.agentic/prompts/critic.md': (
        'bb7069683bd79bc8ec53fc7ef5b5759a986b8ff2cac4c16936a6ecd3663653e1',
        '2c2a371547c8db015cc0be9557760ea3871c5d06', 2527),
    '.agentic/prompts/specialist-reviewer.md': (
        '3b26d9247428da66a8e826ad50f71ff34b48bee477289a1af15c22b8fbfe834b',
        'e8e615104b3623064bfcac2c03cd4ac962703f1b', 2649),
    '.agentic/prompts/worker.md': (
        '78f933e8a8ba52380817e4d0b2b8ef542a45d00500d625f128706772831a7ec3',
        'ce27d4840386da283a441f830216c6352fb433ce', 2879),
    '.agentic/review-loop/critic-prompt.md': (
        '29f7168d4a9b53e66ffd5b1949920a4a45a8c415f43e5e68d9a87c30385abef4',
        '03c4d1244c218fd7aec28c958fb5fd58d475c559', 2321),
    '.agentic/review-loop/first-draft-worker-prompt.md': (
        '3d0d4a14e6fab4c30ce67696fc337ae3dda86c96adaba4353026656b9a666643',
        '7a5cc7691c31c165b47eb57b09439715594d7e5e', 691),
    '.agentic/review-loop/worker-prompt.md': (
        '41fdc2f23c7ba34063afe7482146618d75aa9e277f1e0f803e4214d4992241e7',
        '6ef6729f670e311cf74a938f0400f4cb77276453', 1978),
    '.agentic/templates/critic-report.md': (
        '4eb56c2919c33d2d6854afe51e2b883c1523642bc00b7b38c1148b98038eea8d',
        '18d447fdadbbcb904d9ab79cb38fcd742f3dc9c3', 360),
    'global/awf-portable/references/workflow.md': (
        '837df332476fab978daab7a1dfc89d62ccc349944821c19e725019b8a72937b7',
        'd762bd7aa8089665a3489e217ebdbf2e513be5f7', 6800),
    'global/awf/references/workflow.md': (
        '592c2f9eff9c5753c3bf94e0b561108ad423a3543d2e919331ca39a8142b485b',
        'd507058447f27dcb4e5e6474d59b01c51bc85e12', 6750),
    'scripts/generate_review_loop.py': (
        'd054e0c23663f5eeb0d4e186a8d4b1567103b779e0b1739dd7a885b29f3f3368',
        '343cdf2a5f91f62732163cee3f33c9f6663745ec', 6972),
    'scripts/prompt_templates/amendment.md': (
        '99fdf23206b59af9dc6cfcc4386afba5f2576263836878281f9aa4b7918fbec3',
        '1ca25122683545b4e32a2b58babee1ab7f8c5167', 2569),
    'scripts/prompt_templates/controller.md': (
        '427be50652b5d69c82d762b12513f50725290862d51b3b023e5f523f26c1d809',
        'ee983223276c9fa44e90877f2fa80d84abd59c87', 3206),
    'scripts/prompt_templates/critic.md': (
        '1ee8905a78bd23d64bb405da275ebf4cd366541e72d7ce55b335f82911fd8f78',
        '45c46c8d966806b2d28d9325df7f753d2cad290b', 2533),
    'scripts/prompt_templates/specialist-reviewer.md': (
        '6d0993a94d4272b711fa8beec9d8fcccf2d2f739856f94f5f530801a2329ac92',
        '880fc6be6ab82f6fa55407128e8ee026786d9831', 2655),
    'scripts/prompt_templates/worker.md': (
        '6f4306e5fb1c7c75c272237c7b08da95a2f9f45e16f55b3741d4949a12465a37',
        '2d6d82369e1e8d9d30d41caf34cf879d76fd9652', 2885),
    'scripts/tests/path_mutation_allowlist.json': (
        '2311c73deff9a22f8b896b5035920680e6ced4558e2ae1f06666c685d87e5d4c',
        '510db57771e5b5b130cd881ffc5d63a198c2a305', 213628),
}

# Filenames retain the decoded historical digest. Base64 storage prevents
# escaped newlines and test-only path literals from resembling published paths.
# Storage pins are separate from the unchanged raw manifest/blob/length pins.
ENCODED_FIXTURES = {
    'e1bae09a347dad14e2924ec747949d5261b535cc4b2ca6c7fed0e5160d742d6a':
        '6ac9d83e564659dcc2fb0e8d60ccd93b834ab0ce7832d2f169ad22c822ebc455',
    '120833a9b88e20ebd5d6ba723bdd82e5877f9a7ec970ce9ca84168152c6f07e1':
        '48b398251133ae5fe7e71e3b17c9f55741b811ea4b515544014859aa3525d377',
    '2311c73deff9a22f8b896b5035920680e6ced4558e2ae1f06666c685d87e5d4c':
        '3c3d8b3af13de066300508f4cf247a5c43bae63ba2a4ea744d24bdb6302c25d1',
}


def frozen_bytes(path):
    raw = path.read_bytes()
    if path.name in ENCODED_FIXTURES:
        if digest(raw) != ENCODED_FIXTURES[path.name]:
            raise AssertionError('Encoded pre-slice storage integrity mismatch')
        raw = base64.b64decode(b''.join(raw.splitlines()), validate=True)
        if digest(raw) != path.name:
            raise AssertionError('Decoded pre-slice member integrity mismatch')
    return raw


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
    """Reconstruct exact historical manifest members without a live Git reader."""
    raw = (FIXTURES / 'pre-awf314-pr315-manifest.json').read_bytes()
    manifest_blob = hashlib.sha1(b'blob ' + str(len(raw)).encode('ascii')
                                 + b'\0' + raw).hexdigest()
    if (digest(raw) != PRE_SLICE_MANIFEST_SHA256
            or manifest_blob != PRE_SLICE_MANIFEST_BLOB
            or len(raw) != PRE_SLICE_MANIFEST_LENGTH):
        raise AssertionError('Pre-slice manifest integrity mismatch')
    manifest = json.loads(raw)
    if not PRE_SLICE_PINS.keys() <= manifest['files'].keys():
        raise AssertionError('Pre-slice manifest is missing pinned members')
    destination.mkdir()
    with Tree(ROOT) as tree:
        for relative, expected in manifest['files'].items():
            candidates = (FIXTURES / expected,
                          ROOT / '.agentic/tests/fixtures/history/blobs' / expected)
            frozen = next((path for path in candidates if path.is_file()), None)
            if relative in PRE_SLICE_PINS:
                sha256, blob, length = PRE_SLICE_PINS[relative]
                if frozen is None:
                    raise AssertionError('Missing frozen pre-slice member: ' + relative)
                data = frozen_bytes(frozen)
                actual_blob = hashlib.sha1(b'blob ' + str(len(data)).encode('ascii')
                                           + b'\0' + data).hexdigest()
                if expected != sha256 or actual_blob != blob or len(data) != length:
                    raise AssertionError('Pre-slice member integrity mismatch: ' + relative)
            else:
                data = frozen_bytes(frozen) if frozen else release_bytes(tree, relative)
            if digest(data) != expected:
                raise AssertionError('Pre-slice member integrity mismatch: ' + relative)
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    (destination / 'MANIFEST.json').write_bytes(raw)
    return manifest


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
        self.assertEqual(8, len(list((ROOT / '.agentic/tests').glob('test_awf314_*.py'))))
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
