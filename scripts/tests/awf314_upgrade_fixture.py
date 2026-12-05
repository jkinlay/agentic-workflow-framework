"""Check the AWF-314 installed-member undo fixture without reading Git.

Run: python -B -m scripts.tests.awf314_upgrade_fixture --check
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
import subprocess
from pathlib import Path, PurePosixPath
import zlib

ROOT = Path(__file__).resolve().parents[2]
FIXTURE_SHA256 = '66303548bb82b14a60198478e3e347ae28f21636da50de95a52d9ac37c024584'
FIXTURE = 'scripts/tests/fixtures/awf314/' + FIXTURE_SHA256
MAIN_COMMIT = '819990fea643100543433f48bd1323a137196ddf'
MAIN_GATES_SHA256 = '76d309e937b030a1702599cdadd758e9ad8ad46f1544d5f1ff4632062e81d1a6'
MAIN_GATES = '.agentic/tests/fixtures/awf314/main-gates-819990fe'
GATES = '.agentic/lib/agentic/gates.py'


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


def record_main_gates(root=ROOT):
    """Record exact local comparison-main bytes; never infer them from AWF-314."""
    raw = subprocess.check_output(['git', 'show', MAIN_COMMIT + ':' + GATES], cwd=root)
    if digest(raw) != MAIN_GATES_SHA256:
        raise AssertionError('Comparison-main gate integrity mismatch')
    target = root / MAIN_GATES
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    return raw


def refresh_main_gates(root=ROOT):
    """Regenerate only gate before-bytes, retaining all other undo assertions."""
    overlay, unused = load_overlay(root)
    raw = record_main_gates(root)
    overlay['modified'][GATES] = dict(
        after_sha256=digest((root / GATES).read_bytes()),
        before_sha256=digest(raw),
        before_zlib_base64=base64.b64encode(zlib.compress(raw, 9)).decode('ascii'))
    overlay['added'] = sorted(set(overlay['added']) | {MAIN_GATES})
    payload = (json.dumps(overlay, indent=2, sort_keys=True) + '\n').encode('utf-8')
    pin = digest(payload)
    destination = root / 'scripts/tests/fixtures/awf314' / pin
    if destination.exists() and destination.read_bytes() != payload:
        raise AssertionError('Pre-slice fixture destination integrity mismatch')
    destination.write_bytes(payload)
    tool = root / 'scripts/tests/awf314_upgrade_fixture.py'
    source = tool.read_text(encoding='utf-8')
    old = "FIXTURE_SHA256 = '" + FIXTURE_SHA256 + "'"
    if source.count(old) != 1:
        raise AssertionError('Pre-slice fixture pin identity mismatch')
    tool.write_text(source.replace(old, "FIXTURE_SHA256 = '" + pin + "'"),
                    encoding='utf-8', newline='\n')
    print('Regenerated comparison-main gate fixture:', pin)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check', action='store_true')
    mode.add_argument('--refresh-main-gates', action='store_true',
                      help='regenerate gate before-bytes from the pinned local comparison main')
    args = parser.parse_args()
    if args.refresh_main_gates:
        refresh_main_gates()
        return
    overlay, before = load_overlay()
    main_gates = (ROOT / MAIN_GATES).read_bytes()
    if digest(main_gates) != MAIN_GATES_SHA256 or before[GATES] != main_gates:
        raise AssertionError('Pre-slice gate differs from comparison main')
    members = json.loads((ROOT / 'MANIFEST.json').read_bytes())['files']
    missing = (set(overlay['added']) | set(overlay['modified'])) - set(members)
    if missing:
        raise AssertionError('Pre-slice fixture needs regenerating: ' + ', '.join(sorted(missing)))
    print('Checked', len(overlay['modified']), 'modified members and',
          len(overlay['added']), 'added members')


if __name__ == '__main__':
    main()
