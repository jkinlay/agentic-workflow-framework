"""AWF-254 fixed refusal explanations retain the operating no-echo boundary."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import source_only
from agentic import ValidationError, operating as op
import test_awf242_settings_pr as settings_fixture

ROOT = Path(__file__).resolve().parents[2]
ORDER_REASON = 'Review presentation time must precede cutoff time'
ORDER_PATH = '$.operating_calendar.review_batching.presentation_time'
MISSING_REASON = 'required field missing: model'
SENTINEL = 'PRIVATE_OPERATING_INPUT_SENTINEL_254'


class RefusalExplanationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = settings_fixture.SettingsPRTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root, self.gov, self.value = self.fixture.root, self.fixture.gov, self.fixture.value
        self.proposed = self.root / 'proposed.yaml'

    def files(self):
        return {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob('*')
                if p.is_file() and '.git' not in p.relative_to(self.root).parts}

    def cli(self, command, *args, private=()):
        before = self.files()
        result = subprocess.run([sys.executable, '-B', str(ROOT / '.agentic/scripts/operating.py'),
            '--root', str(self.root), command, *args], capture_output=True, text=True,
            env={**os.environ, 'AWF_STATE_HOME': str(self.root / 'external-state')}, timeout=60)
        self.assertEqual(2, result.returncode, result.stdout + result.stderr)
        for marker in (SENTINEL, *private):
            self.assertNotIn(marker, result.stdout)
            self.assertNotIn(marker, result.stderr)
        self.assertNotIn('Traceback', result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual('REJECTED', report['status'])
        self.assertFalse(report['execution_authority'])
        self.assertEqual(before, self.files(), 'Refused input must not be persisted')
        return report

    def surfaces(self, invalid, path, reason, *, private=()):
        original = deepcopy(invalid)
        with self.assertRaises(op.OperatingError) as caught:
            op.validate_operating(invalid, self.gov)
        self.assertEqual(original, invalid)
        self.assertTrue(any(row['path'] == path and row['reason'] == reason
                            for row in caught.exception.refusals), caught.exception.refusals)
        self.proposed.write_bytes(op._json(invalid))
        for flags in ((), ('--json',)):
            report = self.cli('validate', '--file', str(self.proposed), *flags, private=private)
            self.assertTrue(any(row['path'] == path and row['reason'] == reason
                                for row in report['refusals']), report)
        # Exercise real immutable default-branch bytes through resolve_protected.
        self.fixture.publish(invalid)
        self.fixture.write(self.value)
        with self.assertRaises(ValidationError) as accepted:
            op.read_operating(self.root, self.gov)
        self.assertIn(path + ': ' + reason, str(accepted.exception))
        for marker in (SENTINEL, *private):
            self.assertNotIn(marker, str(accepted.exception))
        for flags in ((), ('--json',)):
            report = self.cli('show', *flags, private=private)
            self.assertIn(path + ': ' + reason, json.dumps(report))
        self.fixture.publish(self.value)

    def test_opening_at_or_after_cutoff_has_fixed_ordering_explanation(self):
        for opening, cutoff in (('16:23', '16:23'), ('18:47', '16:23')):
            with self.subTest(opening_relation='equal' if opening == cutoff else 'after'):
                invalid = deepcopy(self.value)
                invalid['operating_calendar']['review_batching'].update(
                    presentation_time=opening, cutoff_time=cutoff)
                self.surfaces(invalid, ORDER_PATH, ORDER_REASON, private=(opening, cutoff))

    def test_missing_controller_model_names_the_schema_owned_field(self):
        invalid = deepcopy(self.value)
        invalid['controller'].pop('model')
        invalid['controller']['reasoning_effort'] = SENTINEL
        self.surfaces(invalid, '$.controller', MISSING_REASON)

    def test_missing_fields_below_dynamic_keys_do_not_name_the_keys(self):
        invalid = deepcopy(self.value)
        invalid['epic_overrides'] = {'PRIVATE_SENTINEL-254': {'controller': {
            'reasoning_effort': SENTINEL}}}
        self.surfaces(invalid, '$.epic_overrides[entry].controller', MISSING_REASON,
                      private=('PRIVATE_SENTINEL-254',))

    def test_multiple_missing_literal_fields_and_array_items_are_named(self):
        invalid = deepcopy(self.value)
        invalid['controller'] = {}
        errors = op._schema('operating-config', invalid)
        self.assertTrue(any(row['path'] == '$.controller' and row['reason'] ==
                            'required field missing: model, reasoning_effort' for row in errors), errors)
        invalid = deepcopy(self.value)
        invalid['reporting'] = {'mode': 'off', 'bindings': [{'destination': SENTINEL}]}
        errors = op._schema('operating-config', invalid)
        required = [row for row in errors if row['reason'].startswith('required field missing')]
        self.assertTrue(required)
        for row in required:
            self.assertEqual('$.reporting.bindings[item]', row['path'])
            self.assertEqual('required field missing: platform, project, repository, revision, scope_revision, secret_ref',
                             row['reason'])
        self.assertNotIn(SENTINEL, json.dumps(errors))

    def test_required_names_without_literal_properties_stay_private(self):
        with tempfile.TemporaryDirectory(prefix='awf254-schema-') as raw:
            schemas = Path(raw)
            (schemas / 'private.schema.json').write_text(json.dumps({
                'type': 'object', 'required': [SENTINEL], 'properties': {}}), encoding='utf-8')
            with patch.object(op, 'SCHEMAS', schemas):
                errors = op._schema('private', {})
        self.assertEqual([op.refusal('$', 'required field missing')], errors)
        self.assertNotIn(SENTINEL, json.dumps(errors))

    def test_unregistered_calendar_exception_text_stays_private(self):
        for message in (SENTINEL, ORDER_REASON + ': ' + SENTINEL):
            with self.subTest(message_kind='raw' if message == SENTINEL else 'lookalike'):
                with patch.object(op, 'effective_calendar', side_effect=ValidationError(message)):
                    with self.assertRaises(op.OperatingError) as caught:
                        op.validate_operating(self.value, self.gov)
                self.assertEqual([op.refusal(ORDER_PATH, 'not allowed')], caught.exception.refusals)
                self.assertNotIn(SENTINEL, str(caught.exception))

    def test_parser_unknown_key_and_rejected_value_details_stay_private(self):
        invalid = deepcopy(self.value)
        invalid['operating_calendar'][SENTINEL] = SENTINEL
        raws = [op._json(invalid),
                ('operating_calendar: [' + SENTINEL).encode(),
                (SENTINEL + ': 1\n' + SENTINEL + ': 2\n').encode()]
        for raw in raws:
            with self.subTest(kind='structured' if raw.startswith(b'{') else 'parser'):
                self.proposed.write_bytes(raw)
                for flags in ((), ('--json',)):
                    self.cli('validate', '--file', str(self.proposed), *flags)


if __name__ == '__main__':
    unittest.main()
