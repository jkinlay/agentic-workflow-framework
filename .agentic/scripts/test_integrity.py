#!/usr/bin/env python3
"""Print advisory test-integrity JSON for a pinned head against its merge base.

Usage: test_integrity.py --root . --base <target-ref> --expected-head <full-sha>
Exit 0 records COMPLETED (including empty), PARTIAL, or the explicit
REFUSED_REPORT_TOO_LARGE analysis refusal with the entry count; 2 means no
record was produced. Flags and unsupported coverage never produce a verdict or refusal of
review. Save stdout as the report; a missing file is not an empty report.
"""
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

import argparse
import json
from agentic import ValidationError
from agentic.test_integrity import generate_report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--expected-head", required=True)
    args = parser.parse_args(argv)
    try:
        report = generate_report(args.root, base=args.base, head=args.head,
                                 expected_head=args.expected_head)
    except (ValidationError, OSError, UnicodeError, RecursionError):
        print("test-integrity: report not run: invalid binding, unavailable history or analysis bound", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=True, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
