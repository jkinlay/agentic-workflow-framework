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
        original = Tree.write
        def swapped(tree, relative, raw, **kwargs):
            os.replace(replacement, path)
            return original(tree, relative, raw, **kwargs)
        with patch.object(Tree, 'write', swapped), self.assertRaises(ValidationError):
            self.adapter['_write_record'](path, {'status': 'OBSERVED'})
        self.assertEqual(b'owner', path.read_bytes())

    def test_valid_record_updates_keep_canonical_bytes(self):
        path = self.root / 'record.json'
        for value in ({'status': 'INTENT'}, {'status': 'OBSERVED', 'id': 'one'}):
            self.adapter['_write_record'](path, value)
            self.assertEqual(canonical(value) + b'\n', path.read_bytes())
        self.adapter['_write_private'](self.root / 'config.toml', b'private\n')
        self.assertEqual(b'private\n', (self.root / 'config.toml').read_bytes())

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

    def test_outbox_parent_refusal_precedes_any_directory_creation(self):
        ports = self.ports()
        outbox = self.root / 'outbox'
        self.assertFalse(outbox.exists())
        with patch.object(Tree, '__init__', side_effect=ValidationError('unsafe parent')), \
                self.assertRaises(ValidationError):
            ports['deliver_status']({'delivery_id': 'one'})
        self.assertFalse(outbox.exists())
