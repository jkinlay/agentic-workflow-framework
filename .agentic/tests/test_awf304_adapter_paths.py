"""AWF-304: managed adapter writes retain unrelated namespace objects."""
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '.agentic/lib'))
from agentic import ValidationError
from agentic.canonical import canonical, sha256
from agentic.safeio import Tree
from test_reference_controller_adapter import _base_config, FakeClock, FakeRunner


class AdapterPathTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='awf304-paths-')
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.adapter = runpy.run_path(str(ROOT / '.agentic/adapters/reference_controller_adapter.py'))

    def test_private_config_is_exclusive_and_keeps_existing_owner_leaf(self):
        path = self.root / 'config.toml'
        path.write_bytes(b'owner')
        with self.assertRaises((ValidationError, FileExistsError)):
            self.adapter['_write_private'](path, b'new')
        self.assertEqual(b'owner', path.read_bytes())

    def test_record_does_not_truncate_a_preexisting_temporary_hardlink(self):
        owner = self.root / 'owner'
        owner.write_bytes(b'owner')
        temporary = self.root / 'record.tmp'
        os.link(owner, temporary)
        self.adapter['_write_record'](self.root / 'record.json', {'status': 'OBSERVED'})
        self.assertEqual(b'owner', owner.read_bytes())
        self.assertEqual(b'owner', temporary.read_bytes())
        self.assertEqual(canonical({'status': 'OBSERVED'}) + b'\n',
                         (self.root / 'record.json').read_bytes())

    def test_record_refuses_hardlinked_destination_and_preserves_both_names(self):
        owner = self.root / 'owner'
        owner.write_bytes(b'owner')
        path = self.root / 'record.json'
        os.link(owner, path)
        with self.assertRaises(ValidationError):
            self.adapter['_write_record'](path, {'status': 'OBSERVED'})
        self.assertEqual(b'owner', path.read_bytes())
        self.assertEqual(b'owner', owner.read_bytes())

    def test_record_replacement_after_authentication_is_refused(self):
        path = self.root / 'record.json'
        path.write_bytes(b'old')
        replacement = self.root / 'replacement'
        replacement.write_bytes(b'owner')
        original = os.fsync
        def swapped(fd):
            os.replace(replacement, path)
            return original(fd)
        with patch.object(os, 'fsync', swapped), self.assertRaises(ValidationError):
            self.adapter['_write_record'](path, {'status': 'OBSERVED'})
        self.assertEqual(b'owner', path.read_bytes())

    def test_valid_record_updates_keep_canonical_bytes(self):
        path = self.root / 'record.json'
        for value in ({'status': 'INTENT'}, {'status': 'OBSERVED', 'id': 'one'}):
            self.adapter['_write_record'](path, value)
            self.assertEqual(canonical(value) + b'\n', path.read_bytes())
        self.adapter['_write_private'](self.root / 'config.toml', b'private\n')
        self.assertEqual(b'private\n', (self.root / 'config.toml').read_bytes())

    def test_watcher_can_replace_handoff_during_parent_publication(self):
        path = self.root / 'run.handoff.json'
        value = dict(pid=123, launch_nonce='fixture', status='LAUNCHED')
        raw = canonical(value) + b'\n'
        replace = os.replace
        watcher_writes = []

        def publish_then_watcher(source, destination, **kwargs):
            replace(source, destination, **kwargs)
            if Path(destination).name == path.name and not watcher_writes:
                watcher_writes.append(True)
                # The detached watcher publishes this identical handoff on entry,
                # then startup/terminal proofs alongside the parent's record.
                for target in (path, self.root / 'run.startup.json',
                               self.root / 'run.terminal.json'):
                    fd, temporary = tempfile.mkstemp(prefix='.awf-durable-', dir=self.root)
                    with os.fdopen(fd, 'wb') as stream:
                        stream.write(raw)
                        stream.flush()
                        os.fsync(stream.fileno())
                    replace(temporary, target)

        with patch.object(os, 'replace', publish_then_watcher):
            self.adapter['_write_record'](path, value)
        self.assertEqual([True], watcher_writes)
        for name in ('run.handoff.json', 'run.startup.json', 'run.terminal.json'):
            self.assertEqual(raw, (self.root / name).read_bytes())

    def test_overlapping_record_writers_own_distinct_temporaries(self):
        path = self.root / 'run.handoff.json'
        value = dict(pid=123, launch_nonce='fixture', status='LAUNCHED')
        fsync, mkstemp = os.fsync, tempfile.mkstemp
        watcher_writes, temporaries = [], []

        def created(*args, **kwargs):
            fd, temporary = mkstemp(*args, **kwargs)
            temporaries.append(temporary)
            return fd, temporary

        def flushed(fd):
            fsync(fd)
            if not watcher_writes:
                watcher_writes.append(True)
                self.adapter['_write_record'](path, value)
                self.adapter['_write_record'](self.root / 'run.startup.json', value)

        with patch.object(os, 'fsync', flushed), patch.object(tempfile, 'mkstemp', created):
            self.adapter['_write_record'](path, value)
        self.assertEqual([True], watcher_writes)
        self.assertEqual(3, len(temporaries))
        self.assertEqual(3, len(set(temporaries)))
        for name in ('run.handoff.json', 'run.startup.json'):
            self.assertEqual(canonical(value) + b'\n', (self.root / name).read_bytes())

    def ports(self):
        return self.adapter['build_adapters']({**_base_config(self.root),
            '_runner': FakeRunner(), '_clock': FakeClock()})

    def test_outbox_hardlink_is_refused_without_touching_owner_bytes(self):
        ports = self.ports()
        outbox = self.root / 'outbox'
        outbox.mkdir(exist_ok=True)
        owner = self.root / 'owner'
        owner.write_bytes(b'')
        os.link(owner, outbox / 'controller-status.jsonl')
        with self.assertRaises(ValidationError):
            ports['deliver_status']({'delivery_id': 'one'})
        self.assertEqual(b'', owner.read_bytes())

    def test_outbox_valid_receipt_bytes_order_and_idempotency_are_preserved(self):
        ports = self.ports()
        first = ports['deliver_status']({'delivery_id': 'one'})
        path = self.root / 'outbox/controller-status.jsonl'
        raw = path.read_bytes()
        self.assertEqual(first, ports['deliver_status']({'delivery_id': 'one'}))
        self.assertEqual(raw, path.read_bytes())
        ports['deliver_status']({'delivery_id': 'two'})
        rows = [json.loads(line) for line in path.read_bytes().splitlines()]
        self.assertEqual(['one', 'two'], [row['delivery_id'] for row in rows])
        self.assertTrue(path.read_bytes().startswith(raw))

    def test_ticket_intent_checks_parent_custody_before_provider_post(self):
        from test_awf316_w8 import creation_host
        config = _base_config(self.root)
        config.update(usage={}, test_reporting_on=False)
        accepted_path = Path(config['observations']['accepted_project_config']['path'])
        accepted = json.loads(accepted_path.read_text(encoding='utf-8'))
        accepted['jira']['scope'].update(allow_entire_project=True, included_epics=[],
            labels_any=[], components_any=[], additional_jql='')
        accepted_path.write_text(json.dumps(accepted), encoding='utf-8')
        config['observations']['accepted_project_config']['sha256'] = sha256(accepted_path.read_bytes())
        ports = creation_host(config)
        request = dict(operation_id='scope-case', preparation=None, fields=dict(
            project=dict(id='project-1'), issuetype=dict(name='Task'),
            summary='Synthetic ticket', labels=['awf-created']))
        with patch.dict(os.environ, {'AWF_JIRA_TOKEN': 'fixture-token'}), \
                patch.object(Tree, 'write_exclusive', side_effect=ValidationError('lost parent custody')), \
                self.assertRaisesRegex(ValidationError, 'lost parent custody'):
            ports['create_ticket'](request)
        self.assertEqual([], list(Path(config['codex']['run_record_directory']).glob('ticket-create-*.json')))

    def test_ticket_intent_tolerates_watchers_vanishing_sibling_temporary(self):
        from test_awf316_w8 import creation_host
        config = _base_config(self.root)
        config.update(usage={}, test_reporting_on=False)
        accepted_path = Path(config['observations']['accepted_project_config']['path'])
        accepted = json.loads(accepted_path.read_text(encoding='utf-8'))
        accepted['jira']['scope'].update(allow_entire_project=True, included_epics=[],
            labels_any=[], components_any=[], additional_jql='')
        accepted_path.write_text(json.dumps(accepted), encoding='utf-8')
        config['observations']['accepted_project_config']['sha256'] = sha256(accepted_path.read_bytes())
        ports = creation_host(config)
        records = Path(config['codex']['run_record_directory'])
        fd, temporary_name = tempfile.mkstemp(prefix='.awf-durable-', dir=records)
        temporary = Path(temporary_name)
        raw = canonical(dict(status='RUNNING')) + b'\n'
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        published = records / 'run.startup.json'
        watcher_writes = []
        scandir, exclusive = os.scandir, Tree.write_exclusive

        def publish():
            if not watcher_writes:
                os.replace(temporary, published)
                watcher_writes.append(True)

        class VanishingEntry:
            def __enter__(self):
                self.entries = scandir(records)
                return self

            def __iter__(self):
                for entry in self.entries:
                    if entry.name == temporary.name:
                        publish()
                    yield entry

            def __exit__(self, *args):
                self.entries.close()

        def concurrent_scan(directory):
            matches = (os.fstat(directory).st_ino == records.stat().st_ino
                       if isinstance(directory, int) else Path(directory) == records)
            return VanishingEntry() if matches else scandir(directory)

        def create(tree, *args, **kwargs):
            if tree.root == records:
                publish()
            return exclusive(tree, *args, **kwargs)

        request = dict(operation_id='concurrent-intent', preparation=None, fields=dict(
            project=dict(id='project-1'), issuetype=dict(name='Task'),
            summary='Synthetic ticket', labels=['awf-created']))
        with patch.dict(os.environ, {'AWF_JIRA_TOKEN': 'fixture-token'}), \
                patch.object(os, 'scandir', concurrent_scan), \
                patch.object(Tree, 'write_exclusive', create):
            self.assertEqual(dict(id='100', key='EX-42'), ports['create_ticket'](request))
        self.assertEqual([True], watcher_writes)
        self.assertEqual(raw, published.read_bytes())

    def test_outbox_parent_refusal_precedes_any_directory_creation(self):
        ports = self.ports()
        outbox = self.root / 'outbox'
        self.assertFalse(outbox.exists())
        with patch.object(Tree, '__init__', side_effect=ValidationError('unsafe parent')), \
                self.assertRaises(ValidationError):
            ports['deliver_status']({'delivery_id': 'one'})
        self.assertFalse(outbox.exists())
