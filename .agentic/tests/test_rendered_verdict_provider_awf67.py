"""Bounded production transport contract, with every response injected."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '.agentic/lib'))
from agentic import ValidationError
from agentic.providers.github_review_host import HostDriver
from agentic.providers import github_rendered_verdict as rendered


class RenderedProviderTests(unittest.TestCase):
    def setUp(self):
        self.host = object.__new__(HostDriver)
        self.host.c = dict(repository='example/project', repository_id=123, pr=7)
        self.candidate = dict(host='https://github.com', repository='example/project',
                              repository_id=123, pr_number=7, head_sha='a' * 40)
        self.response = dict(number=7, html_url='https://github.com/example/project/pull/7',
                             base={'repo': {'id': 123, 'full_name': 'example/project'}},
                             head={'sha': 'a' * 40}, body='source',
                             body_html='<a id="user-content-review-verdict-1-record"></a>')
        self.host.run = Mock(return_value=json.dumps(self.response).encode())

    def test_authoritative_endpoint_media_type_and_binary_bound(self):
        self.assertEqual(self.response, self.host.rendered_pull_request(self.candidate))
        self.host.run.assert_called_once_with('gh', [
            'api', '--hostname', 'github.com', '--method', 'GET',
            'repos/example/project/pulls/7', '-H',
            'Accept: application/vnd.github.full+json', '-H',
            'X-GitHub-Api-Version: 2022-11-28'], binary=True)
        self.assertEqual(8 * 1024 * 1024, rendered.MAX_RESPONSE_BYTES)

    def test_wrong_enrollment_never_fetches(self):
        for field, value in (('repository', 'other/project'), ('repository_id', 999), ('pr', 8)):
            with self.subTest(field=field):
                old = self.host.c[field]
                self.host.c[field] = value
                with self.assertRaisesRegex(rendered.RenderedVerdictRefusal,
                                            '^POSTING_RENDERED_IDENTITY_MISMATCH:'):
                    self.host.rendered_pull_request(self.candidate)
                self.host.c[field] = old
        self.host.run.assert_not_called()

    def test_raw_response_limit_precedes_json_decode(self):
        self.host.run.return_value = b'x' * (rendered.MAX_RESPONSE_BYTES + 1)
        with self.assertRaisesRegex(rendered.RenderedVerdictRefusal,
                                    '^POSTING_RENDERED_BODY_OVERSIZED:'):
            self.host.rendered_pull_request(self.candidate)

    def test_transport_limit_has_distinct_refusal(self):
        self.host.run.side_effect = ValidationError('SUBPROCESS_STDOUT_LIMIT: bounded')
        with self.assertRaisesRegex(rendered.RenderedVerdictRefusal,
                                    '^POSTING_RENDERED_BODY_OVERSIZED:'):
            self.host.rendered_pull_request(self.candidate)

    def test_unavailable_and_malformed_json(self):
        for value in (b'not JSON', b'\xff', b'{"body_html":1,"body_html":2}'):
            with self.subTest(value=value):
                self.host.run.return_value = value
                with self.assertRaisesRegex(rendered.RenderedVerdictRefusal,
                                            '^POSTING_RENDERED_PROVIDER_UNAVAILABLE:'):
                    self.host.rendered_pull_request(self.candidate)
        self.host.run.side_effect = OSError('offline')
        with self.assertRaisesRegex(rendered.RenderedVerdictRefusal,
                                    '^POSTING_RENDERED_PROVIDER_UNAVAILABLE:'):
            self.host.rendered_pull_request(self.candidate)

    def test_source_read_race_refuses(self):
        self.host.rendered_pull_request = Mock(return_value=self.response)
        with self.assertRaisesRegex(rendered.RenderedVerdictRefusal,
                                    '^POSTING_RENDERED_IDENTITY_MISMATCH:'):
            rendered.verify_rendered_verdict_anchor(
                self.host, self.candidate, 'review-verdict-1-record', 'other source')

    def test_html_parser_exact_attributes_and_literal_nesting(self):
        target = 'user-content-review-verdict-1-record'
        for markup in ('<a id="' + target + '" id="other"></a>',
                       '<a name="other" name="' + target + '"></a>',
                       '<code/><a id="' + target + '"></a>',
                       '<code><pre></code></pre><a id="' + target + '"></a>'):
            with self.subTest(markup=markup):
                parser = rendered._AnchorParser(target)
                parser.feed(markup)
                parser.close()
                self.assertFalse(parser.found)
        parser = rendered._AnchorParser(target)
        parser.feed('<pre><code>literal</code></pre><a name="' + target + '"></a>')
        parser.close()
        self.assertTrue(parser.found)


if __name__ == '__main__':
    unittest.main()
