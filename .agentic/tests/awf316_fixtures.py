"""Synthetic AWF-316 responses and retained snapshots, never live evidence.

ISSUE's KNOWN/UNASSIGNED path awaits the adapter slice. Its observation-only GET
must request ?fields=assignee,project,updated and retain id/key, fields.assignee,
fields.project and fields.updated. Today's identity/policy readers lack these;
the reader-based tests exercise their actual outputs separately.
"""
from copy import deepcopy
from contextlib import closing
import json
import sqlite3

from test_awf316_usage_metadata import SCOPE, START, member, prediction, attribution, estimate
from test_awf316_usage_reports import run, ticket


PROVIDER = dict(cloud_id='tenant', site='https://jira.example.invalid', project_id='project-1',
                project_key='T', controller_actor_id='controller-fixture')
ISSUE = dict(id='issue-1', key='T-1', fields=dict(
    project=dict(id='project-1', key='T'), updated=START,
    assignee=dict(accountId='private-account-1', displayName='Jira Display',
                  emailAddress='private@example.invalid')))


def receipt(request):
    """Test-only independent verifier double; no receipt is self-authenticating."""
    return dict(status='VERIFIED', evidence_id='host-evidence', observation_id='host-observation',
                request=deepcopy(request), person_id='opaque-person')


def bundle():
    return dict(version=1, scope={k: SCOPE[k] for k in ('project_id', 'repository_id', 'tenant_id')},
                tickets=[ticket()], coverage_start=START, coverage_gaps=[])


def databases(root, rows=None, enroll=True):
    rows = [run()] if rows is None else rows
    ledger, registry = root / 'ledger.sqlite3', root / 'enrollments.sqlite3'
    with closing(sqlite3.connect(ledger)) as db, db:
        db.execute('CREATE TABLE model_runs (run_id TEXT, project_id TEXT, ticket_id TEXT, role TEXT, '
                   'agent_id TEXT, status TEXT, actual_tokens INTEGER, reserved_tokens INTEGER, request TEXT)')
        for row in rows:
            keys = ('run_id', 'project_id', 'ticket_id', 'role', 'agent_id', 'status',
                    'actual_tokens', 'reserved_tokens', 'request')
            db.execute('INSERT INTO model_runs VALUES (?,?,?,?,?,?,?,?,?)', tuple(row[k] for k in keys))
        db.execute('CREATE TABLE routing_run_provenance (actual_tokens INTEGER)')
        db.execute('INSERT INTO routing_run_provenance VALUES (999999)')
    with closing(sqlite3.connect(registry)) as db, db:
        db.execute('CREATE TABLE budget_enrollments (run_id TEXT PRIMARY KEY, binding TEXT)')
        if enroll:
            for row in {r['run_id']: r for r in rows}.values():
                binding = json.loads(row['request']).get('_budget_binding')
                if binding:
                    db.execute('INSERT INTO budget_enrollments VALUES (?,?)',
                               (row['run_id'], json.dumps(binding)))
    return ledger, registry
