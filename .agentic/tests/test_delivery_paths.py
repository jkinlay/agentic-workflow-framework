"""AWF-322 delivery intake and read-only terminal verification regressions."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_only
from agentic import ValidationError
from agentic.canonical import canonical, fingerprint, load
from agentic.contracts import Contracts
from agentic.closeout import validate_closeout
from agentic.gates import evaluate, evaluate_delivery_final_gate
from agentic.delivery import validate_intake_contract
from agentic.jira_lifecycle import closing_comment, planned_write
from agentic.lifecycle import JIRA_WRITES
from agentic.references import content_digest
from test_revision_references import fixtures, NOW
from delivery_authorization_fixture import DeliveryAuthority
from agentic.lifecycle import definition

ROOT = Path(__file__).resolve().parents[2]


class DeliveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contracts = Contracts(ROOT / ".agentic" / "schemas")

    def setUp(self):
        bundle = load(ROOT / ".agentic" / "examples" / "evidence-bundle.json")
        self.contract = deepcopy(bundle["contract"])
        self.snapshot = deepcopy(bundle["snapshot"])
        self.workflow = definition()
        self.config = load(ROOT / ".agentic" / "examples" / "PROJECT_CONFIG.yaml")
        self.refs, self.contents = fixtures()
        self.payloads = {}
        self.serial = 0

    def reference(self, value):
        self.serial += 1
        ref = deepcopy(self.refs["awf_state"])
        ref["identity"]["path"] = (Path("records") / "delivery" / (str(self.serial) + ".json")).as_posix()
        raw = canonical(value)
        ref["digest_sha256"] = content_digest(ref, raw)
        ref["revision"] = {"sha256": ref["digest_sha256"]}
        self.payloads[ref["digest_sha256"]] = raw
        return ref

    def reader(self, ref):
        content = self.payloads.get(ref["digest_sha256"], self.contents[ref["system"]])
        return {"identity": ref["identity"], "revision": ref["revision"], "content": content}

    def prepare(self, path):
        c = self.contract
        c.update(schema_version=4, delivery_path=path)
        if path == "design_procedure":
            c["responsible_reviewers"] = ["owner", "procedure-reviewer"]
        if path == "operational_acceptance":
            c["acceptance_scope"] = {"build": self.refs["git"], "environment": {"id": "uat", "revision": "7"},
                                     "scenario": self.refs["document"], "decider": "owner"}
        binding = {key: c[key] for key in ("project_id", "repository_id", "issue_id", "requirements_hash", "policy_hash")}
        binding.update(contract_hash=fingerprint("contract", c), candidate_id="a" * 64)
        r = dict(schema_version=3, record_id="00000000-0000-4000-8000-000000000001", created_at=NOW,
                 producer_id="controller", run_id="00000000-0000-4000-8000-000000000002", binding=binding,
                 delivery_path=path)
        common = {"contract_hash": binding["contract_hash"], "execution_authority": False}
        if path == "design_procedure":
            r["document"] = deepcopy(self.refs["document"])
            r["agreements"] = [self.reference(dict(common, document=r["document"], reviewer=name, decision="AGREE", agreed_at=NOW))
                               for name in c["responsible_reviewers"]]
            r["publication"] = self.reference(dict(common, document=r["document"], publisher="owner", published_at=NOW))
        else:
            decision = {key: deepcopy(c["acceptance_scope"][key]) for key in ("build", "environment", "scenario", "decider")}
            decision.update(evidence=[self.refs["evidence"]], decision="ACCEPT", decided_at=NOW, execution_authority=False)
            r["acceptance"] = self.reference(decision)
            run = dict(common, **{key: decision[key] for key in ("build", "environment", "scenario", "evidence")},
                       operator="human-owner", executed_at=NOW, run_kind="HUMAN", defects=[],
                       acceptance_criteria=[{"id": ac["id"], "verdict": "PASS"} for ac in c["acceptance_criteria"]])
            r["human_run"] = self.reference(run)
        self.accepted_contract_hash = fingerprint("contract", c)
        # Terminal gate fixtures carry the controller's sealed intake binding.
        from agentic.cli import _ReviewedConfigWithRuntime
        from agentic.intake_assignment import assign_intake
        intake_config, state = deepcopy(dict(self.config)), {}
        intake_config['jira']['enabled'] = False
        assignment = assign_intake(intake_config, {
            'key': c['ticket'], 'contract': c, 'summary': 'Routine work',
            'description': '', 'risk_flags': [],
            'write_paths': [(Path('docs') / 'procedure.md').as_posix()]},
            state, None, now=NOW, controller_actor_id='fixture-controller')
        self.config = _ReviewedConfigWithRuntime(dict(self.config), {
            'intake_assignments': {c['ticket']: assignment}})
        self.authority = DeliveryAuthority(self.config, NOW)
        if path == "design_procedure":
            for name, ref in zip(c["responsible_reviewers"], r["agreements"]):
                self.authority.authorize(c, ref, "reviewer", name, r["document"])
            self.authority.authorize(c, r["publication"], "publisher", "owner", r["document"])
        else:
            self.authority.authorize(c, r["human_run"], "operator", "human-owner", r["acceptance"])
            self.authority.authorize(c, r["acceptance"], "decider", "owner", r["acceptance"])
        return r

    def trust(self):
        return {"accepted_contract_hash": self.accepted_contract_hash, "authorization": self.authority.context()}

    def gate_context(self):
        return dict(self.trust(), config=self.config, workflow=self.workflow, snapshot=self.snapshot, now=NOW)

    def check(self, record, **kwargs):
        return validate_closeout(record, ROOT, self.contracts, contract=self.contract,
                                 reader=self.reader, current_document=lambda ref: ref, **self.trust(), **kwargs)

    def test_new_contract_requires_path_but_legacy_is_unchanged(self):
        original = deepcopy(self.contract)
        self.contracts.validate("ticket-contract", self.contract)
        self.assertEqual(original, self.contract)
        with self.assertRaises(ValidationError):
            validate_intake_contract(self.contract, self.contracts)
        self.contract["schema_version"] = 4
        with self.assertRaises(ValidationError):
            self.contracts.validate("ticket-contract", self.contract)
        self.contract["delivery_path"] = "software_change"
        validate_intake_contract(self.contract, self.contracts)

    def test_mixed_paths_and_missing_reviewers_are_refused(self):
        self.contract.update(schema_version=4, delivery_path=["software_change", "design_procedure"])
        with self.assertRaises(ValidationError):
            validate_intake_contract(self.contract, self.contracts)
        self.contract["delivery_path"] = "design_procedure"
        with self.assertRaises(ValidationError):
            validate_intake_contract(self.contract, self.contracts)

    def test_document_requires_verified_publication_and_all_exact_agreements(self):
        r = self.prepare("design_procedure")
        self.assertEqual("VALID", self.check(r)["status"])
        for field in ("publication", "agreements", "document"):
            bad = deepcopy(r)
            del bad[field]
            with self.subTest(field=field), self.assertRaises(ValidationError):
                self.check(bad)
        r["agreements"].pop()
        with self.assertRaises(ValidationError):
            self.check(r)

    def test_edit_voids_agreement_even_if_historical_revision_is_readable(self):
        r = self.prepare("design_procedure")
        newer = deepcopy(r["document"])
        newer["revision"]["version"] += 1
        with self.assertRaises(ValidationError):
            validate_closeout(r, ROOT, self.contracts, contract=self.contract, reader=self.reader,
                              current_document=lambda ref: newer, **self.trust())
        r["document"] = newer
        with self.assertRaises(ValidationError):
            self.check(r)

    def test_reader_absence_missing_revision_and_bad_bytes_refuse(self):
        r = self.prepare("design_procedure")
        for reader in (None, lambda ref: None, lambda ref: dict(self.reader(ref), content=b"changed")):
            with self.subTest(reader=reader), self.assertRaises(ValidationError):
                validate_closeout(r, ROOT, self.contracts, contract=self.contract,
                                  reader=reader, current_document=lambda ref: ref, **self.trust())
        with self.assertRaises(ValidationError):
            validate_closeout(r, ROOT, self.contracts, contract=self.contract, reader=self.reader, **self.trust())

    def test_human_acceptance_requires_all_bound_references_and_run(self):
        r = self.prepare("operational_acceptance")
        self.assertEqual("VALID", self.check(r)["status"])
        for field in ("human_run", "acceptance"):
            bad = deepcopy(r)
            del bad[field]
            with self.subTest(field=field), self.assertRaises(ValidationError):
                self.check(bad)
        for field in ("build", "environment", "scenario", "evidence", "decision"):
            bad = deepcopy(r)
            decision = json.loads(self.payloads[r["acceptance"]["digest_sha256"]])
            if field == "decision":
                decision[field] = "REJECT"
            elif field == "environment":
                decision[field]["revision"] = "8"
            else:
                del decision[field]
            bad["acceptance"] = self.reference(decision)
            with self.subTest(field=field), self.assertRaises(ValidationError):
                self.check(bad)

    def test_agent_run_or_unresolved_defect_never_closes(self):
        r = self.prepare("operational_acceptance")
        for update in ({"run_kind": "AGENT"}, {"defects": ["unresolved"]}, {"acceptance_criteria": []}):
            bad = deepcopy(r)
            run = json.loads(self.payloads[r["human_run"]["digest_sha256"]])
            run.update(update)
            bad["human_run"] = self.reference(run)
            with self.subTest(update=update), self.assertRaises(ValidationError):
                self.check(bad)

    def test_retained_schema_errors_do_not_expose_source_contents(self):
        r = self.prepare("operational_acceptance")
        decision = json.loads(self.payloads[r["acceptance"]["digest_sha256"]])
        decision["decision"] = "private-retained-source"
        r["acceptance"] = self.reference(decision)
        with self.assertRaises(ValidationError) as caught:
            self.check(r)
        self.assertNotIn("private-retained-source", str(caught.exception))

    def test_late_observer_failure_has_no_private_diagnostics(self):
        r = self.prepare("design_procedure")
        calls = []
        def observer(ref):
            calls.append(ref)
            if len(calls) == 1:
                return ref
            raise RuntimeError("private observer diagnostic")
        with self.assertRaisesRegex(ValidationError, "Current document revision unavailable"):
            validate_closeout(r, ROOT, self.contracts, contract=self.contract,
                              reader=self.reader, current_document=observer, **self.trust())

    def test_contract_substitution_and_wrong_path_refuse(self):
        r = self.prepare("design_procedure")
        self.contract["objective"] = "Changed objective"
        with self.assertRaises(ValidationError):
            self.check(r)
        r["delivery_path"] = "software_change"
        with self.assertRaises(ValidationError):
            self.check(r)

    def test_final_gate_and_closing_comments_use_verified_terminal_event(self):
        for path in ("design_procedure", "operational_acceptance"):
            self.setUp()
            r = self.prepare(path)
            gate = evaluate_delivery_final_gate(self.contract, r, contracts=self.contracts, reader=self.reader,
                                                current_document=lambda ref: ref, **self.gate_context())
            self.assertEqual("DELIVERY_VERIFIED", gate["conclusion"])
            self.assertFalse(gate["execution_authority"])
            routed = evaluate(self.config, self.workflow, {"contract": self.contract, "delivery_closeout": r, "snapshot": self.snapshot}, self.contracts, NOW,
                              reference_reader=self.reader, current_document=lambda ref: ref, **self.trust())
            self.assertEqual(gate, routed)
            comment = closing_comment(contract=self.contract, closeout=r, contracts=self.contracts,
                                      reader=self.reader, current_document=lambda ref: ref, **self.trust())
            self.assertIn("published approved document revision" if path == "design_procedure" else "human-run acceptance decision", comment)
            bad = deepcopy(r)
            del bad["publication" if path == "design_procedure" else "human_run"]
            with self.assertRaises(ValidationError):
                evaluate_delivery_final_gate(self.contract, bad, contracts=self.contracts, reader=self.reader,
                                             current_document=lambda ref: ref, **self.gate_context())

    def test_jira_mapping_stays_identical_with_path_specific_guards(self):
        expected = {"WORKER_STARTED": "in_progress", "PR_READY": "in_review", "OWNER_CHANGES_REQUESTED": "in_progress",
                    "HEAD_CHANGED": "in_progress", "JIRA_RECONCILED": "done"}
        self.assertEqual(expected, JIRA_WRITES)
        for path in ("software_change", "design_procedure", "operational_acceptance"):
            c = dict(self.contract, delivery_path=path)
            facts = {"run_registered": True, "worktree_verified": True, "draft_cleared": True, "review_ready": True,
                     "merge_confirmed": True, "terminal_verified": True, "closeout_valid": True,
                     "external_event_recorded": True, "prior_evidence_invalidated": True}
            for event, status in expected.items():
                self.assertEqual(status, planned_write(self.config, c, event, facts, state="FINAL_REVIEW")[0])
            for event in ("BLOCK", "CAP_PARK"):
                self.assertIsNone(planned_write(self.config, c, event, {})[0])
            with self.assertRaises(ValidationError):
                planned_write(self.config, c, "JIRA_RECONCILED", {})

    def test_legacy_software_golden_matches_head_function(self):
        import agentic.closeout as closeout
        def fixed_legacy(record, repository):
            if missing:
                raise ValidationError("missing terminal merge")
            return {"record_id": "legacy", "pr_number": 7,
                    "checked": ["reviewed_head_sha", "base_sha", "merge_commit_sha", "sha_relationship", "merge_tree_sha"],
                    "working_tree_read": False, "merge_relationship": "squash", "status": "VALID",
                    "execution_authority": False}
        namespace = {"validate_closeout": fixed_legacy}
        r = {"record_id": "legacy", "pr_number": 7, "reviewed_head_sha": "b" * 40, "base_sha": "c" * 40,
             "merge_commit_sha": "f" * 40, "merge_tree_sha": "e" * 40, "bound_files": []}
        for missing in (False, True):
            def exists(repo, sha, field):
                if missing:
                    raise ValidationError("missing terminal merge")
                return "tree" if field == "merge_tree_sha" else "commit"
            with patch.object(closeout, "object_exists", exists), patch.object(closeout, "validate_relationship", return_value="squash"), patch.object(closeout, "git", side_effect=["e" * 40, b""]):
                with patch.dict(namespace, object_exists=exists, validate_relationship=closeout.validate_relationship, git=closeout.git):
                    if missing:
                        with self.assertRaises(ValidationError):
                            namespace["validate_closeout"](r, ROOT)
                        with self.assertRaises(ValidationError):
                            validate_closeout(r, ROOT, contract=self.contract)
                    else:
                        expected = namespace["validate_closeout"](r, ROOT)
                        closeout.git.side_effect = ["e" * 40, b""]
                        self.assertEqual(expected, validate_closeout(r, ROOT, contract=self.contract))
        self.assertEqual("Done: PR #7, reviewed head " + "b" * 40 + ", merge commit " + "f" * 40 + ".",
                         closing_comment(7, "b" * 40, "f" * 40, contract=self.contract))
