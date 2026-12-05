#!/usr/bin/env python3
"""Opt-in AWF-284 full release-history regression; never a default unit scan.

Run --mode red then --mode green once each, outside CI unit/installed jobs and
unit shards. Each full scan takes 12-30 minutes: enforce an external 40-minute
limit per invocation. Red requires the original six Windows findings plus all
38 AWF-266 allowlist findings; green requires PASS and zero blocking findings.
Redirect stdout to separate external JSON files and archive their SHA-256
digests. Output reuses the publication-scan schema; red evidence stays BLOCKED.
Exit zero means the selected regression passed, never publication authority.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import re
import sys
import time
from unittest.mock import patch

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".agentic/lib"))
from agentic import publication  # noqa: E402

# Audited full-line identities, independent of the scanner's live registry.
# Each has one added-patch occurrence and one current-file occurrence in the
# release range: six Windows findings plus thirty-eight AWF-266 UNC findings.
AUDITED_IDENTITIES = (
    ('.agentic/tests/test_bootstrap_configuration.py', 'builtin.windows_absolute',
     'e059da2a49d3c2859d5cb07446e7b79089da9e6439c7ea657d0feb4e231192fc'),
    ('.agentic/tests/test_bootstrap_configuration.py', 'builtin.windows_absolute',
     'ddf78f0200e1992ac4aed760dae42c6117a8e0d31a21acd8b6c986e7553e719e'),
    ('scripts/tests/test_installed_self_test_shards.py', 'builtin.windows_absolute',
     'c82f1a1b6007051ea0852bc0abf4fa53883fbd6b7b6bd1e1aa403cd64d04cc7f'),
    ('scripts/tests/path_mutation_allowlist.json', 'builtin.unc_path',
     '5e57f3a5d73e7cb3bb6bb9be63bdd3eb96cca8ae53ab2e066e5025e10e189a6e'),
    ('scripts/tests/path_mutation_allowlist.json', 'builtin.unc_path',
     'e86018120f4ef62f0518ec117cc1e64051a6641dc14f4fcc18c1112f96993aa9'),
    ('scripts/tests/path_mutation_allowlist.json', 'builtin.unc_path',
     '04d0e31cc33f85925daaa33475254f83400e9c9784877adbf3d98c1461340823'),
    ('scripts/tests/path_mutation_allowlist.json', 'builtin.unc_path',
     'ef8a3c4eeedb07a3fe5729e26e239601bca427bd43ab6441d28ec719927087ee'),
    ('scripts/tests/path_mutation_allowlist.json', 'builtin.unc_path',
     'e06006434b1997c0c851df19712cb95c79e1157910ac78a27e767d13cf0be12a'),
    ('scripts/tests/path_mutation_allowlist.json', 'builtin.unc_path',
     '1e0306fa0d67dd7a9bd9cd4eaa94bdcbcaeb88a7b5c01af267c84dadb9f97177'),
    ('scripts/tests/path_mutation_allowlist.json', 'builtin.unc_path',
     'fbec46d8eef7f325ae3f127cec53d91a9c56506d9afc9f53b905d18f0b6591e4'),
    ('scripts/tests/path_mutation_allowlist.json', 'builtin.unc_path',
     '70873cc8e32ef2593b8015b7fff7fc28b29e537042bbac59f51791f961a9b9bd'),
    ('scripts/tests/path_mutation_allowlist.json', 'builtin.unc_path',
     '510ea9a59ede9e42111bec69346aca9a2cd1edea4c4a804c9921e0b44ea8783a'),
    ('scripts/tests/path_mutation_allowlist.json', 'builtin.unc_path',
     '5c077e2f4d92f86da36b16073c381862f2ee9ec867f10a816a56417f38131912'),
    ('scripts/tests/path_mutation_allowlist.json', 'builtin.unc_path',
     'b42e7ee590d6be8db043d389a96f1e40695ddef9ff5a925360c75e7f5a3305b8'),
    ('scripts/tests/path_mutation_allowlist.json', 'builtin.unc_path',
     'd3f4460f94902e9668f5ff98b6809b2fb104e5b73791a07c7d70334f631fba8f'),
    ('scripts/tests/path_mutation_allowlist.json', 'builtin.unc_path',
     'dba53e096f34796a8b0962b422f56423be0f97b8378d2626e3b0f0f73d239679'),
    ('scripts/tests/path_mutation_allowlist.json', 'builtin.unc_path',
     '3bc6ecfcc6c03a21bc21f8e3218f4ae23d1dcba872ca75970879ce63c832228c'),
    ('scripts/tests/path_mutation_allowlist.json', 'builtin.unc_path',
     'd73d3371915702cc9a39aa958298913d4c4703feafda889d6c37eea38f2b6b38'),
    ('scripts/tests/path_mutation_allowlist.json', 'builtin.unc_path',
     'e5197bf7b06f3bb460b5ea10cca76591f068f3f4ac87f8cfb4786a254d6cb394'),
    ('scripts/tests/path_mutation_allowlist.json', 'builtin.unc_path',
     'ea5c29fff19b3b7d9d8cc9d2294be41f89f0f53be4ee5d2ecb45dd2f5dc82648'),
    ('scripts/tests/path_mutation_allowlist.json', 'builtin.unc_path',
     '7c129d4878ad82e1fd584b056fa349e720f13ade67b3ce53eacb81a780e79892'),
    ('scripts/tests/path_mutation_allowlist.json', 'builtin.unc_path',
     '410126ed9da9c7049076e0a20d94fefb4757e9297a30faf947a7d1b6f30ad4e4'),
)


def git_text(root, *arguments):
    return publication._git(root, *arguments).stdout.decode("utf-8", "strict").rstrip("\r\n")


def release_range(root):
    tags = git_text(root, "tag", "--list").splitlines()
    tag = "v1.9.5"
    if tag not in tags:
        releases = [value for value in tags
                    if re.fullmatch(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", value)]
        if not releases:
            raise AssertionError("No local release tag; full history regression cannot run")
        tag = min(releases, key=lambda value: tuple(map(int, value[1:].split("."))))
        print("v1.9.5 missing locally; using earliest release tag " + tag, file=sys.stderr)
    base = git_text(root, "rev-parse", "--verify", "refs/tags/" + tag + "^{commit}")
    head = git_text(root, "rev-parse", "--verify", "HEAD^{commit}")
    commits = git_text(root, "rev-list", "--reverse", "--topo-order", base + ".." + head).splitlines()
    if not commits:
        raise AssertionError("Release range must contain commits")
    return base, head, commits


def run_scan(root, *, red=False):
    """Call the shipped scanner exactly once; red removes only audited IDs in memory."""
    root = Path(root)
    mapping = root / publication.DEFAULT_MAPPING
    if mapping.exists() or mapping.is_symlink():
        raise AssertionError("Release regression requires no operator mapping")
    base, head, commits = release_range(root)
    registry = publication._HISTORICAL_SELF_REFERENCES
    for key in {(path, detector) for path, detector, _digest in AUDITED_IDENTITIES}:
        expected = frozenset(digest for path, detector, digest in AUDITED_IDENTITIES
                             if (path, detector) == key)
        if registry.get(key) != expected:
            raise AssertionError("Audited registry group differs: " + repr(key))
    removed = dict(registry)
    for path, detector, digest in AUDITED_IDENTITIES:
        removed[path, detector] = removed[path, detector] - {digest}
    context = patch.object(publication, "_HISTORICAL_SELF_REFERENCES", removed) if red else nullcontext()
    with context:
        result = publication.scan_repository(root, base, head)
    return result, (base, head, commits)


def blocking_identities(root, result):
    """Derive full-line identities from the scan findings and their Git blobs."""
    # Patch additions and current-file findings use the named commit's own line
    # numbers. Unexpected sources/deletions fail, rather than guessing a parent.
    observed = Counter()
    blobs = {}
    for item in result["findings"]:
        if item["classification"] != "BLOCKING":
            continue
        if not (item["source"] == "current-file" and item["change"] is None
                or item["source"] == "patch" and item["change"] == "added"):
            raise AssertionError("Unexpected red finding source")
        key = item["commit"], item["path"]
        if key not in blobs:
            blobs[key] = git_text(root, "show", item["commit"] + ":" + item["path"]).splitlines()
        line = blobs[key][item["line"] - 1]
        digest = hashlib.sha256(line.encode("utf-8", "surrogatepass")).hexdigest()
        observed[item["path"], item["detector_id"], digest, item["source"]] += 1
    return observed


def validate_scan(root, result, expected_range, *, red=False):
    """Reject missing coverage, wrong counts and unexpected blocking identities."""
    base, head, commits = expected_range
    if (result["base_sha"], result["head_sha"], result["commits_scanned"]) != (base, head, commits):
        raise AssertionError("Scanner did not cover the complete release range")
    if result["mapping_loaded"] or result["mapping_sha256"] is not None:
        raise AssertionError("Operator mapping loaded")
    if result["unscanned_count"] != 0 or result["unscanned"]:
        raise AssertionError("Unscanned release content")
    for channel in ("current_files", "commit_messages", "every_patch", "strict_utf8"):
        if result["coverage"].get(channel) is not True:
            raise AssertionError("Missing release coverage: " + channel)
    blocking = [item for item in result["findings"] if item["classification"] == "BLOCKING"]
    if result["blocking_findings"] != len(blocking):
        raise AssertionError("Contradictory blocking count")
    if not red:
        if result["status"] != "PASS" or blocking:
            raise AssertionError("Registered release history must PASS with zero blocking findings")
        return
    observed = blocking_identities(root, result)
    expected = Counter((path, detector, digest, source)
                       for path, detector, digest in AUDITED_IDENTITIES
                       for source in ("patch", "current-file"))
    if result["status"] != "BLOCKED" or observed != expected:
        raise AssertionError("Red blocking identities differ: missing=" + repr(expected - observed)
                             + " unexpected=" + repr(observed - expected))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True, choices=("red", "green"),
                        help="explicit opt-in; run each once, with an external 40-minute limit")
    args = parser.parse_args(argv)
    started = time.monotonic()
    try:
        result, expected_range = run_scan(ROOT, red=args.mode == "red")
        # Keep the scanner report unchanged alongside full-line identity
        # evidence, including when the regression assertion subsequently fails.
        identities = blocking_identities(ROOT, result)
        evidence = {
            "blocking_findings": sum(identities.values()),
            "findings": [dict(path=path, detector=detector, full_line_sha256=digest)
                         for path, detector, digest, _source in identities.elements()],
        }
        print(json.dumps({"scan_report": result, "identity_evidence": evidence}, sort_keys=True, indent=2))
        validate_scan(ROOT, result, expected_range, red=args.mode == "red")
    except Exception as exc:
        print("Release history regression FAILED: " + type(exc).__name__ + ": " + str(exc), file=sys.stderr)
        return 1
    finally:
        print(f"Release history {args.mode}: {time.monotonic() - started:.3f} seconds", file=sys.stderr)
    print("Release history regression PASS (" + args.mode + ")", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
