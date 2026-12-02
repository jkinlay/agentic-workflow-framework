"""Second-look reproductions: retained bytes alone do not authorize delivery."""
from copy import deepcopy
from pathlib import Path
import inspect
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_delivery_paths as T
from test_revision_references import NOW
ROOT = T.ROOT
from agentic import ValidationError
from agentic.canonical import fingerprint
from agentic.gates import evaluate
from agentic.cli import local_semantics


class DeliveryFindingTests(T.DeliveryTests):
    # Reuse fixtures, without running the inherited test inventory a second time.
    def test_untrusted_contract_context_is_refused(self):
        for field, value in (("project_id", "11111111-1111-4111-8111-111111111111"),
                             ("repository_id", 7654321), ("policy_hash", "0" * 64),
                             ("requirements_hash", "0" * 64),
                             ("acceptance_criteria", self.contract["acceptance_criteria"][:1]),
                             ("dependencies", self.contract["dependencies"][:-1])):
            self.setUp()
            if field == "dependencies":
                self.snapshot["dependencies"] = [{"issue_id": "EX-99", "ticket": "EX-99", "kind": "code",
                    "direction": "requires", "satisfied": True, "target": "reviewed change",
                    "evidence": ["urn:awf:fixture:dependency"]}]
                self.contract["dependencies"] = deepcopy(self.snapshot["dependencies"])
                self.contract["requirements_hash"] = fingerprint("requirements", self.snapshot)
            self.contract[field] = value
            r = self.prepare("design_procedure")
            # Even a matching self-authored closeout and substituted intake hash
            # cannot override reviewed configuration or the Jira snapshot.
            r["binding"].update({key: self.contract[key] for key in
                ("project_id", "repository_id", "requirements_hash", "policy_hash")})
            r["binding"]["contract_hash"] = fingerprint("contract", self.contract)
            with self.subTest(field=field), self.assertRaises(ValidationError):
                evaluate(self.config, self.workflow, {"contract": self.contract, "delivery_closeout": r, "snapshot": self.snapshot},
                         self.contracts, NOW, reference_reader=self.reader,
                         current_document=lambda ref: ref, accepted_contract_hash=fingerprint("contract", self.contract),
                         authorization=self.authority.context())
        self.setUp()
        self.test_persisted_intake_prevents_legacy_path_downgrade_and_hash_override()
        self.test_jira_scope_and_tier_declaration_remain_mandatory()

    def test_jira_scope_and_tier_declaration_remain_mandatory(self):
        from agentic.gates import evaluate_delivery_final_gate
        for mode in ("scope", "tier"):
            self.setUp()
            if mode == "scope":
                self.snapshot["project_key"] = "OTHER"
                self.contract["requirements_hash"] = fingerprint("requirements", self.snapshot)
            else:
                self.contract.update(risk_tier=1, tier_justification="Claimed low risk")
                self.contract["risk_flags"] = {key: False for key in self.contract["risk_flags"]}
                self.contract["scope"]["expected_paths"] = [(Path(".agentic") / "lib" / "policy.py").as_posix()]
            r = self.prepare("design_procedure")
            with self.subTest(mode=mode), self.assertRaises(ValidationError):
                evaluate_delivery_final_gate(self.contract, r, contracts=self.contracts, reader=self.reader,
                    current_document=lambda ref: ref, **self.gate_context())

    def test_empty_configuration_is_refused(self):
        r = self.prepare("design_procedure")
        with self.assertRaises(ValidationError):
            evaluate({}, {}, {"contract": self.contract, "delivery_closeout": r}, self.contracts,
                     NOW, reference_reader=self.reader, current_document=lambda ref: ref)

    def test_self_asserted_delivery_signoffs_are_unverified(self):
        for path in ("design_procedure", "operational_acceptance"):
            self.setUp()
            r = self.prepare(path)
            with self.subTest(path=path), self.assertRaisesRegex(ValidationError, "UNVERIFIED"):
                # No authorization port or accepted intake is supplied.
                from agentic.closeout import validate_closeout
                validate_closeout(r, ROOT, self.contracts, contract=self.contract,
                                  reader=self.reader, current_document=lambda ref: ref)

    def test_real_contract_intake_refuses_new_schema_three_omission(self):
        with self.assertRaises(ValidationError):
            from agentic.delivery import validate_intake_contract
            validate_intake_contract(self.contract, self.contracts)

    def test_disabled_jira_empty_owners_and_owner_keywords_refuse(self):
        for mode in ("jira", "owners", "closure"):
            self.setUp()
            r = self.prepare("design_procedure")
            if mode == "jira":
                self.config["jira"]["enabled"] = False
            elif mode == "owners":
                self.config["merge_gate"]["trusted_owner_ids"] = []
            else:
                self.snapshot["summary"] = "Production acceptance"
                self.contract["requirements_hash"] = fingerprint("requirements", self.snapshot)
            with self.subTest(mode=mode), self.assertRaises(ValidationError):
                from agentic.gates import evaluate_delivery_final_gate
                evaluate_delivery_final_gate(self.contract, r, contracts=self.contracts,
                    reader=self.reader, current_document=lambda ref: ref, **self.gate_context())

    def test_path_switch_after_accepted_intake_is_refused(self):
        self.prepare("design_procedure")
        accepted = self.accepted_contract_hash
        del self.contract["responsible_reviewers"]
        r = self.prepare("operational_acceptance")
        with self.assertRaisesRegex(ValidationError, "accepted intake"):
            from agentic.closeout import validate_closeout
            validate_closeout(r, ROOT, self.contracts, contract=self.contract, reader=self.reader,
                accepted_contract_hash=accepted, authorization=self.authority.context())

    def test_each_signoff_needs_its_own_authorization(self):
        for path in ("design_procedure", "operational_acceptance"):
            self.setUp()
            r = self.prepare(path)
            for key in list(self.authority.records):
                saved = self.authority.records.pop(key)
                with self.subTest(path=path, role=saved["request"]["subject"]["role"]), self.assertRaisesRegex(ValidationError, "UNVERIFIED"):
                    self.check(r)
                self.authority.records[key] = saved

    def test_verified_signoffs_use_only_authorization_verify_record(self):
        import agentic.authorization as authorization
        r = self.prepare("operational_acceptance")
        with patch.object(authorization, "verify_record", wraps=authorization.verify_record) as verify:
            self.assertEqual("VALID", self.check(r)["status"])
        self.assertEqual(2, verify.call_count)
        self.assertEqual({"operator", "decider"}, {call.kwargs["delivery_subject"]["role"] for call in verify.call_args_list})

    def test_authorization_refuses_edited_untrusted_wrong_digest_time_and_replay(self):
        for mode in ("edited", "untrusted", "digest", "time", "configuration", "replay", "missing_source", "missing_ledger", "clock", "other_source"):
            self.setUp()
            r = self.prepare("design_procedure")
            record = next(iter(self.authority.records.values()))
            source = record["source"]
            if mode == "edited":
                source["updated_at"] = "2026-12-01T12:00:01Z"
            elif mode == "untrusted":
                source["actor_id"] = 987654321
            elif mode == "digest":
                record["request"]["subject"]["terminal"]["digest_sha256"] = "0" * 64
            elif mode == "time":
                self.authority.now = "2026-12-01T12:10:00Z"
            elif mode == "configuration":
                record["request"]["configuration_sha256"] = "0" * 64
            elif mode == "replay":
                self.authority.ledger[record["request"]["request_id"]] = "0" * 64
            elif mode == "missing_source":
                self.authority.sources.clear()
            elif mode == "clock":
                verify = self.authority.verify
                self.authority.verify = lambda source, request: dict(verify(source, request), trusted_now="2026-12-01T12:00:01Z")
            elif mode == "other_source":
                source["channel"] = "other_signoff"
            else:
                self.authority.retain = None
            with self.subTest(mode=mode), self.assertRaisesRegex(ValidationError, "UNVERIFIED"):
                self.check(r)

    def test_controller_intake_validates_before_any_mutation(self):
        from agentic.intake_assignment import assign_intake
        state = {}
        with patch("agentic.intake_assignment._ensure_jira_writes_allowed") as mutation:
            with self.assertRaises(ValidationError):
                assign_intake(self.config, {"key": self.contract["ticket"], "contract": self.contract},
                    state, None, now=NOW, controller_actor_id="fixture-controller")
        self.assertFalse(mutation.called)
        self.assertEqual({}, state)

    def test_controller_intake_seals_the_accepted_path_and_digest(self):
        from agentic.intake_assignment import assign_intake, verify_assignment_record
        self.prepare("design_procedure")
        expected = {"delivery_path": "design_procedure", "contract_hash": self.accepted_contract_hash}
        config, state = deepcopy(self.config), {}
        config["jira"]["enabled"] = False
        item = {"key": self.contract["ticket"], "contract": self.contract, "summary": "Document review",
                "description": "", "risk_flags": [], "write_paths": [(Path("docs") / "procedure.md").as_posix()]}
        record = assign_intake(config, item, state, None, now=NOW, controller_actor_id="fixture-controller")
        self.assertEqual(expected, record["delivery"])
        self.assertEqual(expected, state["tier_assignments"][item["key"]]["delivery"])
        verify_assignment_record(record)
        self.contract["delivery_path"] = "operational_acceptance"
        self.assertEqual(expected, record["delivery"])
        from test_intake_assignment import owner_source, verify_owner_source
        from intake_policy_fixture import change_assignment_with_policy
        reason = "Retain the accepted delivery through tier reassignment"
        source = owner_source(item["key"], record["assignment_id"], 3, 3, reason)
        source.update(created_at=NOW, updated_at=NOW)
        changed = change_assignment_with_policy(config, item["key"], state, None, requested_tier=3,
            requested_cap=3, owner_source=source, verify_owner_source=verify_owner_source, reason=reason,
            now=NOW, controller_actor_id="fixture-controller")
        self.assertEqual(expected, changed["delivery"])

    def test_persisted_intake_prevents_legacy_path_downgrade_and_hash_override(self):
        from agentic.cli import _ReviewedConfigWithRuntime
        from agentic.intake_assignment import assign_intake
        from agentic.gates import _delivery_contract_checks, evaluate_delivery_final_gate
        r = self.prepare("design_procedure")
        config, state = deepcopy(self.config), {}
        config["jira"]["enabled"] = False
        item = {"key": self.contract["ticket"], "contract": self.contract, "summary": "Document review",
                "description": "", "risk_flags": [], "write_paths": [(Path("docs") / "procedure.md").as_posix()]}
        record = assign_intake(config, item, state, None, now=NOW, controller_actor_id="fixture-controller")
        reviewed = _ReviewedConfigWithRuntime(self.config, {"intake_assignments": {item["key"]: record}})
        legacy = deepcopy(self.contract)
        legacy["schema_version"] = 3
        del legacy["delivery_path"], legacy["responsible_reviewers"]
        for supplied in (None, fingerprint("contract", legacy)):
            with self.subTest(supplied=supplied), self.assertRaisesRegex(ValidationError, "accepted intake"):
                _delivery_contract_checks(reviewed, self.workflow, legacy, self.snapshot, self.contracts,
                                          accepted_contract_hash=supplied)
        gate = evaluate_delivery_final_gate(self.contract, r, contracts=self.contracts, reader=self.reader,
            current_document=lambda ref: ref, config=reviewed, workflow=self.workflow, snapshot=self.snapshot,
            now=NOW, authorization=self.authority.context())
        self.assertEqual("DELIVERY_VERIFIED", gate["conclusion"])

    def test_batch_merge_never_closes_nonsoftware_contract(self):
        import test_merge_train_controller as batch_tests
        for path in ("design_procedure", "operational_acceptance"):
            case = batch_tests.BatchReconciliationSafetyTests()
            case.setUp()
            try:
                spy = batch_tests.JiraSpy()
                original = case.controller._batch_jira_inputs
                def validated_context(config, batch, merge, policies, now):
                    # Isolate the dispatch seam from the closed context schema:
                    # RED must exercise the dropped path, not a shape refusal.
                    contracts = {key: facts.get("contract") for key, facts in policies.items()}
                    result = original(config, batch, merge,
                        {key: {k: v for k, v in facts.items() if k != "contract"}
                         for key, facts in policies.items()}, now)
                    for key, contract in contracts.items():
                        if contract is not None:
                            result["policy_context"][key]["contract"] = contract
                    return result
                with patch.object(case.controller, "_batch_jira_inputs", validated_context):
                    result = case.run_batch(spy, policy_context={member["binding"]["issue_id"]:
                        {"contract": {"schema_version": 4, "delivery_path": path}}
                        for member in case.batch["constituents"]})
                self.assertFalse(result["complete"])
                self.assertFalse(any(call[0] == "write" for call in spy.calls))
            finally:
                case.doCleanups()

    def test_legacy_record_validation_is_not_new_contract_intake(self):
        from agentic.delivery import delivery_path
        self.contracts.validate("ticket-contract", self.contract)
        local_semantics("ticket-contract", self.contract)
        self.assertEqual("software_change", delivery_path(self.contract))

    def test_cli_closeout_legacy_merge_needs_no_contract(self):
        from agentic.cli import main
        import io
        from contextlib import redirect_stdout
        record_path = Path("records") / "closeout.json"
        merge = {"record_id": "legacy-merge"}
        from agentic.canonical import load
        def read(path):
            return merge if Path(path) == record_path else load(path)
        with patch("agentic.cli.load", side_effect=read), patch("agentic.closeout.validate_closeout", return_value={"status": "VALID"}) as validate:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(0, main(["validate-closeout", str(record_path)], default_root=ROOT))
        self.assertEqual(merge, validate.call_args.args[0])
        self.assertIsNone(validate.call_args.kwargs["contract"])

    def test_cli_closeout_nonsoftware_requires_contract_before_git_validation(self):
        from agentic.cli import main
        import io
        from contextlib import redirect_stderr
        from agentic.canonical import load
        record_path = Path("records") / "closeout.json"
        for path in ("design_procedure", "operational_acceptance"):
            def read(file):
                return {"delivery_path": path} if Path(file) == record_path else load(file)
            with self.subTest(path=path), patch("agentic.cli.load", side_effect=read), patch("agentic.closeout.validate_closeout") as validate:
                with redirect_stderr(io.StringIO()) as diagnostic:
                    self.assertEqual(2, main(["validate-closeout", str(record_path)], default_root=ROOT))
                self.assertIn("requires --contract", diagnostic.getvalue())
                self.assertFalse(validate.called)

    def test_legacy_golden_has_fixed_outputs_without_head_lookup(self):
        source = inspect.getsource(T.DeliveryTests.test_legacy_software_golden_matches_head_function)
        self.assertNotIn("HEAD:", source)
        self.assertIn('"merge_relationship": "squash"', source)


# Fixture inheritance above is deliberate; expose only this slice's regressions.
for _name, _method in inspect.getmembers(T.DeliveryTests, inspect.isfunction):
    if _name.startswith("test_"):
        setattr(DeliveryFindingTests, _name, None)
