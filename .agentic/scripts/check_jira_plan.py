#!/usr/bin/env python3
"""Check explicit offline plan inputs; stdout only, no Jira or network access."""
import argparse
import json
import os
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).absolute().parents[1] / 'lib'))
from agentic.jira_plan import check_plan
from agentic.safeio import Tree
from agentic.specification_checks import bounded_json, safe_path, MAX_FILE, MAX_TOTAL


class Arguments(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError('invalid check arguments')


def main(argv=None):
    parser = Arguments(description=__doc__, add_help=False)
    parser.add_argument('--root', required=True)
    for name in ('proposal', 'spec', 'config', 'plan', 'existing'):
        parser.add_argument('--' + name, required=True)
    try:
        args = parser.parse_args(argv)
        names = [getattr(args, n) for n in ('proposal', 'spec', 'config', 'plan', 'existing')]
        if len({n.casefold() for n in names}) != len(names):
            raise ValueError('input aliases')
        with Tree(args.root, authenticate_root=False) as tree:
            def read(name):
                safe_path(name)
                for i in range(len(name.split('/'))):
                    parent, handle, leaf = tree.parent('/'.join(name.split('/')[:i + 1]))
                    if leaf not in os.listdir(parent if os.name == 'nt' else handle):
                        raise ValueError('noncanonical input spelling')
                return tree.read(name, MAX_FILE)
            raw = [read(n) for n in names]
            if sum(map(len, raw)) > MAX_TOTAL:
                raise ValueError('input inventory bound')
            proposal, spec, config, plan, existing = raw
            report = check_plan(bounded_json(proposal), spec, bounded_json(config),
                                bounded_json(plan), bounded_json(existing))
            if raw != [read(n) for n in names]:
                raise ValueError('input changed')
        code = 0 if report['status'] == 'PASS' else 1
    except (ValueError, OSError, KeyError, TypeError):
        report = {'format': 'awf-jira-plan-mechanical-1', 'status': 'INVALID',
                  'execution_authority': False, 'errors': ['invalid or unavailable explicit inputs']}
        code = 2
    print(json.dumps(report, sort_keys=True, separators=(',', ':'), allow_nan=False))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
