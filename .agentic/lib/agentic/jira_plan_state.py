"""Controller-owned review history and single-use requests, outside worktrees.

AWF_STATE_HOME is host configuration, never a command argument. Workers must
not have write access to this state. A sole controller retains it for the
project lifetime, including failed reviews and owner-authorized continuations.
"""
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
import os
import re
import sqlite3

from . import ValidationError
from .canonical import load_yaml
from .contracts import Contracts
from .lifecycle import definition
from .policy import validate_config


def accepted_configuration(root):
    """Read the fixed configuration from the accepted immutable default ref."""
    from .shared_owner_policy import _default_ref, _git, _blob
    root = Path(root).resolve()
    ref, _ = _default_ref(root)
    if ref is None:
        raise ValidationError('Accepted default-branch configuration unavailable')
    commit = _git(root, 'rev-parse', '--verify', ref + '^{commit}').decode('ascii').strip()
    raw = _blob(root, commit, '.agentic/PROJECT_CONFIG.yaml')
    if raw is None:
        raise ValidationError('Accepted configuration missing at .agentic/PROJECT_CONFIG.yaml')
    config = load_yaml(raw)
    contracts = Contracts(Path(__file__).resolve().parents[2] / 'schemas')
    policy = validate_config(config, definition(), contracts, accepted_policy_root=root)
    if (_default_ref(root)[0] != ref or
            _git(root, 'rev-parse', '--verify', ref + '^{commit}').decode('ascii').strip() != commit or
            _blob(root, commit, '.agentic/PROJECT_CONFIG.yaml') != raw):
        raise ValidationError('Accepted policy changed during verification')
    return config, contracts, policy


@contextmanager
def controller_state(root, config):
    from .budgeting import project_ledger_path, protected_state_roots
    from .controller_state import protected_state_path, configure_database
    path = project_ledger_path(config['project']['id'], accounting_enabled=True,
                               worktree_roots=(root,)).with_name('jira-plans.sqlite3')
    path = protected_state_path(path, protected_state_roots(root))
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)
    db = sqlite3.connect(path, timeout=10, isolation_level=None)
    try:
        configure_database(db, path, 0x4157504c)
        db.execute('CREATE TABLE IF NOT EXISTS rounds '
                   '(subject TEXT, generation INTEGER, round INTEGER, record TEXT, plan TEXT, result TEXT, '
                   'PRIMARY KEY(subject,generation,round))')
        db.execute('CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, raw BLOB, consumed INTEGER)')
        db.execute('CREATE TABLE IF NOT EXISTS artifacts '
                   '(subject TEXT, generation INTEGER, round INTEGER, record_raw BLOB, plan_raw BLOB, '
                   'PRIMARY KEY(subject,generation,round))')
        db.execute('CREATE TABLE IF NOT EXISTS authorizations '
                   '(request_id TEXT PRIMARY KEY, record BLOB, observation BLOB)')
        db.execute('CREATE TABLE IF NOT EXISTS continuations '
                   '(subject TEXT, generation INTEGER, authorization BLOB, PRIMARY KEY(subject,generation))')
        db.execute('CREATE TABLE IF NOT EXISTS subjects (subject TEXT PRIMARY KEY, ticket TEXT)')
        db.execute('BEGIN IMMEDIATE')
        yield db
        db.execute('COMMIT')
    except BaseException:
        if db.in_transaction:
            db.execute('ROLLBACK')
        raise
    finally:
        db.close()


def subject_key(specification_sha256, ticket, db=None):
    if not isinstance(ticket, str) or re.fullmatch(r'[A-Z][A-Z0-9_]*-[1-9][0-9]*', ticket) is None:
        raise ValidationError('Controller ticket key required')
    subject = sha256(('specification:' + specification_sha256).encode('ascii')).hexdigest()
    if db is not None:
        saved = db.execute('SELECT ticket FROM subjects WHERE subject=?', (subject,)).fetchone()
        if saved is not None and saved[0] != ticket:
            raise ValidationError('Specification review lineage already belongs to another ticket')
        if saved is None:
            # Fail closed on pre-upgrade history: never silently reset its cap.
            for prior, raw in db.execute('SELECT subject,plan_raw FROM artifacts'):
                from .specification_checks import bounded_json
                if bounded_json(raw).get('source_specification_sha256') == specification_sha256 and prior != subject:
                    raise ValidationError('Legacy specification review lineage requires controller reconciliation')
            db.execute('INSERT INTO subjects VALUES (?,?)', (subject, ticket))
    return subject


def continuation_prior(db, subject):
    """Return immutable prior bytes only for an owner-opened continuation."""
    generation = db.execute('SELECT COUNT(*) FROM continuations WHERE subject=?', (subject,)).fetchone()[0]
    if not generation:
        return None
    row = db.execute('SELECT r.record,r.plan,a.record_raw,a.plan_raw FROM rounds r JOIN artifacts a '
        'USING(subject,generation,round) WHERE subject=? AND generation=? ORDER BY round DESC LIMIT 1',
        (subject, generation - 1)).fetchone()
    if (row is None or sha256(row[2]).hexdigest() != row[0] or sha256(row[3]).hexdigest() != row[1]):
        raise ValidationError('Protected continuation artifacts unavailable or inconsistent')
    return row[2], row[3]


def retain_rounds(db, subject, rows, artifacts):
    """Require an exact prefix of retained history, then append new rounds."""
    generation = db.execute('SELECT COUNT(*) FROM continuations WHERE subject=?', (subject,)).fetchone()[0]
    if generation and len(rows) != 1:
        raise ValidationError('Owner decision opens one further review only; OWNER_DECISION_REQUIRED')
    retained = db.execute('SELECT round,record,plan,result FROM rounds WHERE subject=? AND generation=? '
                          'ORDER BY round', (subject, generation)).fetchall()
    if len(rows) < len(retained) or rows[:len(retained)] != retained:
        raise ValidationError('Review chain does not continue protected ledger; OWNER_DECISION_REQUIRED after failed round 3')
    if len(artifacts) != len(rows):
        raise ValidationError('Every retained round requires original artifact bytes')
    for row, raw in zip(rows[len(retained):], artifacts[len(retained):]):
        db.execute('INSERT INTO rounds VALUES (?,?,?,?,?,?)', (subject, generation, *row))
        db.execute('INSERT INTO artifacts VALUES (?,?,?,?,?)', (subject, generation, row[0], *raw))
    return generation
