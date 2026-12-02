#!/usr/bin/env python3
"""Recompute offline review gates, including the bound owner-accepted Major exemption."""
import argparse
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).absolute().parents[1] / 'lib'))
from agentic.specification_checks import check_specification


class Arguments(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError('invalid check arguments')


def main(argv=None):
    parser = Arguments(description=__doc__, add_help=False)
    parser.add_argument('command', choices=('check', 'validate-review'))
    parser.add_argument('--root', required=True)
    parser.add_argument('--spec', required=True)
    parser.add_argument('--mechanical')
    parser.add_argument('--review')
    parser.add_argument('--previous')
    try:
        args = parser.parse_args(argv)
        if ((args.command == 'check' and any((args.mechanical, args.review, args.previous))) or
                (args.command == 'validate-review' and not (args.mechanical and args.review))):
            raise ValueError('invalid command inputs')
    except ValueError:
        # The same complete report shape applies to argument refusals.
        report, _ = check_specification('', '../invalid')
        print(json.dumps(report, sort_keys=True, separators=(',', ':')))
        print('Invalid check arguments', file=sys.stderr)
        return 2
    if args.command == 'validate-review':
        from agentic.specification_review import validate_review
        report, code = validate_review(args.root, args.spec, args.mechanical, args.review, args.previous)
    else:
        report, code = check_specification(args.root, args.spec)
    print(json.dumps(report, sort_keys=True, separators=(',', ':')))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
