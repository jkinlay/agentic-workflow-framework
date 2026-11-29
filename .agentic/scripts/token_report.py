#!/usr/bin/env python3
"""On-demand read-only token reports from explicitly supplied retained sources.

Default OFF. Reading retained accounting inputs never enables collection,
delivery, Jira or execution authority. No source is created or discovered.
"""
import argparse
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from agentic.reporting.usage_entry import main as report_main
from agentic.reporting.usage_sections import render_json


class _ValueFreeParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's message can contain any supplied option or value. Never
        # render it, including for ambiguity, missing values or extra arguments.
        self.exit(2, 'token-report: error: invalid arguments; '
            '--accounting choices: on, off; '
            '--group-by choices: all, ticket, epic, sprint, individual, project; '
            '--format choices: text, json. '
            '--project-root is required for standalone use. '
            '--project-root, --worker-root, --ledger, --enrollments, --records, '
            '--forecasts, --attributions, --estimates and --as-of require one value; '
            'unknown options and positional arguments are not accepted.\n')


class _StandaloneHelp(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        # Preserve the original standalone help bytes without exposing its
        # default parser to unvalidated arguments.
        report_main(['--help'])


def main(argv=None, *, default_root=None, standalone=False):
    """Register the existing reader's options without changing its contracts."""
    parser = _ValueFreeParser(description=__doc__, add_help=not standalone)
    if standalone:
        parser.add_argument('-h', '--help', nargs=0, action=_StandaloneHelp)
    parser.add_argument('--project-root', type=Path, default=default_root,
                        required=default_root is None)
    parser.add_argument('--worker-root', action='append', default=[], type=Path,
                        help='Additional checkout excluded from protected sources')
    for name in ('ledger', 'enrollments', 'records', 'forecasts', 'attributions', 'estimates'):
        parser.add_argument('--' + name, type=Path, help='Absolute existing retained source')
    for name in ('metadata-store', 'attribution-store'):
        parser.add_argument('--' + name, type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--accounting', choices=('on', 'off'), default='off',
                        help='Read supplied snapshots when on; changes no settings or collection')
    parser.add_argument('--group-by', choices=('all', 'ticket', 'epic', 'sprint', 'individual', 'project'),
                        default='all')
    parser.add_argument('--format', choices=('text', 'json'), default='text')
    parser.add_argument('--as-of', help='Retained snapshot timestamp; absent means Unknown')
    args = parser.parse_args(argv)
    if standalone:
        # The legacy reader has the same argument grammar; prevalidation keeps
        # its valid output/help/refusal contracts byte-identical.
        return report_main(argv)
    # Absence is an ordinary dormant state. Existing but unsafe/inconsistent
    # inputs still go through the reader's refusal checks, never recovery.
    if args.accounting == 'on' and any(
            path is None or not path.exists() for path in (args.ledger, args.enrollments, args.records)):
        reason = 'No complete usage sources supplied; usage and forecast are Unknown; collection unchanged'
        report = dict(format='awf-attributed-usage-report-1', status='USAGE_SOURCES_UNAVAILABLE',
                      reason=reason, actual_tokens=None, forecast_tokens=None)
        print(render_json(report) if args.format == 'json' else
              'USAGE_SOURCES_UNAVAILABLE | ' + reason + '\n', end='')
        return 0
    forwarded = ['--project-root', str(args.project_root), '--accounting', args.accounting,
                 '--group-by', args.group_by, '--format', args.format]
    for path in args.worker_root:
        forwarded.extend(['--worker-root', str(path)])
    for name in ('ledger', 'enrollments', 'records', 'forecasts', 'attributions', 'estimates', 'as_of', 'metadata_store', 'attribution_store'):
        value = getattr(args, name)
        if value is not None:
            forwarded.extend(['--' + name.replace('_', '-'), str(value)])
    return report_main(forwarded)


if __name__ == '__main__':
    # Preserve the existing standalone command, including help and refusals.
    raise SystemExit(main(standalone=True))
