"""Check the AWF-314 installed-member undo fixture without reading Git.

Run: python -B scripts/check_awf314_upgrade_fixture.py --check
The baseline is the current release with only AWF-314's installed changes undone.
After an overlapping edit, reconstruct the before bytes by undoing AWF-314 in a
separate source directory, review the conflict, then regenerate the compressed
payload and its before/after digests and re-pin FIXTURE_SHA256 here. Never update
after_sha256 alone: that would silently discard the overlapping main change.
Unrelated release members and their membership come from the current manifest.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
from pathlib import Path, PurePosixPath
import zlib

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_SHA256 = 'ee882b8eea9eb3c14b71513c36612541679c475596647f3b0c0f13ec5ccac085'
FIXTURE = 'scripts/tests/fixtures/awf314/' + FIXTURE_SHA256


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def load_overlay(root=ROOT):
    raw = (root / FIXTURE).read_bytes()
    if digest(raw) != FIXTURE_SHA256:
        raise AssertionError('Pre-slice fixture integrity mismatch')
    overlay = json.loads(raw)
    if (set(overlay) != {'format', 'added', 'modified'}
            or overlay['format'] != 'awf314-upgrade-overlay-1'):
        raise AssertionError('Pre-slice fixture identity mismatch')
    added, modified = overlay['added'], overlay['modified']
    if (len(added) != len(set(added)) or set(added) & set(modified)
            or not added or not modified):
        raise AssertionError('Pre-slice fixture membership mismatch')
    for relative in [*added, *modified]:
        path = PurePosixPath(relative)
        if (not relative.startswith('.agentic/') or path.is_absolute()
                or '..' in path.parts or path.as_posix() != relative):
            raise AssertionError('Pre-slice fixture path mismatch: ' + relative)
    before = {}
    for relative, entry in modified.items():
        if set(entry) != {'after_sha256', 'before_sha256', 'before_zlib_base64'}:
            raise AssertionError('Pre-slice fixture identity mismatch: ' + relative)
        data = zlib.decompress(base64.b64decode(entry['before_zlib_base64'], validate=True))
        if digest(data) != entry['before_sha256']:
            raise AssertionError('Pre-slice fixture integrity mismatch: ' + relative)
        try:
            current = (root / relative).read_bytes()
        except FileNotFoundError as exc:
            raise AssertionError('Pre-slice fixture needs regenerating: ' + relative) from exc
        if digest(current) != entry['after_sha256']:
            raise AssertionError('Pre-slice fixture needs regenerating: ' + relative)
        before[relative] = data
    return overlay, before


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', required=True)
    parser.parse_args()
    overlay, unused = load_overlay()
    members = json.loads((ROOT / 'MANIFEST.json').read_bytes())['files']
    missing = (set(overlay['added']) | set(overlay['modified'])) - set(members)
    if missing:
        raise AssertionError('Pre-slice fixture needs regenerating: ' + ', '.join(sorted(missing)))
    print('Checked', len(overlay['modified']), 'modified members and',
          len(overlay['added']), 'added members')


if __name__ == '__main__':
    main()
