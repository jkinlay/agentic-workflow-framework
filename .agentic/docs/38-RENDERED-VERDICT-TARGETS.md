# Provider-rendered verdict targets

The production posting collector retains its Markdown-source checks and also
reads `GET /repos/{owner}/{repo}/pulls/{number}` through the enrolled review host,
with `Accept: application/vnd.github.full+json`. The authoritative rendered field
is `body_html`. Repository name/ID, PR number/URL, source body and candidate head
SHA must match; another head refuses even when its rendered anchor matches.

GitHub prefixes user identifiers with `user-content-`. An `html.parser` parser
requires an `a` element with exactly matching `id` or `name`
`user-content-review-verdict-<round>-<record_id>`, outside `code` and `pre`.
Escaped HTML, comments, non-anchor elements and stripped markup supply no target.
The bounded host runner caps response reads at 8 MiB; rendered HTML has an
additional 1 MiB UTF-8 cap. No timeout or existing cap increases.

Refusals are `POSTING_RENDERED_PROVIDER_UNAVAILABLE`,
`POSTING_RENDERED_BODY_MISSING`, `POSTING_RENDERED_ANCHOR_MISSING`,
`POSTING_RENDERED_HEAD_MISMATCH`, `POSTING_RENDERED_BODY_OVERSIZED`, and
`POSTING_RENDERED_IDENTITY_MISMATCH`. They prevent collector registration.
Rendered HTML and candidate binding enter the retained provider-response digest.
Tests inject a fake review host only in test code. Production constructs the
enrolled host and offers no environment switch or synthetic-render fallback.
Human review, publication and merge authority remain unchanged.
