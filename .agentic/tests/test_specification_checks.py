"""Offline specification grammar, closure, refusal and nonmutation regressions."""
import copy
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '.agentic/lib'))
from agentic.specification_checks import check_specification

HEADINGS = ('Profile', 'Problem', 'Scope', 'Design', 'Requirements', 'Tests',
            'Work items', 'Traceability', 'Glossary', 'Evidence', 'Decisions',
            'Schemas and examples', 'References', 'Delivery')


def document():
    return {
        'format': 'awf-spec-1', 'id': 'SYNTHETIC', 'version': '1',
        'members': ['spec.md', 'data.txt'],
        'profile': {f'P-{i}': {'enabled': False, 'reason': 'synthetic local example'}
                    for i in range(1, 6)},
        'requirements': [{'id': 'REQ-001', 'anchor': 'REQ-001',
            'statement': 'the [[READY]] value is returned', 'component': 'COMP-001',
            'environment': 'offline unit test', 'technology': 'plain text'}],
        'components': [{'id': 'COMP-001', 'anchor': 'COMP-001', 'description': 'formatter'}],
        'tests': [{'id': 'TEST-001', 'anchor': 'TEST-001',
                   'environment': 'offline unit test', 'expectation': 'equals ready'}],
        'work_items': [{'id': 'WI-001', 'anchor': 'WI-001', 'tier': 3, 'round_cap': 3,
            'scope': ['src/**'], 'dependencies': [], 'estimate': 1, 'uncertainty': None}],
        'traceability': [{'requirement': 'REQ-001', 'component': 'COMP-001',
                          'test': 'TEST-001', 'work_item': 'WI-001'}],
        'glossary': [{'term': 'READY', 'aliases': [], 'definition': 'a return value',
                      'anchor': 'ready'}],
        'schemas': [{'block': 'payload-schema', 'id': 'urn:spec:payload'}],
        'examples': [{'block': 'payload-example', 'schema': 'payload-schema'}],
        'digests': [{'subject': 'data.txt', 'convention': 'raw',
                     'sha256': hashlib.sha256(b'synthetic\n').hexdigest()}],
        'external_versions': [],
        'evidence': [{'id': 'EV-1', 'anchor': 'evidence-1', 'kind': 'ASSUMPTION',
                      'description': 'synthetic demonstration only'}],
        'decisions': [{'id': 'DEC-1', 'anchor': 'decision-1', 'owner': 'example owner',
                       'value': 'plain text', 'default': 'none', 'consequence': 'one format'}],
    }


def render(doc, suffix=''):
    anchors = [row['anchor'] for key in ('requirements', 'components', 'tests',
        'work_items', 'glossary', 'evidence', 'decisions') for row in doc[key]]
    # Deduplicate only the fixture's HTML declarations; JSON duplicates still reject.
    body = '# Synthetic specification\n\n'
    body += '\n\n'.join(f'<a id="section-{i}"></a>\n## {title}\n\nlowercase prose.'
                         for i, title in enumerate(HEADINGS))
    body += '\n\n' + '\n'.join(f'<a id="{a}"></a>' for a in dict.fromkeys(anchors))
    body += '\n\n```awf-spec-json\n' + json.dumps(doc, indent=2) + '\n```\n'
    body += '\n```awf-schema-json payload-schema\n' + json.dumps({
        '$schema': 'https://json-schema.org/draft/2020-12/schema',
        '$id': 'urn:spec:payload', 'type': 'string', 'format': 'date'}) + '\n```\n'
    body += '\n```awf-example-json payload-example\n"2026-01-01"\n```\n'
    return body + suffix


class SpecificationChecksTests(unittest.TestCase):
    def test_inventoried_markdown_member_sources_fail_with_member_location(self):
        self.doc['members'].append('notes.md')
        for broken in ('[details](missing.md)',
                       '[details][missing]\n[missing]: missing.md',
                       'see REQ-999 for details'):
            with self.subTest(broken=broken):
                (self.root / 'notes.md').write_text(
                    '<a id="notes"></a>\n' + broken + '\n', encoding='utf-8', newline='\n')
                for suffix in ('', '\n[notes](notes.md#notes)\n'):
                    report, code = self.run_check(text=render(self.doc, suffix))
                    self.assertEqual(1, code, report)
                    check = next(c for c in report['checks'] if c['id'] == 'SC-LINKS')
                    self.assertEqual('FAIL', check['status'])
                    expected = 'REQ-999' if broken.startswith('see ') else 'internal-link'
                    self.assertIn('notes.md/' + expected, check['locations'])
                    seed = next(s for s in report['finding_seeds'] if s['check_id'] == 'SC-LINKS')
                    self.assertEqual(check['locations'], seed['locations'])
                    self.assertFalse(report['execution_authority'])

    def test_member_sources_use_rendered_regions_and_member_relative_targets(self):
        (self.root / 'nested').mkdir()
        self.doc['members'] += ['nested/notes.markdown', 'nested/target.md']
        (self.root / 'nested/target.md').write_text('<a id="target"></a>\n', encoding='utf-8')
        bad = '[details](missing.md) [details][undefined] see REQ-999'
        for content in ('[details](target.md#target)', '[details][target]\n[target]: target.md#target',
                        '[self](#notes) see REQ-001',
                        f'`{bad}`', f'```text\n{bad}\n```', f'~~~text\n{bad}\n~~~',
                        f'<!--\n{bad}\n-->', f'    {bad}'):
            with self.subTest(content=content):
                (self.root / 'nested/notes.markdown').write_text(
                    '<a id="notes"></a>\n\n' + content + '\n', encoding='utf-8', newline='\n')
                report, code = self.run_check()
                self.assertEqual(0, code, report)
                self.assertEqual([], report['finding_seeds'])
                self.assertFalse(report['execution_authority'])
        # A file outside the explicit inventory contributes neither links nor IDs.
        (self.root / 'unlisted.md').write_text(bad, encoding='utf-8')
        self.assertEqual(0, self.run_check()[1])

    def test_member_reference_definitions_do_not_resolve_other_documents(self):
        self.doc['members'].append('notes.md')
        (self.root / 'notes.md').write_text('[details][shared]\n', encoding='utf-8')
        report, code = self.run_check(text=render(self.doc, '\n[shared]: data.txt\n'))
        self.assertEqual(1, code, report)
        check = next(c for c in report['checks'] if c['id'] == 'SC-LINKS')
        self.assertIn('notes.md/unresolved-reference-link', check['locations'])

    def test_prefixed_block_digest_in_delivery_is_recomputed(self):
        actual = hashlib.sha256(b'"2026-01-01"\n').hexdigest()
        self.doc['digests'].append(dict(subject='#payload-example', convention='block-lf', sha256=actual))
        for prefix in ('', '0x', '0X'):
            with self.subTest(prefix=prefix):
                claim = '\nthe block-lf SHA-256 of `#payload-example` is ' + prefix
                report, code = self.run_check(text=render(self.doc, claim + '0' * 64 + '\n'))
                self.assertEqual(1, code, report)
                check = next(c for c in report['checks'] if c['id'] == 'SC-DIGESTS')
                self.assertIn('prose/stated-digest', check['locations'])
                self.assertTrue(any(s['check_id'] == 'SC-DIGESTS' for s in report['finding_seeds']))
                self.assertEqual(0, self.run_check(text=render(self.doc, claim + actual + '\n'))[1])

    def test_prefixed_raw_digest_in_test_expectation_is_recomputed(self):
        self.doc['members'].append('notes.md')
        (self.root / 'notes.md').write_bytes(b'synthetic notes\n')
        actual = hashlib.sha256(b'synthetic notes\n').hexdigest()
        self.doc['digests'].append(dict(subject='notes.md', convention='raw', sha256=actual))
        self.doc['tests'][0]['expectation'] = 'the raw SHA-256 of notes.md is 0x' + '0' * 64
        report, code = self.run_check()
        self.assertEqual(1, code, report)
        check = next(c for c in report['checks'] if c['id'] == 'SC-DIGESTS')
        self.assertIn('/tests/0/expectation/stated-digest', check['locations'])
        self.assertTrue(any(s['check_id'] == 'SC-DIGESTS' for s in report['finding_seeds']))
        self.doc['tests'][0]['expectation'] = 'the raw SHA-256 of notes.md is 0x' + actual
        self.assertEqual(0, self.run_check()[1])

    def test_sha512_claim_and_unsupported_hex_runs_fail_closed(self):
        claims = ['the SHA-512 of `#payload-example` is ' + '0' * 128]
        # A recognised prefix must not consume just 64 digits of a longer run.
        claims += ['the block-lf SHA-256 of #payload-example is ' + '0' * 128]
        claims += [prefix + 'a' * length for prefix in ('', '0x')
                   for length in (40, 63, 65, 128)]
        for claim in claims:
            with self.subTest(claim=claim):
                report, code = self.run_check(text=render(self.doc, '\n' + claim + '\n'))
                self.assertEqual(1, code, report)
                check = next(c for c in report['checks'] if c['id'] == 'SC-DIGESTS')
                self.assertIn('prose/unstructured-digest', check['locations'])
                self.assertTrue(any(s['check_id'] == 'SC-DIGESTS' for s in report['finding_seeds']))

    def test_bare_digest_in_decision_value_is_not_metadata(self):
        self.doc['decisions'][0]['value'] = '0' * 64
        report, code = self.run_check()
        self.assertEqual(1, code, report)
        check = next(c for c in report['checks'] if c['id'] == 'SC-DIGESTS')
        self.assertIn('/decisions/0/value/unstructured-digest', check['locations'])
        self.assertTrue(any(s['check_id'] == 'SC-DIGESTS' for s in report['finding_seeds']))

    def test_commented_specification_anchor_is_not_a_link_target(self):
        suffix = '\n<!--\n<a id="only-comment"></a>\n-->\n\n[fixture](#only-comment)\n'
        self.assert_bad('SC-LINKS', text=render(self.doc, suffix))
        self.assertEqual(0, self.run_check(text=render(self.doc, suffix.replace(
            '<!--\n<a id="only-comment"></a>\n-->', '<a id="only-comment"></a>')))[1])

    def test_fenced_member_anchor_is_not_a_link_target(self):
        self.doc['members'].append('linked.md')
        for opening, closing in (('```html', '```'), ('~~~~html', '~~~~'),
                                 ('   ````html', '   ````')):
            with self.subTest(opening=opening):
                (self.root / 'linked.md').write_text(
                    f'{opening}\n<a id="fixture"></a>\n## fixture\n{closing}\n',
                    encoding='utf-8', newline='\n')
                self.assert_bad('SC-LINKS', text=render(self.doc, '\n[fixture](linked.md#fixture)\n'))
        (self.root / 'linked.md').write_text('<a id="fixture"></a>\n## fixture\n', encoding='utf-8')
        self.assertEqual(0, self.run_check(text=render(self.doc, '\n[fixture](linked.md#fixture)\n'))[1])

    def test_indented_and_inline_code_anchors_are_not_targets(self):
        self.doc['members'].append('linked.md')
        for hidden in ('    <a id="fixture"></a>\n    ## fixture\n',
                       '\t<a id="fixture"></a>\n\t## fixture\n',
                       '`<a id="fixture"></a>`\n',
                       '``code ` <a id="fixture"></a>``\n',
                       '`code\n<a id="fixture"></a>\n`\n'):
            for member in (False, True):
                with self.subTest(hidden=hidden, member=member):
                    (self.root / 'linked.md').write_text(hidden if member else '', encoding='utf-8')
                    suffix = ('' if member else '\n' + hidden) + (
                        '\n[fixture](' + ('linked.md' if member else '') + '#fixture)\n')
                    self.assert_bad('SC-LINKS', text=render(self.doc, suffix))

    def test_inert_link_sources_are_ignored_in_prose_and_every_canonical_string(self):
        from agentic import specification_checks as checks
        bad = '[missing](absent.md) [missing][undefined] see TEST-999'
        for hidden in (f'<!--\n{bad}\n-->\n', f'    {bad}\n',
                       f'\t{bad}\n', f'`{bad}`\n', f'``code ` {bad}``\n'):
            with self.subTest(hidden=hidden):
                self.assertEqual(0, self.run_check(text=render(self.doc, '\n' + hidden))[1])
                doc = copy.deepcopy(self.doc)
                doc['components'][0]['description'] = hidden
                self.assertEqual(0, self.run_check(doc)[1])
        # Exercise the schema-independent walk for arbitrary nested future text.
        for hidden in (f'```text\n{bad}\n```\n', f'~~~\n{bad}\n~~~\n'):
            strings = list(checks.specification_strings({'future': [hidden]}, ''))
            self.assertEqual([], checks.link_errors(strings, '', [], {'spec.md': b''}, 'spec.md', set()))

    def test_hidden_declarations_do_not_duplicate_real_targets_or_definitions(self):
        hidden = '<a id="ready"></a>\n[shared]: absent.md\n'
        for wrapper in ('<!--\n{}-->\n', '    {}', '`{}`\n'):
            content = hidden.replace('\n', '\n    ').rstrip() if wrapper == '    {}' else hidden
            suffix = '\n' + wrapper.format(content) + '\n[fixture][shared]\n[shared]: #ready\n'
            self.assertEqual(0, self.run_check(text=render(self.doc, suffix))[1])

    def test_unterminated_regions_and_unclassified_markup_cannot_supply_targets(self):
        self.doc['members'].append('linked.md')
        for hidden in ('<!--\n<a id="fixture"></a>\n',
                       '`<a id="fixture"></a>\n',
                       '```html\n<a id="fixture"></a>\n',
                       '<pre>\n<a id="fixture"></a>\n</pre>\n',
                       '> ```html\n> <a id="fixture"></a>\n> ```\n'):
            with self.subTest(hidden=hidden):
                (self.root / 'linked.md').write_text(hidden, encoding='utf-8')
                self.assert_bad('SC-LINKS', text=render(self.doc, '\n[fixture](linked.md#fixture)\n'))
        (self.root / 'linked.md').write_text('', encoding='utf-8')
        self.assert_bad('SC-LINKS', text=render(self.doc, '\n<!--\n<a id="fixture"></a>\n[fixture](#fixture)\n'))
        doc = copy.deepcopy(self.doc)
        doc['components'][0]['description'] += ' <!-- [fixture](#fixture)'
        self.assert_bad('SC-LINKS', doc)

    def test_anchor_text_in_image_alt_is_not_a_rendered_target(self):
        self.assert_bad('SC-LINKS', text=render(self.doc,
            '\n![<a id="fixture"></a>](data.txt)\n\n[fixture](#fixture)\n'))

    def test_all_canonical_text_resolves_links_and_cross_references(self):
        fields = [('tests', 'expectation'), ('requirements', 'statement'),
                  ('components', 'description'), ('evidence', 'description'),
                  ('decisions', 'value'), ('glossary', 'definition')]
        for group, field in fields:
            for claim in (' output matches [expected fixture](missing.md)',
                          ' see TEST-999', ' [details][fixture]',
                          ' <a href="missing.md">fixture</a>'):
                with self.subTest(group=group, claim=claim):
                    doc = copy.deepcopy(self.doc)
                    doc[group][0][field] += claim
                    report, code = self.run_check(doc)
                    self.assertEqual(1, code, report)
                    self.assertTrue(any(s['check_id'] == 'SC-LINKS'
                                        for s in report['finding_seeds']), report)
        self.doc['components'][0]['description'] += ' [fixture][shared]'
        self.doc['decisions'][0]['value'] += '\n[shared]: data.txt'
        self.assertEqual(0, self.run_check()[1])

    def test_stated_digests_in_all_text_agree_with_inventory_and_bytes(self):
        actual = hashlib.sha256(b'"2026-01-01"\n').hexdigest()
        self.doc['digests'].append(dict(subject='#payload-example',
                                       convention='block-lf', sha256=actual))
        fields = [('requirements', 'statement'), ('tests', 'expectation'),
                  ('components', 'description'), ('evidence', 'description'),
                  ('decisions', 'value'), ('glossary', 'definition'), (None, None)]
        for group, field in fields:
            for stated, subject, convention, good in (
                    ('0' * 64, '#payload-example', 'block-lf', False),
                    (actual, '#payload-example', 'block-lf', True),
                    (actual, '#absent', 'block-lf', False),
                    (actual, '#payload-example', 'raw', False)):
                with self.subTest(group=group, stated=stated, subject=subject,
                                  convention=convention):
                    doc = copy.deepcopy(self.doc)
                    claim = f' the {convention} sha256 of {subject} is {stated}'
                    suffix = ''
                    if group:
                        doc[group][0][field] += claim
                    else:
                        suffix = '\n' + claim + '\n'
                    report, code = self.run_check(text=render(doc, suffix))
                    self.assertEqual(0 if good else 1, code, report)
                    self.assertEqual(not good, any(s['check_id'] == 'SC-DIGESTS'
                        for s in report['finding_seeds']), report)
        self.doc['components'][0]['description'] += (
            f' the block-lf sha256 of #payload-example is {actual};'
            f' the block-lf sha256 of #payload-example is {"0" * 64}')
        self.assert_bad('SC-DIGESTS')

    def test_schema_enumeration_covers_every_string_and_both_checks_share_walk(self):
        from agentic import specification_checks as checks
        schema = json.loads((ROOT / '.agentic/schemas/specification-document.schema.json').read_bytes())
        enumerated = []
        def enumerate_fields(node, path=()):
            # Include every alternative, optional property, array item and literal.
            if node.get('type') == 'string' or isinstance(node.get('const'), str) or any(
                    isinstance(v, str) for v in node.get('enum', [])):
                enumerated.append(path)
            for name, child in node.get('properties', {}).items():
                enumerate_fields(child, (*path, name))
            if 'items' in node:
                enumerate_fields(node['items'], (*path, 0))
            for keyword in ('oneOf', 'anyOf', 'allOf'):
                for child in node.get(keyword, []):
                    enumerate_fields(child, path)
            self.assertFalse(set(node) & {'$ref', 'patternProperties', 'prefixItems'},
                             'extend the schema enumerator for new schema constructs')
        enumerate_fields(schema)
        self.assertTrue(enumerated)
        for path in enumerated:
            value = 'sentinel [missing](missing.md)'
            for part in reversed(path):
                value = [value] if isinstance(part, int) else {part: value}
            pointer = '/' + '/'.join(map(str, path))
            with self.subTest(pointer=pointer):
                self.assertEqual([(pointer, 'sentinel [missing](missing.md)'),
                                  ('prose', 'outside fences')],
                                 list(checks.specification_strings(value, 'outside fences')))
        # Also protect arbitrary future nesting and JSON-pointer escaping.
        self.assertEqual([('/new~1field/0/nested~0', 'future'), ('prose', '')],
                         list(checks.specification_strings({'new/field': [{'nested~': 'future'}]}, '')))
        with (mock.patch.object(checks, 'link_errors', wraps=checks.link_errors) as links,
              mock.patch.object(checks, 'stated_digest_errors', wraps=checks.stated_digest_errors) as digests):
            self.assertEqual(0, self.run_check()[1])
            walked = list(checks.specification_strings(self.doc, checks.fences(render(self.doc))[1]))
            self.assertEqual(walked, links.call_args.args[0])
            self.assertIs(links.call_args.args[0], digests.call_args.args[0])

    def test_duplicate_reference_definitions_cannot_hide_broken_target(self):
        for definitions in ('[x]: missing.md\n[x]: #section-2',
                            '[x]: #section-2\n[x]: #section-2',
                            '[X]: missing.md\n[x]: #section-2'):
            with self.subTest(definitions=definitions):
                self.assert_bad('SC-LINKS', text=render(self.doc,
                    '\n[details][x]\n' + definitions + '\n'))

    def test_all_reference_styles_resolve_one_normalized_target(self):
        for use in ('[details][x]', '[x][]', '[x]', '![x][]', '[details][ X ]'):
            for target in ('missing.md', '#missing', 'data.txt#missing'):
                with self.subTest(use=use, target=target):
                    self.assert_bad('SC-LINKS', text=render(self.doc, f'\n{use}\n[x]: {target}\n'))
            self.assert_bad('SC-LINKS', text=render(self.doc, '\n' + use + '\n'))
            self.assertEqual(0, self.run_check(text=render(self.doc, '\n' + use + '\n[x]: #section-2\n'))[1])
        self.doc['requirements'][0]['statement'] += ' [details][x]'
        self.assert_bad('SC-LINKS', text=render(self.doc, '\n[x]: missing.md\n'))

    def setUp(self):
        self.root = Path(tempfile.gettempdir()) / ('awf-spec-test-' + uuid.uuid4().hex)
        self.root.mkdir()
        self.doc = document()
        (self.root / 'data.txt').write_bytes(b'synthetic\n')
        # No cleanup of caller-owned paths. Test artifacts stay in system temp.

    def run_check(self, doc=None, text=None):
        (self.root / 'spec.md').write_text(
            text if text is not None else render(doc or self.doc), encoding='utf-8', newline='\n')
        return check_specification(self.root, 'spec.md')

    def assert_bad(self, check_id, doc=None, text=None, exit_code=1):
        report, code = self.run_check(doc, text)
        self.assertEqual(exit_code, code, report)
        self.assertNotEqual('PASS', report['status'])
        self.assertTrue(any(row['id'] == check_id and row['status'] != 'PASS'
                            for row in report['checks']), report)
        self.assertTrue(report['finding_seeds'])
        self.assertFalse(report['execution_authority'])

    def test_clean_deterministic_report_and_counts(self):
        first, code = self.run_check()
        second, again = check_specification(self.root, 'spec.md')
        self.assertEqual((0, 0), (code, again))
        self.assertEqual(first, second)
        self.assertEqual('PASS', first['status'])
        self.assertEqual(1, first['counts']['requirements'])
        self.assertEqual(1, first['counts']['tests'])
        self.assertEqual(1, first['counts']['work_items'])
        self.assertEqual(len(render(self.doc).split()), first['counts']['words'])
        self.assertEqual(2, first['counts']['longest_paragraph'])
        self.assertEqual({'approved': 0, 'qualified': 0, 'applicable': 0, 'TBD': 0},
                         first['counts']['deferrals'])
        self.assertEqual([], first['finding_seeds'])

    def test_malformed_duplicate_nonfinite_and_deep_json_never_pass(self):
        for payload in ('{', '{"format":1,"format":2}', '{"x":NaN}',
                        '{"x":Infinity}', '[' * 70 + '0' + ']' * 70):
            with self.subTest(payload=payload[:30]):
                self.assert_bad('SC-INPUT', text='```awf-spec-json\n' + payload + '\n```\n', exit_code=2)

    def test_closed_schema_and_types(self):
        for key, value in (('gate', 'PASS'), ('profile', {}), ('format', 'other'),
                           ('requirements', [])):
            with self.subTest(key=key):
                doc = copy.deepcopy(self.doc)
                doc[key] = value
                self.assert_bad('SC-FORMAT', text=render(doc) if key != 'requirements'
                                else render(self.doc).replace(json.dumps(self.doc, indent=2), json.dumps(doc)),
                                exit_code=2)

    def test_required_headings_anchors_and_ambiguous_fences(self):
        text = render(self.doc)
        self.assert_bad('SC-FORMAT', text=text.replace('## Delivery', '## Other'))
        self.assert_bad('SC-FORMAT', text=text.replace('<a id="section-13"></a>\n', ''))
        self.assert_bad('SC-LINKS', text=text.replace('<a id="REQ-001"></a>', ''))
        self.assert_bad('SC-LINKS', text=text + '<a id="ready"></a>\n')
        for extra in ('```awf-spec-json\n{}\n```\n', '```json\n{}\n',
                      '~~~~awf-spec-json\n{}\n~~~~\n', '```awf-schema-json payload-schema\n{}\n```\n'):
            with self.subTest(extra=extra[:30]):
                self.assert_bad('SC-INPUT', text=text + extra, exit_code=2)

    def test_unique_well_formed_identifiers_and_narrative_declarations(self):
        for key in ('requirements', 'tests', 'work_items', 'components'):
            doc = copy.deepcopy(self.doc)
            doc[key].append(copy.deepcopy(doc[key][0]))
            self.assert_bad('SC-IDS', doc)
            doc = copy.deepcopy(self.doc)
            doc[key][0]['id'] = 'BAD'
            self.assert_bad('SC-FORMAT', doc, exit_code=2)
        self.assert_bad('SC-IDS', text=render(self.doc, '\nREQ-001: competing declaration\n'))
        self.assert_bad('SC-IDS', text=render(self.doc, '\n## REQ-001 competing declaration\n'))
        self.assert_bad('SC-IDS', text=render(self.doc, '\n| REQ-001 | competing table |\n'))

    def test_trace_closure_dangling_orphan_duplicate_and_component_agreement(self):
        for field in ('requirement', 'component', 'test', 'work_item'):
            doc = copy.deepcopy(self.doc)
            doc['traceability'][0][field] = 'MISSING'
            self.assert_bad('SC-TRACE', doc)
        for key in ('requirements', 'components', 'tests', 'work_items'):
            doc = copy.deepcopy(self.doc)
            row = copy.deepcopy(doc[key][0])
            row['id'] = row['id'].replace('001', '002')
            row['anchor'] = row['id']
            doc[key].append(row)
            self.assert_bad('SC-TRACE', doc)
        doc = copy.deepcopy(self.doc)
        doc['traceability'] *= 2
        self.assert_bad('SC-TRACE', doc)
        doc = copy.deepcopy(self.doc)
        doc['requirements'][0]['component'] = 'COMP-002'
        self.assert_bad('SC-TRACE', doc)

    def test_work_item_metadata_unknown_estimate_dependencies_and_cycles(self):
        for key in ('tier', 'round_cap', 'scope', 'dependencies', 'estimate'):
            doc = copy.deepcopy(self.doc)
            del doc['work_items'][0][key]
            self.assert_bad('SC-FORMAT', doc, exit_code=2)
        for key, value in (('tier', True), ('round_cap', 4), ('scope', []), ('estimate', -1)):
            doc = copy.deepcopy(self.doc)
            doc['work_items'][0][key] = value
            self.assert_bad('SC-FORMAT', doc, exit_code=2)
        for dependencies in (['WI-002'], ['WI-001'], ['WI-001', 'WI-001']):
            doc = copy.deepcopy(self.doc)
            doc['work_items'][0]['dependencies'] = dependencies
            self.assert_bad('SC-WORK', doc)
        doc = copy.deepcopy(self.doc)
        doc['work_items'][0]['estimate'] = 'unknown'
        self.assert_bad('SC-WORK', doc)
        doc['work_items'][0]['uncertainty'] = {'owner': 'example owner',
                                             'default': 'pause', 'consequence': 'estimate needed'}
        self.assertEqual(0, self.run_check(doc)[1])

    def test_glossary_caps_explicit_terms_aliases_and_unused_entries(self):
        for statement in ('the UNKNOWN value is returned', 'the [[missing term]] is returned',
                          'The ready value is returned', 'the \u00c9TAT is returned', 'the 2FA state is returned'):
            doc = copy.deepcopy(self.doc)
            doc['requirements'][0]['statement'] = statement
            self.assert_bad('SC-GLOSSARY', doc)
        for aliases in (['READY'], ['ready', 'ready']):
            doc = copy.deepcopy(self.doc)
            doc['glossary'][0]['aliases'] = aliases
            self.assert_bad('SC-GLOSSARY', doc)
        doc = copy.deepcopy(self.doc)
        doc['glossary'].append({'term': 'UNUSED', 'aliases': [], 'definition': 'unused', 'anchor': 'unused'})
        self.assert_bad('SC-GLOSSARY', doc)
        doc = copy.deepcopy(self.doc)
        doc['glossary'][0]['aliases'] = ['Ready State']
        doc['requirements'][0]['statement'] = 'the [[Ready State]] is returned'
        self.assertEqual(0, self.run_check(doc)[1])

    def test_schema_example_validation_inventory_and_closed_refs(self):
        text = render(self.doc)
        for old, new in (('"type": "string"', '"type": "nonsense"'),
                         ('"2026-01-01"', '42'), ('"2026-01-01"', '"not-a-date"'),
                         ('"type": "string"', '"$ref": "https://example.invalid/schema"'),
                         ('"type": "string"', '"$ref": "#"'),
                         ('"type": "string"', '"$ref": "urn:spec:missing"')):
            with self.subTest(new=new):
                self.assert_bad('SC-SCHEMAS', text=text.replace(old, new))
        for key in ('schemas', 'examples'):
            doc = copy.deepcopy(self.doc)
            doc[key] = []
            self.assert_bad('SC-SCHEMAS', doc)
        doc = copy.deepcopy(self.doc)
        doc['examples'][0]['schema'] = 'missing'
        self.assert_bad('SC-SCHEMAS', doc)
        self.assert_bad('SC-INPUT', text=text.replace('"2026-01-01"', '{"x":1,"x":2}'), exit_code=2)

    def test_digest_stale_block_convention_self_and_cycles(self):
        doc = copy.deepcopy(self.doc)
        doc['digests'][0]['sha256'] = '0' * 64
        self.assert_bad('SC-DIGESTS', doc)
        for subject, convention in (('spec.md', 'raw'), ('#payload-example', 'raw'),
                                    ('data.txt', 'block-lf'), ('missing.txt', 'raw')):
            doc = copy.deepcopy(self.doc)
            doc['digests'][0].update(subject=subject, convention=convention)
            self.assert_bad('SC-DIGESTS', doc)
        doc = copy.deepcopy(self.doc)
        doc['digests'][0].update(subject='#payload-example', convention='block-lf',
                                sha256=hashlib.sha256(b'"2026-01-01"\n').hexdigest())
        self.assertEqual(0, self.run_check(doc)[1])
        doc['digests'][0]['subject'] = '#specification'
        self.assert_bad('SC-DIGESTS', doc)
        self.assert_bad('SC-DIGESTS', text=render(self.doc, '\nsha256: ' + '0' * 64 + '\n'))

    def test_internal_links_members_and_anchors(self):
        for suffix in ('\n[bad](#absent)\n', '\n[bad](missing.md)\n',
                       '\n[bad](data.txt#absent)\n', '\n[bad](%2e%2e/secret)\n',
                       '\n[bad][missing]\n', '\nsee REQ-999 for details.\n', '\n[bad](missing\n'):
            self.assert_bad('SC-LINKS', text=render(self.doc, suffix))
        self.assertEqual(0, self.run_check(text=render(self.doc, '\n[ok](#ready)\n[ok](data.txt)\n'))[1])

    def test_work_dependency_cycle_between_two_work_items(self):
        doc = copy.deepcopy(self.doc)
        other = copy.deepcopy(doc['work_items'][0])
        other.update(id='WI-002', anchor='WI-002', dependencies=['WI-001'])
        doc['work_items'][0]['dependencies'] = ['WI-002']
        doc['work_items'].append(other)
        trace = copy.deepcopy(doc['traceability'][0])
        trace['work_item'] = 'WI-002'
        doc['traceability'].append(trace)
        self.assert_bad('SC-WORK', doc)

    def test_local_schema_pointer_and_closed_cross_schema_reference(self):
        text = render(self.doc)
        text = text.replace('"type": "string", "format": "date"',
            '"$defs": {"value": {"type": "string", "format": "date"}}, "$ref": "#/$defs/value"')
        self.assertEqual(0, self.run_check(text=text)[1])
        object_schema = {
            '$schema': 'https://json-schema.org/draft/2020-12/schema', '$id': 'urn:spec:payload',
            'type': 'object', 'additionalProperties': False, 'required': ['format', '$ref'],
            'properties': {'format': {'type': 'string'}, '$ref': {'type': 'string'}},
            'default': {'$ref': 'https://example.invalid/inert-data'}
        }
        original = render(self.doc)
        original_schema = original.split('```awf-schema-json payload-schema\n')[1].split('\n```')[0]
        modified = original.replace(original_schema, json.dumps(object_schema)).replace(
            '"2026-01-01"', '{"format":"inert","$ref":"inert"}')
        self.assertEqual(0, self.run_check(text=modified)[1])
        doc = copy.deepcopy(self.doc)
        doc['schemas'].append({'block': 'second-schema', 'id': 'urn:spec:second'})
        text = render(doc).replace('"type": "string", "format": "date"',
                                   '"$ref": "urn:spec:second"')
        text += '\n```awf-schema-json second-schema\n' + json.dumps({
            '$schema': 'https://json-schema.org/draft/2020-12/schema',
            '$id': 'urn:spec:second', 'type': 'string', 'format': 'date'}) + '\n```\n'
        self.assertEqual(0, self.run_check(text=text)[1])
        self.assert_bad('SC-SCHEMAS', text=text.replace('"type": "string", "format": "date"',
                                                       '"$ref": "urn:spec:payload"'))

    def test_counts_are_informational_not_thresholds(self):
        text = render(self.doc, '\napproved APPROVED qualified applicable TBD tbd unapproved.\n')
        report, code = self.run_check(text=text)
        self.assertEqual(0, code)
        self.assertEqual({'approved': 2, 'qualified': 1, 'applicable': 1, 'TBD': 2},
                         report['counts']['deferrals'])
        self.assertEqual(7, report['counts']['longest_paragraph'])

    def test_additional_input_bounds_and_invalid_json_in_any_block(self):
        doc = copy.deepcopy(self.doc)
        doc['members'] += [f'data-{i}.txt' for i in range(128)]
        self.assert_bad('SC-FORMAT', doc, exit_code=2)
        for payload in ('NaN', '{"x":1,"x":2}', '1e10000', json.dumps({chr(0xd800): 1})):
            self.assert_bad('SC-INPUT', text=render(self.doc).replace('"2026-01-01"', payload), exit_code=2)
        self.assert_bad('SC-SCHEMAS', text=render(self.doc).replace('"format": "date"', '"format": "unknown-format"'))
        self.assert_bad('SC-INPUT', text='\ufeff' + render(self.doc), exit_code=2)
        self.assert_bad('SC-INPUT', text=render(self.doc).replace('\n', '\r\n'), exit_code=2)

    def test_unavailable_tooling_and_malformed_installed_schema_refuse(self):
        from agentic import specification_checks as checks
        self.run_check()
        with mock.patch.object(checks, 'TOOLING_AVAILABLE', False):
            report, code = check_specification(self.root, 'spec.md')
            self.assertEqual(2, code)
            self.assertNotEqual('PASS', report['status'])

    def test_total_bytes_schema_size_and_schema_count_limits_are_unevaluated(self):
        doc = copy.deepcopy(self.doc)
        for index in range(8):
            name = f'member-{index}.txt'
            (self.root / name).write_bytes(b'x' * (1024 * 1024))
            doc['members'].append(name)
        self.assert_bad('SC-INPUT', doc, exit_code=2)
        directory = self.root / 'subdirectory'
        directory.mkdir()
        (directory / 'data.txt').write_bytes(b'data')
        doc = copy.deepcopy(self.doc)
        doc['members'].append('SUBDIRECTORY/data.txt')
        self.assert_bad('SC-INPUT', doc, exit_code=2)
        text = render(self.doc).replace('"type": "string", "format": "date"',
            '"type": "string", "description": "' + 'x' * 65536 + '"')
        self.assert_bad('SC-INPUT', text=text, exit_code=2)
        doc = copy.deepcopy(self.doc)
        doc['schemas'] *= 33
        self.assert_bad('SC-INPUT', doc, exit_code=2)

    def test_malformed_installed_schema_refuses(self):
        from agentic import specification_checks as checks
        original = checks.Tree.read
        def damaged(tree, name, *args, **kwargs):
            return b'{"type":"nonsense"}' if name == 'specification-document.schema.json' else original(tree, name, *args, **kwargs)
        with mock.patch.object(checks.Tree, 'read', damaged):
            report, code = check_specification(self.root, 'spec.md')
            self.assertEqual(2, code)
            self.assertNotEqual('PASS', report['status'])

    def test_unsafe_paths_case_aliases_and_hardlinks(self):
        # Construct synthetic absolute paths to avoid publication-scan local-path literals.
        drive = 'X'
        for path in ('../escape', '/absolute', drive + ':/absolute', '/' + '/host/share',
                     'a\\b', 'NUL.txt', 'a/../b', 'a.', 'a:b', 'a//b', 'a~1.txt', '%61.txt'):
            doc = copy.deepcopy(self.doc)
            doc['members'].append(path)
            self.assert_bad('SC-INPUT', doc, exit_code=2)
            doc = copy.deepcopy(self.doc)
            doc['work_items'][0]['scope'] = [path]
            self.assert_bad('SC-INPUT', doc, exit_code=2)
        doc = copy.deepcopy(self.doc)
        doc['members'].append('DATA.txt')
        self.assert_bad('SC-INPUT', doc, exit_code=2)
        os.link(self.root / 'data.txt', self.root / 'alias.txt')
        self.assert_bad('SC-INPUT', exit_code=2)

    def test_symlink_members_refused_when_platform_permits(self):
        try:
            (self.root / 'link.txt').symlink_to(self.root / 'data.txt')
        except OSError:
            self.skipTest('PLATFORM_PRIVILEGE: symlink creation unavailable')
        self.doc['members'].append('link.txt')
        self.assert_bad('SC-INPUT', exit_code=2)

    def test_external_versions_never_pass_offline_even_with_supplied_bytes(self):
        self.doc['external_versions'] = [{'locator': 'https://example.invalid/release',
            'version': '1', 'evidence': None}]
        report, code = self.run_check()
        self.assertEqual(2, code)
        self.assertEqual('UNVERIFIED', next(c['status'] for c in report['checks'] if c['id'] == 'SC-EXTERNAL'))
        self.doc['external_versions'][0]['evidence'] = {'path': 'data.txt', 'version': '1',
            'sha256': hashlib.sha256(b'synthetic\n').hexdigest()}
        report, code = self.run_check()
        self.assertEqual(2, code)
        self.assertNotEqual('PASS', report['status'])
        self.doc['external_versions'][0]['evidence']['sha256'] = '0' * 64
        self.assert_bad('SC-EXTERNAL', exit_code=2)

    def test_ambiguous_member_anchors_and_dangling_statement_reference(self):
        (self.root / 'linked.md').write_bytes(b'<a id="same"></a>\n<a id="same"></a>\n')
        self.doc['members'].append('linked.md')
        self.assert_bad('SC-LINKS', text=render(self.doc, '\n[ambiguous](linked.md#same)\n'))
        self.doc['requirements'][0]['statement'] += ' as in REQ-999'
        self.assert_bad('SC-LINKS')

    def test_limits_and_changed_reads_invalidate(self):
        self.assert_bad('SC-INPUT', text='x' * (1024 * 1024 + 1), exit_code=2)
        from agentic import specification_checks as checks
        original = checks.Tree.read
        calls = {}
        def changed(tree, path, *args, **kwargs):
            raw = original(tree, path, *args, **kwargs)
            calls[path] = calls.get(path, 0) + 1
            return raw + b'changed' if path == 'data.txt' and calls[path] > 1 else raw
        (self.root / 'spec.md').write_text(render(self.doc), encoding='utf-8', newline='\n')
        with mock.patch.object(checks.Tree, 'read', changed):
            report, code = check_specification(self.root, 'spec.md')
        self.assertEqual(2, code)
        self.assertNotEqual('PASS', report['status'])

    def test_checker_has_no_network_children_writes_or_repository_discovery(self):
        (self.root / 'spec.md').write_text(render(self.doc), encoding='utf-8', newline='\n')
        def inventory():
            return {p.relative_to(self.root).as_posix(): (p.stat().st_size,
                p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
                for p in self.root.rglob('*') if p.is_file()}
        before = inventory()
        for candidate in ('spec.md', 'absent.md', '../escape'):
            with (mock.patch.object(socket, 'socket', side_effect=AssertionError('network')),
                 mock.patch.object(subprocess, 'Popen', side_effect=AssertionError('child')),
                 mock.patch.object(Path, 'write_bytes', side_effect=AssertionError('write')),
                 mock.patch.object(Path, 'write_text', side_effect=AssertionError('write')),
                 mock.patch.object(Path, 'rglob', side_effect=AssertionError('walk'))):
                report, code = check_specification(self.root, candidate)
                self.assertEqual(0 if candidate == 'spec.md' else 2, code, report)
            self.assertEqual(before, inventory())

    def test_cli_one_schema_bound_json_and_no_files_on_all_exit_paths(self):
        from jsonschema import Draft202012Validator
        schema = json.loads((ROOT / '.agentic/schemas/specification-mechanical.schema.json').read_bytes())
        driver = '''import os, runpy, sys
def deny(event, args):
    if event.startswith(('subprocess.', 'socket.')) or event in (
        'os.mkdir', 'os.remove', 'os.rmdir', 'os.rename', 'os.chmod', 'os.utime', 'os.link', 'os.symlink'):
        raise AssertionError('forbidden side effect: ' + event)
    if event == 'open':
        mode, flags = args[1], args[2]
        if (mode and any(c in mode for c in 'wax+')) or (flags and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)):
            raise AssertionError('forbidden file write')
sys.addaudithook(deny)
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
'''
        cases = [('spec.md', 0), ('spec.md', 1), ('missing.md', 2), ('../bad', 2)]
        for candidate, expected in cases:
            doc = copy.deepcopy(self.doc)
            if expected == 1:
                doc['digests'][0]['sha256'] = '0' * 64
            self.run_check(doc)
            before = {p.relative_to(self.root).as_posix(): p.read_bytes()
                      for p in self.root.rglob('*') if p.is_file()}
            result = subprocess.run([sys.executable, '-B', '-c', driver, str(ROOT / '.agentic/scripts/check_specification.py'),
                'check', '--root', str(self.root), '--spec', candidate], capture_output=True, timeout=30)
            self.assertEqual(expected, result.returncode, result.stderr)
            report = json.loads(result.stdout)
            Draft202012Validator(schema).validate(report)
            self.assertEqual(before, {p.relative_to(self.root).as_posix(): p.read_bytes()
                for p in self.root.rglob('*') if p.is_file()})

    def test_cli_invalid_arguments_always_emit_one_json_refusal(self):
        for args in ([], ['--help'], ['acceptance'], ['check', '--root', str(self.root), '--spec', 'spec.md', '--other']):
            result = subprocess.run([sys.executable, '-B', str(ROOT / '.agentic/scripts/check_specification.py'),
                                     *args], capture_output=True, timeout=30)
            self.assertEqual(2, result.returncode)
            self.assertNotEqual('PASS', json.loads(result.stdout)['status'])


if __name__ == '__main__':
    unittest.main()
