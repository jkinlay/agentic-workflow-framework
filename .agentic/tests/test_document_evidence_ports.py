"""AWF-323 AC1-AC5: entirely offline, with hostile provider observations."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_only  # noqa: F401,E402
from agentic import ValidationError
from agentic.canonical import canonical, sha256
from agentic.document_evidence import (build_controller_apply, operation_id,
    provisional, read_reference, signoff_request, signoff_text, verify_signoff)
from agentic.reference_document_evidence import (ReferenceDocumentAdapter,
    ReferenceEvidenceAdapter, MemoryJournal)

NOW = "2026-12-03T12:00:00Z"
LATER = "2026-12-03T12:05:00Z"
CONTENT = b"Approved fixture revision\n"


def reference(system="document", version=2):
    digest = sha256(CONTENT)
    return dict(system=system, identity=({"namespace": "fixture", "id": "record"}
        if system == "document" else {"uri": "urn:sha256:" + digest}),
        revision=({"version": version} if system == "document" else {"sha256": digest}),
        digest_sha256=digest, retrieved_at=NOW, observer="fixture",
        provisional=False, execution_authority=False)


class Backend:
    """Provider fake: side effects and pinned reads, with failure injection."""
    def __init__(self):
        self.calls = []
        self.values = {}
        self.failure = None

    def publish(self, request, content):
        self.calls.append("write")
        ref = deepcopy(request["reference"])
        self.values[canonical([ref["identity"], ref["revision"]])] = content
        if self.failure == "unknown":
            raise OSError("private backend diagnostic")
        return {key: ref[key] for key in ("identity", "revision", "digest_sha256")}

    def read(self, ref):
        self.calls.append("read")
        identity = ref.get("adopted_key", ref["identity"])
        content = self.values.get(canonical([identity, ref["revision"]]))
        if self.failure == "unreadable":
            raise OSError("private backend diagnostic")
        if content is None:
            return None
        return dict(identity=deepcopy(identity), revision=deepcopy(ref["revision"]),
                    content=b"changed" if self.failure == "mismatch" else content)


class PortTests(unittest.TestCase):
    def setUp(self):
        self.config = dict(document_evidence=dict(document=dict(enabled=True, adapter_id="fixture-doc"),
            evidence=dict(enabled=True, adapter_id="fixture-evidence"),
            responsible_reviewer_ids=[8], signoff_ttl_seconds=900),
            merge_gate=dict(trusted_owner_ids=[7]))
        self.backend = Backend()
        self.journal = MemoryJournal()
        self.adapters = {"document": ReferenceDocumentAdapter(self.backend.read, self.backend.publish),
                         "evidence": ReferenceEvidenceAdapter(self.backend.read, self.backend.publish)}
        self.observe = lambda source_id: deepcopy(self.source)
        self.apply = build_controller_apply(self.adapters, self.journal,
            accepted_config=lambda: deepcopy(self.config), clock=lambda: NOW,
            approve=lambda operation, locator: locator == "approved",
            observe_signoff=self.observe)

    def prepare(self, ref=None, actor=7, request_id="request-1", source_id="source-1"):
        ref = ref or reference()
        request = signoff_request(ref, request_id, self.config, NOW, LATER)
        body = signoff_text(request)
        self.source = dict(source_id=source_id, actor_id=actor, created_at=NOW, updated_at=NOW,
            raw_body=body, raw_body_sha256=sha256(body.encode()), status="VERIFIED",
            configuration_sha256=sha256(canonical(self.config)))
        return request

    def write(self, ref=None, locator="approved"):
        ref = ref or reference()
        request = self.prepare(ref) if ref["system"] == "document" else None
        return self.apply(ref, CONTENT, locator, signoff=request, source_id="source-1")

    def test_ac1_both_ports_roundtrip_without_network(self):
        with patch("socket.socket", side_effect=AssertionError("network forbidden")):
            for system in ("document", "evidence"):
                result = self.write(reference(system))
                self.assertEqual("VERIFIED", result["status"])
                self.assertFalse(result["execution_authority"])
                self.assertEqual(reference(system), result["reference"])
            self.assertEqual(["write", "read", "write", "read"], self.backend.calls)

    def test_ac1_default_off_and_disabled_no_requests(self):
        for settings in ({}, {"document_evidence": {"document": {"enabled": False}}}):
            self.config = settings
            result = self.apply(reference(), CONTENT, "approved")
            self.assertEqual("PROVISIONAL", result["status"])
            self.assertTrue(result["reference"]["provisional"])
        self.assertEqual([], self.backend.calls)

    def test_ac2_write_needs_opaque_apply_capability(self):
        request = dict(reference=reference(), operation_id="a" * 64)
        for adapter in self.adapters.values():
            for capability in (None, object(), {"approved": True}):
                with self.assertRaises(ValidationError):
                    adapter.write(request, CONTENT, capability=capability)
        self.assertEqual("VALIDATION_REFUSED", self.write(locator="unapproved")["reason_code"])
        self.assertEqual([], self.backend.calls)

    def test_ac2_retained_intent_precedes_write_and_contains_no_content(self):
        original = self.backend.publish
        seen = []
        def publish(request, content):
            seen.append(True)
            intent = self.journal.operations[request["operation_id"]]
            self.assertEqual("INTENT", intent["status"])
            self.assertNotIn(CONTENT.decode().strip(), str(intent))
            return original(request, content)
        self.adapters["document"]._write = publish
        self.write()
        self.assertEqual([True], seen)
        self.assertEqual("OBSERVED", next(iter(self.journal.operations.values()))["status"])

    def test_ac2_mismatch_unknown_and_restart_never_reissue(self):
        for failure in ("mismatch", "unknown", "unreadable"):
            with self.subTest(failure=failure):
                self.setUp()
                self.backend.failure = failure
                result = self.write()
                self.assertEqual("UNVERIFIED", result["status"])
                self.assertNotIn("private", str(result))
                self.backend.failure = None
                # Rebuild the apply closure, retaining the same protected journal.
                self.apply = build_controller_apply(self.adapters, self.journal,
                    accepted_config=lambda: deepcopy(self.config), clock=lambda: NOW,
                    approve=lambda operation, locator: True, observe_signoff=self.observe)
                request = self.prepare(reference(version=3), request_id="request-2", source_id="source-2")
                result = self.apply(reference(version=3), CONTENT, "approved",
                                    signoff=request, source_id="source-2")
                self.assertEqual("VALIDATION_REFUSED", result["reason_code"])
                self.assertEqual(1, self.backend.calls.count("write"))

    def test_ac2_completed_operation_is_not_reissued(self):
        ref = reference("evidence")
        first = self.write(ref)
        second = self.write(ref)
        self.assertEqual(first, second)
        self.assertEqual(1, self.backend.calls.count("write"))

    def test_document_journal_fences_refuse_without_consuming_signoff(self):
        for status in ("INTENT", "STOPPED"):
            for same_operation in (True, False):
                with self.subTest(status=status, same_operation=same_operation):
                    self.setUp()
                    retained = reference(version=2 if same_operation else 3)
                    identity = operation_id(retained, self.config)
                    scope = sha256(canonical(["document", "fixture-doc"]))
                    self.journal.begin(identity, scope, dict(operation_id=identity,
                        scope=scope, reference=retained, status="INTENT"))
                    if status == "STOPPED":
                        self.journal.finish(identity, "STOPPED", {"status": "UNVERIFIED"})
                    before = deepcopy(self.journal.operations)
                    result = self.write()
                    self.assertEqual("VALIDATION_REFUSED", result["reason_code"])
                    self.assertEqual({}, self.journal.signoffs)
                    self.assertEqual(before, self.journal.operations)
                    self.assertEqual([], self.backend.calls)

    def test_observed_document_replay_does_not_consume_presented_signoff(self):
        first = self.write()
        before = deepcopy(self.journal.signoffs)
        request = self.prepare(request_id="request-2", source_id="source-2")
        replay = self.apply(reference(), CONTENT, "approved",
                            signoff=request, source_id="source-2")
        self.assertEqual(first, replay)
        self.assertEqual(before, self.journal.signoffs)
        self.assertEqual(["write", "read"], self.backend.calls)

    def test_consume_replay_refusal_closes_intent_not_sent(self):
        request = self.prepare()
        self.assertEqual("VERIFIED", self.verify(request)["status"])
        before = deepcopy(self.journal.signoffs)
        result = self.apply(reference(), CONTENT, "approved",
                            signoff=request, source_id="source-1")
        self.assertEqual("VALIDATION_REFUSED", result["reason_code"])
        identity = operation_id(reference(), self.config)
        self.assertEqual("NOT_SENT", self.journal.operations[identity]["status"])
        self.assertEqual(before, self.journal.signoffs)
        self.assertEqual([], self.backend.calls)

    def test_document_adapter_preflight_refusal_preserves_same_signoff_for_retry(self):
        for failure in ("capability", "argument"):
            with self.subTest(failure=failure):
                self.setUp()
                adapter = self.adapters["document"]
                original = adapter.write
                def refuse(request, content, *, capability):
                    if failure == "capability":
                        request["operation_id"] = "0" * 64
                    else:
                        request["reference"]["system"] = "evidence"
                    return original(request, content, capability=capability)
                adapter.write = refuse
                request = self.prepare()
                result = self.apply(reference(), CONTENT, "approved",
                                    signoff=request, source_id="source-1")
                self.assertEqual("VALIDATION_REFUSED", result["reason_code"])
                self.assertEqual({}, self.journal.signoffs)
                self.assertEqual([], self.backend.calls)
                self.assertEqual("NOT_SENT", next(iter(self.journal.operations.values()))["status"])
                adapter.write = original
                result = self.apply(reference(), CONTENT, "approved",
                                    signoff=request, source_id="source-1")
                self.assertEqual("VERIFIED", result["status"])
                self.assertEqual(["write", "read"], self.backend.calls)

    def test_wrong_document_adapter_refused_before_consumption_or_adapter_call(self):
        self.adapters["document"].system = "evidence"
        with patch.object(self.adapters["document"], "write",
                          side_effect=AssertionError("wrong adapter called")) as write:
            result = self.write()
            self.assertEqual("VALIDATION_REFUSED", result["reason_code"])
            write.assert_not_called()
        self.assertEqual({}, self.journal.signoffs)
        self.assertEqual({}, self.journal.operations)
        self.assertEqual([], self.backend.calls)
        self.adapters["document"].system = "document"
        self.assertEqual("VERIFIED", self.write()["status"])

    def test_unconsumed_capability_return_stops_scope_even_with_matching_readback(self):
        for system in ("document", "evidence"):
            for effect in (False, True):
                with self.subTest(system=system, effect=effect):
                    self.setUp()
                    ref = reference(system)
                    # Even pre-existing exact content cannot prove whether this
                    # protocol-violating call performed an effect.
                    self.backend.values[canonical([ref["identity"], ref["revision"]])] = CONTENT
                    def write(request, content, *, capability):
                        if effect:
                            return self.backend.publish(request, content)
                        return {key: request["reference"][key]
                                for key in ("identity", "revision", "digest_sha256")}
                    self.adapters[system].write = write
                    result = self.write(ref)
                    self.assertEqual("UNKNOWN_OUTCOME", result["reason_code"])
                    self.assertEqual("UNVERIFIED", result["status"])
                    self.assertEqual("STOPPED", next(iter(self.journal.operations.values()))["status"])
                    before = list(self.backend.calls)
                    self.assertEqual(["write", "read"] if effect else ["read"], before)
                    self.assertEqual("VALIDATION_REFUSED", self.write(ref)["reason_code"])
                    self.assertEqual(before, self.backend.calls)

    def test_ac2_operation_id_binds_settings_reference_and_content(self):
        ref = reference()
        self.assertEqual(operation_id(ref, self.config), operation_id(deepcopy(ref), deepcopy(self.config)))
        self.assertNotEqual(operation_id(ref, self.config), operation_id(reference(version=3), self.config))
        changed = deepcopy(self.config)
        changed["document_evidence"]["document"]["adapter_id"] = "other"
        self.assertNotEqual(operation_id(ref, self.config), operation_id(ref, changed))

    def test_unconsumed_capability_presend_exception_cannot_reissue_write(self):
        from agentic.document_evidence import PreSendRefused
        for system in ("document", "evidence"):
            with self.subTest(system=system):
                self.setUp()
                ref = reference(system)
                request = self.prepare() if system == "document" else None
                def write(request, content, *, capability):
                    self.backend.publish(request, content)
                    raise PreSendRefused("private adapter diagnostic")
                self.adapters[system].write = write
                first = self.apply(ref, CONTENT, "approved",
                                   signoff=request, source_id="source-1")
                second = self.apply(ref, CONTENT, "approved",
                                    signoff=request, source_id="source-1")
                self.assertEqual(1, self.backend.calls.count("write"))
                self.assertEqual("UNKNOWN_OUTCOME", first["reason_code"])
                self.assertEqual("UNVERIFIED", first["status"])
                self.assertEqual("VALIDATION_REFUSED", second["reason_code"])
                retained = next(iter(self.journal.operations.values()))
                self.assertEqual("STOPPED", retained["status"])
                self.assertEqual(first, retained["result"])
                self.assertNotIn("private", str((first, second, retained)))
                self.assertEqual({}, self.journal.signoffs)

    def verify(self, request, ref=None):
        return verify_signoff(request, "source-1", ref or reference(),
            accepted_config=lambda: deepcopy(self.config), observe=self.observe,
            clock=lambda: NOW, journal=self.journal)

    def test_ac3_owner_and_named_responsible_reviewer(self):
        for actor in (7, 8):
            self.setUp()
            self.assertEqual("VERIFIED", self.verify(self.prepare(actor=actor))["status"])

    def test_ac3_stale_edited_untrusted_replayed_refused(self):
        for failure in ("stale", "edited", "untrusted", "replayed", "text", "future", "config", "digest"):
            with self.subTest(failure=failure):
                self.setUp()
                request = self.prepare()
                ref = reference()
                if failure == "stale": ref = reference(version=3)
                if failure == "edited": self.source["updated_at"] = LATER
                if failure == "untrusted": self.source["actor_id"] = 9
                if failure == "text": self.source["raw_body"] += " "
                if failure == "future": self.source["created_at"] = self.source["updated_at"] = LATER
                if failure == "config": self.source["configuration_sha256"] = "0" * 64
                if failure == "digest": self.source["raw_body_sha256"] = "0" * 64
                if failure == "replayed": self.assertEqual("VERIFIED", self.verify(request)["status"])
                self.assertEqual("UNVERIFIED", self.verify(request, ref)["status"])

    def test_ac3_apply_requires_verified_signoff_exact_revision(self):
        request = self.prepare()
        self.source["updated_at"] = LATER
        result = self.apply(reference(), CONTENT, "approved", signoff=request, source_id="source-1")
        self.assertEqual("UNVERIFIED", result["status"])
        self.assertEqual([], self.backend.calls)

    def test_intent_survives_missing_completion_and_blocks_other_operations(self):
        ref = reference("evidence")
        identity = operation_id(ref, self.config)
        scope = sha256(canonical(["evidence", "fixture-evidence"]))
        self.journal.begin(identity, scope, dict(operation_id=identity, scope=scope,
                                               reference=ref, status="INTENT"))
        self.assertEqual("VALIDATION_REFUSED", self.write(ref)["reason_code"])
        other = deepcopy(ref)
        other["identity"]["uri"] = "urn:awf:evidence:other"
        self.assertEqual("VALIDATION_REFUSED", self.write(other)["reason_code"])
        self.assertEqual([], self.backend.calls)

    def test_capability_cannot_be_reused_by_backend(self):
        saved = []
        original = self.adapters["evidence"].write
        def write(request, content, *, capability):
            saved.append((request, content, capability))
            return original(request, content, capability=capability)
        self.adapters["evidence"].write = write
        self.write(reference("evidence"))
        request, content, capability = saved[0]
        with self.assertRaises(ValidationError):
            original(request, content, capability=capability)
        self.assertEqual(1, self.backend.calls.count("write"))

    def test_journal_refusal_prevents_any_write(self):
        def refuse(*args): raise OSError("protected state unavailable")
        self.journal.begin = refuse
        with self.assertRaises(OSError):
            self.write(reference("evidence"))
        self.assertEqual([], self.backend.calls)

    def test_unknown_write_still_attempts_pinned_readback(self):
        self.backend.failure = "unknown"
        self.assertEqual("UNVERIFIED", self.write(reference("evidence"))["status"])
        self.assertEqual(["write", "read"], self.backend.calls)

    def test_configuration_oserror_returns_only_refusal_code(self):
        for call in (1, 2, 3):
            with self.subTest(call=call):
                self.setUp()
                calls = []
                def config():
                    calls.append(True)
                    if len(calls) == call:
                        raise OSError("private configuration diagnostic")
                    return deepcopy(self.config)
                apply = build_controller_apply(self.adapters, self.journal,
                    accepted_config=config, clock=lambda: NOW,
                    approve=lambda *args: True, observe_signoff=self.observe)
                result = apply(reference("evidence"), CONTENT, "approved")
                self.assertEqual("VALIDATION_REFUSED", result["reason_code"])
                self.assertNotIn("private", str(result))
                self.assertEqual({}, self.journal.operations)
                self.assertEqual([], self.backend.calls)

    def test_journal_begin_oserror_has_only_refusal_code(self):
        for retain_intent in (False, True):
            with self.subTest(retain_intent=retain_intent):
                self.setUp()
                begin = self.journal.begin
                def fail(*args):
                    if retain_intent:
                        begin(*args)
                    raise OSError("private journal admission diagnostic")
                self.journal.begin = fail
                with self.assertRaises(OSError) as caught:
                    self.write(reference("evidence"))
                self.assertEqual(("VALIDATION_REFUSED",), caught.exception.args)
                self.assertTrue(caught.exception.__suppress_context__)
                self.assertNotIn("private", str(self.journal.operations))
                self.assertEqual([], self.backend.calls)
                self.journal.begin = begin
                if retain_intent:
                    self.assertEqual("VALIDATION_REFUSED",
                                     self.write(reference("evidence"))["reason_code"])
                    self.assertEqual([], self.backend.calls)

    def test_journal_finish_oserror_is_coded_and_fenced_before_or_after_write(self):
        for stage in ("preflight", "observed", "unknown"):
            for always_fail in (False, True):
                with self.subTest(stage=stage, always_fail=always_fail):
                    self.setUp()
                    adapter = self.adapters["evidence"]
                    write, finish = adapter.write, self.journal.finish
                    if stage == "preflight":
                        def refuse(request, content, *, capability):
                            request["operation_id"] = "0" * 64
                            return write(request, content, capability=capability)
                        adapter.write = refuse
                    elif stage == "unknown":
                        self.backend.failure = "unknown"
                    calls = []
                    def fail(*args):
                        calls.append(True)
                        if always_fail or len(calls) == 1:
                            raise OSError("private journal completion diagnostic")
                        return finish(*args)
                    self.journal.finish = fail
                    result = self.write(reference("evidence"))
                    expected = "VALIDATION_REFUSED" if stage == "preflight" else "UNKNOWN_OUTCOME"
                    self.assertEqual(expected, result["reason_code"])
                    self.assertEqual("UNVERIFIED", result["status"])
                    retained = next(iter(self.journal.operations.values()))
                    self.assertIn(retained["status"], ("INTENT", "STOPPED"))
                    if retained["status"] == "STOPPED":
                        self.assertEqual(result, retained["result"])
                    self.assertNotIn("private", str((result, retained)))
                    self.journal.finish, adapter.write = finish, write
                    self.backend.failure = None
                    before = list(self.backend.calls)
                    self.assertEqual("VALIDATION_REFUSED",
                                     self.write(reference("evidence"))["reason_code"])
                    self.assertEqual(before, self.backend.calls)
                    self.assertEqual(0 if stage == "preflight" else 1,
                                     self.backend.calls.count("write"))

    def test_approval_rechecked_before_retaining_intent(self):
        decisions = iter([True, False])
        apply = build_controller_apply(self.adapters, self.journal,
            accepted_config=lambda: deepcopy(self.config), clock=lambda: NOW,
            approve=lambda operation, locator: next(decisions), observe_signoff=self.observe)
        self.assertEqual("UNVERIFIED", apply(reference("evidence"), CONTENT, "approved")["status"])
        self.assertEqual([], self.backend.calls)
        self.assertEqual({}, self.journal.operations)

    def test_presend_signoff_refusal_leaves_scope_available(self):
        for failure in ("stale", "edited", "expired", "forged"):
            with self.subTest(failure=failure):
                self.setUp()
                request = self.prepare()
                if failure == "stale":
                    request["reference"]["revision"]["version"] = 1
                if failure == "edited":
                    self.source["updated_at"] = LATER
                if failure == "expired":
                    request["expires_at"] = NOW
                if failure == "forged":
                    self.source["raw_body"] += " forged"
                    self.source["raw_body_sha256"] = sha256(self.source["raw_body"].encode())
                result = self.apply(reference(), CONTENT, "approved",
                                    signoff=request, source_id="source-1")
                self.assertEqual("VALIDATION_REFUSED", result["reason_code"])
                self.assertEqual("UNVERIFIED", result["status"])
                self.assertEqual([], self.backend.calls)
                self.assertEqual({}, self.journal.operations)
                self.assertEqual({}, self.journal.signoffs)
                self.assertEqual("VERIFIED", self.write()["status"])
                self.assertEqual(["write", "read"], self.backend.calls)

    def test_presend_approval_or_config_refusal_leaves_scope_available(self):
        for failure in ("revoked", "config"):
            with self.subTest(failure=failure):
                self.setUp()
                decisions = iter([True, False, True, True])
                reads = iter([self.config, self.config, dict(self.config, changed=True)])
                apply = build_controller_apply(self.adapters, self.journal,
                    accepted_config=(lambda: deepcopy(next(reads))) if failure == "config"
                        else lambda: deepcopy(self.config), clock=lambda: NOW,
                    approve=(lambda operation, locator: next(decisions)) if failure == "revoked"
                        else lambda operation, locator: True, observe_signoff=self.observe)
                result = apply(reference("evidence"), CONTENT, "approved")
                self.assertEqual("VALIDATION_REFUSED", result["reason_code"])
                self.assertEqual([], self.backend.calls)
                self.assertEqual({}, self.journal.operations)
                self.assertEqual("VERIFIED", self.write(reference("evidence"))["status"])

    def test_revoked_document_approval_allows_later_valid_signoff(self):
        decisions = iter([True, False, True, True])
        apply = build_controller_apply(self.adapters, self.journal,
            accepted_config=lambda: deepcopy(self.config), clock=lambda: NOW,
            approve=lambda operation, locator: next(decisions), observe_signoff=self.observe)
        request = self.prepare()
        result = apply(reference(), CONTENT, "approved", signoff=request, source_id="source-1")
        self.assertEqual("VALIDATION_REFUSED", result["reason_code"])
        self.assertEqual([], self.backend.calls)
        self.assertEqual({}, self.journal.operations)
        request = self.prepare(request_id="request-2", source_id="source-2")
        result = apply(reference(), CONTENT, "approved", signoff=request, source_id="source-2")
        self.assertEqual("VERIFIED", result["status"])
        self.assertEqual(["write", "read"], self.backend.calls)

    def test_signoff_expiring_during_observation_refused(self):
        request = self.prepare()
        times = iter([NOW, LATER])
        result = verify_signoff(request, "source-1", reference(),
            accepted_config=lambda: deepcopy(self.config), observe=self.observe,
            clock=lambda: next(times), journal=self.journal)
        self.assertEqual("UNVERIFIED", result["status"])
        self.assertEqual({}, self.journal.signoffs)

    def test_final_checks_do_not_consume_signoff(self):
        for failure in ("revoked", "expired", "config"):
            with self.subTest(failure=failure):
                self.setUp()
                request = self.prepare()
                decisions = iter([True, failure != "revoked"])
                times = iter([NOW, NOW, LATER if failure == "expired" else NOW])
                configs = iter([self.config] * 4 + [dict(self.config, changed=True)])
                apply = build_controller_apply(self.adapters, self.journal,
                    accepted_config=(lambda: deepcopy(next(configs))) if failure == "config"
                        else lambda: deepcopy(self.config), clock=lambda: next(times),
                    approve=lambda operation, locator: next(decisions), observe_signoff=self.observe)
                result = apply(reference(), CONTENT, "approved", signoff=request, source_id="source-1")
                self.assertEqual("VALIDATION_REFUSED", result["reason_code"])
                self.assertEqual({}, self.journal.operations)
                self.assertEqual({}, self.journal.signoffs)
                self.assertEqual([], self.backend.calls)
                # A fresh system-clock observation inside the original window,
                # with approval restored, can use the exact same request/source.
                result = self.apply(reference(), CONTENT, "approved", signoff=request, source_id="source-1")
                self.assertEqual("VERIFIED", result["status"])
                result = self.apply(reference(), CONTENT, "approved", signoff=request, source_id="source-1")
                self.assertEqual("VERIFIED", result["status"])
                self.assertEqual(["write", "read"], self.backend.calls)

    def test_adapter_presend_refusal_closes_intent_without_fence(self):
        for failure in ("capability", "argument"):
            with self.subTest(failure=failure):
                self.setUp()
                adapter = self.adapters["evidence"]
                original = adapter.write
                def refuse(request, content, *, capability):
                    if failure == "capability":
                        request["operation_id"] = "0" * 64
                    else:
                        request["reference"]["system"] = "document"
                    return original(request, content, capability=capability)
                adapter.write = refuse
                result = self.write(reference("evidence"))
                self.assertEqual("VALIDATION_REFUSED", result["reason_code"])
                self.assertEqual([], self.backend.calls)
                retained = next(iter(self.journal.operations.values()))
                self.assertEqual("NOT_SENT", retained["status"])
                adapter.write = original
                self.assertEqual("VERIFIED", self.write(reference("evidence"))["status"])
                self.assertEqual(["write", "read"], self.backend.calls)

    def test_typed_refusal_after_effect_is_unknown_and_never_reissued(self):
        from agentic.document_evidence import PreSendRefused
        original = self.backend.publish
        def publish(request, content):
            original(request, content)
            raise PreSendRefused("private backend diagnostic")
        self.adapters["evidence"]._write = publish
        result = self.write(reference("evidence"))
        self.assertEqual("UNKNOWN_OUTCOME", result["reason_code"])
        self.assertNotIn("private", str(result))
        self.assertEqual(["write", "read"], self.backend.calls)
        self.assertEqual("STOPPED", next(iter(self.journal.operations.values()))["status"])
        self.assertEqual("VALIDATION_REFUSED", self.write(reference("evidence"))["reason_code"])
        self.assertEqual(["write", "read"], self.backend.calls)

    def test_apply_uses_verified_expiry_despite_caller_mutation(self):
        request = self.prepare()
        def observe(source_id):
            request["expires_at"] = "2026-12-03T12:10:00Z"
            return deepcopy(self.source)
        times = iter([NOW, NOW, LATER])
        apply = build_controller_apply(self.adapters, self.journal,
            accepted_config=lambda: deepcopy(self.config), clock=lambda: next(times),
            approve=lambda operation, locator: True, observe_signoff=observe)
        result = apply(reference(), CONTENT, "approved", signoff=request, source_id="source-1")
        self.assertEqual("UNVERIFIED", result["status"])
        self.assertEqual([], self.backend.calls)

    def test_provider_receipt_is_not_readback_and_must_match(self):
        original = self.backend.publish
        def publish(request, content):
            receipt = original(request, content)
            receipt["digest_sha256"] = "0" * 64
            return receipt
        self.adapters["evidence"]._write = publish
        result = self.write(reference("evidence"))
        self.assertEqual("UNVERIFIED", result["status"])
        self.assertEqual(["write", "read"], self.backend.calls)

    def test_signoff_rechecks_policy_and_retains_verified_observation(self):
        request = self.prepare()
        self.assertEqual("VERIFIED", self.verify(request)["status"])
        evidence = next(iter(self.journal.signoffs.values()))
        self.assertEqual(request, evidence["request"])
        self.assertEqual(self.source, evidence["source"])
        self.setUp()
        request = self.prepare()
        def observe(source_id):
            self.config["merge_gate"]["trusted_owner_ids"] = []
            return deepcopy(self.source)
        self.observe = observe
        self.assertEqual("UNVERIFIED", self.verify(request)["status"])

    def test_closed_schemas_and_default_settings(self):
        from agentic.contracts import Contracts
        from agentic.document_evidence import settings
        contracts = Contracts(Path(__file__).resolve().parents[1] / "schemas")
        options = settings({})
        self.assertFalse(options["document"]["enabled"])
        self.assertFalse(options["evidence"]["enabled"])
        contracts.validate("document-evidence-settings", options)
        bad = dict(options, site="refused")
        with self.assertRaises(ValidationError):
            contracts.validate("document-evidence-settings", bad)
        with self.assertRaises(ValidationError):
            settings({"document_evidence": {"document": {"enabled": True}}})

    def test_ac4_evidence_readback_hash_mismatch(self):
        self.backend.failure = "mismatch"
        self.assertEqual("UNVERIFIED", self.write(reference("evidence"))["status"])
        self.assertEqual(["write", "read"], self.backend.calls)

    def test_offline_provisional_explicit_adoption(self):
        from agentic.references import adopt, verify
        record = provisional(reference(), "local-1")
        self.assertEqual("PROVISIONAL_UNADOPTED", verify(record, self.backend.read)["reason_code"])
        self.assertEqual([], self.backend.calls)
        adopted = adopt(record, reference()["identity"], reference())
        self.backend.values[canonical([reference()["identity"], reference()["revision"]])] = CONTENT
        self.assertEqual("VERIFIED", read_reference(adopted, self.adapters, self.config)["status"])

    def test_ac5_no_adapter_constructed_or_called_when_off(self):
        def forbidden(*args): raise AssertionError("adapter access while off")
        self.config = {}
        apply = build_controller_apply({}, self.journal, accepted_config=lambda: {},
            clock=forbidden, approve=forbidden, observe_signoff=forbidden)
        self.assertEqual("PROVISIONAL", apply(reference(), CONTENT, None)["status"])
        self.assertEqual("UNVERIFIED", read_reference(reference(), {}, {})["status"])

    def test_credentials_refused_by_existing_shared_grammar(self):
        from agentic.document_evidence import validate_metadata
        validate_metadata({"ordinary": ["task-record", "risk-tier"]})
        for prefix in ("", " ", "(", ":"):
            for token in ("gh" + "p_" + "a" * 30, "github_" + "pat_" + "b" * 30,
                          "sk" + "-" + "c" * 30, "xox" + "b-" + "d" * 30):
                with self.subTest(prefix=prefix, token=token[:3]):
                    with self.assertRaises(ValidationError):
                        validate_metadata({"nested": [prefix + token]})


if __name__ == "__main__":
    unittest.main()
