"""AWF-48 binding of AWF-16 review caps to intake assignments."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".agentic/lib"))

from agentic import ValidationError
from agentic.canonical import fingerprint
from agentic.review_policy import cap_disposition_plan, cap_status
from agentic.review_tiers import review_decision, round_cap, validate_round
from agentic.intake_assignment import assign_intake, assign_inventory
from test_authorization_awf98 import review_round_transition


class AssignmentRecordCaps(unittest.TestCase):
    def setUp(self):
        from accepted_owner_fixture import AcceptedOwnerFixture
        self.owner_fixture = AcceptedOwnerFixture(self, owners=(1001,))

    def config(self):
        return {"execution": {"max_amendment_cycles": 3, "max_cap_extensions": 2,
                              "risk_tiers": {"tier1_eligible_paths": ["docs/**"],
                                             "tier1_excluded_paths": [],
                                             "tier1_review": {}, "tier2_review": {},
                                             "tier3_review": {"max_rounds": 3}}},
                "scope": {"protected_paths": []}, "jira": {"enabled": False},
                "merge_gate": {"trusted_owner_ids": []}}

    def record(self, tier, cap, assignment_id="assignment-1"):
        record = {"assignment_id": assignment_id, "ticket_key": "AWF-48", "tier": tier,
                  "round_cap": cap, "owner_review_required": tier == 3}
        record["assignment_sha256"] = fingerprint("intake_assignment_record", record)
        return record

    def test_round_cap_and_escalation_read_assignment_record(self):
        assigned = self.record(2, 2)
        self.assertEqual(2, round_cap(2, assignment_record=assigned))
        self.assertEqual("ROUTE_TO_OWNER", review_decision(
            2, 2, open_findings=[{"id": "F1", "severity": "MAJOR"}],
            assignment_record=assigned, accepted_policy_root=self.owner_fixture.root)["status"])
        with self.assertRaisesRegex(ValidationError, "cap is 2"):
            validate_round(2, 3, assignment_record=assigned, accepted_policy_root=self.owner_fixture.root)

    def test_owner_change_applies_to_next_round(self):
        old = self.record(2, 2, "assignment-old")
        changed = self.record(3, 3, "assignment-new")
        with self.assertRaises(ValidationError):
            validate_round(2, 3, assignment_record=old, accepted_policy_root=self.owner_fixture.root)
        self.assertTrue(validate_round(3, 3, assignment_record=changed, accepted_policy_root=self.owner_fixture.root))
        self.assertEqual(3, review_decision(3, 3, assignment_record=changed, accepted_policy_root=self.owner_fixture.root)["cap"])

    def test_mutated_assignment_record_fails_closed(self):
        record = self.record(2, 2)
        record["round_cap"] = 1
        with self.assertRaisesRegex(ValidationError, "digest"):
            round_cap(2, assignment_record=record)

    def test_review_policy_cap_status_reads_assignment_record(self):
        cfg = {"execution": {"max_amendment_cycles": 3, "max_cap_extensions": 2}}
        status = cap_status(cfg, 2, 0, assignment_record=self.record(2, 2))
        self.assertTrue(status["cap_reached"])
        self.assertEqual(2, status["max_amendment_cycles"])

    def test_cap_disposition_cannot_mislabel_a_tier_three_assignment(self):
        cfg = {"execution": {"max_amendment_cycles": 3, "max_cap_extensions": 2}}
        disposition = {"decision": "EXTEND_ONE_CYCLE", "open_finding_ids": []}
        with self.assertRaisesRegex(ValidationError, "disagrees"):
            cap_disposition_plan(cfg, disposition, 3, 0, [], risk_tier=2,
                                 assignment_record=self.record(3, 3))

    def test_authenticated_extension_uses_the_recorded_tier_two_cap(self):
        disposition = {
            "decision": "EXTEND_ONE_CYCLE", "record_id": "owner-record",
            "created_at": "2026-10-10T08:00:00Z", "producer_id": "verifier",
            "run_id": "run", "binding": {}, "open_finding_ids": [],
            "notes": "extend", "cycles": 2, "cap_extensions": 1,
            "successor_ticket": None, "authorization_request_id": "request",
            "owner_source": {"channel": "github_pr_comment", "comment_id": 1, "actor_id": 1001},
            "evidence": ["urn:awf:test:evidence"],
        }
        self.assertTrue(validate_round(2, 3, owner_cap_disposition=disposition,
                                       assignment_record=self.record(2, 2), accepted_policy_root=self.owner_fixture.root))

    def test_live_lifecycle_and_cap_disposition_use_intake_bound_record(self):
        cfg = self.config()
        state = {}
        record = assign_intake(cfg, {"key": "AWF-48", "summary": "Moderate code",
                                     "description": "", "write_paths": ["src/x.py"],
                                     "risk_flags": []}, state, None,
                               now="2026-10-10T08:00:00Z", controller_actor_id="controller")
        self.assertEqual(2, round_cap(2, cfg))
        with self.assertRaisesRegex(ValidationError, "cap is 2"):
            review_round_transition(2, 3, verdict="PASS", config=cfg)
        self.assertEqual(record["assignment_id"],
                         cfg["_awf_runtime"]["intake_assignments"]["AWF-48"]["assignment_id"])

    def test_runtime_assignments_are_ticket_keyed_for_multiple_tickets(self):
        cfg, state = self.config(), {}
        assign_inventory(
            cfg,
            [{"key": "AWF-48", "summary": "Moderate code", "description": "",
              "write_paths": ["src/x.py"], "risk_flags": []},
             {"key": "AWF-49", "summary": "Docs", "description": "",
              "write_paths": ["docs/x.md"], "risk_flags": []}],
            state, None, now="2026-10-10T08:00:00Z",
            controller_actor_id="controller",
        )
        self.assertEqual({"AWF-48", "AWF-49"},
                         set(cfg["_awf_runtime"]["intake_assignments"]))
        self.assertEqual(2, round_cap(2, cfg))
        self.assertEqual(2, round_cap(2, cfg, ticket_key="AWF-48"))
        self.assertEqual(1, round_cap(1, cfg, ticket_key="AWF-49"))

    def test_serialized_state_reloads_selected_ticket_for_awf16_calls(self):
        import json
        from agentic.intake_assignment import load_runtime_assignments

        cfg, state = self.config(), {}
        cfg["execution"]["risk_tiers"]["tier2_review"]["max_rounds"] = 1
        assign_intake(
            cfg,
            {"key": "AWF-48", "summary": "Moderate code", "description": "",
             "write_paths": ["src/x.py"], "risk_flags": []},
            state, None, now="2026-10-10T08:00:00Z",
            controller_actor_id="controller",
        )
        cfg["execution"]["risk_tiers"]["tier2_review"]["max_rounds"] = 2
        assign_intake(
            cfg,
            {"key": "AWF-49", "summary": "Another moderate change", "description": "",
             "write_paths": ["src/y.py"], "risk_flags": []},
            state, None, now="2026-10-10T08:00:01Z",
            controller_actor_id="controller",
        )
        reloaded_state = json.loads(json.dumps(state))
        fresh_config = self.config()
        load_runtime_assignments(fresh_config, reloaded_state)
        with self.assertRaisesRegex(ValidationError, "select a ticket key"):
            round_cap(2, fresh_config)

        load_runtime_assignments(fresh_config, reloaded_state, ticket_key="AWF-48")
        self.assertEqual(1, round_cap(2, fresh_config))
        with self.assertRaisesRegex(ValidationError, "cap is 1"):
            review_round_transition(2, 2, verdict="PASS", config=fresh_config)

        load_runtime_assignments(fresh_config, reloaded_state, ticket_key="AWF-49")
        self.assertEqual(2, round_cap(2, fresh_config))


if __name__ == "__main__":
    unittest.main()
