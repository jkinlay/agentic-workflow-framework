"""Protected snapshot mechanics, not host authentication or comprehension."""
from dataclasses import FrozenInstanceError, replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from agentic import ValidationError
from agentic.canonical import canonical, fingerprint
from agentic.coding_standards import CodingStandardsError
from agentic import coding_standards_snapshot as snapshots
from agentic.safeio import Tree


PROJECT = '12345678-1234-4234-9234-123456789abc'
RUN = '12345678-1234-4234-9234-123456789abd'
OTHER_RUN = '12345678-1234-4234-9234-123456789abe'
ROOT_PIN = 'd' * 64
DIGEST = 'a' * 64
TIME = '2026-01-01T00:00:00Z'
LATER = '2026-01-01T00:00:01Z'
URI = 'urn:example:receipt-evidence'
RAW = b'Rules\r\nKeep exact bytes.\r\n'


def binding():
    return dict(project_id=PROJECT, repository_id=123, issue_id='EX-1',
                requirements_hash=DIGEST, contract_hash=DIGEST,
                policy_hash=DIGEST, candidate_id=DIGEST)


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.gettempdir()) / ('awf314-' + uuid.uuid4().hex)
        self.root.mkdir()
        self.addCleanup(shutil.rmtree, self.root)
        self.tree = Tree(self.root)
        self.addCleanup(self.tree.close)
        self.store = snapshots.SnapshotStore(self.tree, project_id=PROJECT,
                                             repository_id=123,
                                             root_registration_sha256=ROOT_PIN)

    def descriptor(self, raw=RAW):
        digest = hashlib.sha256(raw).hexdigest()
        return dict(format='awf-coding-standards-1', project_id=PROJECT,
                    repository_id=123, default_branch_ref='refs/remotes/origin/main',
                    default_branch_commit='b' * 40, config_sha256=DIGEST,
                    workflow_sha256=DIGEST, policy_sha256=DIGEST,
                    project_instructions_sha256=None, path='docs/CODING_STANDARDS.md',
                    blob_oid='c' * 40, content_sha256=digest, byte_count=len(raw),
                    word_count=len(raw.split()), lint_declarations_sha256=DIGEST,
                    evidence_uri=self.store.evidence_uri(digest))

    def retain(self, raw=RAW):
        return self.store.retain(self.descriptor(raw), raw)

    def delivery(self, snapshot=None, **changes):
        return self.store.deliver(snapshot or self.retain(), **dict(
            dict(role='worker', run_id=RUN, binding=binding(), delivered_at=TIME), **changes))

    def acknowledge(self, snapshot, delivery, **changes):
        return self.store.acknowledge(snapshot, delivery, **dict(dict(
            role='worker', run_id=RUN, binding=binding(), record_id=PROJECT,
            producer_id='example-host', acknowledged_at=LATER, evidence=[URI]), **changes))

    def refuse(self, function, *args, **kwargs):
        with self.assertRaises(CodingStandardsError) as caught:
            function(*args, **kwargs)
        self.assertEqual('CODING_STANDARDS_SNAPSHOT_INVALID', caught.exception.code)
        self.assertIsNone(caught.exception.__context__)
        self.assertIsNone(caught.exception.__cause__)
        self.assertNotIn(str(self.root), str(caught.exception))

    def test_exact_content_address_and_frozen_handles(self):
        descriptor = self.descriptor()
        snapshot = self.store.retain(descriptor, RAW)
        self.assertEqual(fingerprint('coding-standards', descriptor), snapshot.snapshot_sha256)
        self.assertEqual(canonical(descriptor), snapshot.descriptor_json)
        self.assertEqual(RAW, self.store.read(snapshot))
        self.assertEqual(RAW, self.tree.read(snapshot.object_path))
        self.assertEqual(canonical(descriptor), self.tree.read(snapshot.descriptor_path))
        self.assertIn(descriptor['content_sha256'], snapshot.object_path)
        self.assertNotIn(str(self.root), snapshot.descriptor_json.decode())
        with self.assertRaises(FrozenInstanceError):
            snapshot.snapshot_sha256 = DIGEST
        descriptor['path'] = 'changed.md'
        self.assertEqual('docs/CODING_STANDARDS.md', json.loads(snapshot.descriptor_json)['path'])

    def test_retain_is_idempotent_and_does_not_replace(self):
        first = self.retain()
        second = self.retain()
        self.assertEqual(first, second)
        with mock.patch.object(self.tree, 'write', side_effect=AssertionError('replacement')):
            self.assertEqual(RAW, self.store.read(first))
            self.assertEqual(first, self.retain())

    def test_descriptor_raw_and_identity_mismatches_write_nothing(self):
        for field, bad in [('project_id', RUN), ('repository_id', 124),
                           ('content_sha256', DIGEST), ('byte_count', len(RAW) + 1),
                           ('word_count', 1), ('evidence_uri', 'urn:example:unbound')]:
            self.refuse(self.store.retain, dict(self.descriptor(), **{field: bad}), RAW)
        self.refuse(self.store.retain, self.descriptor(), bytearray(RAW))
        self.refuse(self.store.retain, self.descriptor(), b'bad\x00')
        self.assertEqual([], self.tree.file_list())

    def test_content_limits_and_crlf_rehash(self):
        for raw in (b'x', b'x' * 32768, b'x ' * 4000):
            snapshot = self.retain(raw)
            self.assertEqual(raw, self.store.read(snapshot))
        for raw in (b'', b'x' * 32769, b'x ' * 4001, b'\xff', b'\xef\xbb\xbfrules',
                    b'version https://git-lfs.github.com/spec/v1\n'):
            self.refuse(self.store.retain, self.descriptor(raw), raw)
        self.assertNotEqual(hashlib.sha256(RAW).hexdigest(),
                            hashlib.sha256(RAW.replace(b'\r\n', b'\n')).hexdigest())

    def test_project_repository_and_root_registration_isolation(self):
        snapshot = self.retain()
        for changes in ({'project_id': RUN}, {'repository_id': 124},
                        {'root_registration_sha256': 'e' * 64}):
            other = snapshots.SnapshotStore(self.tree, **dict(dict(project_id=PROJECT,
                repository_id=123, root_registration_sha256=ROOT_PIN), **changes))
            self.assertNotEqual(self.store.scope_sha256, other.scope_sha256)
            self.refuse(other.read, snapshot)
        self.assertIn(self.store.scope_sha256, snapshot.object_path)

    def test_constructor_requires_a_pinned_tree_and_valid_host_registration(self):
        for tree in (self.root, str(self.root), None, mock.Mock()):
            self.refuse(snapshots.SnapshotStore, tree, project_id=PROJECT,
                        repository_id=123, root_registration_sha256=ROOT_PIN)
        for changes in ({'project_id': 'bad'}, {'repository_id': True},
                        {'repository_id': 0}, {'root_registration_sha256': '../x'}):
            self.refuse(snapshots.SnapshotStore, self.tree, **dict(dict(project_id=PROJECT,
                repository_id=123, root_registration_sha256=ROOT_PIN), **changes))

    def test_every_read_rehashes_even_if_identity_unchanged(self):
        snapshot = self.retain()
        with mock.patch.object(self.tree, 'read', return_value=b'X' * len(RAW)):
            self.refuse(self.store.read, snapshot)
        self.assertEqual(RAW, self.store.read(snapshot))

    def test_leaf_tamper_missing_and_same_bytes_replacement_refused(self):
        for mutation in ('tamper', 'missing', 'replace'):
            snapshot = self.retain((mutation + ' rules').encode())
            path = self.root / snapshot.object_path
            if mutation == 'tamper':
                path.write_bytes(b'changed bytes')
            elif mutation == 'missing':
                path.unlink()
            else:
                replacement = self.root / ('replacement-' + mutation)
                replacement.write_bytes(path.read_bytes())
                os.replace(replacement, path)
            self.refuse(self.store.read, snapshot)

    def test_replacement_during_read_is_refused_before_return(self):
        snapshot = self.retain()
        original = self.tree.read
        def racing_read(relative, **kwargs):
            data = original(relative, **kwargs)
            if relative == snapshot.object_path:
                replacement = self.root / 'racing-replacement'
                replacement.write_bytes(data)
                os.replace(replacement, self.root / relative)
            return data
        with mock.patch.object(self.tree, 'read', side_effect=racing_read):
            self.refuse(self.store.read, snapshot)

    def test_existing_corrupt_occupant_is_retained(self):
        descriptor = self.descriptor()
        relative = self.store.object_path(descriptor['content_sha256'])
        self.tree.write_exclusive(relative, b'owner content')
        self.refuse(self.store.retain, descriptor, RAW)
        self.assertEqual(b'owner content', (self.root / relative).read_bytes())

    def test_creation_race_does_not_overwrite_occupant(self):
        original = self.tree.write_exclusive
        def racing_write(relative, data):
            original(relative, b'owner content')
            return original(relative, data)
        with mock.patch.object(self.tree, 'write_exclusive', side_effect=racing_write):
            self.refuse(self.store.retain, self.descriptor(), RAW)
        path = self.store.object_path(hashlib.sha256(RAW).hexdigest())
        self.assertEqual(b'owner content', (self.root / path).read_bytes())

    def test_hardlinked_leaf_and_ancestor_file_refused(self):
        descriptor = self.descriptor()
        relative = self.store.object_path(descriptor['content_sha256'])
        self.tree.parent(relative, create=True)
        target = self.root / 'hardlink-target'
        target.write_bytes(RAW)
        os.link(target, self.root / relative)
        self.refuse(self.store.retain, descriptor, RAW)
        self.assertEqual(RAW, target.read_bytes())
        other_root = self.root / 'other-root'
        other_root.mkdir()
        with Tree(other_root) as tree:
            store = snapshots.SnapshotStore(tree, project_id=PROJECT, repository_id=123,
                                             root_registration_sha256=ROOT_PIN)
            (other_root / 'coding-standards').write_bytes(b'not a directory')
            self.refuse(store.retain, descriptor, RAW)

    def test_no_follow_leaf_and_ancestor_link_even_without_symlink_privilege(self):
        # Windows junctions need no symlink privilege; POSIX uses real symlinks.
        outside = self.root / 'outside'
        outside.mkdir()
        root = self.root / 'linked-root'
        root.mkdir()
        link = root / 'coding-standards'
        if os.name == 'nt':
            result = subprocess.run(['cmd', '/d', '/c', 'mklink', '/J', str(link), str(outside)],
                                    capture_output=True, timeout=30)
            self.assertEqual(0, result.returncode, result.stderr)
        else:
            link.symlink_to(outside, target_is_directory=True)
        with Tree(root) as tree:
            store = snapshots.SnapshotStore(tree, project_id=PROJECT, repository_id=123,
                                             root_registration_sha256=ROOT_PIN)
            self.refuse(store.retain, self.descriptor(), RAW)
        self.assertEqual([], list(outside.iterdir()))
        # Exercise leaf reparse refusal with a directory junction on Windows.
        leaf = self.root / self.store.object_path(hashlib.sha256(RAW).hexdigest())
        leaf.parent.mkdir(parents=True, exist_ok=True)
        if os.name == 'nt':
            result = subprocess.run(['cmd', '/d', '/c', 'mklink', '/J', str(leaf), str(outside)],
                                    capture_output=True, timeout=30)
            self.assertEqual(0, result.returncode, result.stderr)
        else:
            target = outside / 'rules'
            target.write_bytes(RAW)
            leaf.symlink_to(target)
        self.refuse(self.store.retain, self.descriptor(), RAW)

    def test_pinned_parents_checked_before_and_after_read(self):
        snapshot = self.retain()
        with mock.patch.object(self.tree, 'check_parents', side_effect=ValidationError('parent changed')):
            self.refuse(self.store.read, snapshot)
        if os.name == 'nt':
            with self.assertRaises(OSError):
                (self.root / 'coding-standards').rename(self.root / 'swapped')
        else:
            (self.root / 'coding-standards').rename(self.root / 'swapped')
            (self.root / 'coding-standards').mkdir()
            self.refuse(self.store.read, snapshot)

    def test_forged_handles_and_destination_cannot_select_files(self):
        snapshot = self.retain()
        for change in ({'object_path': '../owner'}, {'snapshot_sha256': DIGEST},
                       {'descriptor_json': b'{}'}, {'scope_sha256': DIGEST},
                       {'object_identity': None}, {'descriptor_path': '../owner'},
                       {'descriptor_identity': None}):
            self.refuse(self.store.read, replace(snapshot, **change))
        for digest in ('../owner', 'A' * 64, 'a' * 63, None):
            self.refuse(self.store.object_path, digest)
        self.refuse(self.store.read, {})

    def test_retained_descriptor_tampering_and_replacement_refused(self):
        snapshot = self.retain()
        path = self.root / snapshot.descriptor_path
        replacement = self.root / 'descriptor-replacement'
        replacement.write_bytes(path.read_bytes())
        os.replace(replacement, path)
        self.refuse(self.store.read, snapshot)
        other = self.retain(b'Other rules')
        (self.root / other.descriptor_path).write_bytes(b'{}')
        self.refuse(self.store.read, other)

    def test_closed_tree_cannot_be_reopened_implicitly(self):
        snapshot = self.retain()
        self.tree.close()
        self.refuse(self.store.read, snapshot)
        self.refuse(self.store.retain, self.descriptor(b'new rules'), b'new rules')

    def test_handle_identity_survives_a_new_tree_instance(self):
        snapshot = self.retain()
        self.tree.close()
        with Tree(self.root) as tree:
            store = snapshots.SnapshotStore(tree, project_id=PROJECT, repository_id=123,
                                             root_registration_sha256=ROOT_PIN)
            self.assertEqual(RAW, store.read(snapshot))
            path = self.root / snapshot.object_path
            replacement = self.root / 'new-tree-replacement'
            replacement.write_bytes(RAW)
            os.replace(replacement, path)
            self.refuse(store.read, snapshot)

    def test_all_roles_deliver_exact_bytes_and_bound_read_receipts(self):
        snapshot = self.retain()
        for role in ('worker', 'amendment', 'critic', 'specialist'):
            delivery = self.delivery(snapshot, role=role)
            self.assertEqual(RAW, delivery.raw)
            receipt = json.loads(delivery.receipt_json)
            self.assertEqual(RUN, receipt['run_id'])
            self.assertEqual(role, receipt['role'])
            self.assertEqual(hashlib.sha256(delivery.receipt_json).hexdigest(),
                             delivery.delivery_receipt_sha256)
            record = self.acknowledge(snapshot, delivery, role=role)
            self.assertEqual(binding(), record['binding'])
            self.assertEqual(RUN, record['run_id'])
            self.assertEqual(snapshot.snapshot_sha256, record['snapshot_sha256'])
            self.assertEqual(hashlib.sha256(RAW).hexdigest(), record['read_content_sha256'])
            self.assertEqual('BEFORE_WRITE' if role in ('worker', 'amendment') else 'BEFORE_REVIEW', record['phase'])
            self.assertEqual(TIME, record['delivered_at'])
            self.assertEqual(LATER, record['acknowledged_at'])
            self.assertEqual([URI], record['evidence'])
            retained = self.tree.read(self.store.read_receipt_path(record))
            self.assertEqual(canonical(record), retained)
            with self.assertRaises(FrozenInstanceError):
                delivery.raw = b'changed'

    def test_run_role_contract_snapshot_and_project_replay_refused(self):
        snapshot = self.retain()
        delivery = self.delivery(snapshot)
        for changes in ({'run_id': OTHER_RUN}, {'role': 'critic'},
                        {'binding': dict(binding(), contract_hash='f' * 64)},
                        {'binding': dict(binding(), project_id=RUN)},
                        {'binding': dict(binding(), candidate_id='f' * 64)}):
            self.refuse(self.acknowledge, snapshot, delivery, **changes)
        self.refuse(self.acknowledge, self.retain(b'Different rules'), delivery)
        self.refuse(self.delivery, snapshot, role='controller')
        self.refuse(self.delivery, snapshot, run_id='run')
        self.refuse(self.delivery, snapshot, binding=dict(binding(), repository_id=124))

    def test_acknowledgement_rehashes_raw_and_delivery_receipt(self):
        snapshot = self.retain()
        delivery = self.delivery(snapshot)
        for changes in ({'raw': b'changed'}, {'receipt_json': b'{}'},
                        {'delivery_receipt_sha256': DIGEST}, {'receipt_identity': None}):
            self.refuse(self.acknowledge, snapshot, replace(delivery, **changes))
        path = self.root / delivery.receipt_path
        path.write_bytes(b'changed')
        self.refuse(self.acknowledge, snapshot, delivery)

    def test_delivery_and_read_receipt_replacements_are_not_adopted(self):
        snapshot = self.retain()
        delivery = self.delivery(snapshot)
        record = self.acknowledge(snapshot, delivery)
        for path in (self.root / self.store.read_receipt_path(record),
                     self.root / delivery.receipt_path):
            replacement = self.root / ('receipt-replacement-' + uuid.uuid4().hex)
            replacement.write_bytes(path.read_bytes())
            os.replace(replacement, path)
            self.refuse(self.acknowledge, snapshot, delivery)

    def test_acknowledgement_refuses_tampered_raw_and_reverse_times(self):
        snapshot = self.retain()
        delivery = self.delivery(snapshot)
        self.refuse(self.acknowledge, snapshot, delivery, acknowledged_at='2025-12-31T23:59:59Z')
        self.refuse(self.acknowledge, snapshot, delivery, acknowledged_at='yesterday')
        self.refuse(self.acknowledge, snapshot, delivery, evidence=[])
        (self.root / snapshot.object_path).write_bytes(b'changed')
        self.refuse(self.acknowledge, snapshot, delivery)

    def test_import_has_no_side_effects(self):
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
import agentic.coding_standards_snapshot
import agentic.coding_standards_schema
'''
        result = subprocess.run([sys.executable, '-B', '-c', script,
                                 str(Path(__file__).resolve().parents[1] / 'lib')],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertEqual('', result.stdout)


if __name__ == '__main__':
    unittest.main()
