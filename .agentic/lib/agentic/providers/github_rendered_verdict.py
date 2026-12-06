"""Read GitHub's authoritative rendered PR body through the enrolled host.

GET /repos/{owner}/{repo}/pulls/{number}, Accept:
application/vnd.github.full+json, supplies body_html and the observed head SHA.
The host's existing bounded runner limits the complete response before parsing;
HTML is additionally limited to 1 MiB of UTF-8. There is no offline fallback.
"""
from __future__ import annotations

from html.parser import HTMLParser

from .. import ValidationError
from ..canonical import loads
from ..child_process import HOST_PROVIDER_RUNNER_POLICY
from .github import GITHUB_REST_API_VERSION, repository_name

ACCEPT = 'application/vnd.github.full+json'
MAX_RESPONSE_BYTES = HOST_PROVIDER_RUNNER_POLICY.stdout_limit
MAX_BODY_BYTES = 1024 * 1024


class RenderedVerdictRefusal(ValidationError):
    """A coded refusal without raw provider errors or response data."""
    def __init__(self, code, detail):
        self.code = code
        self.detail = detail
        super().__init__(f'{code}: {detail}')


def _refuse(suffix, detail):
    raise RenderedVerdictRefusal('POSTING_RENDERED_' + suffix, detail)


def read_rendered_pull_request(review_host, candidate):
    """Production transport, invoked only by HostDriver's dedicated method."""
    config = review_host.c
    if (config.get('repository') != candidate.get('repository')
            or config.get('repository_id') != candidate.get('repository_id')
            or config.get('pr') != candidate.get('pr_number')
            or candidate.get('host') != 'https://github.com'):
        _refuse('IDENTITY_MISMATCH', 'enrollment differs from the candidate')
    repository = repository_name(config['repository'])
    number = candidate.get('pr_number')
    if type(number) is not int or number <= 0:
        _refuse('IDENTITY_MISMATCH', 'candidate PR number is invalid')
    try:
        raw = review_host.run('gh', [
            'api', '--hostname', 'github.com', '--method', 'GET',
            f'repos/{repository}/pulls/{number}',
            '-H', 'Accept: ' + ACCEPT,
            '-H', 'X-GitHub-Api-Version: ' + GITHUB_REST_API_VERSION,
        ], binary=True)
        if not isinstance(raw, (bytes, str)):
            _refuse('PROVIDER_UNAVAILABLE', 'provider response is not JSON bytes')
        if len(raw) > MAX_RESPONSE_BYTES:
            _refuse('BODY_OVERSIZED', 'provider response exceeds the read bound')
        encoded = raw.encode('utf-8') if isinstance(raw, str) else raw
        if len(encoded) > MAX_RESPONSE_BYTES:
            _refuse('BODY_OVERSIZED', 'provider response exceeds the read bound')
        return loads(encoded.decode('utf-8'))
    except RenderedVerdictRefusal:
        raise
    except (OSError, ValueError, ValidationError) as exc:
        # The enrolled runner refuses before retaining output beyond its cap.
        if str(exc).startswith(('SUBPROCESS_STDOUT_LIMIT:', 'SUBPROCESS_AGGREGATE_LIMIT:',
                                'HOST_STDOUT_LIMIT:')):
            _refuse('BODY_OVERSIZED', 'provider response exceeds the read bound')
        _refuse('PROVIDER_UNAVAILABLE', 'rendered PR read did not complete')


class _AnchorParser(HTMLParser):
    def __init__(self, target):
        super().__init__(convert_charrefs=True)
        self.target = target
        self.literal = []
        self.found = False

    def handle_starttag(self, tag, attrs):
        if tag in {'code', 'pre'}:
            self.literal.append(tag)
        if tag == 'a' and not self.literal:
            ids = [value for key, value in attrs if key == 'id']
            names = [value for key, value in attrs if key == 'name']
            if len(ids) <= 1 and len(names) <= 1:
                self.found |= self.target in ids or self.target in names

    def handle_startendtag(self, tag, attrs):
        # HTML does not self-close code/pre; keep their contents excluded.
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if self.literal and tag == self.literal[-1]:
            self.literal.pop()


def verify_rendered_verdict_anchor(review_host, candidate, fragment, source_body):
    """Require an exact prefixed a id/name outside code/pre in live body_html."""
    try:
        pull = review_host.rendered_pull_request(candidate)
    except RenderedVerdictRefusal:
        raise
    except (AttributeError, TypeError, OSError, ValueError, ValidationError):
        _refuse('PROVIDER_UNAVAILABLE', 'rendered PR provider is unavailable')
    if not isinstance(pull, dict):
        _refuse('PROVIDER_UNAVAILABLE', 'rendered PR response is malformed')
    prefix = f"{candidate['host']}/{candidate['repository']}/pull/{candidate['pr_number']}"
    base = pull.get('base')
    repo = base.get('repo') if isinstance(base, dict) else None
    if (type(pull.get('number')) is not int or pull['number'] != candidate['pr_number']
            or pull.get('html_url') != prefix or not isinstance(repo, dict)
            or repo.get('id') != candidate['repository_id']
            or repo.get('full_name') != candidate['repository']):
        _refuse('IDENTITY_MISMATCH', 'rendered response is for another repository or PR')
    head = pull.get('head')
    if (not isinstance(candidate.get('head_sha'), str) or not candidate['head_sha']
            or not isinstance(head, dict) or head.get('sha') != candidate['head_sha']):
        _refuse('HEAD_MISMATCH', 'rendered PR head differs from the candidate head')
    if pull.get('body') != source_body:
        _refuse('IDENTITY_MISMATCH', 'source body changed between provider reads')
    body = pull.get('body_html')
    if not isinstance(body, str):
        _refuse('BODY_MISSING', 'provider omitted textual body_html')
    if len(body) > MAX_BODY_BYTES:
        _refuse('BODY_OVERSIZED', 'body_html exceeds 1 MiB of UTF-8')
    try:
        encoded = body.encode('utf-8')
    except UnicodeError:
        _refuse('BODY_MISSING', 'body_html is not valid UTF-8 text')
    if len(encoded) > MAX_BODY_BYTES:
        _refuse('BODY_OVERSIZED', 'body_html exceeds 1 MiB of UTF-8')
    parser = _AnchorParser('user-content-' + fragment)
    try:
        parser.feed(body)
        parser.close()
    except (ValueError, AssertionError):
        _refuse('ANCHOR_MISSING', 'body_html cannot establish the verdict target')
    if not parser.found:
        _refuse('ANCHOR_MISSING', 'provider stripped or omitted the exact a id/name')
    return {'body_html': body, 'head_sha': head['sha'],
            'repository_id': repo['id'], 'repository': repo['full_name'],
            'pr_number': pull['number']}
