"""Dormant read-only report entry; supplied protected snapshots are not attestation.

Read a quiescent canonical routing ledger plus its protected enrollment registry.
No constructors, initialization, migrations, Jira, telemetry or writes occur.
SQLite immutable mode avoids journal/SHM writes; sidecars refuse rather than
silently ignoring live WAL bytes. The host must supply a consistent, quiescent
copy and protect both sources outside every worker checkout. Path checks are
defense in depth, not authentication or a substitute for that host boundary.

--records is a closed scope/tickets/coverage envelope. Optional --forecasts,
--attributions and --estimates are JSON arrays using the slice-2 contracts.
These supplied metadata records receive consistency checks, not authentication.
Accounting defaults OFF, reading no source until explicitly requested ON.
"""
import argparse
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import sys
import re

from .. import ValidationError
from ..budget_enrollment import validate_binding
from ..canonical import loads, timestamp
from ..controller_state import is_link_component
from ..path_containment import is_within
from .delivery import require
from .usage import _usage_lines, _display, _membership_lines
from .usage_contracts import closed
from .usage_sections import attributed_report, render_json, _baseline_lines


LEVELS = dict(ticket='tickets', epic='epics', sprint='sprints', individual='persons', project='projects')
MAX_BYTES = 8 * 1024 * 1024
MAX_RECORDS = 100000


def _file(path, roots=()):
    require(path is not None, 'USAGE_INPUT_REQUIRED')
    value = Path(path)
    require(value.is_absolute(), 'USAGE_ABSOLUTE_INPUT_REQUIRED')
    require(not any(is_link_component(p) for p in (value, *value.parents)), 'USAGE_INPUT_LINK')
    require(value.is_file() and value.stat().st_nlink == 1, 'USAGE_INPUT_UNAVAILABLE')
    require(not any(is_within(value.resolve(), root) for root in roots), 'USAGE_PROTECTED_INPUT_REQUIRED')
    return value


def _json(path):
    source = _file(path)
    with source.open('rb') as stream:
        raw = stream.read(MAX_BYTES + 1)
    require(len(raw) <= MAX_BYTES, 'USAGE_INPUT_TOO_LARGE')
    return loads(raw.decode('utf-8'))


def _array(path):
    if path is None:
        return []
    value = _json(path)
    require(isinstance(value, list) and len(value) <= MAX_RECORDS, 'USAGE_INPUT_ARRAY')
    return value


def _sqlite_header(source, reason):
    """Reject modes that can create WAL/SHM before SQLite opens a source."""
    with source.open('rb') as stream:
        header = stream.read(100)
    require(header[:16] == b'SQLite format 3\x00', 'USAGE_DATABASE_INTEGRITY')
    require(header[18:20] == b'\x01\x01', reason)


def _safe_usage(value):
    """Apply existing credential/path diagnostic policy to every decoded field."""
    from ..child_process import render_diagnostic
    from .safety import safe_report

    def walk(item):
        if isinstance(item, str):
            # Reuse the diagnostic grammar for drive/UNC/POSIX paths, adding
            # home-relative and forward-slash UNC forms without filesystem I/O.
            item = re.sub(r'(?<![\w])~(?:[^\s/\\]*)[/\\][^\r\n;,\"\'\[\]{}()]*',
                          '<redacted-path>', item)
            item = re.sub(r'(?<![:/\w])//[^/\s]+/[^\r\n;,\"\'\[\]{}()]*',
                          '<redacted-path>', item)
            # Preserve the report's spaced arithmetic division operator; it
            # is not an absolute path. Sanitize each adjacent text segment.
            return '/'.join(render_diagnostic(part) for part in
                            re.split(r'(?<=\s)/(?=\s|$)', item))
        if isinstance(item, dict):
            return {walk(key): walk(member) for key, member in item.items()}
        if isinstance(item, (list, tuple)):
            return [walk(member) for member in item]
        return item

    return walk(safe_report(value, trusted_keys=True))


def _read_database(path, roots, query, parameters=()):
    source = _file(path, roots)
    require(not any(Path(str(source) + suffix).exists() for suffix in ('-wal', '-shm', '-journal')),
            'USAGE_QUIESCENT_SNAPSHOT_REQUIRED')
    _sqlite_header(source, 'USAGE_QUIESCENT_SNAPSHOT_REQUIRED')
    db = sqlite3.connect(source.as_uri() + '?mode=ro&immutable=1', uri=True,
                         timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        # Read-only main databases can still spill sorts/integrity scratch to
        # disk. Keep all SQLite temporary storage inside this connection's RAM.
        db.execute('PRAGMA temp_store=MEMORY')
        db.execute('PRAGMA query_only=ON')
        require(db.execute('PRAGMA quick_check').fetchone()[0] == 'ok', 'USAGE_DATABASE_INTEGRITY')
        rows = db.execute(query, parameters).fetchmany(MAX_RECORDS + 1)
        require(len(rows) <= MAX_RECORDS, 'USAGE_DATABASE_WINDOW_TOO_LARGE')
        return [dict(row) for row in rows]
    finally:
        db.close()


def _enrollments(rows, records, *, project_id=None):
    enrolled = {}
    for record in records:
        require(isinstance(record['binding'], str), 'USAGE_ENROLLMENT_TEXT_REQUIRED')
        binding = validate_binding(loads(record['binding']))
        require(record['run_id'] == binding['run_id'], 'USAGE_ENROLLMENT_ID_MISMATCH')
        require(record['run_id'] not in enrolled, 'USAGE_ENROLLMENT_DUPLICATE')
        enrolled[record['run_id']] = binding
    projects = {project_id} if project_id is not None else {row['project_id'] for row in rows}
    present = {row['run_id'] for row in rows}
    require(all(run_id in present for run_id, binding in enrolled.items()
                if binding['project_id'] in projects), 'USAGE_ENROLLED_RUN_MISSING')
    for row in rows:
        require(isinstance(row['request'], str), 'USAGE_REQUEST_TEXT_REQUIRED')
        request = loads(row['request'])
        require(isinstance(request, dict), 'USAGE_REQUEST_INVALID')
        mode = request.get('_budgeting')
        if (isinstance(mode, dict) and mode.get('accounting_enabled') is True
                and mode.get('attributable') is True):
            binding = validate_binding(request.get('_budget_binding'))
            require(enrolled.get(row['run_id']) == binding, 'USAGE_ENROLLMENT_UNVERIFIED')


def _selected(report, selection):
    result = deepcopy(report)
    levels = set(LEVELS.values()) if selection == 'all' else {LEVELS[selection]}
    for level in set(LEVELS.values()) - levels:
        result.pop(level)
        result['entity_averages'].pop(level)
    return result


def _text(report, *, live_metadata=False):
    if report['status'] == 'ACCOUNTING_OFF':
        return 'ACCOUNTING_OFF | no sources read; collection unchanged\n'
    lines = ['USAGE_REPORT | ' + report['scope']['project_id'], report['trust_basis'],
        report['visibility'], report['forecast_attribution_basis'],
        'As of: ' + _display(report['as_of']) + '; supplied snapshot time',
        'Excluded runs: ' + str(report['excluded_run_count'])
        + '; duplicate reads: ' + str(report['duplicate_run_count']),
        'Forecast methods: ' + (', '.join(report['forecast_methods']) or 'Unknown')
        + ('; ROUGH means measured rough rates, or illustrative generic rates at zero samples'
           if live_metadata else '; ROUGH means assumed rate')
        + '; MEASURED means supplied comparable history',
        'Coverage start: ' + _display(report['coverage']['start'])
        + '; gaps: ' + (', '.join(report['coverage']['gaps']) or 'none supplied')]
    for level in LEVELS.values():
        for group in report.get(level, []):
            lines.append(level + ' | ' + group.get('display_name', _display(group['id'])))
            lines.extend(_usage_lines(group['usage'], '  '))
            lines.extend(_baseline_lines(group['baseline_forecast']))
            comparison = group['baseline_forecast']['completed_comparison']
            lines.append('  forecast vs actual: ' + _display(comparison['forecast_tokens'])
                         + ' / ' + _display(comparison['actual_tokens'])
                         + '; signed error: ' + _display(comparison['error_tokens']))
            if level == 'tickets':
                comparison = group['forecast']
                lines.append('  ' + comparison['kind'] + '; forecast: ' + _display(comparison['tokens'])
                    + '; spent: ' + _display(comparison['actual_tokens'])
                    + '; signed error: ' + _display(comparison['error_tokens'])
                    + '; relative error: ' + _display(comparison['relative_error']))
                if live_metadata:
                    for revision in group['forecast_history']['revisions']:
                        lines.append('  forecast revision ' + str(revision['revision']) + ': ' + revision['method']
                            + '; sample count: ' + str(revision['sample_count']) + '; ' + revision['basis'])
        if level in report['entity_averages']:
            mean = report['entity_averages'][level]
            lines.append(level + ' entity mean: ' + _display(mean['mean_tokens'])
                + '; denominator: ' + str(mean['entity_denominator'])
                + '; known/unknown: ' + str(mean['known_entity_count']) + '/' + str(mean['unknown_entity_count'])
                + '; known entity mean: ' + _display(mean['known_entity_mean_tokens']))
            if 'denominator_basis' in mean:
                lines.extend(_membership_lines(mean))
    return '\n'.join(lines) + '\n'


def main(argv=None):
    """Print one read-only supplied snapshot, returning 0 or sanitized refusal 2."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project-root', required=True, type=Path)
    parser.add_argument('--worker-root', action='append', default=[], type=Path,
                        help='Additional worker/reviewer checkout to exclude from protected sources')
    parser.add_argument('--ledger', type=Path, help='Absolute existing quiescent canonical ledger path')
    parser.add_argument('--enrollments', type=Path, help='Absolute protected enrollment registry path')
    parser.add_argument('--records', type=Path, help='Absolute scope/tickets/coverage JSON envelope path')
    for name in ('forecasts', 'attributions', 'estimates'):
        parser.add_argument('--' + name, type=Path)
    for name in ('metadata-store', 'attribution-store'):
        parser.add_argument('--' + name, type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--accounting', choices=('on', 'off'), default='off',
                        help='Read retained inputs when on; changes no collection or settings')
    parser.add_argument('--format', choices=('text', 'json'), default='text')
    parser.add_argument('--group-by', choices=('all', *LEVELS), default='all')
    parser.add_argument('--as-of', help='Retained snapshot timestamp; absent means Unknown')
    args = parser.parse_args(argv)
    if args.accounting == 'off':
        report = dict(format='awf-attributed-usage-report-1', status='ACCOUNTING_OFF',
                      reason='No sources read; collection unchanged')
    else:
        try:
            if args.as_of is not None:
                timestamp(args.as_of)
            roots = [args.project_root.absolute(), *(p.absolute() for p in args.worker_root)]
            records = _json(args.records)
            closed(records, {'version', 'scope', 'tickets', 'coverage_start', 'coverage_gaps'})
            require(type(records['version']) is int and records['version'] == 1, 'USAGE_INPUT_VERSION')
            closed(records['scope'], {'project_id', 'repository_id', 'tenant_id'})
            require(isinstance(records['tickets'], list) and len(records['tickets']) <= MAX_RECORDS,
                    'USAGE_INPUT_TICKETS')
            retained = dict(attributions=_array(args.attributions), forecasts=_array(args.forecasts),
                            estimates=_array(args.estimates))
            if args.metadata_store is not None or args.attribution_store is not None:
                require(args.metadata_store is None or (args.forecasts is None and args.estimates is None),
                        'USAGE_METADATA_INPUT_CONFLICT')
                require(args.attribution_store is None or args.attributions is None, 'USAGE_ATTRIBUTION_INPUT_CONFLICT')
                from contextlib import ExitStack
                from .observations import _usage_images, _usage_database, _usage_rows, _usage_metadata
                paths = [args.ledger, args.enrollments]
                paths += [p for p in (args.metadata_store, args.attribution_store) if p is not None]
                images = _usage_images(paths, roots)
                with ExitStack() as stack:
                    databases = [stack.enter_context(_usage_database(image)) for image in images]
                    rows = _usage_rows(databases[0],
                        'SELECT * FROM model_runs WHERE project_id=? ORDER BY run_id LIMIT 100001',
                        (records['scope']['project_id'],))
                    enrollments = _usage_rows(databases[1], 'SELECT run_id,binding FROM budget_enrollments LIMIT 100001')
                    index = 2
                    if args.metadata_store is not None:
                        retained.update(_usage_metadata(databases[index]))
                        index += 1
                    if args.attribution_store is not None:
                        from .usage_live import run_attributions
                        retained['attributions'] = run_attributions(databases[index])
                retained = {k: [r for r in values if all(r['scope'][f] == records['scope'][f]
                            for f in records['scope'])] for k, values in retained.items()}
            else:
                rows = _read_database(args.ledger, roots,
                    'SELECT * FROM model_runs WHERE project_id=? ORDER BY run_id LIMIT 100001',
                    (records['scope']['project_id'],))
                enrollments = _read_database(args.enrollments, roots,
                    'SELECT run_id,binding FROM budget_enrollments LIMIT 100001')
            _enrollments(rows, enrollments, project_id=records['scope']['project_id'])
            report = attributed_report(rows, records['tickets'],
                **retained, coverage_start=records['coverage_start'],
                coverage_gaps=records['coverage_gaps'], **records['scope'])
            report['trust_basis'] = ('SUPPLIED protected quiescent canonical ledger and enrollment registry; '
                'metadata consistency checked; source authentication remains the host responsibility')
            report['as_of'] = args.as_of
            report['forecast_methods'] = sorted({r['method'] for t in report['tickets']
                                                 for r in t['forecast_history']['revisions']})
            # Setter identities and free-text rationale are retained metadata,
            # not a team-visible person directory. No account mapping is read.
            for item in report['tickets']:
                item['estimate_history'] = [{k: e[k] for k in (
                    'revision', 'made_at', 'time_value', 'time_unit', 'difficulty')}
                    for e in item['estimate_history']]
            report = _selected(report, args.group_by)
        except (ValidationError, OSError, sqlite3.Error, ValueError, TypeError, KeyError, OverflowError):
            print('USAGE_REPORT_REFUSED: unavailable, inconsistent or unsafe supplied snapshot', file=sys.stderr)
            return 2
    from ..child_process import redact_retention_credentials
    report = _safe_usage(report)
    output = render_json(report) if args.format == 'json' else _text(report,
        live_metadata=args.metadata_store is not None or args.attribution_store is not None)
    print(redact_retention_credentials(output), end='')
    return 0
