"""Offline reference adapters: injected pinned reads and conditional writes only.

No HTTP implementation is supplied. A production backend must authenticate its
resource identity and atomically publish the requested version only when its
predecessor is still current; immutable evidence keys must never be overwritten.
"""
from copy import deepcopy
from threading import RLock

from . import ValidationError
from .document_evidence import PreSendRefused, require_write_capability


class ReferenceDocumentAdapter:
    system = "document"

    def __init__(self, read_pinned, publish_revision):
        self._read, self._write = read_pinned, publish_revision

    def read(self, reference):
        if reference["system"] != self.system:
            raise ValidationError("Wrong reference adapter")
        return self._read(deepcopy(reference))

    def write(self, request, content, *, capability=None):
        # Only this pure block can report a pre-send refusal. Consume the
        # capability last, before entering the backend; never translate its errors.
        try:
            if request["reference"]["system"] != self.system:
                raise ValidationError("Wrong write adapter")
            prepared = deepcopy(request)
        except Exception as error:
            raise PreSendRefused("Invalid write arguments") from error
        require_write_capability(capability, request, content)
        return self._write(prepared, content)


class ReferenceEvidenceAdapter(ReferenceDocumentAdapter):
    system = "evidence"


class MemoryJournal:
    """Fake atomic journal for tests/demonstrations; never restart-safe storage."""
    def __init__(self):
        self.operations = {}
        self.signoffs = {}
        self._requests, self._sources = set(), set()
        self._lock = RLock()

    def begin(self, operation_id, scope, intent):
        with self._lock:
            existing = self.operations.get(operation_id)
            if existing is not None and existing["status"] != "NOT_SENT":
                if existing["status"] == "OBSERVED" and existing["scope"] == scope:
                    return deepcopy(existing["result"])
                raise ValidationError("Retained write intent; reconcile without reissue")
            if any(record["scope"] == scope and record["status"] not in {"OBSERVED", "NOT_SENT"}
                   for record in self.operations.values()):
                raise ValidationError("Adapter stopped; reconcile without reissue")
            self.operations[operation_id] = deepcopy(intent)
            return None

    def finish(self, operation_id, status, result):
        with self._lock:
            record = self.operations[operation_id]
            if record["status"] != "INTENT" or status not in {"OBSERVED", "STOPPED", "NOT_SENT"}:
                raise ValidationError("Invalid write journal transition")
            record.update(status=status, result=deepcopy(result))

    def consume_signoff(self, request_id, source_id, evidence):
        with self._lock:
            if request_id in self._requests or source_id in self._sources:
                return False
            self._requests.add(request_id)
            self._sources.add(source_id)
            self.signoffs[request_id] = deepcopy(evidence)
            return True
