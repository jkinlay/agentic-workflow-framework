"""AWF-228: reject glued prose without changing distribution word counts."""
from pathlib import Path
import sys
import tempfile
import unittest
import unicodedata

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
import release_hygiene as hygiene
from generate_prompts import render_prompts
from agentic import ValidationError


class GluedProseTests(unittest.TestCase):
    def release_root(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        templates = root / 'scripts/prompt_templates'
        templates.mkdir(parents=True)
        for source in (ROOT / 'scripts/prompt_templates').glob('*.md'):
            (templates / source.name).write_text('# Role {{VERSION}}\n', encoding='utf-8')
        (root / '.agentic/prompts').mkdir(parents=True)
        (root / '.agentic/docs').mkdir()
        for name, content in render_prompts(root).items():
            (root / '.agentic/prompts' / name).write_text(content, encoding='utf-8')
        for name in ('AGENTS.md', 'README.md'):
            (root / name).write_text('# Guide\n', encoding='utf-8')
        return root

    def test_word_count_matches_main_and_distribution_exactly(self):
        from build_skill_distribution import count_words
        for body in ('owner-reviewer-critic', 'owner,reviewer,critic',
                     'owner-reviewer,critic', 'caf\u00e9,reviewer-critic',
                     'well-known read-only two-step file-backed',
                     '---\nname: awf\n---\n# AWF\nword\tword', '`two words`', ''):
            with self.subTest(body=body):
                self.assertEqual(len(body.split()), hygiene.count_words(body))
                self.assertEqual(count_words(body), hygiene.count_words(body))

    def test_hyphen_glue_is_refused_without_recounting(self):
        root = self.release_root()
        body = '-'.join(['word'] * 801)
        self.assertEqual(1, hygiene.count_words(body))
        (root / 'README.md').write_text('# Guide\n' + body, encoding='utf-8')
        with self.assertRaisesRegex(ValidationError, r'README.md:2: GLUED_HYPHEN_PROSE'):
            hygiene.check_release(root)

    def test_comma_glue_is_refused_without_recounting(self):
        root = self.release_root()
        body = ','.join(['word'] * 801)
        self.assertEqual(1, hygiene.count_words(body))
        (root / 'README.md').write_text('# Guide\n' + body, encoding='utf-8')
        with self.assertRaisesRegex(ValidationError, r'README.md:2: GLUED_COMMA_PROSE'):
            hygiene.check_release(root)

    def test_comma_glue_covers_pairs_unicode_and_mixed_separators(self):
        root = self.release_root()
        for body in ('owner,reviewer', 'owner,reviewer,critic', 'owner-reviewer,critic',
                     'caf\u00e9,reviewer-critic', 'OWNER,reviewer',
                     '`safe` owner,reviewer', 'guide.md owner,reviewer',
                     'owner,reviewer https://example.invalid/safe'):
            with self.subTest(body=body):
                (root / 'README.md').write_text('# Guide\n\n' + body, encoding='utf-8')
                with self.assertRaisesRegex(ValidationError, r'README.md:3: GLUED_COMMA_PROSE'):
                    hygiene.check_release(root)

    def test_hyphen_rule_has_a_precise_five_word_boundary(self):
        root = self.release_root()
        for body in ('owner-reviewer-critic-gate-owner', 'word-word-word-word-word',
                     'the-owner-must-review-this', 'word-word-word-word-word-word'):
            with self.subTest(body=body):
                (root / 'README.md').write_text('# Guide\n' + body, encoding='utf-8')
                with self.assertRaisesRegex(ValidationError, r'README.md:2: GLUED_HYPHEN_PROSE'):
                    hygiene.check_release(root)

    def test_sentence_punctuation_does_not_exempt_hyphen_glue(self):
        root = self.release_root()
        chain = 'owner-reviewer-critic-gate-owner'
        for suffix in ('.', ',', ';', ':', '!', '?', ')', ']', '}', "'", '"',
                       '\u2019', '\u201d', '\u00bb', '\u203a', '.)', '."',
                       '.\u201d)', '...'):
            with self.subTest(suffix=suffix):
                (root / 'README.md').write_text(
                    '# Guide\n\n(' + chain + suffix + '\nNext sentence.\n', encoding='utf-8')
                with self.assertRaisesRegex(ValidationError, r'README.md:3: GLUED_HYPHEN_PROSE'):
                    hygiene.check_release(root)

    def test_unicode_hyphens_are_ascii_equivalent_inside_word_chains(self):
        root = self.release_root()
        words = ('owner', 'reviewer', 'critic', 'gate', 'owner')
        for separator in ('\u2010', '\u2011', '\u2012', '\u2013', '\u2212'):
            for chain in (separator.join(words),
                          'owner-reviewer' + separator + 'critic-gate-owner'):
                with self.subTest(separator=separator, chain=chain):
                    (root / 'README.md').write_text('# Guide\n' + chain + '.', encoding='utf-8')
                    with self.assertRaisesRegex(ValidationError, r'README.md:2: GLUED_HYPHEN_PROSE'):
                        hygiene.check_release(root)

    def test_full_width_comma_is_ascii_equivalent_between_letters(self):
        root = self.release_root()
        for body in ('owner\uff0creviewer', 'caf\u00e9\uff0creviewer',
                     'owner-reviewer\uff0ccritic', 'OWNER\uff0creviewer.'):
            with self.subTest(body=body):
                (root / 'README.md').write_text('# Guide\n' + body, encoding='utf-8')
                with self.assertRaisesRegex(ValidationError, r'README.md:2: GLUED_COMMA_PROSE'):
                    hygiene.check_release(root)

    def test_punctuation_and_unicode_keep_technical_and_prose_controls(self):
        root = self.release_root()
        for body in (
                'Allow 3\u20135 minutes; 10\u201320 cases, and pages 3\u20135.',
                'owner\u2013reviewer\u2013critic\u2013gate; human\u2011in\u2011the\u2011loop.',
                'files owner-reviewer-critic-gate-owner.md. owner,reviewer.csv).',
                'files owner\u2011reviewer\u2011critic\u2011gate\u2011owner.md.',
                'versions v1.9.6-rc1. 1.9.6\u2011rc1; 1\uff0c234\uff0c567.',
                'identifiers owner_review_id,critic_id. ownerReviewer,criticGate!',
                'https://example.invalid/owner-reviewer-critic-gate-owner.',
                'https://example.invalid/owner\u2011reviewer\u2011critic\u2011gate\u2011owner.',
                '`owner\uff0creviewer` and `owner\u2011reviewer\u2011critic\u2011gate\u2011owner.`'):
            with self.subTest(body=body):
                (root / 'README.md').write_text('# Guide\n' + body, encoding='utf-8')
                self.assertEqual('PASS', hygiene.check_release(root)['status'])

    def test_glued_stale_claims_are_detected(self):
        for body in ('Use-template-1.6.0', 'Use,template,1.6.0',
                     'AWF,release,1.6.0', 'managed-1.6.0-workflow'):
            with self.subTest(body=body):
                self.assertEqual(['1.6.0'], hygiene.stale_versions(body, '1.9.6'))

    def test_glued_stale_claim_is_rejected_by_release_check(self):
        root = self.release_root()
        (root / 'README.md').write_text('Use-template-1.6.0', encoding='utf-8')
        with self.assertRaisesRegex(ValidationError, 'README.md: stale operational'):
            hygiene.check_release(root)

    def test_approved_prose_and_technical_grammar_pass(self):
        root = self.release_root()
        bodies = (
            'well-known read-only two-step file-backed source-only owner-reviewer-critic',
            'human-in-the-loop state-of-the-art end-to-end',
            'owner-reviewer-critic-gate word-word-word-word',
            'base-plus-declared-changes three-hundred-thousand-token one-byte-per-character',
            'go-word-word-word-word-word word-word-word-word-word-go',
            '[steps](#owner-recovery-and-retiring-resolved-diagnostics)',
            'Versions v1.9.6 and 1.9.6-rc1; 1,234,567 and 3.14,2.72.',
            'files owner-reviewer-critic-gate-owner.md and owner,reviewer.csv; dir/owner,reviewer.txt',
            'identifiers owner_review_id,critic_id and ownerReviewer,criticGate; AWF1.2.',
            '--owner-reviewer-critic-gate-owner --include=owner,reviewer',
            'https://example.invalid/Use-template-1.6.0?q=owner,reviewer',
            '`Use-template-1.6.0` and ``owner,reviewer``; `two words`.',
            '```text\nowner,reviewer owner-reviewer-critic-gate-owner\n```',
            '~~~text\nowner,reviewer owner-reviewer-critic-gate-owner\n~~~',
            '~~~text\nowner,reviewer\n~~~~',
            '```text\nowner,reviewer\n````',
            '~~~text\nowner,reviewer',
            '```text\nowner,reviewer',
            'owner, reviewer, critic; word-word-word; AWF 1.9.6.',
        )
        for body in bodies:
            with self.subTest(body=body):
                (root / 'README.md').write_text('# Guide\n' + body, encoding='utf-8')
                self.assertEqual('PASS', hygiene.check_release(root)['status'])

    def test_technical_atoms_keep_their_word_count(self):
        for body in ('v1.9.6-rc1', 'release-notes.md', 'owner_review_id',
                     'https://example.invalid/owner-reviewer?q=one,two',
                     '`owner-reviewer,critic`', '``owner-reviewer,critic``'):
            with self.subTest(body=body):
                self.assertEqual(1, hygiene.count_words(body))
        self.assertEqual(2, hygiene.count_words('`two words`'))

    def test_technical_atoms_do_not_hide_neighboring_prose(self):
        self.assertEqual(2, hygiene.count_words('owner,reviewer release-notes.md'))
        self.assertEqual(['1.6.0'], hygiene.stale_versions(
            '`safe-code` Use-template-1.6.0 https://example.invalid/a-b', '1.9.6'))
        # Existing detection inside code/URLs is retained, never exempted.
        self.assertEqual(['1.6.0'], hygiene.stale_versions('`AWF 1.6.0`', '1.9.6'))

    def test_code_spans_preserve_line_numbers_and_neighbor_checks(self):
        root = self.release_root()
        for code in ('```text\nowner,reviewer\n```', '~~~\nowner,reviewer\n~~~',
                     '~~~\nowner,reviewer\n~~~~', '```\nowner,reviewer\n````',
                     '`owner,\nreviewer`'):
            with self.subTest(code=code):
                body = code + '\nowner,reviewer'
                (root / 'README.md').write_text(body, encoding='utf-8')
                line = len(body.splitlines())
                with self.assertRaisesRegex(ValidationError, f'README.md:{line}: GLUED_COMMA_PROSE'):
                    hygiene.check_release(root)

    def test_prose_rule_also_checks_history_and_text_but_not_source_fixtures(self):
        root = self.release_root()
        for relative in ('CHANGELOG.md', 'MIGRATION-old.md', 'operator.txt'):
            with self.subTest(relative=relative):
                path = root / relative
                path.write_text('owner,reviewer', encoding='utf-8')
                with self.assertRaisesRegex(ValidationError, relative + ':1: GLUED_COMMA_PROSE'):
                    hygiene.check_release(root)
                path.write_text('owner, reviewer', encoding='utf-8')
        for relative in ('tests/fixture.md', 'example.py', 'example.json'):
            path = root / relative
            path.parent.mkdir(exist_ok=True)
            path.write_text('owner,reviewer', encoding='utf-8')
        self.assertEqual('PASS', hygiene.check_release(root)['status'])

    def test_historical_exemptions_remain_exact(self):
        paths = (hygiene.HISTORICAL_PILOT_DOCUMENTS | hygiene.HISTORICAL_RELEASE_ARTIFACTS
                 | {name for name in hygiene.HISTORY if Path(name).suffix == '.md'}
                 | {'MIGRATION-old.md', 'RED-TEAM-DISPOSITION-old.md',
                    '.agentic/validation/history/old.json', 'docs/showcase/old.md'})
        for relative in sorted(paths):
            with self.subTest(relative=relative):
                root = self.release_root()
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('Use-template-1.6.0\n', encoding='utf-8')
                self.assertEqual('PASS', hygiene.check_release(root)['status'])
                neighbor = root / 'docs/current-guide.md'
                neighbor.parent.mkdir(exist_ok=True)
                neighbor.write_text('Use-template-1.6.0\n', encoding='utf-8')
                with self.assertRaisesRegex(ValidationError, 'current-guide.md: stale operational'):
                    hygiene.check_release(root)



    def test_all_dash_punctuation_and_comma_forms_are_classified(self):
        # Generate the dash class from Unicode, including compatibility forms.
        dashes = [chr(value) for value in range(sys.maxunicode + 1)
                  if unicodedata.category(chr(value)) == 'Pd']
        self.assertTrue({'\uff0d', '\ufe63'} <= set(dashes))
        chain = ('owner', 'reviewer', 'critic', 'gate', 'owner')
        for separator in [*dashes, '\u2212']:
            for body in (separator.join(chain),
                         'owner-reviewer' + separator + 'critic-gate-owner'):
                with self.subTest(separator=ascii(separator), body=ascii(body)):
                    self.assertEqual([(1, 'GLUED_HYPHEN_PROSE')],
                                     hygiene.glued_prose(body + '.'))
            for body in (f'3{separator}5 2024{separator}2026',
                         f'owner {separator} reviewer {separator} critic {separator} gate {separator} owner',
                         separator.join(chain[:4]),
                         separator.join(chain) + '.md',
                         '`' + separator.join(chain) + '.`'):
                with self.subTest(control=ascii(body)):
                    self.assertEqual([], hygiene.glued_prose(body))
        for separator in (',', '\uff0c', '\ufe50', '\u3001', '\u060c'):
            for body in (f'owner{separator}reviewer', f'caf\u00e9{separator}reviewer'):
                with self.subTest(comma=ascii(body)):
                    self.assertEqual([(1, 'GLUED_COMMA_PROSE')], hygiene.glued_prose(body))
            for body in (f'owner{separator} reviewer', f'1{separator}234',
                         f'owner{separator}reviewer.csv', f'`owner{separator}reviewer`'):
                with self.subTest(control=ascii(body)):
                    self.assertEqual([], hygiene.glued_prose(body))

    def test_unicode_token_edges_and_nested_markdown_cannot_hide_glue(self):
        edges = [chr(value) for value in range(sys.maxunicode + 1)
                 if unicodedata.category(chr(value)).startswith("P")]
        self.assertTrue({'\uff09', '\u3009'} <= set(edges))
        chain = 'owner-reviewer-critic-gate-owner'
        for edge in [*edges, '*', '_', '~', '**', '__', '~~', '**_~']:
            for core, code in ((chain, 'GLUED_HYPHEN_PROSE'),
                               ('owner,reviewer', 'GLUED_COMMA_PROSE')):
                for body in (core + '.' + edge, edge + core + '.' + edge,
                             '.' + edge + core + edge + '.'):
                    with self.subTest(edge=ascii(edge), body=ascii(body)):
                        self.assertEqual([(3, code)], hygiene.glued_prose('Guide\n\n' + body))
            for core in (chain + '.md', 'owner,reviewer.csv', 'v1.9.6-rc1',
                         'https://example.invalid/' + chain,
                         'owner_review_id,critic_id', 'ownerReviewer,criticGate',
                         '`' + chain + '.`', '``owner,reviewer``',
                         '--' + chain):
                body = edge + core + '.' + edge
                with self.subTest(technical=ascii(body)):
                    self.assertEqual([], hygiene.glued_prose(body))

    def test_reported_round_two_bypasses_fail_release_check(self):
        root = self.release_root()
        chain = 'owner-reviewer-critic-gate-owner'
        for body in (chain + '.\uff09', chain + '.\u3009', '**' + chain + '.**',
                     '\uff0d'.join(chain.split('-')), '\ufe63'.join(chain.split('-'))):
            with self.subTest(body=ascii(body)):
                (root / 'README.md').write_text('# Guide\n' + body, encoding='utf-8')
                with self.assertRaisesRegex(ValidationError, r'README.md:2: GLUED_HYPHEN_PROSE'):
                    hygiene.check_release(root)



    def test_round_three_mixed_dash_edges_fail_release_check(self):
        root = self.release_root()
        chain = 'owner-reviewer-critic-gate-owner'
        for dash in ('\u2014', '\u2013', '\uff0d', '\u2212'):
            for body in (chain + '.' + dash, dash + '.' + chain,
                         dash + '.' + chain + '.' + dash):
                with self.subTest(body=ascii(body)):
                    (root / 'README.md').write_text('# Guide\n' + body, encoding='utf-8')
                    with self.assertRaisesRegex(ValidationError, r'README.md:2: GLUED_HYPHEN_PROSE'):
                        hygiene.check_release(root)

    def test_every_single_and_double_unicode_edge_combination(self):
        from itertools import chain, product
        edges = [chr(value) for value in range(sys.maxunicode + 1)
                 if unicodedata.category(chr(value)).startswith("P")]
        edges.extend(['\u2212', '*', '_', '~'])
        self.assertTrue({'\u2014', '\u2013', '\uff0d', '\u2212'} <= set(edges))
        self.assertEqual({'Pc', 'Pd', 'Ps', 'Pe', 'Pi', 'Pf', 'Po'},
                         {unicodedata.category(edge) for edge in edges if edge != '\u2212' and edge != '~'})
        core = 'owner-reviewer-critic-gate-owner'
        expected = [(1, 'GLUED_HYPHEN_PROSE')]
        controls = ('3\u20135 2024\uff0d2026 owner \u2212 reviewer',
                    core + '.md', 'owner,reviewer.csv', 'v1.9.6-rc1',
                    'https://example.invalid/' + core,
                    'owner_review_id,critic_id', 'ownerReviewer,criticGate',
                    '`' + core + '.`', '--' + core)
        for characters in chain(product(edges, repeat=1), product(edges, repeat=2)):
            edge = ''.join(characters)
            self.assertEqual(expected, hygiene.glued_prose(core + edge), ascii(edge))
            # Check both ends independently of explicit command-line exemptions.
            token = edge + core + edge
            self.assertEqual(core, hygiene.prose_token_core(
                hygiene.re.match(r'\S+', token)).strip(), ascii(edge))
            # Every edge pair also surrounds a positive technical/prose control.
            control = controls[sum(map(ord, edge)) % len(controls)]
            self.assertEqual([], hygiene.glued_prose(edge + control + edge),
                             ascii(edge + control + edge))

    def test_round_four_connector_edges_fail_release_check(self):
        root = self.release_root()
        core = 'owner-reviewer-critic-gate-owner'
        connectors = [chr(value) for value in range(sys.maxunicode + 1)
                      if unicodedata.category(chr(value)) == 'Pc']
        self.assertTrue({'\u203f', '\uff3f'} <= set(connectors))
        for connector in connectors:
            for body in (core + '.' + connector, core + connector + '.',
                         connector + '.' + core + '.' + connector):
                with self.subTest(body=ascii(body)):
                    (root / 'README.md').write_text('# Guide\n' + body, encoding='utf-8')
                    with self.assertRaisesRegex(ValidationError, r'README.md:2: GLUED_HYPHEN_PROSE'):
                        hygiene.check_release(root)
            # A connector between word characters remains internal.
            internal = 'owner' + connector + 'reviewer'
            self.assertEqual(internal, hygiene.prose_token_core(
                hygiene.re.match(r'\S+', internal)))
        for identifier in ('owner_review_id,critic_id',
                           'owner_reviewer_critic_gate_owner',
                           'owner-reviewer_critic-gate-owner'):
            self.assertEqual([], hygiene.glued_prose(identifier))


if __name__ == '__main__':
    unittest.main()
