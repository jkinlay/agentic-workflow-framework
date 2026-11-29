"""Dormant, project-scoped storage through a host-supplied pinned Tree.

The trusted host must provide exclusive ownership and a protected external root
and registration independent of candidate input. This module cannot establish
that custody, accepted-policy authenticity, clock trust or tool-admission order.
Receipts prove byte delivery/acknowledgement consistency, never comprehension.
No filesystem destination or absolute locator comes from portable records.
"""
from dataclasses import dataclass
from functools import wraps
import hashlib
import re
import uuid

from . import ValidationError
from .canonical import canonical, fingerprint, timestamp
from .coding_standards import CodingStandardsError, inspect_blob
from .coding_standards_schema import MAX_RECORD_BYTES, validate_document
from .safeio import Tree, loads_bounded_json


def _refuse():
    raise CodingStandardsError('CODING_STANDARDS_SNAPSHOT_INVALID', None)


def _guard(function):
    @wraps(function)
    def guarded(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except (ValidationError, OSError, TypeError, ValueError, KeyError,
                AttributeError, UnicodeError, RecursionError):
            pass
        # Do not retain parser messages, host paths, rejected contents or causes.
        _refuse()
    return guarded


def _digest(value):
    if type(value) is not str or re.fullmatch('[0-9a-f]{64}', value) is None:
        _refuse()
    return value


def _phase(role):
    if role in ('worker', 'amendment'):
        return 'BEFORE_WRITE'
    if role in ('critic', 'specialist'):
        return 'BEFORE_REVIEW'
    _refuse()


@dataclass(frozen=True)
class Snapshot:
    scope_sha256: str
    snapshot_sha256: str
    descriptor_json: bytes
    descriptor_path: str
    descriptor_identity: tuple
    object_path: str
    object_identity: tuple


@dataclass(frozen=True)
class Delivery:
    raw: bytes
    receipt_json: bytes
    delivery_receipt_sha256: str
    receipt_path: str
    receipt_identity: tuple


class SnapshotStore:
    """One host registration, using immutable leaves and no replacement writes.

    The caller owns the Tree lifetime. Handles retain original namespace
    identities even across another Tree instance; they are consistency data,
    not credentials, and must stay in protected host state.
    """

    @_guard
    def __init__(self, tree, *, project_id, repository_id, root_registration_sha256):
        if (type(tree) is not Tree or not tree._dirs or type(project_id) is not str
                or str(uuid.UUID(project_id)) != project_id
                or type(repository_id) is not int or not 1 <= repository_id < 2**53):
            _refuse()
        _digest(root_registration_sha256)
        tree.check_parents()
        self._tree = tree
        self._project_id = project_id
        self._repository_id = repository_id
        self.scope_sha256 = fingerprint('coding-standards-scope', dict(
            project_id=project_id, repository_id=repository_id,
            root_registration_sha256=root_registration_sha256))
        self._prefix = 'coding-standards/' + self.scope_sha256

    @_guard
    def evidence_uri(self, content_sha256):
        return 'urn:awf:coding-standards:' + self.scope_sha256 + ':' + _digest(content_sha256)

    @_guard
    def object_path(self, content_sha256):
        return self._prefix + '/objects/' + _digest(content_sha256) + '.raw'

    def _read_retained(self, path, identity, maximum):
        if not self._tree._dirs or type(identity) is not tuple or not identity:
            _refuse()
        self._tree.check_entry(path, identity)
        raw = self._tree.read(path, maximum=maximum)
        self._tree.check_entry(path, identity)
        return raw

    def _put(self, path, raw):
        if not self._tree._dirs:
            _refuse()
        self._tree.check_parents()
        identity = self._tree.entry_identity(path)
        if identity is None:
            # O_EXCL refuses a creation race. Never retry by adopting its winner.
            self._tree.write_exclusive(path, raw)
            identity = self._tree.entry_identity(path)
        if self._read_retained(path, identity, max(1, len(raw))) != raw:
            _refuse()
        return identity

    def _descriptor(self, descriptor):
        validate_document('coding-standards-snapshot', descriptor)
        if (descriptor['project_id'] != self._project_id
                or descriptor['repository_id'] != self._repository_id
                or descriptor['evidence_uri'] != self.evidence_uri(descriptor['content_sha256'])):
            _refuse()
        return descriptor

    def _check_raw(self, descriptor, raw):
        standard = inspect_blob(descriptor['path'], '100644', raw)
        if any(getattr(standard, key) != descriptor[key]
               for key in ('content_sha256', 'byte_count', 'word_count')):
            _refuse()

    @_guard
    def retain(self, descriptor, raw):
        """Reinspect supplied accepted bytes and retain without replacing a leaf."""
        # Own an immutable canonical copy before deriving any locator.
        descriptor_json = canonical(descriptor)
        descriptor = self._descriptor(loads_bounded_json(descriptor_json,
                                                        maximum=MAX_RECORD_BYTES))
        self._check_raw(descriptor, raw)
        path = self.object_path(descriptor['content_sha256'])
        identity = self._put(path, raw)
        digest = fingerprint('coding-standards', descriptor)
        descriptor_path = self._prefix + '/snapshots/' + digest + '.json'
        descriptor_identity = self._put(descriptor_path, descriptor_json)
        return Snapshot(self.scope_sha256, digest, descriptor_json, descriptor_path,
                        descriptor_identity, path, identity)

    def _snapshot_descriptor(self, snapshot):
        if type(snapshot) is not Snapshot or snapshot.scope_sha256 != self.scope_sha256:
            _refuse()
        descriptor = self._descriptor(loads_bounded_json(snapshot.descriptor_json,
                                                        maximum=MAX_RECORD_BYTES))
        if (canonical(descriptor) != snapshot.descriptor_json
                or fingerprint('coding-standards', descriptor) != snapshot.snapshot_sha256
                or self.object_path(descriptor['content_sha256']) != snapshot.object_path
                or self._prefix + '/snapshots/' + snapshot.snapshot_sha256 + '.json' != snapshot.descriptor_path
                or self._read_retained(snapshot.descriptor_path, snapshot.descriptor_identity,
                                       MAX_RECORD_BYTES) != snapshot.descriptor_json):
            _refuse()
        return descriptor

    @_guard
    def read(self, snapshot):
        """Recheck parents, original leaf identity and untouched raw bytes each time."""
        descriptor = self._snapshot_descriptor(snapshot)
        raw = self._read_retained(snapshot.object_path, snapshot.object_identity, 32768)
        self._check_raw(descriptor, raw)
        return raw

    def _record(self, snapshot, *, role, run_id, binding, delivered_at,
                acknowledged_at, record_id, producer_id, evidence, delivery_digest):
        descriptor = self._snapshot_descriptor(snapshot)
        record = dict(schema_version=3, record_id=record_id, created_at=acknowledged_at,
                      producer_id=producer_id, run_id=run_id, binding=binding,
                      role=role, phase=_phase(role), snapshot_sha256=snapshot.snapshot_sha256,
                      read_content_sha256=descriptor['content_sha256'],
                      delivered_at=delivered_at, acknowledged_at=acknowledged_at,
                      delivery_receipt_sha256=delivery_digest, evidence=evidence)
        validate_document('coding-standards-read', record)
        if (binding['project_id'] != self._project_id
                or binding['repository_id'] != self._repository_id
                or timestamp(delivered_at) > timestamp(acknowledged_at)):
            _refuse()
        return record

    def _delivery_value(self, snapshot, record):
        return dict(format='awf-coding-standards-delivery-1', scope_sha256=self.scope_sha256,
                    snapshot_sha256=snapshot.snapshot_sha256,
                    read_content_sha256=record['read_content_sha256'], role=record['role'],
                    phase=record['phase'], run_id=record['run_id'], binding=record['binding'],
                    delivered_at=record['delivered_at'])

    def _delivery_path(self, digest):
        return self._prefix + '/deliveries/' + _digest(digest) + '.json'

    @_guard
    def deliver(self, snapshot, *, role, run_id, binding, delivered_at):
        """Return exact bytes plus a retained role/run/contract delivery receipt.

        Time and identities are supplied by the trusted host, never discovered
        from a worker environment or candidate. No tool permission is issued.
        """
        raw = self.read(snapshot)
        record = self._record(snapshot, role=role, run_id=run_id, binding=binding,
            delivered_at=delivered_at, acknowledged_at=delivered_at, record_id=run_id,
            producer_id='host-delivery', evidence=[self._snapshot_descriptor(snapshot)['evidence_uri']],
            delivery_digest='0' * 64)
        receipt_json = canonical(self._delivery_value(snapshot, record))
        digest = hashlib.sha256(receipt_json).hexdigest()
        path = self._delivery_path(digest)
        identity = self._put(path, receipt_json)
        return Delivery(raw, receipt_json, digest, path, identity)

    @_guard
    def read_receipt_path(self, record):
        validate_document('coding-standards-read', record)
        if (record['binding']['project_id'] != self._project_id
                or record['binding']['repository_id'] != self._repository_id):
            _refuse()
        return self._prefix + '/reads/' + hashlib.sha256(canonical(record)).hexdigest() + '.json'

    @_guard
    def acknowledge(self, snapshot, delivery, *, role, run_id, binding,
                    record_id, producer_id, acknowledged_at, evidence):
        """Rehash raw/delivery evidence and retain a revision-3 bound read record.

        This observes no first tool action. Before-write/review enforcement and
        the independent authentication of this record await host integration.
        """
        if type(delivery) is not Delivery or delivery.raw != self.read(snapshot):
            _refuse()
        digest = hashlib.sha256(delivery.receipt_json).hexdigest()
        if (digest != delivery.delivery_receipt_sha256
                or self._delivery_path(digest) != delivery.receipt_path
                or self._read_retained(delivery.receipt_path, delivery.receipt_identity,
                                       MAX_RECORD_BYTES) != delivery.receipt_json):
            _refuse()
        receipt = loads_bounded_json(delivery.receipt_json, maximum=MAX_RECORD_BYTES)
        record = self._record(snapshot, role=role, run_id=run_id, binding=binding,
            delivered_at=receipt['delivered_at'], acknowledged_at=acknowledged_at,
            record_id=record_id, producer_id=producer_id, evidence=evidence, delivery_digest=digest)
        if canonical(self._delivery_value(snapshot, record)) != delivery.receipt_json:
            _refuse()
        raw = canonical(record)
        self._put(self.read_receipt_path(record), raw)
        # Return a separate data copy; callers cannot mutate retained receipts.
        return loads_bounded_json(raw, maximum=MAX_RECORD_BYTES)
