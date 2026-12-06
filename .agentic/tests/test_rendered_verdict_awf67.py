"""Injected provider-rendered verdict target regressions for AWF-67."""
from __future__ import annotations

import base64
import copy
import html
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '.agentic/lib'))
from agentic.posting_collector import collect_posting_observation, PostingCollectorMismatch
from agentic.canonical import sha256


class FakeReviewHost:
    """Only tests instantiate this no-network host; production has no switch."""
    def __init__(self, candidate, pull, comment):
        self.candidate = candidate
        self.pull = pull
        self.comment = comment
        self.rendered = copy.deepcopy(pull)
        self.calls = []
        self.error = None

    def api(self, suffix):
        return copy.deepcopy(self.comment if suffix.startswith('issues/') else self.pull)

    def rendered_pull_request(self, candidate):
        self.calls.append(copy.deepcopy(candidate))
        if self.error:
            raise self.error
        return copy.deepcopy(self.rendered)


class RenderedPostingTests(unittest.TestCase):
    def setUp(self):
        self.candidate = dict(host='https://github.com', repository='example/project',
                              repository_id=123, pr_number=7, head_sha='a' * 40)
        self.fragment = 'review-verdict-1-10000000-0000-4000-8000-000000000001'
        prefix = 'https://github.com/example/project/pull/7'
        self.verdict = dict(round=1, record_id='10000000-0000-4000-8000-000000000001',
                            critic_artifact_binding={'round': 1},
                            pr_comment_url=prefix + '#issuecomment-9',
                            pr_body_link=prefix + '#' + self.fragment)
        self.receipt = dict(critic_artifact_binding={'round': 1},
                            review_verdict_json='{"verdict":"PASS"}',
                            review_verdict_sha256=sha256(b'{"verdict":"PASS"}'))
        marker = ('review-verdict:1:' + self.verdict['record_id'] + ':'
                  + self.receipt['review_verdict_sha256'])
        pull = dict(number=7, html_url=prefix,
                    base={'repo': {'id': 123, 'full_name': 'example/project'}},
                    head={'sha': self.candidate['head_sha']},
                    body=marker + '\n<a id="' + self.fragment + '"></a>\n',
                    body_html='<a id="user-content-' + self.fragment + '"></a>')
        comment = dict(id=9, html_url=self.verdict['pr_comment_url'],
                       body=self.receipt['review_verdict_json'])
        self.host = FakeReviewHost(self.candidate, pull, comment)

    def collect(self):
        return collect_posting_observation(
            self.host, candidate=self.candidate, verdict=self.verdict,
            review_round_receipt=self.receipt, collector_run_id='test-run',
            observed_at='2026-12-06T00:00:00Z', release_sha256='d' * 64)

    def refused(self, code):
        with self.assertRaisesRegex(PostingCollectorMismatch, '^' + code + ':'):
            self.collect()

    def test_happy_path_reads_exact_candidate(self):
        result = self.collect()
        self.assertEqual([self.candidate], self.host.calls)
        raw = base64.b64decode(result['observation']['provider_response_bytes']['data'])
        provider = json.loads(raw)
        self.assertEqual(self.host.rendered['body_html'], provider['rendered_pull']['body_html'])
        self.assertEqual(self.candidate['head_sha'], provider['rendered_pull']['head_sha'])

    def test_name_anchor(self):
        self.host.rendered['body_html'] = '<a name="user-content-' + self.fragment + '"></a>'
        self.assertTrue(self.collect()['registration']['receipts'])

    def test_provider_unavailable(self):
        self.host.error = OSError('provider offline')
        self.refused('POSTING_RENDERED_PROVIDER_UNAVAILABLE')

    def test_missing_provider_method_is_unavailable(self):
        self.host.rendered_pull_request = None
        self.refused('POSTING_RENDERED_PROVIDER_UNAVAILABLE')

    def test_missing_body_html(self):
        for value in (None, 7):
            with self.subTest(value=value):
                self.host.rendered['body_html'] = value
                self.refused('POSTING_RENDERED_BODY_MISSING')
        del self.host.rendered['body_html']
        self.refused('POSTING_RENDERED_BODY_MISSING')

    def test_anchor_missing_or_stripped(self):
        for value in ('', '<p>stripped</p>'):
            with self.subTest(value=value):
                self.host.rendered['body_html'] = value
                self.refused('POSTING_RENDERED_ANCHOR_MISSING')

    def test_head_mismatch(self):
        self.host.rendered['head']['sha'] = 'b' * 40
        self.refused('POSTING_RENDERED_HEAD_MISMATCH')

    def test_missing_head(self):
        del self.host.rendered['head']
        self.refused('POSTING_RENDERED_HEAD_MISMATCH')

    def test_oversized_body_utf8(self):
        self.host.rendered['body_html'] = '\u00e9' * (1024 * 1024)
        self.refused('POSTING_RENDERED_BODY_OVERSIZED')

    def test_exact_pull_identity(self):
        for field, value in (('number', 8), ('html_url', 'https://github.com/other/repo/pull/7'),
                             ('base', {'repo': {'id': 999, 'full_name': 'other/repo'}})):
            with self.subTest(field=field):
                old = self.host.rendered[field]
                self.host.rendered[field] = value
                self.refused('POSTING_RENDERED_IDENTITY_MISMATCH')
                self.host.rendered[field] = old

    def test_rendered_bypass_probes(self):
        anchor = '<a id="user-content-' + self.fragment + '"></a>'
        probes = {
            'code span': '<p><code>' + anchor + '</code></p>',
            'fence': '<pre><code>' + anchor + '</code></pre>',
            'pre': '<pre>' + anchor + '</pre>',
            'comment': '<!--' + anchor + '-->',
            'escaped': html.escape(anchor),
            'entity': '&#60;a id="user-content-' + self.fragment + '"&#62;&#60;/a&#62;',
            'non-a name': '<div name="user-content-' + self.fragment + '"></div>',
            'stripped form': '<form id="user-content-' + self.fragment + '"></form>',
            'no prefix': '<a id="' + self.fragment + '"></a>',
            'rewritten': '<a id="user-content-' + self.fragment + '-other"></a>',
            'nested code': '<pre><code></code>' + anchor + '</pre>',
        }
        for label, markup in probes.items():
            with self.subTest(probe=label):
                self.host.rendered['body_html'] = markup
                self.refused('POSTING_RENDERED_ANCHOR_MISSING')

    def test_source_checks_still_apply(self):
        self.host.pull['body'] = '`' + self.host.pull['body'] + '`'
        self.refused('POSTING_ANCHOR_MISMATCH')
        self.assertEqual([], self.host.calls)


if __name__ == '__main__':
    unittest.main()
