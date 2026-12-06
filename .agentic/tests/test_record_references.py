"""Additive reference bindings preserve legacy records and block unread sources."""
from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import patch

import source_only
from agentic import ValidationError
from agentic.canonical import canonical, load, sha256
from agentic.authorization import make_request, render_request
from agentic.closeout import render_markdown, validate_closeout, require_jira_reconciliation_before_counts
from agentic.digest import render
from agentic.lifecycle import definition, transition
from agentic.gates import evaluate
from agentic.review_completion import validate_ready_gate_completion
from agentic.references import git_digest
import test_review_policy as fixture
import test_integration_queue as queue_fixture
import test_integration_queue_closeout as closeout_fixture

ROOT = Path(__file__).resolve().parents[2]


def reference(content):
    digest = sha256(content)
    return dict(system="evidence", identity={"uri": "urn:awf:evidence:record"},
                revision={"sha256": digest}, digest_sha256=digest,
                retrieved_at=fixture.NOW, observer="fixture-observer",
                provisional=False, execution_authority=False)


def state_reference(state):
    item = reference(b"unused")
    revision = dict(commit=state["head_sha"], tree=state["tree_sha"])
    item.update(system="git", identity={"repository": "example/project"},
                revision=revision, digest_sha256=git_digest(revision))
    return item


class RecordReferenceTests(unittest.TestCase):
    setUpClass = classmethod(fixture.Fixture.setUpClass.__func__)

    def setUp(self):
        fixture.DigestTests.setUp(self)
        fixture.bind_review_admission(self.bundle)
        self.gate = evaluate(self.config, definition(), self.bundle, self.contracts, fixture.NOW)
        worker = fixture.Fixture(methodName="runTest")
        worker.setUpClass()
        worker.setUp()
        self.addCleanup(worker.doCleanups)
        self.ready_gate = worker.gate()
        self.artifact = worker.bundle["review_round_receipts"][0]["result_json"].encode("utf-8")
        self.state = fixture.DigestTests.state(self)
        self.closeout = load(ROOT / ".agentic/templates/closeout-record.yaml")["record"]
        self.closeout.update(binding=deepcopy(self.bundle["critic"]["binding"]),
            reviewed_head_sha="b" * 40, base_sha="c" * 40,
            merge_commit_sha="d" * 40, merge_tree_sha="e" * 40,
            bound_files=[dict(path="/".join(("src", "example.py")), blob_sha="f" * 40,
                              sha256=sha256(self.artifact))])
        self.closeout.pop("references", None)

    def reader(self, item):
        return dict(identity=item["identity"], revision=item["revision"],
                    content=item["revision"] if item["system"] == "git" else self.artifact)

    def validate_closeout(self, value, reader=None):
        def git(repository, *args, binary=False):
            if args[0] == "rev-parse":
                return value["merge_tree_sha"]
            if args[0] == "ls-tree":
                item = value["bound_files"][0]
                return ("100644 blob " + item["blob_sha"] + "\t" + item["path"]).encode() + b"\0"
            return self.artifact
        def kind(repository, value, field):
            return "tree" if field == "merge_tree_sha" else "blob" if field.startswith("blob for") else "commit"
        with patch("agentic.closeout.git", side_effect=git), \
                patch("agentic.closeout.object_exists", side_effect=kind), \
                patch("agentic.closeout.validate_relationship", return_value="merge_commit"):
            return validate_closeout(value, ROOT, self.contracts, reference_reader=reader)

    def test_matching_references_pass_and_never_grant_authority(self):
        self.state.update(head_sha=self.ready_gate["candidate"]["head_sha"],
                          tree_sha=self.ready_gate["candidate"]["head_tree_sha"],
                          base_sha=self.ready_gate["candidate"]["target_base_sha"])
        self.closeout["references"] = [reference(self.artifact)]
        self.ready_gate["references"] = [reference(self.artifact)]
        self.state["references"] = [state_reference(self.state)]
        self.contracts.validate("closeout-record", self.closeout)
        self.contracts.validate("final-gate", self.ready_gate)
        self.contracts.validate("comment-digest-input", self.state)
        report = self.validate_closeout(self.closeout, self.reader)
        self.assertEqual("VALID", report["status"])
        self.assertIs(False, report["execution_authority"])
        validate_ready_gate_completion(self.ready_gate, reference_reader=self.reader)
        request = make_request(self.ready_gate, self.contracts, fixture.NOW, reference_reader=self.reader)
        self.assertEqual(self.ready_gate["record_id"], request["gate_id"])
        self.assertEqual("READY_FOR_OWNER_AUTHORIZATION", transition("FINAL_REVIEW", "FINAL_GATE_PASSED",
            dict(final_gate=self.ready_gate, derived_gate_ready=True, requirements_current=True,
                 final_gate_current=True), reference_reader=self.reader))
        body = render(self.state, gate=self.ready_gate, reference_reader=self.reader)
        self.assertIn(self.state["references"][0]["digest_sha256"], body)
        self.assertIs(False, self.ready_gate["execution_authority"])

    def test_existing_consumers_refuse_unverified_references_without_new_arguments(self):
        # RED on the prior head: its gate guard silently ignores citations.
        self.ready_gate["references"] = [reference(self.artifact)]
        with self.assertRaisesRegex(ValidationError, "UNVERIFIED"):
            validate_ready_gate_completion(self.ready_gate)

    def test_cited_gate_binds_every_displayed_candidate_field_in_both_statuses(self):
        for conclusion in ("NOT_READY", "READY_FOR_OWNER_AUTHORIZATION"):
            gate = deepcopy(self.ready_gate)
            gate.update(conclusion=conclusion, references=[reference(self.artifact)])
            candidate = gate["candidate"]
            current = dict(self.state, head_sha=candidate["head_sha"],
                tree_sha=candidate["head_tree_sha"], base_sha=candidate["target_base_sha"],
                pr_number=candidate["pr_number"], repository=candidate["repository"],
                risk_tier=gate["risk_tier"])
            self.contracts.validate("final-gate", gate)
            self.assertIn("Reference:", render(current, gate=gate, reference_reader=self.reader))
            changes = dict(head_sha="f" * 40, tree_sha="f" * 40, base_sha="f" * 40,
                           pr_number=99, repository="other/project", risk_tier=3)
            for field, value in changes.items():
                for missing in (False, True) if field != "repository" else (False,):
                    changed = deepcopy(current)
                    if missing:
                        changed.pop(field)
                    else:
                        changed[field] = value
                    calls = []
                    def reader(item):
                        calls.append(item)
                        return self.reader(item)
                    with self.subTest(conclusion=conclusion, field=field, missing=missing):
                        with self.assertRaises(ValidationError):
                            render(changed, gate=gate, reference_reader=reader)
                        self.assertEqual([], calls)

    def test_matching_cited_gate_preserves_output_bytes_for_both_statuses(self):
        from agentic.digest import footer
        from agentic.references import citation_lines
        for conclusion in ("NOT_READY", "READY_FOR_OWNER_AUTHORIZATION"):
            gate = deepcopy(self.ready_gate)
            gate["conclusion"] = conclusion
            candidate = gate["candidate"]
            current = dict(self.state, head_sha=candidate["head_sha"],
                tree_sha=candidate["head_tree_sha"], base_sha=candidate["target_base_sha"])
            legacy = render(current, gate=gate)
            gate["references"] = [reference(self.artifact)]
            expected = legacy.replace("\n\n" + footer(),
                "\n" + "\n".join(citation_lines(gate)) + "\n\n" + footer())
            with self.subTest(conclusion=conclusion):
                self.assertEqual(expected, render(current, gate=gate, reference_reader=self.reader))

    def test_authorization_refuses_every_candidate_mismatch_with_cited_gate(self):
        from agentic.authorization import verify_record
        (state, bundle, gate, request, authorization, delta, config, contracts,
         registry, delta_registry, mode_registry) = queue_fixture.trusted_readiness()
        content = bundle["review_round_receipts"][0]["result_json"].encode("utf-8")
        gate["references"] = [reference(content)]
        reader = lambda item: dict(identity=item["identity"], revision=item["revision"], content=content)
        request = make_request(gate, contracts, queue_fixture.GATE_NOW, reference_reader=reader)
        for key in ("request_id", "gate_id", "gate_hash", "candidate", "binding", "expires_at"):
            authorization[key] = deepcopy(request[key])
        for conclusion in ("NOT_READY", "READY_FOR_OWNER_AUTHORIZATION"):
            cited = dict(gate, conclusion=conclusion)
            for field, value in gate["candidate"].items():
                changed = deepcopy(request)
                changed["candidate"][field] = value + 1 if type(value) is int else (
                    "f" * len(value) if field.endswith(("sha", "sha256")) else
                    {"host": "https://other.example", "repository": "other/project",
                     "target_base_branch": "other", "merge_method": "rebase"}[field])
                signed = deepcopy(authorization)
                signed["candidate"] = deepcopy(changed["candidate"])
                reason = ("Gate/request candidate or policy mismatch" if conclusion ==
                          "READY_FOR_OWNER_AUTHORIZATION" else "Final gate is not ready")
                with self.subTest(conclusion=conclusion, field=field), self.assertRaisesRegex(ValidationError, reason):
                    verify_record(signed, changed, cited, config, contracts,
                        queue_fixture.GATE_NOW, reference_reader=reader)

    def test_queue_refuses_cited_gate_with_changed_header_candidate_fields(self):
        (state, bundle, gate, request, authorization, delta, config, contracts,
         registry, delta_registry, mode_registry) = queue_fixture.trusted_readiness()
        content = bundle["review_round_receipts"][0]["result_json"].encode("utf-8")
        gate["references"] = [reference(content)]
        reader = lambda item: dict(identity=item["identity"], revision=item["revision"], content=content)
        for conclusion in ("NOT_READY", "READY_FOR_OWNER_AUTHORIZATION"):
            for field, value in dict(head_sha="f" * 40, head_tree_sha="f" * 40,
                    target_base_sha="f" * 40, pr_number=99, repository="other/project", risk_tier=3).items():
                changed = deepcopy(gate)
                changed["conclusion"] = conclusion
                if field == "risk_tier":
                    changed[field] = value
                else:
                    changed["candidate"][field] = value
                result = queue_fixture.integration_status(state, 7, bundle, changed,
                    request, authorization, delta, config=config, contracts=contracts,
                    posting_collector_registry=registry, delta_review_observer_registry=delta_registry,
                    mode_observer_registry=mode_registry, now=queue_fixture.GATE_NOW,
                    reference_reader=reader)
                with self.subTest(conclusion=conclusion, field=field):
                    self.assertEqual("pending", result["status"])
                    self.assertIn("does not match current framework evaluation", result["reason"])

    def test_closeout_refuses_changed_candidate_under_old_authenticated_record(self):
        case = closeout_fixture.IntegrationQueueCloseoutTests(methodName="runTest")
        case.setUpClass()
        self.addCleanup(case.tearDownClass)
        record = case.record()
        record["references"] = [reference(b"value = 2\n")]
        arguments = case.gate(record, case.reconciliation(), return_args=True)
        reader = lambda item: dict(identity=item["identity"], revision=item["revision"], content=b"value = 2\n")
        for field, value in dict(pr_number=99, reviewed_head_sha="f" * 40, base_sha="f" * 40,
                merge_commit_sha="f" * 40, merge_tree_sha="f" * 40,
                gate_record_id="10000000-0000-0000-0000-000000000099", repository_id=999).items():
            changed = deepcopy(record)
            if field == "repository_id":
                changed["binding"][field] = value
            else:
                changed[field] = value
            with self.subTest(field=field), self.assertRaises(ValidationError):
                require_jira_reconciliation_before_counts(**dict(arguments, closeout_record=changed),
                    reference_reader=reader)

    def test_stale_not_ready_gate_citation_refuses_each_new_candidate_component(self):
        gate = deepcopy(self.ready_gate)
        gate["conclusion"] = "NOT_READY"
        gate["references"] = [reference(self.artifact)]
        candidate = gate["candidate"]
        current = dict(self.state, head_sha=candidate["head_sha"], tree_sha=candidate["head_tree_sha"],
                       base_sha=candidate["target_base_sha"])
        self.assertIn("Reference:", render(current, gate=gate, reference_reader=self.reader))
        for field in ("head_sha", "tree_sha"):
            changed = dict(current, **{field: "f" * 40})
            with self.subTest(field=field), self.assertRaises(ValidationError):
                render(changed, gate=gate, reference_reader=self.reader)

    def test_closeout_uses_the_verified_snapshot_after_reader_replacement(self):
        self.closeout["references"] = [reference(self.artifact)]
        expected = render_markdown(deepcopy(self.closeout), reference_reader=self.reader)
        def replace_caller(item):
            self.closeout["merge_commit_sha"] = "a" * 40
            self.closeout["references"][0]["identity"] = {"uri": "urn:awf:evidence:unread"}
            return self.reader(item)
        self.assertEqual(expected, render_markdown(self.closeout, reference_reader=replace_caller))

    def test_authorization_uses_gate_snapshot_after_reader_replacement(self):
        self.ready_gate["references"] = [reference(self.artifact)]
        expected_candidate = deepcopy(self.ready_gate["candidate"])
        def replace_caller(item):
            self.ready_gate["candidate"]["head_sha"] = "f" * 40
            return self.reader(item)
        request = make_request(self.ready_gate, self.contracts, fixture.NOW, reference_reader=replace_caller)
        self.assertEqual(expected_candidate, request["candidate"])

    def test_mismatched_existing_digest_binding_is_refused(self):
        for name, value in (("closeout-record", self.closeout), ("final-gate", self.ready_gate)):
            with self.subTest(record=name):
                value["references"] = [reference(b"Different artifact\n")]
                with self.assertRaises(ValidationError):
                    self.contracts.validate(name, value)

    def test_closeout_git_reference_preserves_the_merge_pair(self):
        item = reference(b"unused")
        revision = dict(commit=self.closeout["merge_commit_sha"], tree=self.closeout["merge_tree_sha"])
        item.update(system="git", identity={"repository": "/".join(("example", "project"))},
                    revision=revision, digest_sha256=git_digest(revision))
        self.closeout["references"] = [item]
        reader = lambda value: dict(identity=value["identity"], revision=value["revision"], content=value["revision"])
        self.assertEqual("VALID", self.validate_closeout(self.closeout, reader)["status"])
        item["revision"] = dict(revision, commit="a" * 40)
        item["digest_sha256"] = git_digest(item["revision"])
        with self.assertRaises(ValidationError):
            self.contracts.validate("closeout-record", self.closeout)

    def test_queue_readiness_verifies_citations_and_preserves_legacy_outcome(self):
        case = queue_fixture.IntegrationQueueTests(methodName="runTest")
        case.setUp()
        self.addCleanup(case.doCleanups)
        (state, bundle, gate, request, authorization, delta, config, contracts,
         registry, delta_registry, mode_registry) = queue_fixture.trusted_readiness()
        options = dict(config=config, contracts=contracts, posting_collector_registry=registry,
            delta_review_observer_registry=delta_registry, mode_observer_registry=mode_registry,
            now=queue_fixture.GATE_NOW)
        def consume(reader):
            return queue_fixture.integration_status(state, 7, bundle, gate, request, authorization,
                delta, reference_reader=reader, **options)
        legacy = consume(lambda value: self.fail("Legacy queue must not invoke the reference reader"))
        self.assertEqual("success", legacy["status"])
        content = bundle["review_round_receipts"][0]["result_json"].encode("utf-8")
        gate["references"] = [reference(content)]
        reader = lambda value: dict(identity=value["identity"], revision=value["revision"], content=content)
        request = make_request(gate, contracts, queue_fixture.GATE_NOW, reference_reader=reader)
        for key in ("schema_version", "request_id", "gate_id", "gate_hash", "candidate", "binding", "expires_at"):
            authorization[key] = deepcopy(request[key])
        raw = render_request(request)
        authorization["source"].update(raw_body=raw, raw_body_sha256=sha256(raw.encode("utf-8")))
        self.assertEqual(legacy, consume(reader))
        for unavailable in (None, lambda value: None):
            result = consume(unavailable)
            self.assertEqual("pending", result["status"])
            self.assertIn("UNVERIFIED", result["reason"])

    def test_unverified_and_missing_reader_block_every_consuming_step(self):
        self.closeout["references"] = [reference(self.artifact)]
        self.ready_gate["references"] = [reference(self.artifact)]
        self.state["references"] = [state_reference(self.state)]
        for reader in (None, lambda item: None, lambda item: dict(self.reader(item), content=b"changed")):
            for consume in (lambda: self.validate_closeout(self.closeout, reader),
                            lambda: render_markdown(self.closeout, reference_reader=reader),
                            lambda: validate_ready_gate_completion(self.ready_gate, reference_reader=reader),
                            lambda: make_request(self.ready_gate, self.contracts, fixture.NOW, reference_reader=reader),
                            lambda: render(self.state, reference_reader=reader),
                            lambda: render(fixture.DigestTests.state(self), gate=self.ready_gate, reference_reader=reader),
                            lambda: transition("FINAL_REVIEW", "FINAL_GATE_PASSED",
                                dict(final_gate=self.ready_gate, derived_gate_ready=True, requirements_current=True,
                                     final_gate_current=True), reference_reader=reader)):
                with self.subTest(reader=reader, consume=consume), self.assertRaises(ValidationError):
                    consume()

    def test_post_merge_counts_require_verified_closeout_references(self):
        case = closeout_fixture.IntegrationQueueCloseoutTests(methodName="runTest")
        case.setUpClass()
        self.addCleanup(case.tearDownClass)
        record = case.record()
        arguments = case.gate(record, case.reconciliation(), return_args=True)
        legacy = require_jira_reconciliation_before_counts(**arguments,
            reference_reader=lambda value: self.fail("Legacy counts must not read references"))
        content = b"value = 2\n"
        record["references"] = [reference(content)]
        reader = lambda value: dict(identity=value["identity"], revision=value["revision"], content=content)
        accepted = require_jira_reconciliation_before_counts(**arguments, reference_reader=reader)
        for field in ("status", "count_allowed", "jira_reconciled", "ticket", "pr_number",
                      "reviewed_head_sha", "merge_commit_sha", "closeout_validation", "execution_authority"):
            self.assertEqual(legacy[field], accepted[field])
        self.assertIs(False, accepted["execution_authority"])
        for unavailable in (None, lambda value: None):
            with self.assertRaisesRegex(ValidationError, "UNVERIFIED"):
                require_jira_reconciliation_before_counts(**arguments, reference_reader=unavailable)

    def test_references_cannot_grant_authority_or_omit_required_fields(self):
        for name, value in (("closeout-record", self.closeout), ("final-gate", self.ready_gate),
                            ("comment-digest-input", self.state)):
            for field in ("execution_authority", "revision", "digest_sha256"):
                with self.subTest(record=name, field=field):
                    item = reference(self.artifact)
                    if field == "execution_authority":
                        item[field] = True
                    else:
                        del item[field]
                    value["references"] = [item]
                    with self.assertRaises(ValidationError):
                        self.contracts.validate(name, value)

    def test_legacy_outputs_match_existing_golden_and_ignore_reader(self):
        reader = lambda item: self.fail("legacy records must not invoke a reader")
        finding = fixture.Fixture.finding(self, "F1", "MAJOR", {"criterion_id": "AC1"})
        body = render(self.state, audience="jira", gate=self.gate, findings=[finding],
            validation=self.bundle["worker"]["validation"], ci=self.bundle["ci"]["checks"],
            reviewer={"engine": "codex", "run_id": "r-1"}, reference_reader=reader)
        self.assertEqual((ROOT / ".agentic/examples/digest-jira.md").read_text(encoding="utf-8"), body)
        self.assertEqual(self.validate_closeout(self.closeout), self.validate_closeout(self.closeout, reader))
        self.assertEqual(render_markdown(self.closeout), render_markdown(self.closeout, reference_reader=reader))
        legacy_form = load(ROOT / ".agentic/templates/closeout-record.yaml")["record"]
        legacy_form.pop("references", None)
        self.assertEqual("933178017b50b2b1facb26bba8a30b96a36b78eb67fb34cdcab801b9c530f0c6",
                         sha256(render_markdown(legacy_form).encode("utf-8")))
        self.assertEqual("028754501f494a43c9a59e436e55e847d8fe2e571c8a0f94ae96d50a651b052f",
                         sha256(canonical(self.validate_closeout(self.closeout))))
        self.assertEqual(validate_ready_gate_completion(self.ready_gate),
                         validate_ready_gate_completion(self.ready_gate, reference_reader=reader))


class CommentReferenceBindingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from agentic.contracts import Contracts
        cls.contracts = Contracts(ROOT / ".agentic/schemas")

    def setUp(self):
        self.state = dict(ticket="EX-1", awf_state="MERGED", pr_number=7,
            head_sha="b" * 40, base_sha="c" * 40, tree_sha="e" * 40, risk_tier=2)
        self.item = dict(system="git", identity={"repository": "example/project"},
            revision=dict(commit=self.state["head_sha"], tree=self.state["tree_sha"]),
            retrieved_at=fixture.NOW, observer="fixture-observer", provisional=False,
            execution_authority=False)
        self.item["digest_sha256"] = git_digest(self.item["revision"])
        self.state["references"] = [self.item]

    def reader(self, item):
        return dict(identity=item.get("adopted_key", item["identity"]),
                    revision=item["revision"], content=item["revision"])

    def assert_refused(self):
        with self.assertRaises(ValidationError):
            self.contracts.validate("comment-digest-input", self.state)
        with self.assertRaises(ValidationError):
            render(self.state, audience="jira", reference_reader=self.reader)

    def test_reader_replacement_cannot_change_verified_citation_or_header(self):
        expected = render(deepcopy(self.state), audience="jira", reference_reader=self.reader)
        calls = []
        def replace_caller(item):
            calls.append(deepcopy(item))
            self.item["revision"] = dict(commit="c" * 40, tree="d" * 40)
            self.item["digest_sha256"] = git_digest(self.item["revision"])
            self.state.update(head_sha="c" * 40, tree_sha="d" * 40)
            return self.reader(item)
        self.assertEqual(expected, render(self.state, audience="jira", reference_reader=replace_caller))
        self.assertEqual(1, len(calls))
        self.assertEqual("b" * 40, calls[0]["revision"]["commit"])

    def test_valid_citations_preserve_the_existing_golden_bytes(self):
        expected = (ROOT / ".agentic/examples/digest-jira-references.md").read_text(encoding="utf-8")
        self.assertEqual(expected, render(self.state, audience="jira", reference_reader=self.reader))

    def test_token_segment_is_refused_before_reader_and_citation_rendering(self):
        from agentic.references import citation_lines
        self.item["identity"]["repository"] = "example/" + "".join(("gh", "p_", "x" * 36))
        calls = []
        def reader(item):
            calls.append(item)
            return self.reader(item)
        with self.assertRaises(ValidationError):
            render(self.state, audience="jira", reference_reader=reader)
        self.assertEqual([], calls)
        with self.assertRaises(ValidationError):
            citation_lines(self.state)

    def test_reviewer_reproduction_refuses_another_commit_and_repository(self):
        self.item.update(identity={"repository": "other/repo"},
                         revision={"commit": "a" * 40, "tree": "9" * 40})
        self.item["digest_sha256"] = git_digest(self.item["revision"])
        self.assert_refused()

    def test_each_git_revision_component_must_match_and_be_present(self):
        for key, field in (("commit", "head_sha"), ("tree", "tree_sha")):
            with self.subTest(component=key):
                original = self.item["revision"][key]
                self.item["revision"][key] = "a" * 40
                self.item["digest_sha256"] = git_digest(self.item["revision"])
                self.assert_refused()
                self.item["revision"][key] = original
                self.item["digest_sha256"] = git_digest(self.item["revision"])
                saved = self.state.pop(field)
                self.assert_refused()
                self.state[field] = saved

    def test_matching_git_reference_passes_with_optional_repository_binding(self):
        for bound in (False, True):
            with self.subTest(repository_bound=bound):
                if bound:
                    self.state["repository"] = self.item["identity"]["repository"]
                self.contracts.validate("comment-digest-input", self.state)
                body = render(self.state, reference_reader=self.reader)
                self.assertIn(self.item["digest_sha256"], body)
                self.assertIs(False, self.item["execution_authority"])

    def test_repository_binding_uses_adopted_native_identity(self):
        self.state["repository"] = "example/project"
        self.item["identity"] = {"repository": "other/repo"}
        self.assert_refused()
        self.item.update(provisional=True,
            identity={"provisional_id": "urn:awf:provisional:git-example"},
            adopted_key={"repository": self.state["repository"]})
        self.contracts.validate("comment-digest-input", self.state)
        self.assertIn(self.item["digest_sha256"], render(self.state, reference_reader=self.reader))
        self.item["adopted_key"]["repository"] = "other/repo"
        self.assert_refused()

    def test_non_git_references_without_existing_input_bindings_refuse(self):
        from test_revision_references import fixtures
        records, _ = fixtures()
        for system in ("document", "evidence", "awf_state"):
            with self.subTest(system=system):
                self.state["references"] = [records[system]]
                self.assert_refused()

    def test_jira_reference_binds_the_existing_ticket_key(self):
        from test_revision_references import fixtures
        records, content = fixtures()
        item = records["jira"]
        self.state["references"] = [item]
        reader = lambda value: dict(identity=value.get("adopted_key", value["identity"]),
            revision=value["revision"], content=content["jira"])
        for adopted in (False, True):
            with self.subTest(adopted=adopted):
                if adopted:
                    item.update(provisional=True,
                        adopted_key=deepcopy(item["identity"]),
                        identity={"provisional_id": "urn:awf:provisional:jira-example"})
                self.contracts.validate("comment-digest-input", self.state)
                self.assertIn(item["digest_sha256"], render(self.state, reference_reader=reader))
                self.state["ticket"] = "EX-2"
                self.assert_refused()
                self.state["ticket"] = "EX-1"


class ReferenceTemplateTests(unittest.TestCase):
    def test_all_reference_drafts_explain_optional_placeholders_outside_record(self):
        for name in ("closeout-record", "final-gate", "comment-digest-input"):
            with self.subTest(template=name):
                draft = load(ROOT / (".agentic/templates/" + name + ".yaml"))
                self.assertIn("Optional references:", draft["instructions"])
                self.assertIn("remove the references field", draft["instructions"])
                self.assertIn("existing bindings", draft["instructions"])
                self.assertNotIn("instructions", draft["record"])

    def test_closeout_template_can_be_filled_without_stripping_references(self):
        from agentic.contracts import Contracts
        record = load(ROOT / ".agentic/templates/closeout-record.yaml")["record"]
        revision = dict(commit=record["merge_commit_sha"], tree=record["merge_tree_sha"])
        item = state_reference(dict(head_sha=revision["commit"], tree_sha=revision["tree"]))
        record["references"] = [item]
        Contracts(ROOT / ".agentic/schemas").validate("closeout-record", record)
        reader = lambda value: dict(identity=value["identity"], revision=value["revision"],
                                    content=value["revision"])
        self.assertIn(item["digest_sha256"], render_markdown(record, reference_reader=reader))


if __name__ == "__main__":
    unittest.main()
