"""Permanent regressions for AWF243-R1 through R4 (Tier 3, FULL)."""
import copy
import unittest
from unittest.mock import patch
from source_only import COMMITTED_GIT_REASON, committed_git_tuple, skip_unless_source_repo
from historical_fixtures import historical_bytes

import test_jira_mutation_scope as scope_fixture
from test_jira_mutation_scope import Jira, snapshot, KEY, NOW
from agentic import ValidationError
from agentic.canonical import fingerprint
from agentic.jira_lifecycle import TierAssignmentOutcomeError
from agentic.continuous_controller import ContinuousControllerStore, production_jira_lifecycle, post_merge_jira_progress


CLI_OBSERVER_TIMEOUT_SECONDS = 120


def adopt_history(store, config):
    from agentic.continuous_controller import adopt_legacy_jira_identity
    return adopt_legacy_jira_identity(store, config,
        expected_project_id=config['project']['id'], expected_repository_id=config['github']['repository_id'],
        operator='fixture-owner', now=NOW)


class CloseoutGateRegressions(unittest.TestCase):
    def test_durable_done_receipt_cannot_bypass_invalid_closeout_gate(self):
        import test_integration_queue_closeout as closeout_fixture
        from agentic.continuous_controller import production_merge_observed

        fixture = closeout_fixture.IntegrationQueueCloseoutTests()
        fixture.setUpClass()
        self.addCleanup(fixture.tearDownClass)
        self.addCleanup(fixture.doCleanups)
        mutations = {
            "unauthenticated closeout": lambda gate: gate.update(closeout_observer_registry={}),
            "missing Git object": lambda gate: gate["closeout_record"].update(merge_commit_sha="f" * 40),
            "missing reconciliation": lambda gate: gate["closeout_record"].update(jira_transition_record_id=None),
        }
        for name, mutate in mutations.items():
            with self.subTest(evidence=name):
                args = fixture.production_progress_fixture()
                mutate(args["count_gate"])
                pages = []
                args["fetch_scope_page"] = lambda scope, cursor: pages.append((scope, cursor))
                result = production_merge_observed(
                    lifecycle_state="MERGING",
                    lifecycle_facts={"merge_confirmed": True, "candidate_matched": True},
                    jira_progress=args)["jira_progress"]
                self.assertEqual("UNOBSERVED", result["jira_state"])
                self.assertEqual("UNOBSERVED", result["closed"])
                self.assertEqual("UNOBSERVED", result["remaining_open"])
                self.assertEqual([], pages)
                self.assertEqual("SUCCEEDED", args["store"].jira_operations("AWF-17")[0]["status"])


class AssignmentRegressions(unittest.TestCase):
    setUp = scope_fixture.JiraMutationScopeTests.setUp
    policy = scope_fixture.JiraMutationScopeTests.policy

    def assign(self, jira, config=None):
        from agentic.jira_lifecycle import write_tier_assignment
        return write_tier_assignment(jira, self.assignment, config=self.config if config is None else config,
            controller_actor_id='fixture-controller', acting_actor_id='fixture-controller', store=self.store)

    def done(self, **overrides):
        def write(record):
            self.writes.append(record)
            return {"operation_id": record["operation_id"], "issue_id": KEY,
                    "status": "ATTEMPTED", "observed_at": NOW, "jira_provider": self.provider}
        args = dict(config=self.config, contract={"owner_closure_required": False},
            event="JIRA_RECONCILED", facts={"merge_confirmed": True, "closeout_valid": True},
            binding={"issue_id": KEY}, issue_type="LEAF", state="MERGED",
            producer_id="fixture-controller", run_id="00000000-0000-0000-0000-000000000001",
            now=NOW, evidence=[], transition_id="31", merge_result_id="merge-1",
            observe_provider_identity=lambda: copy.deepcopy(self.provider),
            observe_issue_identity=lambda key: {"issue_key": key, "observed_at": NOW},
            observe_issue_policy=lambda key: self.policy(snapshot()),
            read_current_status=lambda binding: {"issue_id": KEY, "status_id": "In Review",
                "observed_at": NOW, "jira_provider": self.provider},
            write_transition=write,
            read_transition=lambda record, operation: {"issue_id": KEY, "status": "Done",
                "actor": "fixture-controller", "observed_at": NOW, "jira_provider": self.provider})
        args.update(overrides)
        return production_jira_lifecycle(self.store, **args)

    def progress(self, **overrides):
        binding = {"cloud_id": self.provider["cloud_id"], "project_id": self.provider["project_id"],
                   "actor_id": self.provider["controller_actor_id"]}
        rows = self.store.jira_operations(KEY)
        closeout = {"binding": {"issue_id": KEY},
                    "jira_transition_record_id": rows[0]["record"]["record_id"] if rows else "missing"}
        scope = "project = EX"
        args = dict(jira_enabled=True, merged_ticket=KEY, scope=scope, observed_at=NOW,
            jira_binding=binding, count_gate={"closeout_record": closeout}, store=self.store,
            config=self.config, observe_provider_identity=lambda: copy.deepcopy(self.provider),
            observe_issue_identity=lambda key: {"issue_key": key, "observed_at": NOW},
            observe_issue_policy=lambda key: self.policy(snapshot()),
            read_current_status=lambda binding: {"issue_id": KEY, "status_id": "Done",
                "observed_at": NOW, "jira_provider": self.provider},
            reconcile_merged_ticket=lambda key: self.fail("legacy mutation callback must never run"),
            fetch_scope_page=lambda scope, cursor: {"items": [], "next_cursor": None,
                "complete": True, "snapshot_id": "snapshot-1", "observed_at": NOW,
                "scope_sha256": fingerprint("jira-progress-scope", {
                    "scope": scope, "binding": binding, "include_epics": False})})
        args.update(overrides)
        with patch("agentic.closeout.require_jira_reconciliation_before_counts",
                   return_value={"status": "PASS", "count_allowed": True, "ticket": KEY}):
            return post_merge_jira_progress(**args)

    def test_r1_completed_lifecycle_is_observed_without_second_write(self):
        self.writes = []
        self.assertEqual("SUCCEEDED", self.done()["record"]["status"])
        self.assertEqual("COUNTED", self.progress()["jira_state"])
        self.assertEqual("COUNTED", self.progress()["jira_state"])
        self.assertEqual(1, len(self.writes))

    def test_r1_unknown_survives_restart_without_second_write(self):
        self.writes = []
        def unknown(record):
            self.writes.append(record)
            raise TimeoutError("unknown provider outcome")
        self.assertEqual("UNKNOWN", self.done(write_transition=unknown)["record"]["status"])
        self.store = ContinuousControllerStore(self.store.path, ["A"])
        for _ in range(2):
            self.assertEqual("UNOBSERVED", self.progress()["jira_state"])
        self.assertEqual(1, len(self.writes))
        self.assertEqual("UNKNOWN", self.store.jira_operations(KEY)[0]["status"])
        self._assert_done_stop_survives_lifecycle_restart()

    def test_r1_status_only_lifecycle_cannot_clear_unknown_done_write(self):
        self.writes = []
        def unknown(record):
            self.writes.append(record)
            raise TimeoutError("unknown Done outcome")
        self.assertEqual("UNKNOWN", self.done(write_transition=unknown)["record"]["status"])
        self._assert_done_stop_survives_lifecycle_restart()

    def test_r1_progress_timeout_preserves_success_across_reopen(self):
        self.writes = []
        self.assertEqual("SUCCEEDED", self.done()["record"]["status"])
        before = self.store.jira_operations(KEY)[0]
        for value in (TimeoutError(), OSError(), None, {}):
            def unknown(binding):
                if isinstance(value, Exception):
                    raise value
                return value
            with self.subTest(value=value):
                self.store = ContinuousControllerStore(self.store.path, ["A"])
                self.assertEqual("UNOBSERVED", self.progress(read_current_status=unknown)["jira_state"])
                self.assertEqual(before, self.store.jira_operations(KEY)[0])
                self.assertEqual(1, len(self.writes))
        self.store = ContinuousControllerStore(self.store.path, ["A"])
        self.assertEqual("SUCCEEDED", self.store.jira_operations(KEY)[0]["status"])
        self.assertEqual("COUNTED", self.progress()["jira_state"])
        self.assertEqual(1, len(self.writes))

    def _assert_done_stop_survives_lifecycle_restart(self):
        for event, status in (("JIRA_RECONCILED", "Done"), ("WORKER_STARTED", "In Review"),
                              ("JIRA_RECONCILED", "In Review"), ("JIRA_RECONCILED", "Done")):
            self.store = ContinuousControllerStore(self.store.path, ["A"])
            result = self.done(event=event,
                facts={"merge_confirmed": True, "closeout_valid": True,
                       "run_registered": True, "worktree_verified": True},
                read_current_status=lambda binding, status=status: {
                "issue_id": KEY, "status_id": status, "observed_at": NOW,
                "jira_provider": self.provider},
                read_transition=lambda record, operation, status=status: {
                    "issue_id": KEY, "status_id": status, "observed_at": NOW,
                    "jira_provider": self.provider})
            self.assertTrue(result.get("writes_stopped"), result)
            self.assertFalse(result["planned"])
            self.assertEqual("UNKNOWN", self.store.jira_operations(KEY)[0]["status"])
            self.assertEqual(1, len(self.writes))

    def test_revised_candidate_reconciles_after_worker_started(self):
        self.writes = []
        candidate_a = self.candidate_binding()
        candidate_b = {**candidate_a, "candidate_id": "b" * 64}
        started = self.done(binding=candidate_a, event="WORKER_STARTED",
            facts={"run_registered": True, "worktree_verified": True}, state="DISPATCHED",
            read_transition=lambda record, operation: {"issue_id": KEY, "status": "In Progress",
                "actor": "fixture-controller", "observed_at": NOW, "jira_provider": self.provider})
        self.assertEqual("SUCCEEDED", started["record"]["status"])
        self.store = ContinuousControllerStore(self.store.path, ["A"])
        reconciled = self.done(binding=candidate_b)
        self.assertEqual("SUCCEEDED", reconciled["record"]["status"])
        self.assertEqual([candidate_a, candidate_b], [row["binding"] for row in self.writes])
        for provider_field, config_field in (("cloud_id", "cloud_id"), ("site", "site"),
                ("project_id", "provider_project_id"), ("controller_actor_id", "controller_actor_id")):
            value = "https://other.example.invalid" if provider_field == "site" else "other-identity"
            with self.subTest(identity=provider_field), patch.dict(self.provider, {provider_field: value}), \
                 patch.dict(self.config["jira"], {config_field: value}):
                with self.assertRaisesRegex(ValidationError, "different connector/site/project/actor"):
                    self.done(binding=candidate_b, producer_id=self.provider["controller_actor_id"])
        self.assertEqual(2, len(self.writes))

    def candidate_binding(self):
        return {"issue_id": KEY, "project_id": self.config["project"]["id"],
                "repository_id": self.config["github"]["repository_id"],
                "requirements_hash": "c" * 64, "contract_hash": "d" * 64,
                "policy_hash": "e" * 64, "candidate_id": "a" * 64}

    def counted_done(self, calls, **overrides):
        current = overrides.pop("current", "In Review")
        observer = overrides.pop("observer", self.transition_evidence)
        def before(binding):
            calls.append("status")
            return {"issue_id": KEY, "status_id": current, "observed_at": NOW,
                    "jira_provider": copy.deepcopy(self.provider)}
        def after(record, operation):
            calls.append("transition")
            return observer(record, operation)
        return self.done(read_current_status=before, read_transition=after, **overrides)

    def test_pre3_progress_malformed_stale_and_foreign_reads_preserve_success_then_retry(self):
        self.writes = []
        calls = []
        self.counted_done(calls)
        before = self.store.jira_operations(KEY)[0]
        valid = {"issue_id": KEY, "status_id": "Done", "observed_at": NOW,
                 "jira_provider": self.provider}
        variants = [{"status_id": "Done"}, {**valid, "observed_at": "2026-11-03T08:29:59Z"},
                    {**valid, "issue_id": "EX-99"}, {**valid, "observed_at": "bad"}]
        for value in variants:
            def read(binding):
                calls.append("progress")
                return value
            with self.subTest(value=value):
                self.assertEqual("UNOBSERVED", self.progress(read_current_status=read)["jira_state"])
                self.assertEqual(before, self.store.jira_operations(KEY)[0])
                self.assertEqual(1, len(self.writes))
        self.store = ContinuousControllerStore(self.store.path, ["A"])
        def read(binding):
            calls.append("progress")
            return valid
        self.assertEqual("COUNTED", self.progress(read_current_status=read)["jira_state"])
        self.assertEqual(["status", "transition"] + ["progress"] * 5, calls)
        self.assertEqual(1, len(self.writes))

    def test_pre3_every_event_requires_transition_evidence_before_next_event(self):
        from pathlib import Path
        events = [("WORKER_STARTED", {"run_registered": True, "worktree_verified": True}, "DISPATCHED"),
                  ("PR_READY", {"draft_cleared": True}, "PR_DRAFT"),
                  ("OWNER_CHANGES_REQUESTED", {"external_event_recorded": True, "prior_evidence_invalidated": True}, "READY_FOR_CRITIC"),
                  ("HEAD_CHANGED", {"external_event_recorded": True, "prior_evidence_invalidated": True}, "READY_FOR_CRITIC"),
                  ("JIRA_RECONCILED", {"merge_confirmed": True, "closeout_valid": True}, "MERGED")]
        for index, (event, facts, state) in enumerate(events):
            with self.subTest(event=event):
                self.store = ContinuousControllerStore(Path(self.temp.name) / f"event-{index}.sqlite", ["A"])
                self.writes, calls = [], []
                def timeout(record, operation):
                    raise TimeoutError()
                self.assertEqual("UNKNOWN", self.counted_done(calls, event=event, facts=facts,
                    state=state, current="Ready", observer=timeout)["record"]["status"])
                original = self.store.jira_operations(KEY)[0]
                for value in (None, {}, {"status": original["record"]["to_status_id"]},
                              {"issue_id": KEY, "status": original["record"]["to_status_id"],
                               "actor": self.provider["controller_actor_id"], "jira_provider": self.provider,
                               "observed_at": "2026-11-03T08:29:59Z"}):
                    self.store = ContinuousControllerStore(self.store.path, ["A"])
                    result = self.counted_done(calls, event="PR_READY", facts={"draft_cleared": True},
                        state="PR_DRAFT", current=original["record"]["to_status_id"], observer=lambda r, o: value)
                    self.assertTrue(result["writes_stopped"])
                    self.assertEqual(original, self.store.jira_operations(KEY)[0])
                    self.assertEqual(1, len(self.writes))
                result = self.counted_done(calls, event="PR_READY", facts={"draft_cleared": True},
                    state="PR_DRAFT", current=original["record"]["to_status_id"])
                self.assertEqual("SUCCEEDED", self.store.jira_operations(KEY)[0]["status"])
                self.assertEqual(1 if event == "PR_READY" else 2, len(self.writes))
                self.assertEqual(6, calls.count("status"))
                self.assertEqual(6 if event == "PR_READY" else 7, calls.count("transition"))

    def test_pre3_issue_only_identity_is_historical_and_legacy_recovery_is_additive(self):
        from agentic.canonical import loads
        self.writes, calls = [], []
        self.counted_done(calls, event="WORKER_STARTED", facts={"run_registered": True,
            "worktree_verified": True}, state="DISPATCHED", current="Ready")
        row = self.store.jira_operations(KEY)[0]
        for section, field, value in (("project", "id", "other-project"),
                                      ("github", "repository_id", 999999)):
            with self.subTest(field=field), patch.dict(self.config[section], {field: value}):
                self.store = ContinuousControllerStore(self.store.path, ["A"])
                with self.assertRaisesRegex(ValidationError, "different project/repository/issue"):
                    self.counted_done(calls)
                self.assertEqual(1, len(self.writes))
        with self.store.transaction() as db:
            pin = db.execute("SELECT value FROM controller_meta WHERE key=?", ("jira-identity:" + row["operation_id"],)).fetchone()
            self.assertIsNotNone(pin)
            historical = loads(pin["value"])
            db.execute("DELETE FROM controller_meta WHERE key=?", ("jira-identity:" + row["operation_id"],))
        self.store = ContinuousControllerStore(self.store.path, ["A"])
        with self.assertRaisesRegex(ValidationError, "Historical Jira identity.*observe_jira_operation_identity"):
            # An explicitly supplied historical observer must still fail closed;
            # absence now selects the separately tested one-time upgrade adoption.
            self.counted_done(calls, observe_jira_operation_identity=lambda record: None)
        self.assertEqual(row, self.store.jira_operations(KEY)[0])
        history_reads = []
        def history(record):
            history_reads.append(record["operation_id"])
            return historical
        self.counted_done(calls, observe_jira_operation_identity=history)
        self.assertEqual([row["operation_id"]], history_reads)
        self.assertEqual(2, len(self.writes))
        self.assertEqual(5, calls.count("status"))
        self.assertEqual(2, calls.count("transition"))

    def test_pre3_batch_closeout_defers_original_unknown_then_completes_after_evidence(self):
        from test_merge_train_controller import OperationalControllerTests, JiraSpy, NOW as BATCH_NOW
        fixture = OperationalControllerTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        spy = JiraSpy()
        args = fixture.operational_inputs(spy)
        calls = []
        def before(binding):
            calls.append("status")
            return spy.read_current_status(binding)
        def after(record, operation):
            calls.append("transition")
            raise TimeoutError()
        lifecycle = dict(config=args["config"], contract={}, event="JIRA_RECONCILED",
            facts={"merge_confirmed": True, "closeout_valid": True}, binding={"issue_id": "AWF-1"},
            issue_type="LEAF", state="MERGED", producer_id="controller-1", run_id="fixture",
            now=BATCH_NOW, evidence=[], transition_id="31", merge_result_id="merge-1",
            **{name: args[name] for name in ("observe_provider_identity", "observe_issue_identity", "observe_issue_policy")},
            read_current_status=before, write_transition=spy.write_transition, read_transition=after)
        self.assertEqual("UNKNOWN", production_jira_lifecycle(fixture.store, **lifecycle)["record"]["status"])
        result = fixture.controller.production_batch_closeout(fixture.store, **args)
        with fixture.store.connection() as db:
            self.assertEqual("PENDING", db.execute("SELECT status FROM controller_batch_jira_operation WHERE issue_id='AWF-1'").fetchone()[0])
        self.assertFalse(result["jira"]["complete"])
        self.assertEqual(2, len(spy.writes))
        self.assertEqual(2, sum(op == "read" for op, key in spy.calls))
        self.assertEqual(1, sum(op == "read_back" for op, key in spy.calls))
        fixture.store = ContinuousControllerStore(fixture.store.path, ["B"])
        def evidence(record, operation):
            calls.append("transition")
            return spy.read_transition(record, operation)
        lifecycle["read_transition"] = evidence
        self.assertEqual("SUCCEEDED", production_jira_lifecycle(fixture.store, **lifecycle)["record"]["status"])
        args["read_current_status"] = lambda binding: {**spy.read_current_status(binding), "status_id": "Done"}
        self.assertTrue(fixture.controller.production_batch_closeout(fixture.store, **args)["jira"]["complete"])
        self.assertEqual(["status", "transition", "status", "transition"], calls)
        self.assertEqual(2, len(spy.writes))
        self.assertEqual(4, sum(op == "read" for op, key in spy.calls))
        self.assertEqual(2, sum(op == "read_back" for op, key in spy.calls))

    def test_pre3_conflict_retains_success_and_recovers_only_with_transition_evidence(self):
        self.writes, calls = [], []
        self.counted_done(calls)
        success = self.store.jira_operations(KEY)[0]
        def changed(binding):
            calls.append("progress")
            return {"issue_id": KEY, "status_id": "In Review", "observed_at": NOW,
                    "jira_provider": self.provider}
        self.assertEqual("UNOBSERVED", self.progress(read_current_status=changed)["jira_state"])
        conflict = self.store.jira_operations(KEY)[0]
        self.assertEqual("FAILED", conflict["status"])
        self.assertEqual(success["readback_json"], conflict["readback_json"])
        for value in (None, {}, {"status": "Done"}):
            self.assertTrue(self.counted_done(calls, observer=lambda r, o: value)["writes_stopped"])
            self.assertEqual(conflict, self.store.jira_operations(KEY)[0])
        self.assertEqual("SUCCEEDED", self.counted_done(calls)["record"]["status"])
        self.assertEqual("COUNTED", self.progress()["jira_state"])
        self.assertEqual(1, len(self.writes))
        self.assertEqual(5, calls.count("status"))
        self.assertEqual(5, calls.count("transition"))
        self.assertEqual(1, calls.count("progress"))

    def test_pre3_unattempted_claim_and_deferred_batch_resume_without_inventing_transition(self):
        from test_merge_train_controller import BatchReconciliationSafetyTests, JiraSpy, scope_lifecycle, NOW as BATCH_NOW, PROVIDER
        fixture = BatchReconciliationSafetyTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.config["github"]["repository_id"] = 101
        calls, writes = [], []
        def before(binding):
            calls.append("status")
            return {"issue_id": "AWF-1", "status_id": "Ready", "observed_at": BATCH_NOW,
                    "jira_provider": PROVIDER}
        def after(record, operation):
            calls.append("transition")
            return {"issue_id": "AWF-1", "status": "In Progress", "observed_at": BATCH_NOW,
                    "actor": "controller-1", "jira_provider": PROVIDER}
        def write(record):
            writes.append(record)
            return {"issue_id": "AWF-1", "operation_id": record["operation_id"], "status": "ATTEMPTED",
                    "observed_at": BATCH_NOW, "jira_provider": PROVIDER}
        args = dict(config=fixture.config, contract={}, event="WORKER_STARTED",
            facts={"run_registered": True, "worktree_verified": True}, binding={"issue_id": "AWF-1"},
            issue_type="LEAF", state="DISPATCHED", producer_id="controller-1", run_id="fixture",
            now=BATCH_NOW, evidence=[], transition_id="31", observe_provider_identity=lambda: PROVIDER,
            observe_issue_identity=lambda key: {"issue_key": key, "observed_at": BATCH_NOW},
            read_current_status=before, write_transition=write, read_transition=after)
        begin = fixture.store.begin_jira_operation
        spy = JiraSpy()
        def claimed(operation_id, now):
            result = begin(operation_id, now)
            fixture.run_batch(spy)
            return result
        with patch.object(fixture.store, "begin_jira_operation", side_effect=claimed):
            self.assertTrue(scope_lifecycle(fixture.controller, fixture.store, **args)["writes_stopped"])
        self.assertEqual([], writes)
        self.assertEqual([("read", "AWF-2"), ("write", "AWF-2"), ("read_back", "AWF-2")], spy.calls)
        self.assertTrue(scope_lifecycle(fixture.controller, fixture.store, **args)["writes_stopped"])
        self.assertEqual([], writes)
        self.assertEqual(0, calls.count("transition"))
        result = scope_lifecycle(fixture.controller, fixture.store, **{**args, "event": "BLOCK"})
        self.assertFalse(result["planned"])
        self.assertEqual("PENDING", fixture.store.jira_operations("AWF-1")[0]["status"])
        self.assertEqual(0, calls.count("transition"))
        self.assertEqual("SUCCEEDED", scope_lifecycle(fixture.controller, fixture.store, **args)["record"]["status"])
        self.assertEqual(1, len(writes))
        self.assertEqual(4, calls.count("status"))
        self.assertEqual(1, calls.count("transition"))
        fixture.run_batch(spy, read_current_status=lambda b: {**spy.read_current_status(b), "status_id": "Done"})
        self.assertEqual(1, len(spy.writes))
        self.assertEqual(2, sum(op == "read" for op, key in spy.calls))
        self.assertEqual(1, sum(op == "read_back" for op, key in spy.calls))

    def test_pre3_unknown_appearing_after_precheck_stops_other_ordinary_write(self):
        self.writes, calls = [], []
        identities = []
        def provider():
            identities.append(1)
            if len(identities) == 2:
                def timeout(record, operation):
                    raise TimeoutError()
                self.assertEqual("UNKNOWN", self.counted_done(calls, observer=timeout,
                    run_id="00000000-0000-0000-0000-000000000002")["record"]["status"])
            return copy.deepcopy(self.provider)
        self.assertTrue(self.counted_done(calls, observe_provider_identity=provider)["writes_stopped"])
        self.assertEqual(1, len(self.writes))
        self.assertEqual(["status", "status", "transition"], calls)
        self.assertFalse(self.counted_done(calls, event="BLOCK")["planned"])
        self.assertEqual(1, len(self.writes))
        self.assertEqual(3, calls.count("status"))
        self.assertEqual(2, calls.count("transition"))

    def test_pre3_failed_legacy_identity_observers_preserve_journal_until_valid_history(self):
        from agentic.canonical import loads
        self.writes, calls = [], []
        self.counted_done(calls)
        row = self.store.jira_operations(KEY)[0]
        key = "jira-identity:" + row["operation_id"]
        with self.store.transaction() as db:
            history = loads(db.execute("SELECT value FROM controller_meta WHERE key=?", (key,)).fetchone()["value"])
            db.execute("DELETE FROM controller_meta WHERE key=?", (key,))
        history_reads = []
        for value in (None, {}, TimeoutError(), {**history, "operation_id": "foreign"},
                      {**history, "intent_sha256": "0" * 64},
                      {**history, "identity": {**history["identity"], "repository_id": 999999}}):
            def observe(record):
                history_reads.append(record["operation_id"])
                if isinstance(value, Exception):
                    raise value
                return value
            with self.subTest(value=value):
                self.store = ContinuousControllerStore(self.store.path, ["A"])
                with self.assertRaises((ValidationError, TimeoutError)):
                    self.counted_done(calls, observe_jira_operation_identity=observe)
                self.assertEqual(row, self.store.jira_operations(KEY)[0])
                with self.store.connection() as db:
                    self.assertIsNone(db.execute("SELECT value FROM controller_meta WHERE key=?", (key,)).fetchone())
                self.assertEqual(1, len(self.writes))
        self.counted_done(calls, current="Done", observe_jira_operation_identity=lambda r: history_reads.append(r["operation_id"]) or history)
        self.assertEqual(row, self.store.jira_operations(KEY)[0])
        self.assertEqual(7, len(history_reads))
        self.assertEqual(8, calls.count("status"))
        self.assertEqual(1, calls.count("transition"))
        self.assertEqual(1, len(self.writes))

    def test_pre3_legacy_batch_provider_spelling_and_identity_migrate_without_rewriting_rows(self):
        from agentic.canonical import canonical, loads
        from test_merge_train_controller import OperationalControllerTests, JiraSpy, NOW as BATCH_NOW
        fixture = OperationalControllerTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        spy = JiraSpy()
        args = fixture.operational_inputs(spy)
        def timeout(record, operation):
            spy.calls.append(("read_back", record["binding"]["issue_id"]))
            raise TimeoutError()
        fixture.controller.production_batch_closeout(fixture.store, **{**args, "read_transition": timeout})
        with fixture.store.transaction() as db:
            row = dict(db.execute("SELECT * FROM controller_batch_jira_operation WHERE issue_id='AWF-1'").fetchone())
            record = loads(row["record_json"])
            record["jira_provider"]["provider_project_id"] = record["jira_provider"].pop("project_id")
            original = canonical(record).decode()
            intent = fingerprint("controller-jira-operation", {k: v for k, v in record.items() if k != "created_at"})
            db.execute("UPDATE controller_batch_jira_operation SET record_json=?,intent_sha256=? WHERE operation_id=?", (original, intent, row["operation_id"]))
            history = loads(db.execute("SELECT value FROM controller_meta WHERE key=?", ("jira-identity:" + row["operation_id"],)).fetchone()["value"])
            history["intent_sha256"] = intent
            db.execute("DELETE FROM controller_meta WHERE key=?", ("jira-identity:" + row["operation_id"],))
        reads = []
        lifecycle = dict(config=args["config"], contract={}, event="JIRA_RECONCILED",
            facts={"merge_confirmed": True, "closeout_valid": True}, binding={"issue_id": "AWF-1"},
            issue_type="LEAF", state="MERGED", producer_id="controller-1", run_id="fixture",
            now=BATCH_NOW, evidence=[], transition_id="31", merge_result_id="merge-1",
            **{name: args[name] for name in ("observe_provider_identity", "observe_issue_identity", "observe_issue_policy")},
            read_current_status=lambda b: reads.append("status") or spy.read_current_status(b),
            write_transition=lambda r: self.fail("legacy recovery must not write"),
            read_transition=lambda r, o: reads.append("transition") or spy.read_transition(r, o),
            observe_jira_operation_identity=lambda r: reads.append("identity") or history)
        self.assertEqual("SUCCEEDED", production_jira_lifecycle(fixture.store, **lifecycle)["record"]["status"])
        self.assertTrue(fixture.controller.production_batch_closeout(fixture.store, **args)["jira"]["complete"])
        with fixture.store.connection() as db:
            retained = db.execute("SELECT * FROM controller_batch_jira_operation WHERE issue_id='AWF-1'").fetchone()
            self.assertEqual(original, retained["record_json"])
            self.assertEqual(intent, retained["intent_sha256"])
        self.assertEqual(["status", "identity", "transition"], reads)
        self.assertEqual(2, len(spy.writes))
        self.assertEqual(3, sum(op == "read" for op, key in spy.calls))
        self.assertEqual(3, sum(op == "read_back" for op, key in spy.calls))

    def test_pre3_batch_owned_unknown_and_failed_have_lifecycle_evidence_route(self):
        from test_merge_train_controller import OperationalControllerTests, JiraSpy, NOW as BATCH_NOW
        for failure in ("UNKNOWN", "FAILED"):
            with self.subTest(failure=failure):
                fixture = OperationalControllerTests()
                fixture.setUp()
                self.addCleanup(fixture.doCleanups)
                spy = JiraSpy(mismatch="AWF-1" if failure == "FAILED" else None)
                args = fixture.operational_inputs(spy)
                if failure == "UNKNOWN":
                    def timeout(record, operation):
                        spy.calls.append(("read_back", record["binding"]["issue_id"]))
                        raise TimeoutError()
                    args["read_transition"] = timeout
                fixture.controller.production_batch_closeout(fixture.store, **args)
                with fixture.store.connection() as db:
                    before = dict(db.execute("SELECT * FROM controller_batch_jira_operation WHERE issue_id='AWF-1'").fetchone())
                self.assertEqual(failure, before["status"])
                reads = []
                lifecycle = dict(config=args["config"], contract={}, event="JIRA_RECONCILED",
                    facts={"merge_confirmed": True, "closeout_valid": True}, binding={"issue_id": "AWF-1"},
                    issue_type="LEAF", state="MERGED", producer_id="controller-1", run_id="fixture",
                    now=BATCH_NOW, evidence=[], transition_id="31", merge_result_id="merge-1",
                    **{name: args[name] for name in ("observe_provider_identity", "observe_issue_identity", "observe_issue_policy")},
                    read_current_status=lambda b: reads.append("status") or spy.read_current_status(b),
                    write_transition=lambda r: self.fail("recovery must not write"))
                for value in (None, {}, {"status": "Done"}):
                    fixture.store = ContinuousControllerStore(fixture.store.path, ["B"])
                    lifecycle["read_transition"] = lambda r, o: reads.append("transition") or value
                    self.assertTrue(production_jira_lifecycle(fixture.store, **lifecycle)["writes_stopped"])
                    with fixture.store.connection() as db:
                        self.assertEqual(before, dict(db.execute("SELECT * FROM controller_batch_jira_operation WHERE issue_id='AWF-1'").fetchone()))
                    self.assertEqual(1, len(spy.writes))
                spy.mismatch = None
                lifecycle["read_transition"] = lambda r, o: reads.append("transition") or spy.read_transition(r, o)
                self.assertEqual("SUCCEEDED", production_jira_lifecycle(fixture.store, **lifecycle)["record"]["status"])
                args["read_transition"] = spy.read_transition
                self.assertTrue(fixture.controller.production_batch_closeout(fixture.store, **args)["jira"]["complete"])
                self.assertEqual(["status", "transition"] * 4, reads)
                self.assertEqual(2, len(spy.writes))
                self.assertEqual(6, sum(op == "read" for op, key in spy.calls))
                self.assertEqual(3, sum(op == "read_back" for op, key in spy.calls))

    def unknown_readback(self):
        self.writes = []
        def timeout(record, operation):
            raise TimeoutError("write succeeded; readback timed out")
        self.assertEqual("UNKNOWN", self.done(read_transition=timeout)["record"]["status"])
        self.assertEqual(1, len(self.writes))
        self.store = ContinuousControllerStore(self.store.path, ["A"])

    def transition_evidence(self, record, operation):
        self.assertEqual(record["operation_id"], operation["operation_id"])
        self.assertEqual(KEY, operation["issue_id"])
        return {"issue_id": KEY, "status": record["to_status_id"],
                "actor": self.provider["controller_actor_id"], "observed_at": NOW,
                "jira_provider": copy.deepcopy(self.provider)}

    def test_r2_unknown_recovers_through_original_transition_observer_without_write(self):
        self.unknown_readback()
        reads = []
        def observe(record, operation):
            reads.append((copy.deepcopy(record), copy.deepcopy(operation)))
            return self.transition_evidence(record, operation)
        recovered = self.done(read_transition=observe)
        self.assertFalse(recovered["planned"])
        self.assertEqual("SUCCEEDED", recovered["record"]["status"])
        self.assertEqual(1, len(reads))
        self.assertEqual(self.writes[0], reads[0][0])
        self.assertEqual("SUCCEEDED", self.store.jira_operations(KEY)[0]["status"])
        self.store = ContinuousControllerStore(self.store.path, ["A"])
        self.assertFalse(self.done()["planned"])
        self.assertEqual("COUNTED", self.progress()["jira_state"])
        self.assertEqual(1, len(self.writes))

    def test_r2_absent_incomplete_failed_and_status_only_evidence_can_be_read_again(self):
        self.unknown_readback()
        reads = []
        for value in (None, {}, {"status": "Done"}, TimeoutError(), OSError()):
            def observe(record, operation):
                reads.append(record["operation_id"])
                if isinstance(value, Exception):
                    raise value
                return value
            for event in ("JIRA_RECONCILED", "WORKER_STARTED"):
                with self.subTest(value=value, event=event):
                    self.store = ContinuousControllerStore(self.store.path, ["A"])
                    result = self.done(event=event, read_transition=observe)
                    self.assertTrue(result["writes_stopped"])
                    self.assertFalse(result["planned"])
                    self.assertEqual("UNKNOWN", self.store.jira_operations(KEY)[0]["status"])
                    self.assertEqual("UNOBSERVED", self.progress()["jira_state"])
                    self.assertEqual(1, len(self.writes))
        self.assertEqual(10, len(reads))
        self.store = ContinuousControllerStore(self.store.path, ["A"])
        self.done(read_transition=self.transition_evidence)
        self.assertEqual("SUCCEEDED", self.store.jira_operations(KEY)[0]["status"])
        self.assertEqual("COUNTED", self.progress()["jira_state"])
        self.assertEqual(1, len(self.writes))

    def test_r2_legacy_unknown_without_receipt_reads_original_operation_after_reopen(self):
        self.unknown_readback()
        row = self.store.jira_operations(KEY)[0]
        with self.store.transaction() as db:
            db.execute("UPDATE controller_jira_operation SET operation_json=NULL WHERE operation_id=?",
                       (row["operation_id"],))
        reads = []
        def observe(record, operation):
            reads.append((record, operation))
            self.assertEqual(row["record"], record)
            self.assertEqual(record["created_at"], operation["observed_at"])
            return self.transition_evidence(record, operation)
        self.store = ContinuousControllerStore(self.store.path, ["A"])
        self.assertEqual("SUCCEEDED", self.done(read_transition=observe)["record"]["status"])
        self.assertEqual(1, len(reads))
        self.store = ContinuousControllerStore(self.store.path, ["A"])
        self.assertEqual("COUNTED", self.progress()["jira_state"])
        self.assertEqual(1, len(self.writes))

    def test_r2_foreign_actor_target_issue_provider_or_time_stays_unknown(self):
        self.unknown_readback()
        cases = [("actor", "other-actor"), ("status", "In Review"), ("issue_id", "EX-99"),
                 ("jira_provider", {**self.provider, "project_id": "foreign"}),
                 ("observed_at", "2026-11-03T08:29:59Z")]
        for field, value in cases:
            reads = []
            def observe(record, operation):
                reads.append(record["operation_id"])
                return {**self.transition_evidence(record, operation), field: value}
            with self.subTest(field=field):
                self.store = ContinuousControllerStore(self.store.path, ["A"])
                self.assertTrue(self.done(read_transition=observe)["writes_stopped"])
                self.assertEqual(1, len(reads))
                self.assertEqual("UNKNOWN", self.store.jira_operations(KEY)[0]["status"])
                self.assertEqual("UNOBSERVED", self.progress()["jira_state"])
                self.assertEqual(1, len(self.writes))

    def test_r2_mismatched_operation_receipt_never_recovers(self):
        import json
        self.unknown_readback()
        row = self.store.jira_operations(KEY)[0]
        operation = {"operation_id": "other-operation", "issue_id": KEY,
                     "status": "ATTEMPTED", "observed_at": NOW, "jira_provider": self.provider}
        with self.store.transaction() as db:
            db.execute("UPDATE controller_jira_operation SET operation_json=? WHERE operation_id=?",
                       (json.dumps(operation), row["operation_id"]))
        self.store = ContinuousControllerStore(self.store.path, ["A"])
        reads = []
        def observe(record, operation):
            reads.append(operation)
            return self.transition_evidence(record, operation)
        self.assertTrue(self.done(read_transition=observe)["writes_stopped"])
        self.assertEqual([], reads)
        self.assertEqual("UNKNOWN", self.store.jira_operations(KEY)[0]["status"])
        self.assertEqual("UNOBSERVED", self.progress()["jira_state"])
        self.assertEqual(1, len(self.writes))

    def test_r2_reference_observer_refuses_foreign_target_actor_and_outside_window(self):
        import json
        import os
        import runpy
        import tempfile
        from pathlib import Path
        from test_reference_controller_adapter import _base_config, ProgressHttp, FakeClock, FakeRunner, NOW as ADAPTER_NOW
        with tempfile.TemporaryDirectory(prefix="awf243-recovery-") as temporary:
            http = ProgressHttp()
            adapters = runpy.run_path(str(scope_fixture.ROOT / ".agentic/adapters/reference_controller_adapter.py"))["build_adapters"](
                {**_base_config(Path(temporary)), "_http_transport": http,
                 "_runner": FakeRunner(), "_clock": FakeClock()})
            self.config["jira"].update(cloud_id="cloud-1", provider_project_id="project-1",
                                       controller_actor_id="controller")
            from test_reference_controller_adapter import numeric_project_config
            self.config["jira"]["status_map"].update(numeric_project_config()["jira"]["status_map"])
            self.config["jira"]["scope"].update(included_epics=[], labels_any=["awf-fixture"])
            args = {name: adapters[name] for name in ("observe_provider_identity", "observe_issue_identity",
                    "observe_issue_policy", "read_current_status", "write_transition", "read_transition")}
            def timeout(record, operation):
                raise TimeoutError("readback timed out after Done write")
            def invoke(**overrides):
                return self.done(binding={"issue_id": "EX-100"}, now=ADAPTER_NOW,
                                 producer_id="controller", **{**args, **overrides})
            raw_request = http.request
            def original_request(method, url, **kwargs):
                status, body = raw_request(method, url, **kwargs)
                if method == 'GET' and '/issue/' in url and 'fields=status' in url:
                    value = json.loads(body)
                    posted = bool(getattr(http, 'transition_bodies', []))
                    value['key'] = 'EX-100'
                    value['fields'].update(status={'id': '10120' if posted else '10117'},
                        updated=ADAPTER_NOW if posted else '2026-10-09T07:59:59Z')
                    value['changelog'] = {'histories': [dict(id='1', created=ADAPTER_NOW,
                        author={'accountId': 'controller'}, items=[{'field': 'status',
                        'from': '10117', 'to': '10120'}])] if posted else []}
                    body = json.dumps(value)
                return status, body
            http.request = original_request
            cases = [("absent", None), ("incomplete", None), ("actor", "other-actor"),
                     ("target", "10117"), ("time", "2020-01-01T00:00:00Z"),
                     ("time", "2099-01-01T00:00:00Z")]
            with patch.dict(os.environ, {"AWF_JIRA_TOKEN": "fixture-token"}):
                self.assertEqual("UNKNOWN", invoke(read_transition=timeout)["record"]["status"])
                self.assertEqual(1, sum(call[0] == "POST" for call in http.calls))
                for field, value in cases:
                    def changed(method, url, **kwargs):
                        status, body = original_request(method, url, **kwargs)
                        if "expand=changelog" in url:
                            payload = json.loads(body)
                            history = payload["changelog"]["histories"][0]
                            if field == "absent":
                                payload["changelog"]["histories"] = []
                            elif field == "incomplete":
                                history.pop("author")
                            elif field == "actor":
                                history["author"]["accountId"] = value
                            elif field == "target":
                                history["items"][0]["to"] = value
                            else:
                                history["created"] = value
                            body = json.dumps(payload)
                        return status, body
                    with self.subTest(field=field, value=value), patch.object(http, "request", side_effect=changed):
                        self.store = ContinuousControllerStore(self.store.path, ["A"])
                        self.assertTrue(invoke()["writes_stopped"])
                        self.assertEqual("UNKNOWN", self.store.jira_operations("EX-100")[0]["status"])
                        self.assertEqual(1, sum(call[0] == "POST" for call in http.calls))
                self.store = ContinuousControllerStore(self.store.path, ["A"])
                self.assertEqual("SUCCEEDED", invoke()["record"]["status"])
                self.assertEqual(1, sum(call[0] == "POST" for call in http.calls))

    def test_r2_project_and_repository_identity_changes_or_missing_fields_refuse_zero_writes(self):
        self.writes = []
        binding = self.candidate_binding()
        self.assertEqual("SUCCEEDED", self.done(binding=binding, event="WORKER_STARTED",
            facts={"run_registered": True, "worktree_verified": True}, state="DISPATCHED",
            read_transition=lambda record, operation: {**self.transition_evidence(record, operation),
                                                       "status": "In Progress"})["record"]["status"])
        self.assertEqual(1, len(self.writes))
        self.writes.clear()
        cases = [{**binding, "project_id": "00000000-0000-0000-0000-000000000002"},
                 {**binding, "repository_id": binding["repository_id"] + 1},
                 {**binding, "unrecognized_identity": "foreign"}]
        cases.extend({**binding, field: "f" * 64}
                     for field in ("requirements_hash", "contract_hash", "policy_hash"))
        cases.extend({key: value for key, value in binding.items() if key != field}
                     for field in binding)
        for revised in cases:
            with self.subTest(binding=revised):
                self.store = ContinuousControllerStore(self.store.path, ["A"])
                with self.assertRaises(ValidationError):
                    self.done(binding=revised)
                self.assertEqual(0, len(self.writes))

    def test_r1_scope_hold_observers_and_journal_are_required(self):
        self.writes = []
        self.done()
        cases = [dict(observe_issue_policy=None), dict(observe_issue_identity=None),
                 dict(observe_provider_identity=None), dict(read_current_status=None), dict(store=None),
                 dict(observe_issue_policy=lambda key: self.policy(snapshot(epic="EX-2"))),
                 dict(observe_issue_policy=lambda key: self.policy({**snapshot(), "summary": "Release publication qualification"})),
                 dict(observe_issue_policy=lambda key: self.policy({**snapshot(), "labels": ["release"]})),
                 dict(count_gate={"closeout_record": {}})]
        for args in cases:
            with self.subTest(args=args):
                self.assertEqual("UNOBSERVED", self.progress(**args)["jira_state"])
        self.assertEqual(1, len(self.writes))

    def test_r1_cli_requires_observers_before_any_progress_callback(self):
        import importlib.util
        from pathlib import Path
        root = scope_fixture.ROOT
        spec = importlib.util.spec_from_file_location("awf243_controller_cli", root / ".agentic/scripts/continuous_controller.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        names = {"observe_provider_identity", "observe_issue_identity", "observe_issue_policy",
                 "read_current_status", "fetch_scope_page"}
        argv = ["--state", str(self.store.path), "--stream", "A", "--worktree-root", str(root),
                "merge-observed", "--lifecycle-state", "MERGING", "--lifecycle-facts", "facts.json",
                "--jira-progress", "progress.json", "--repository-root", str(root)]
        for missing in names:
            adapters = {name: lambda *args: self.fail("missing capability must precede callback")
                        for name in names - {missing}}
            with self.subTest(missing=missing), patch.object(cli, "load", return_value=self.config), \
                 patch.object(cli, "ContinuousControllerStore", return_value=self.store), \
                 patch.object(cli, "_load_reviewed_adapters", return_value=adapters):
                with self.assertRaisesRegex(ValidationError, missing):
                    cli.main(argv)

    def test_r1_post_reconciliation_mismatch_is_durably_stopped(self):
        self.writes = []
        self.done()
        changed = lambda binding: {"issue_id": KEY, "status_id": "In Review",
                                  "observed_at": NOW, "jira_provider": self.provider}
        self.assertEqual("UNOBSERVED", self.progress(read_current_status=changed)["jira_state"])
        self.assertEqual("FAILED", self.store.jira_operations(KEY)[0]["status"])
        self.assertEqual("UNOBSERVED", self.progress()["jira_state"])
        self.assertEqual(1, len(self.writes))

    def test_r2_hold_appearing_at_last_scope_observation_prevents_write(self):
        self.writes = []
        values = iter([snapshot(), {**snapshot(), "labels": ["release"]}])
        result = self.done(observe_issue_policy=lambda key: self.policy(next(values)))
        self.assertFalse(result["planned"])
        self.assertEqual([], self.writes)

    def test_r1_legacy_reconciliation_never_runs_before_admission(self):
        calls = []
        with patch("agentic.closeout.require_jira_reconciliation_before_counts",
                   side_effect=ValueError("invalid closeout")):
            result = post_merge_jira_progress(jira_enabled=True, merged_ticket="OTHER-42",
                scope="project = EX", observed_at=NOW,
                jira_binding={"cloud_id": "fixture-cloud", "project_id": "fixture-project",
                              "actor_id": "fixture-controller"}, count_gate={},
                reconcile_merged_ticket=lambda key: calls.append(key),
                fetch_scope_page=lambda *args: self.fail("unadmitted count"))
        self.assertEqual([], calls)
        self.assertEqual("UNOBSERVED", result["jira_state"])

    def test_r1_reference_legacy_reconciliation_cannot_post(self):
        import os
        import runpy
        import tempfile
        from pathlib import Path
        from test_reference_controller_adapter import _base_config, FakeHttp, FakeClock, FakeRunner, ROOT
        with tempfile.TemporaryDirectory(prefix="awf243-adapter-") as temporary:
            config = _base_config(Path(temporary))
            http = FakeHttp()
            adapters = runpy.run_path(str(ROOT / ".agentic/adapters/reference_controller_adapter.py"))["build_adapters"](
                {**config, "_http_transport": http, "_runner": FakeRunner(), "_clock": FakeClock()})
            with patch.dict(os.environ, {"AWF_JIRA_TOKEN": "fixture-token"}):
                for _ in range(2):
                    with self.assertRaises(ValidationError):
                        adapters["reconcile_merged_ticket"](KEY)
            self.assertFalse([call for call in http.calls if call[0] == "POST"])

    def test_r3_ineffective_label_write_stops_before_comment(self):
        jira = Jira()
        jira.set_labels = lambda *args, **kwargs: jira.calls.append("labels")
        with self.assertRaises(TierAssignmentOutcomeError) as raised:
            self.assign(jira)
        self.assertEqual(["read", "labels", "read"], jira.calls)
        self.assertEqual("FAILED", raised.exception.outcome["status"])

    def test_r4_all_assignment_capabilities_precede_mutation(self):
        for name in ("read_issue", "set_labels", "add_comment"):
            with self.subTest(capability=name):
                jira = Jira()
                setattr(jira, name, None)
                with self.assertRaises(ValidationError):
                    self.assign(jira)
                self.assertFalse(set(jira.calls) & {"labels", "comment"})

    def test_r2_observed_summary_or_labels_hold_done(self):
        for summary, labels in (("Release publication qualification", []),
                                ("Routine work", ["release"])):
            with self.subTest(summary=summary, labels=labels):
                writes = []
                policy = self.policy({**snapshot(), "summary": summary, "labels": labels})
                result = production_jira_lifecycle(self.store, config=self.config,
                    contract={"owner_closure_required": False}, event="JIRA_RECONCILED",
                    facts={"merge_confirmed": True, "closeout_valid": True},
                    binding={"issue_id": KEY}, issue_type="LEAF", state="MERGED",
                    producer_id="fixture-controller", run_id="00000000-0000-0000-0000-000000000001",
                    now=NOW, evidence=[], transition_id="31", merge_result_id="merge-1",
                    observe_provider_identity=lambda: copy.deepcopy(self.provider),
                    observe_issue_identity=lambda key: {"issue_key": key, "observed_at": NOW},
                    observe_issue_policy=lambda key: policy,
                    read_current_status=lambda binding: {"issue_id": KEY, "status_id": "In Review",
                        "observed_at": NOW, "jira_provider": self.provider},
                    write_transition=lambda record: writes.append(record) or {
                        "operation_id": record["operation_id"], "issue_id": KEY,
                        "status": "ATTEMPTED", "observed_at": NOW, "jira_provider": self.provider},
                    read_transition=lambda record, operation: {"issue_id": KEY, "status": "Done",
                        "actor": "fixture-controller", "observed_at": NOW, "jira_provider": self.provider})
                self.assertEqual([], writes)
                self.assertFalse(result["planned"])


class BatchRecoveryRegressions(unittest.TestCase):
    def setUp(self):
        from test_merge_train_controller import OperationalControllerTests, JiraSpy
        self.fixture = OperationalControllerTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.batch['constituents'] = self.fixture.batch['constituents'][:1]
        self.spy = JiraSpy()
        self.args = self.fixture.operational_inputs(self.spy)

    def reopen(self):
        self.fixture.store = ContinuousControllerStore(self.fixture.store.path, ['B'])

    def batch(self, **overrides):
        return self.fixture.controller.production_batch_closeout(
            self.fixture.store, **{**self.args, **overrides})['jira']

    def lifecycle(self, **overrides):
        args = dict(config=self.args['config'], contract={}, event='BLOCK', facts={},
            binding={'issue_id': 'AWF-1'}, issue_type='LEAF', state='MERGED',
            producer_id='controller-1', run_id='fixture', now=self.args['now'],
            evidence=[], transition_id='31', merge_result_id='merge-1',
            **{key: self.args[key] for key in ('observe_provider_identity',
                'observe_issue_identity', 'observe_issue_policy', 'read_current_status',
                'write_transition', 'read_transition')})
        return production_jira_lifecycle(self.fixture.store, **{**args, **overrides})

    def row(self):
        with self.fixture.store.connection() as db:
            return dict(db.execute('SELECT * FROM controller_batch_jira_operation').fetchone())

    def counts(self, writes, reads, transitions):
        self.assertEqual(writes, sum(op == 'write' for op, _ in self.spy.calls))
        self.assertEqual(reads, sum(op == 'read' for op, _ in self.spy.calls))
        self.assertEqual(transitions, sum(op == 'read_back' for op, _ in self.spy.calls))

    def test_pre4_lost_batch_response_recovers_once_and_closeout_stays_complete(self):
        def lost(record):
            self.spy.write_transition(record)
            raise TimeoutError('response lost after POST')
        self.assertFalse(self.batch(write_transition=lost)['complete'])
        self.counts(1, 1, 0)
        self.reopen()
        self.assertFalse(self.lifecycle().get('writes_stopped', False))
        self.assertEqual('SUCCEEDED', self.row()['status'])
        self.assertIsNone(self.row()['operation_json'])
        self.counts(1, 2, 1)
        for _ in range(2):
            self.reopen()
            self.assertTrue(self.batch()['complete'])
            self.assertEqual('SUCCEEDED', self.row()['status'])
            self.counts(1, 2, 1)

    def test_operator_abandoned_closeout_never_replays_or_counts_in_batch(self):
        from agentic.continuous_controller import resolve_jira_operation
        def lost(record):
            self.spy.write_transition(record)
            raise TimeoutError('response lost after POST')
        self.assertFalse(self.batch(write_transition=lost)['complete'])
        row = self.row()
        config = self.args['config']
        resolved = resolve_jira_operation(self.fixture.store, config, issue=row['issue_id'],
            operation_id=row['operation_id'], expected_intent_sha256=row['intent_sha256'],
            expected_project_id=config['project']['id'], expected_repository_id=config['github']['repository_id'],
            operator='fixture-owner', now=self.args['now'], disposition='ABANDON_NO_REPLAY',
            reason='Operator retires closeout without original transition evidence',
            provenance='urn:awf:fixture:legacy-closeout-investigation')
        self.assertEqual(row, resolved['resolution']['original_row'])
        calls = list(self.spy.calls)
        with self.assertRaisesRegex(ValidationError, 'abandoned'):
            self.batch()
        self.assertEqual(calls, self.spy.calls)
        self.assertEqual(dict(row, status='HELD'), self.row())

    def test_pre4_batch_prewrite_read_failure_retries_without_transition_recovery(self):
        def timeout(binding):
            self.spy.read_current_status(binding)
            raise TimeoutError('GET failed before POST')
        self.assertFalse(self.batch(read_current_status=timeout)['complete'])
        self.counts(0, 1, 0)
        with self.fixture.store.connection() as db:
            self.assertIsNotNone(db.execute('SELECT value FROM controller_meta WHERE key=?',
                ('jira-not-attempted:' + self.row()['operation_id'],)).fetchone())
        self.reopen()
        self.assertFalse(self.lifecycle().get('writes_stopped', False))
        self.assertEqual('PENDING', self.row()['status'])
        self.counts(0, 2, 0)
        self.reopen()
        self.assertTrue(self.batch()['complete'])
        self.counts(1, 3, 1)

    def test_pre4_batch_prewrite_failure_retries_directly_after_reopen(self):
        def timeout(binding):
            self.spy.read_current_status(binding)
            raise TimeoutError()
        self.batch(read_current_status=timeout)
        self.counts(0, 1, 0)
        self.reopen()
        self.assertTrue(self.batch()['complete'])
        self.counts(1, 2, 1)

    def test_pre4_lost_batch_response_status_alone_never_resolves_or_repeats(self):
        def lost(record):
            self.spy.write_transition(record)
            raise TimeoutError()
        self.batch(write_transition=lost)
        stopped = self.row()
        def status_only(record, operation):
            self.spy.calls.append(('read_back', 'AWF-1'))
            return {'status': 'Done'}
        for _ in range(2):
            self.reopen()
            self.assertTrue(self.lifecycle(read_transition=status_only)['writes_stopped'])
            self.assertFalse(self.batch()['complete'])
            self.assertEqual(stopped, self.row())
        self.counts(1, 3, 2)

    def legacy_deferred(self, provable):
        from agentic.canonical import canonical, loads
        def lost(record):
            self.spy.write_transition(record)
            raise TimeoutError('original POST response lost')
        self.assertEqual('UNKNOWN', self.lifecycle(event='WORKER_STARTED', state='DISPATCHED',
            facts={'run_registered': True, 'worktree_verified': True},
            write_transition=lost)['record']['status'])
        self.batch()
        # Legacy closeout copied the predecessor readback (including JSON null)
        # into FAILED, without an operation receipt or a deferred metadata key.
        histories = {}
        with self.fixture.store.transaction() as db:
            db.execute("UPDATE controller_batch_jira_operation SET status='FAILED',readback_json=?",
                       ('null' if provable else canonical({'reason': 'unproven legacy stop'}).decode(),))
            for row in db.execute('SELECT * FROM controller_meta WHERE key LIKE \'jira-identity:%\'').fetchall():
                history = loads(row['value'])
                histories[history['operation_id']] = history
            db.execute("DELETE FROM controller_meta WHERE key LIKE 'jira-deferred:%' OR key LIKE 'jira-identity:%'")
        self.counts(1, 1, 0)
        self.reopen()
        def evidence(record, operation):
            value = self.spy.read_transition(record, operation)
            if record['lifecycle_event'] != 'WORKER_STARTED':
                return None
            return {**value, 'status': record['to_status_id']}
        return self.lifecycle(read_transition=evidence,
            observe_jira_operation_identity=lambda record: histories[record['operation_id']])

    def test_pre4_legacy_proven_deferred_row_does_not_invent_transition(self):
        self.assertFalse(self.legacy_deferred(True).get('writes_stopped', False))
        self.assertEqual('SUCCEEDED', self.fixture.store.jira_operations('AWF-1')[0]['status'])
        self.assertEqual('PENDING', self.row()['status'])
        self.counts(1, 2, 1)
        self.reopen()
        self.assertTrue(self.batch()['complete'])
        self.counts(2, 3, 2)

    def test_pre4_ambiguous_legacy_stop_preserves_original_resolution(self):
        result = self.legacy_deferred(False)
        self.assertTrue(result['writes_stopped'])
        self.assertIn('Legacy batch FAILED row has no proof of an unattempted write', result['reason'])
        self.assertEqual('SUCCEEDED', self.fixture.store.jira_operations('AWF-1')[0]['status'])
        stopped = self.row()
        self.assertEqual('FAILED', stopped['status'])
        self.counts(1, 2, 1)
        self.reopen()
        self.assertFalse(self.batch()['complete'])
        self.assertEqual(stopped, self.row())
        self.counts(1, 2, 1)


class IncomingIdentityRegressions(unittest.TestCase):
    """AWF243-AUX5-1: all admission routes share invariant identity checks."""

    setUp = BatchRecoveryRegressions.setUp
    reopen = BatchRecoveryRegressions.reopen
    batch = BatchRecoveryRegressions.batch
    lifecycle = BatchRecoveryRegressions.lifecycle

    def candidate(self):
        return dict(issue_id='AWF-1', project_id=self.args['config']['project']['id'],
            repository_id=self.args['config']['github']['repository_id'],
            requirements_hash='a' * 64, contract_hash='b' * 64,
            policy_hash='c' * 64, candidate_id='d' * 64)

    def seed(self, history, *, unknown=False):
        def after(record, operation):
            if unknown:
                raise TimeoutError('lost readback')
            return {**self.spy.read_transition(record, operation), 'status': record['to_status_id']}
        if history == 'ordinary':
            result = self.lifecycle(event='WORKER_STARTED', state='DISPATCHED',
                facts={'run_registered': True, 'worktree_verified': True},
                binding=self.candidate(), read_transition=after)
            self.assertEqual('UNKNOWN' if unknown else 'SUCCEEDED', result['record']['status'])
        elif history == 'batch':
            self.assertEqual(not unknown, self.batch(read_transition=after)['complete'])
        self.reopen()
        self.spy.calls.clear()

    def identities(self, route, *, configuration_drift=False):
        from pathlib import Path
        histories = ('ordinary', 'batch') if configuration_drift or route in ('closeout', 'reconciliation') else ('none', 'ordinary', 'batch')
        for history in histories:
            for field in ('project_id', 'repository_id'):
                with self.subTest(route=route, history=history, field=field):
                    self.fixture.store = ContinuousControllerStore(
                        Path(self.fixture.temporary.name) / f'{route}-{history}-{field}.sqlite', ['B'])
                    self.seed(history, unknown=route == 'recovery' and history != 'none')
                    binding = self.candidate()
                    binding[field] = '00000000-0000-0000-0000-000000000002' if field == 'project_id' else 999999
                    if configuration_drift:
                        section, key = ('project', 'id') if field == 'project_id' else ('github', 'repository_id')
                        with patch.dict(self.args['config'][section], {key: binding[field]}):
                            self.invoke(route, binding, history, changed_field=field)
                    else:
                        self.invoke(route, binding, history, changed_field=field)
                    self.assertFalse([call for call in self.spy.calls if call[0] == 'write'])

    def invoke(self, route, binding, history, *, changed_field):
        from agentic.continuous_controller import production_batch_jira_reconciliation, production_merge_observed
        from agentic.jira_lifecycle import write_tier_assignment
        field = changed_field
        if route in ('lifecycle', 'recovery'):
            # Full incoming bindings must be checked even with batch-only history.
            with self.assertRaises(ValidationError):
                self.lifecycle(binding=binding, event='BLOCK' if route == 'recovery' else 'WORKER_STARTED',
                    state='DISPATCHED', facts={'run_registered': True, 'worktree_verified': True})
            self.assertFalse([call for call in self.spy.calls if call[0] == 'read_back'])
        elif route == 'assignment':
            jira = Jira({**snapshot(key='AWF-1', epic='AWF-9'), 'project_key': 'AWF',
                         'labels': [], 'comments': []})
            assignment = dict(assignment_id='fixture', ticket_key='AWF-1', tier=3,
                round_cap=3, owner_review_required=True, reasons=['governance'], binding=binding)
            with self.assertRaises(ValidationError):
                write_tier_assignment(jira, assignment, config=self.args['config'],
                    controller_actor_id='controller-1', acting_actor_id='controller-1',
                    store=self.fixture.store)
            self.assertFalse(set(jira.calls) & {'labels', 'comment'})
        elif route in ('closeout', 'reconciliation'):
            # These routes accept issue-only bindings: configuration supplies the
            # incoming identity, which must still agree with either journal.
            config = copy.deepcopy(self.args['config'])
            config['project' if field == 'project_id' else 'github']['id' if field == 'project_id' else field] = binding[field]
            if route == 'closeout':
                with self.assertRaises(ValidationError):
                    self.batch(config=config)
            else:
                with self.assertRaises(ValidationError):
                    production_batch_jira_reconciliation(self.fixture.store, config=config,
                        role='controller', batch=self.fixture.batch, observed_merge=self.fixture.merge,
                        now=self.args['now'], policy_context={'AWF-1': {'snapshot': self.args['observe_issue_policy']('AWF-1')['snapshot']}},
                        **{key: self.args[key] for key in ('observe_issue_identity', 'read_current_status',
                            'write_transition', 'read_transition')})
        else:
            provider = self.args['observe_provider_identity']()
            count_binding = dict(cloud_id=provider['cloud_id'], project_id=provider['project_id'],
                actor_id=provider['controller_actor_id'])
            rows = self.fixture.store.jira_operations('AWF-1')
            gate = {'closeout_record': {'binding': binding,
                'jira_transition_record_id': rows[0]['record']['record_id'] if rows else 'missing'}}
            args = dict(jira_enabled=True, merged_ticket='AWF-1', scope='project = AWF',
                observed_at=self.args['now'], jira_binding=count_binding, store=self.fixture.store,
                config=self.args['config'], count_gate=gate,
                reconcile_merged_ticket=lambda key: self.fail('legacy write route must never run'),
                fetch_scope_page=lambda *args: self.fail('foreign binding must refuse counts'),
                **{key: self.args[key] for key in ('observe_provider_identity', 'observe_issue_identity',
                    'observe_issue_policy', 'read_current_status')})
            with patch('agentic.closeout.require_jira_reconciliation_before_counts',
                    return_value={'status': 'PASS', 'count_allowed': True, 'ticket': 'AWF-1'}):
                if route == 'merge_observed':
                    result = production_merge_observed(lifecycle_state='MERGING',
                        lifecycle_facts={'merge_confirmed': True, 'candidate_matched': True}, jira_progress=args)['jira_progress']
                elif route == 'production_progress':
                    result = self.fixture.controller.production_post_merge_progress(**args)
                else:
                    result = post_merge_jira_progress(**args)
            self.assertEqual('UNOBSERVED', result['jira_state'])

    def test_pre5_lifecycle_incoming_identity(self):
        self.identities('lifecycle')

    def test_pre5_recovery_incoming_identity(self):
        self.identities('recovery')

    def test_pre5_assignment_incoming_identity(self):
        self.identities('assignment')

    def test_pre5_batch_closeout_incoming_identity(self):
        self.identities('closeout')

    def test_pre5_batch_reconciliation_incoming_identity(self):
        self.identities('reconciliation')

    def test_pre5_progress_incoming_identity(self):
        self.identities('progress')

    def test_pre5_production_progress_incoming_identity(self):
        self.identities('production_progress')

    def test_pre5_merge_observed_incoming_identity(self):
        self.identities('merge_observed')

    def test_pre5_configuration_matching_input_cannot_replace_either_journals_identity(self):
        for route in ('lifecycle', 'recovery', 'assignment', 'closeout', 'reconciliation',
                      'progress', 'production_progress', 'merge_observed'):
            self.identities(route, configuration_drift=True)

    def test_pre5_every_lifecycle_event_refuses_batch_only_identity_escape(self):
        from pathlib import Path
        events = [('WORKER_STARTED', 'DISPATCHED', {'run_registered': True, 'worktree_verified': True}),
                  ('PR_READY', 'PR_DRAFT', {'draft_cleared': True}),
                  ('OWNER_CHANGES_REQUESTED', 'READY_FOR_CRITIC', {'external_event_recorded': True, 'prior_evidence_invalidated': True}),
                  ('HEAD_CHANGED', 'READY_FOR_CRITIC', {'external_event_recorded': True, 'prior_evidence_invalidated': True}),
                  ('JIRA_RECONCILED', 'MERGED', {'merge_confirmed': True, 'closeout_valid': True})]
        for event, state, facts in events:
            for field in ('project_id', 'repository_id'):
                with self.subTest(event=event, field=field):
                    self.fixture.store = ContinuousControllerStore(
                        Path(self.fixture.temporary.name) / f'{event}-{field}.sqlite', ['B'])
                    self.seed('batch')
                    binding = self.candidate()
                    binding[field] = 'foreign-project' if field == 'project_id' else 999999
                    with self.assertRaises(ValidationError):
                        self.lifecycle(binding=binding, event=event, state=state, facts=facts)
                    self.assertFalse([call for call in self.spy.calls if call[0] == 'write'])

    def test_pre5_assignment_with_adapter_journal_accepts_candidate_revision(self):
        from pathlib import Path
        from agentic.jira_lifecycle import write_tier_assignment
        for history in ('ordinary', 'batch'):
            with self.subTest(history=history):
                self.fixture.store = ContinuousControllerStore(
                    Path(self.fixture.temporary.name) / f'assignment-candidate-{history}.sqlite', ['B'])
                self.seed(history)
                jira = Jira({**snapshot(key='AWF-1', epic='AWF-9'), 'project_key': 'AWF',
                             'labels': [], 'comments': []})
                jira.controller_store = self.fixture.store
                result = write_tier_assignment(jira,
                    dict(assignment_id='fixture', ticket_key='AWF-1', tier=3,
                        round_cap=3, owner_review_required=True, reasons=['governance'],
                        binding={**self.candidate(), 'candidate_id': 'e' * 64}),
                    config=self.args['config'], controller_actor_id='controller-1', acting_actor_id='controller-1')
                self.assertEqual('VERIFIED', result['read_back_status'])
                self.assertEqual(['read', 'labels', 'read', 'comment', 'read'], jira.calls)

    def test_pre5_assignment_without_journal_never_assumes_history_is_absent(self):
        from agentic.jira_lifecycle import write_tier_assignment
        jira = Jira({**snapshot(key='AWF-1', epic='AWF-9'), 'project_key': 'AWF',
                     'labels': [], 'comments': []})
        assignment = dict(assignment_id='fixture', ticket_key='AWF-1', tier=3,
            round_cap=3, owner_review_required=True, reasons=['governance'])
        with self.assertRaisesRegex(ValidationError, 'protected controller storage'):
            write_tier_assignment(jira, assignment, config=self.args['config'],
                controller_actor_id='controller-1', acting_actor_id='controller-1')
        self.assertFalse(set(jira.calls) & {'labels', 'comment'})

    def test_pre5_candidate_only_revision_after_each_journal_succeeds(self):
        from pathlib import Path
        for history in ('ordinary', 'batch'):
            with self.subTest(history=history):
                self.fixture.store = ContinuousControllerStore(
                    Path(self.fixture.temporary.name) / f'candidate-{history}.sqlite', ['B'])
                self.seed(history)
                revised = {**self.candidate(), 'candidate_id': 'e' * 64}
                result = self.lifecycle(binding=revised, event='PR_READY', state='PR_DRAFT',
                    facts={'draft_cleared': True},
                    read_current_status=lambda binding: {**self.spy.read_current_status(binding), 'status_id': 'In Progress'},
                    read_transition=lambda record, operation: {**self.spy.read_transition(record, operation), 'status': record['to_status_id']})
                self.assertEqual('SUCCEEDED', result['record']['status'])
                self.assertEqual(1, sum(op == 'write' for op, _ in self.spy.calls))


class AssignmentSharedAdmissionRegressions(unittest.TestCase):
    setUp = BatchRecoveryRegressions.setUp
    reopen = BatchRecoveryRegressions.reopen
    batch = BatchRecoveryRegressions.batch
    lifecycle = BatchRecoveryRegressions.lifecycle

    def jira(self):
        return Jira({**snapshot(key='AWF-1', epic='AWF-9'), 'project_key': 'AWF',
                     'labels': [], 'comments': []})

    def intake(self, jira, **kwargs):
        from agentic.intake_assignment import assign_intake
        ticket = dict(key='AWF-1', summary='Routine work', write_paths=['src/a.py'])
        return assign_intake(self.args['config'], ticket, {}, jira,
            now=self.args['now'], controller_actor_id='controller-1', **kwargs)

    def test_pre6_assignment_refuses_unresolved_lifecycle_and_batch(self):
        for history in ('ordinary', 'batch'):
            with self.subTest(history=history):
                self.setUp()
                def lost(*args):
                    raise TimeoutError('lost readback')
                if history == 'ordinary':
                    self.lifecycle(event='JIRA_RECONCILED', facts={'merge_confirmed': True,
                        'closeout_valid': True}, read_transition=lost)
                else:
                    self.batch(read_transition=lost)
                self.reopen()
                jira = self.jira()
                # Explicit adapter journal reproduces the original bypass.
                jira.controller_store = self.fixture.store
                with self.assertRaises(ValidationError):
                    self.intake(jira)
                self.assertFalse(set(jira.calls) & {'labels', 'comment'})

    def test_pre6_assignment_unknown_stops_lifecycle_and_batch_after_reopen(self):
        for route in ('ordinary', 'batch'):
            with self.subTest(route=route):
                self.setUp()
                jira = self.jira()
                jira.controller_store = self.fixture.store
                def lost(*args, **kwargs):
                    raise TimeoutError('lost comment response')
                jira.add_comment = lost
                with self.assertRaises(TierAssignmentOutcomeError):
                    self.intake(jira)
                self.reopen()
                self.spy.calls.clear()
                result = self.batch() if route == 'batch' else self.lifecycle(
                    event='JIRA_RECONCILED', facts={'merge_confirmed': True, 'closeout_valid': True})
                self.assertTrue(result['writes_stopped'])
                self.assertFalse([call for call in self.spy.calls if call[0] == 'write'])

    def test_pre6_successful_intake_pins_project_and_repository_identity(self):
        for section, field, value in [('project', 'id', 'other-project'),
                                       ('github', 'repository_id', 999999)]:
            with self.subTest(section=section):
                self.setUp()
                jira = self.jira()
                jira.controller_store = self.fixture.store
                self.assertEqual('VERIFIED', self.intake(jira)['jira']['read_back_status'])
                self.reopen()
                self.spy.calls.clear()
                with patch.dict(self.args['config'][section], {field: value}):
                    with self.assertRaises(ValidationError):
                        self.lifecycle(event='JIRA_RECONCILED', facts={'merge_confirmed': True,
                            'closeout_valid': True})
                self.assertFalse([call for call in self.spy.calls if call[0] == 'write'])

    def test_pre6_real_intake_and_project_start_accept_explicit_protected_store(self):
        from agentic.adoption_config import assign_project_start
        self.assertEqual('VERIFIED', self.intake(self.jira(),
            store=self.fixture.store)['jira']['read_back_status'])
        self.setUp()
        records = assign_project_start(self.args['config'],
            [dict(key='AWF-1', summary='Routine work', write_paths=['src/a.py'])], {},
            self.jira(), now=self.args['now'], controller_actor_id='controller-1',
            store=self.fixture.store)
        self.assertEqual('VERIFIED', records['AWF-1']['jira']['read_back_status'])


    def lost_assignment(self):
        jira = self.jira()
        original = jira.add_comment
        def lost(*args, **kwargs):
            original(*args, **kwargs)
            raise TimeoutError('response lost after comment applied')
        jira.add_comment = lost
        self.local_state = {}
        from agentic.intake_assignment import assign_intake
        with self.assertRaises(TierAssignmentOutcomeError):
            assign_intake(self.args['config'], dict(key='AWF-1', summary='Routine work',
                write_paths=['src/a.py']), self.local_state, jira, now=self.args['now'],
                controller_actor_id='controller-1', store=self.fixture.store)
        self.reopen()
        self.spy.calls.clear()
        return jira

    def recovery_evidence(self, record, jira):
        return dict(assignment_id=record['assignment_id'],
            assignment_sha256=record['assignment_sha256'], issue_id='AWF-1',
            jira_identity=copy.deepcopy(record['jira_identity']), labels=jira.issue['labels'],
            comment=jira.issue['comments'][0], observed_at=self.args['now'])

    def test_pre7_protected_current_assignment_restores_empty_and_stale_cache(self):
        from agentic.intake_assignment import assign_intake, _seal
        from agentic.continuous_controller import jira_assignment_state
        for cache in ('empty', 'stale_stop', 'stale_assignment'):
            with self.subTest(cache=cache):
                self.setUp()
                jira = self.lost_assignment()
                reads = []
                def observe(record):
                    reads.append(record['assignment_id'])
                    return self.recovery_evidence(record, jira)
                self.assertFalse(self.lifecycle(read_assignment=observe)['planned'])
                protected = jira_assignment_state(self.fixture.store)
                current = protected['tier_assignments']['AWF-1']
                local = {} if cache == 'empty' else copy.deepcopy(self.local_state)
                if cache == 'stale_stop':
                    local['jira_assignment_write_stops']['AWF-1']['assignment_id'] = 'obsolete'
                elif cache == 'stale_assignment':
                    local['tier_assignments'] = {'AWF-1': _seal({**current, 'assignment_id': 'obsolete'})}
                self.reopen()
                before = copy.deepcopy(protected)
                with self.assertRaisesRegex(ValidationError, 'trusted-owner audit'):
                    assign_intake(self.args['config'], dict(key='AWF-1', summary='Routine work',
                        write_paths=['src/a.py']), local, jira, now=self.args['now'],
                        controller_actor_id='controller-1', store=self.fixture.store)
                self.assertEqual(current, local['tier_assignments']['AWF-1'])
                self.assertNotIn('AWF-1', local.get('jira_assignment_write_stops', {}))
                self.assertEqual(before, jira_assignment_state(self.fixture.store))
                self.assertEqual(1, len(reads))
                self.assertEqual(['read', 'labels', 'read', 'comment'], jira.calls)
                self.assertEqual(1, len(jira.issue['comments']))
                self.assertEqual(1, sum(op == 'read' for op, _ in self.spy.calls))
                self.assertEqual(0, sum(op == 'write' for op, _ in self.spy.calls))

    def test_pre7_project_start_reuses_protected_assignment_without_writes(self):
        from agentic.adoption_config import assign_project_start
        jira = self.jira()
        inventory = [dict(key='AWF-1', summary='Routine work', write_paths=['src/a.py'])]
        first = assign_project_start(self.args['config'], inventory, {}, jira,
            now=self.args['now'], controller_actor_id='controller-1', store=self.fixture.store)
        self.assertEqual(['read', 'labels', 'read', 'comment', 'read'], jira.calls)
        for _ in range(2):
            self.reopen()
            local = {}
            recovered = assign_project_start(self.args['config'], inventory, local, jira,
                now=self.args['now'], controller_actor_id='controller-1', store=self.fixture.store)
            self.assertEqual(first['AWF-1']['assignment_id'], recovered['AWF-1']['assignment_id'])
            self.assertEqual(recovered['AWF-1'], local['tier_assignments']['AWF-1'])
            self.assertEqual(['read', 'labels', 'read', 'comment', 'read'], jira.calls)
            self.assertEqual([], self.spy.calls)

    def test_pre7_done_hold_allows_enabled_lifecycle_and_assignment_after_reopen(self):
        self.args['config']['jira']['lifecycle_writes']['done'] = False
        result = self.batch()
        self.assertEqual(['AWF-1'], result['held'])
        self.assertFalse(result['writes_stopped'])
        self.assertEqual([], self.spy.calls)
        for _ in range(2):
            self.reopen()
            self.assertFalse(self.lifecycle().get('writes_stopped', False))
        self.reopen()
        result = self.lifecycle(event='WORKER_STARTED', state='DISPATCHED',
            facts={'run_registered': True, 'worktree_verified': True},
            read_transition=lambda record, operation: {
                **self.spy.read_transition(record, operation), 'status': record['to_status_id']})
        self.assertEqual('SUCCEEDED', result['record']['status'])
        self.assertEqual(3, sum(op == 'read' for op, _ in self.spy.calls))
        self.assertEqual(1, sum(op == 'write' for op, _ in self.spy.calls))
        self.assertEqual(1, sum(op == 'read_back' for op, _ in self.spy.calls))
        self.assertEqual(['AWF-1'], self.batch()['held'])
        self.reopen()
        jira = self.jira()
        self.assertEqual('VERIFIED', self.intake(jira, store=self.fixture.store)['jira']['read_back_status'])
        self.assertEqual(['read', 'labels', 'read', 'comment', 'read'], jira.calls)
        self.assertEqual(3, sum(op == 'read' for op, _ in self.spy.calls))
        self.assertEqual(1, sum(op == 'write' for op, _ in self.spy.calls))

    def test_pre7_assignment_and_ordinary_history_retain_full_binding(self):
        from agentic.jira_lifecycle import write_tier_assignment
        for history in ('assignment', 'ordinary'):
            for field in ('requirements_hash', 'contract_hash', 'policy_hash', 'binding_form'):
                with self.subTest(history=history, field=field):
                    self.setUp()
                    binding = IncomingIdentityRegressions.candidate(self)
                    jira = self.jira()
                    if history == 'assignment':
                        assignment = dict(assignment_id='fixture', ticket_key='AWF-1', tier=3,
                            round_cap=3, owner_review_required=True, reasons=['governance'], binding=binding)
                        self.assertEqual('VERIFIED', write_tier_assignment(jira, assignment,
                            config=self.args['config'], controller_actor_id='controller-1',
                            acting_actor_id='controller-1', store=self.fixture.store)['read_back_status'])
                        self.assertEqual(['read', 'labels', 'read', 'comment', 'read'], jira.calls)
                        self.assertEqual([], self.spy.calls)
                    else:
                        result = self.lifecycle(binding=binding, event='WORKER_STARTED', state='DISPATCHED',
                            facts={'run_registered': True, 'worktree_verified': True},
                            read_transition=lambda record, operation: {
                                **self.spy.read_transition(record, operation), 'status': record['to_status_id']})
                        self.assertEqual('SUCCEEDED', result['record']['status'])
                        self.assertEqual(1, sum(op == 'read' for op, _ in self.spy.calls))
                        self.assertEqual(1, sum(op == 'write' for op, _ in self.spy.calls))
                        self.assertEqual(1, sum(op == 'read_back' for op, _ in self.spy.calls))
                    changed = {**binding, field: 'f' * 64} if field != 'binding_form' else {
                        key: value for key, value in binding.items()
                        if key not in {'contract_hash', 'policy_hash', 'candidate_id'}}
                    self.reopen()
                    self.spy.calls.clear()
                    before = list(jira.calls)
                    with self.assertRaises(ValidationError):
                        self.lifecycle(binding=changed, event='JIRA_RECONCILED',
                            facts={'merge_confirmed': True, 'closeout_valid': True})
                    self.assertEqual(before, jira.calls)
                    self.assertEqual(1, sum(op == 'read' for op, _ in self.spy.calls))
                    self.assertEqual(0, sum(op == 'write' for op, _ in self.spy.calls))
                    self.assertEqual(0, sum(op == 'read_back' for op, _ in self.spy.calls))

    def test_pre6_assignment_recovery_rejects_invalid_evidence_and_never_writes(self):
        from agentic.continuous_controller import jira_assignment_state
        jira = self.lost_assignment()
        original = jira_assignment_state(self.fixture.store)
        for field, value in [('assignment_id', 'foreign'), ('assignment_sha256', '0'*64),
                ('issue_id', 'AWF-2'), ('jira_identity', {}), ('labels', []),
                ('comment', {}), ('observed_at', '2020-01-01T00:00:00Z')]:
            with self.subTest(field=field):
                result = self.lifecycle(read_assignment=lambda record: {
                    **self.recovery_evidence(record, jira), field: value})
                self.assertTrue(result['writes_stopped'])
                self.assertEqual(original, jira_assignment_state(self.fixture.store))
                self.assertFalse([call for call in self.spy.calls if call[0] == 'write'])

    def test_pre6_assignment_recovery_uses_observer_once_and_unblocks_both_routes(self):
        from agentic.continuous_controller import jira_assignment_state
        for route in ('ordinary', 'batch'):
            with self.subTest(route=route):
                self.setUp()
                jira = self.lost_assignment()
                calls, writes = [], list(jira.calls)
                def observe(record):
                    calls.append(record)
                    return self.recovery_evidence(record, jira)
                result = self.lifecycle(read_assignment=observe)
                self.assertFalse(result['planned'])
                self.assertEqual(1, len(calls))
                self.assertEqual(writes, jira.calls)
                self.assertFalse([call for call in self.spy.calls if call[0] == 'write'])
                self.assertNotIn('AWF-1', jira_assignment_state(self.fixture.store)['jira_assignment_write_stops'])
                self.reopen()
                result = self.batch() if route == 'batch' else self.lifecycle(
                    event='JIRA_RECONCILED', facts={'merge_confirmed': True, 'closeout_valid': True})
                self.assertFalse(result['writes_stopped'])
                self.assertEqual(1, sum(call[0] == 'write' for call in self.spy.calls))
                self.assertEqual(writes, jira.calls)

    def test_pre6_recovery_synchronizes_existing_intake_receipt_without_reissuing(self):
        from agentic.intake_assignment import assign_intake
        jira = self.lost_assignment()
        self.lifecycle(read_assignment=lambda record: self.recovery_evidence(record, jira))
        calls = list(jira.calls)
        with self.assertRaisesRegex(ValidationError, 'trusted-owner audit'):
            assign_intake(self.args['config'], dict(key='AWF-1', summary='Routine work',
                write_paths=['src/a.py']), self.local_state, jira, now=self.args['now'],
                controller_actor_id='controller-1', store=self.fixture.store)
        self.assertEqual('VERIFIED', self.local_state['tier_assignments']['AWF-1']['jira']['read_back_status'])
        self.assertNotIn('AWF-1', self.local_state['jira_assignment_write_stops'])
        self.assertEqual(calls, jira.calls)

    def test_pre6_store_inside_worktree_refuses_before_mutation(self):
        from pathlib import Path
        from agentic.continuous_controller import jira_assignment_state
        with self.assertRaises(ValidationError):
            ContinuousControllerStore(self.fixture.store.path, ['B'],
                worktree_roots=[self.fixture.store.path.parent])
        # Use-time containment also rejects a store whose protected location moved.
        self.fixture.store.worktree_roots = (self.fixture.store.path.parent,)
        jira = self.jira()
        with self.assertRaises(ValidationError):
            self.intake(jira, store=self.fixture.store)
        self.assertFalse(set(jira.calls) & {'labels', 'comment'})


    @skip_unless_source_repo("Bootstrap is source-only", "scripts/bootstrap_project.py")
    def test_pre6_bootstrap_intake_project_start_and_owner_change_forward_store(self):
        import importlib.util
        import json
        from pathlib import Path
        from types import SimpleNamespace
        from test_intake_assignment import owner_source, verify_owner_source
        from intake_policy_fixture import accepted_intake_policy
        spec = importlib.util.spec_from_file_location('assignment_bootstrap_regression',
            scope_fixture.ROOT / 'scripts/bootstrap_project.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        for route in ('project_start_inventory', 'ticket_intake'):
            with self.subTest(route=route):
                self.setUp()
                folder = Path(self.fixture.temporary.name)
                dest = folder / 'project'
                (dest / '.agentic').mkdir(parents=True)
                cfg = copy.deepcopy(self.args['config'])
                cfg['project'].update(id='11111111-1111-4111-8111-111111111111',
                                      name='Synthetic assignment project', short_name='AWF')
                for review in cfg['specialist_reviews'].values():
                    review['reviewer_identity'] = '@fixture-reviewer'
                cfg['validation']['commands'] = ['python -m unittest']
                cfg['merge_gate']['trusted_owner_ids'] = [1001]
                (dest / '.agentic/PROJECT_CONFIG.yaml').write_text(json.dumps(cfg), encoding='utf-8')
                ticket = dict(key='AWF-1', summary='Routine work', write_paths=['src/a.py'])
                source = folder / 'input.json'
                source.write_text(json.dumps([ticket] if route == 'project_start_inventory' else ticket), encoding='utf-8')
                args = SimpleNamespace(project_start_inventory=None, ticket_intake=None,
                    assignment_change=None, assignment_state=folder / 'assignment.json',
                    dest=dest, controller_actor_id='controller-1', assignment_now=self.args['now'],
                    recover=False, dry_run=False)
                setattr(args, route, source)
                jira = self.jira()
                with self.assertRaisesRegex(ValidationError, 'protected controller storage'):
                    module._run_assignment_path(args, jira, None)
                self.assertFalse(set(jira.calls) & {'labels', 'comment'})
                result = module._run_assignment_path(args, jira, None, store=self.fixture.store)
                self.assertEqual({'AWF-1'}, set(result))
                state = json.loads(args.assignment_state.read_text(encoding='utf-8'))
                current = state['tier_assignments']['AWF-1']
                source.write_text(json.dumps(dict(ticket_key='AWF-1', requested_tier=3,
                    requested_cap=3, reason='Governance scope', owner_source=owner_source(
                    'AWF-1', current['assignment_id'], 3, 3, 'Governance scope'))), encoding='utf-8')
                setattr(args, route, None)
                args.assignment_change = source
                self.fixture.store.worktree_roots = (dest,)
                with accepted_intake_policy(cfg, dest):
                    module._run_assignment_path(args, jira, verify_owner_source, store=self.fixture.store)
                state = json.loads(args.assignment_state.read_text(encoding='utf-8'))
                self.assertEqual(3, state['tier_assignments']['AWF-1']['tier'])
                self.assertEqual(2, sum(call == 'comment' for call in jira.calls))


    def test_pre6_read_before_failure_recovers_only_locally_proven_unattempted_assignment(self):
        from agentic.intake_assignment import assign_intake
        from agentic.continuous_controller import jira_assignment_state
        jira, local = self.jira(), {}
        read = jira.read_issue
        def lost(key):
            jira.calls.append('read')
            raise TimeoutError('pre-write read failed')
        jira.read_issue = lost
        ticket = dict(key='AWF-1', summary='Routine work', write_paths=['src/a.py'])
        with self.assertRaises(TierAssignmentOutcomeError):
            assign_intake(self.args['config'], ticket, local, jira, now=self.args['now'],
                controller_actor_id='controller-1', store=self.fixture.store)
        self.reopen()
        self.assertTrue(self.lifecycle(event='JIRA_RECONCILED', facts={
            'merge_confirmed': True, 'closeout_valid': True})['writes_stopped'])
        result = self.lifecycle()
        self.assertFalse(result['planned'])
        self.assertNotIn('AWF-1', jira_assignment_state(self.fixture.store)['jira_assignment_write_stops'])
        self.assertFalse(set(jira.calls) & {'labels', 'comment'})
        self.assertFalse([call for call in self.spy.calls if call[0] == 'write'])
        jira.read_issue = read
        self.assertEqual('VERIFIED', assign_intake(self.args['config'], ticket, local, jira,
            now=self.args['now'], controller_actor_id='controller-1',
            store=self.fixture.store)['jira']['read_back_status'])
        self.assertEqual(1, jira.calls.count('labels'))
        self.assertEqual(1, jira.calls.count('comment'))


class SecondLookUpgradeRegressions(unittest.TestCase):
    setUp = scope_fixture.JiraMutationScopeTests.setUp
    policy = AssignmentRegressions.policy
    done = AssignmentRegressions.done
    transition_evidence = AssignmentRegressions.transition_evidence

    def legacy_worker(self, status='SUCCEEDED'):
        self.writes = []
        self.done(event='WORKER_STARTED', state='DISPATCHED',
            facts={'run_registered': True, 'worktree_verified': True},
            read_transition=lambda r, o: {**self.transition_evidence(r, o), 'status': 'In Progress'})
        row = self.store.jira_operations(KEY)[0]
        with self.store.transaction() as db:
            db.execute('DELETE FROM controller_meta WHERE key=?', ('jira-identity:' + row['operation_id'],))
            db.execute('UPDATE controller_jira_operation SET status=? WHERE operation_id=?', (status, row['operation_id']))
        return self.store.jira_operations(KEY)[0]

    def ready(self, **overrides):
        return self.done(event='PR_READY', state='PR_DRAFT', facts={'draft_cleared': True},
            read_current_status=lambda b: dict(issue_id=KEY, status_id='In Progress',
                observed_at=NOW, jira_provider=self.provider),
            read_transition=lambda r, o: {**self.transition_evidence(r, o), 'status': r['to_status_id']},
            **overrides)

    def test_second_look_healthy_legacy_adopts_once_then_refuses_drift(self):
        from agentic.canonical import loads
        row = self.legacy_worker()
        with self.assertRaisesRegex(ValidationError, 'jira-identity-adopt'):
            self.ready()
        adopt_history(self.store, self.config)
        self.assertEqual('SUCCEEDED', self.ready()['record']['status'])
        self.assertEqual(row, self.store.jira_operations(KEY)[0])
        key = 'jira-identity:' + row['operation_id']
        with self.store.connection() as db:
            pin = db.execute('SELECT value FROM controller_meta WHERE key=?', (key,)).fetchone()['value']
        adopted = loads(pin)
        self.assertEqual('ADOPTED_LEGACY_SUCCEEDED', adopted['provenance']['kind'])
        self.assertEqual(fingerprint('accepted-project-config', self.config), adopted['provenance']['accepted_config_sha256'])
        self.store = ContinuousControllerStore(self.store.path, ['A'])
        self.assertFalse(self.done(event='BLOCK', facts={})['planned'])
        for section, field, value in [('project', 'id', 'changed-project'), ('github', 'repository_id', 999999)]:
            with self.subTest(section=section), patch.dict(self.config[section], {field: value}):
                with self.assertRaises(ValidationError):
                    self.ready()
        with self.store.connection() as db:
            self.assertEqual(pin, db.execute('SELECT value FROM controller_meta WHERE key=?', (key,)).fetchone()['value'])
        self.assertEqual(2, len(self.writes))

    def test_second_look_unhealthy_legacy_never_adopts(self):
        for status in ('UNKNOWN', 'FAILED', 'IN_FLIGHT'):
            with self.subTest(status=status):
                self.setUp()
                row = self.legacy_worker(status)
                with self.assertRaises(ValidationError):
                    self.ready()
                self.assertEqual(row, self.store.jira_operations(KEY)[0])
                with self.store.connection() as db:
                    self.assertIsNone(db.execute('SELECT value FROM controller_meta WHERE key=?',
                        ('jira-identity:' + row['operation_id'],)).fetchone())
                self.assertEqual(1, len(self.writes))

    def test_second_look_corrupt_success_cannot_adopt(self):
        row = self.legacy_worker()
        with self.store.transaction() as db:
            db.execute('UPDATE controller_jira_operation SET readback_json=? WHERE operation_id=?',
                ('{}', row['operation_id']))
        with self.assertRaises(ValidationError):
            self.ready()
        self.assertEqual(1, len(self.writes))

    def test_second_look_disabled_cli_accepts_legacy_adapter_without_jira_calls(self):
        import importlib.util
        from contextlib import redirect_stdout
        import io
        spec = importlib.util.spec_from_file_location('second_look_cli', scope_fixture.ROOT / '.agentic/scripts/continuous_controller.py')
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        self.config['jira']['enabled'] = False
        argv = ['--state', str(self.store.path), '--stream', 'A', '--worktree-root', str(scope_fixture.ROOT), 'merge-observed',
            '--lifecycle-state', 'MERGING', '--lifecycle-facts', 'facts.json',
            '--jira-progress', 'progress.json', '--repository-root', str(scope_fixture.ROOT)]
        progress = dict(jira_enabled=False, merged_ticket=KEY, scope='project = EX',
            observed_at=NOW, jira_binding=dict(cloud_id='fixture-cloud', project_id='fixture-project',
            actor_id='fixture-controller'), count_gate={})
        # The 1.9.5 adapter has the progress callback but no four new Jira observers.
        adapters = {name: lambda *a: self.fail('disabled Jira must perform no adapter operation')
            for name in ('fetch_scope_page', 'observe_accepted_project_config', 'observe_closeout_record')}
        def load(path):
            return {'facts.json': {'merge_confirmed': True, 'candidate_matched': True}, 'progress.json': progress}.get(str(path), self.config)
        with patch.object(cli, 'load', side_effect=load), patch.object(cli, 'ContinuousControllerStore', return_value=self.store), \
             patch.object(cli, '_load_reviewed_adapters', return_value=adapters), \
             patch.object(cli, '_count_gate_inputs', return_value={}), \
             patch('agentic.closeout.require_jira_reconciliation_before_counts',
                   return_value={'status': 'PASS', 'count_allowed': True, 'ticket': KEY}), redirect_stdout(io.StringIO()):
            self.assertEqual(0, cli.main(argv))


class SecondLookAssignmentRegressions(unittest.TestCase):
    setUp = AssignmentSharedAdmissionRegressions.setUp
    jira = AssignmentSharedAdmissionRegressions.jira
    lifecycle = AssignmentSharedAdmissionRegressions.lifecycle
    reopen = AssignmentSharedAdmissionRegressions.reopen
    batch = AssignmentSharedAdmissionRegressions.batch

    def test_second_look_batch_accepts_historical_observer_and_adopts_legacy_success(self):
        from agentic.canonical import loads
        for historical in (False, True):
            with self.subTest(historical=historical):
                self.setUp()
                self.assertEqual('SUCCEEDED', self.lifecycle(event='WORKER_STARTED', state='DISPATCHED',
                    facts={'run_registered': True, 'worktree_verified': True},
                    read_transition=lambda r,o: {**self.spy.read_transition(r,o), 'status': r['to_status_id']})['record']['status'])
                row = self.fixture.store.jira_operations('AWF-1')[0]
                key = 'jira-identity:' + row['operation_id']
                with self.fixture.store.transaction() as db:
                    history = loads(db.execute('SELECT value FROM controller_meta WHERE key=?', (key,)).fetchone()['value'])
                    db.execute('DELETE FROM controller_meta WHERE key=?', (key,))
                self.reopen()
                reads = []
                callbacks = {'observe_jira_operation_identity': lambda r: reads.append(r['operation_id']) or history} if historical else {}
                if not historical:
                    adopt_history(self.fixture.store, self.fixture.config)
                self.assertTrue(self.batch(**callbacks)['complete'])
                self.assertEqual([row['operation_id']] if historical else [], reads)
                self.assertEqual(row, self.fixture.store.jira_operations('AWF-1')[0])
                self.assertEqual(1, len(self.spy.writes))

    def test_second_look_interrupted_claim_uses_issue_scoped_production_recovery(self):
        def crash(record):
            self.spy.write_transition(record)
            raise SystemExit('synthetic interruption after POST')
        with self.assertRaises(SystemExit):
            self.lifecycle(event='WORKER_STARTED', state='DISPATCHED',
                facts={'run_registered': True, 'worktree_verified': True}, write_transition=crash)
        self.assertEqual('IN_FLIGHT', self.fixture.store.jira_operations('AWF-1')[0]['status'])
        self.reopen()
        with patch.object(self.fixture.store, 'recover_jira_operations', wraps=self.fixture.store.recover_jira_operations) as recover:
            self.assertTrue(self.lifecycle(read_transition=lambda r,o: {})['writes_stopped'])
        recover.assert_called_once_with(self.args['now'], issue_id='AWF-1')
        self.assertEqual('UNKNOWN', self.fixture.store.jira_operations('AWF-1')[0]['status'])
        self.assertEqual(1, len(self.spy.writes))

    def test_second_look_owner_change_restores_current_before_authentication(self):
        from agentic.intake_assignment import assign_intake
        from intake_policy_fixture import change_assignment_with_policy as change_assignment
        from agentic.continuous_controller import jira_assignment_state
        from test_intake_assignment import owner_source, verify_owner_source
        config = self.args['config']
        config['project'].update(id='11111111-1111-4111-8111-111111111111',
                                 name='Synthetic assignment project', short_name='AWF')
        for review in config['specialist_reviews'].values():
            review['reviewer_identity'] = '@fixture-reviewer'
        config['validation']['commands'] = ['python -m unittest']
        config['merge_gate']['trusted_owner_ids'] = [1001]
        jira, cache = self.jira(), {}
        first = assign_intake(config, dict(key='AWF-1', summary='Routine work', write_paths=['src/a.py']),
            cache, jira, now=self.args['now'], controller_actor_id='controller-1', store=self.fixture.store)
        stale = copy.deepcopy(cache)
        second = change_assignment(config, 'AWF-1', cache, jira, requested_tier=3, requested_cap=3,
            reason='Governance scope', owner_source=owner_source('AWF-1', first['assignment_id'], 3, 3, 'Governance scope'),
            verify_owner_source=verify_owner_source, now=self.args['now'], controller_actor_id='controller-1', store=self.fixture.store)
        before, calls = jira_assignment_state(self.fixture.store), list(jira.calls)
        self.reopen()
        for local in (stale, {}):
            with self.subTest(empty=not local), self.assertRaises(ValidationError):
                change_assignment(config, 'AWF-1', local, jira, requested_tier=2, requested_cap=3,
                    reason='Obsolete command', owner_source=owner_source('AWF-1', first['assignment_id'], 2, 3, 'Obsolete command'),
                    verify_owner_source=verify_owner_source, now=self.args['now'], controller_actor_id='controller-1', store=self.fixture.store)
            self.assertEqual(second['assignment_id'], local['tier_assignments']['AWF-1']['assignment_id'])
        self.assertEqual(before, jira_assignment_state(self.fixture.store))
        self.assertEqual(calls, jira.calls)


class SecondLookReferenceRegressions(unittest.TestCase):
    def adapter_fixture(self):
        import tempfile
        import runpy
        from pathlib import Path
        from test_reference_controller_adapter import _base_config, FakeClock, FakeRunner, FakeHttp, NOW as ADAPTER_NOW
        temporary = tempfile.TemporaryDirectory(prefix='awf243-second-look-')
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        config = _base_config(root)
        clock = FakeClock()
        http = FakeHttp()
        build = runpy.run_path(str(scope_fixture.ROOT / '.agentic/adapters/reference_controller_adapter.py'))['build_adapters']
        def adapters():
            return build({**config, '_clock': clock, '_runner': FakeRunner(), '_http_transport': http})
        import json
        policy = json.loads(Path(config['observations']['accepted_project_config']['path']).read_text())
        return root, config, clock, http, adapters, policy, ADAPTER_NOW

    def test_second_look_reference_adopts_healthy_and_reads_historical_identity(self):
        import json
        from pathlib import Path
        from agentic.canonical import loads
        root, config, clock, http, adapters, policy, now = self.adapter_fixture()
        store = ContinuousControllerStore(root / 'controller.sqlite', ['A'])
        calls = adapters()
        provider = dict(cloud_id='cloud-1', site='https://jira.example.invalid', project_id='project-1', project_key='EX', controller_actor_id='controller')
        def invoke(**overrides):
            args = {key: calls[key] for key in ('observe_provider_identity', 'observe_issue_identity', 'observe_issue_policy')}
            args.update(config=policy, contract={}, event='BLOCK', facts={},
                binding={'issue_id': KEY}, issue_type='LEAF', state='IN_PROGRESS', producer_id='controller',
                run_id='fixture', now=now, evidence=[], transition_id='3',
                read_current_status=lambda b: dict(issue_id=KEY, status_id='10119', observed_at=now, jira_provider=provider),
                write_transition=lambda r: dict(operation_id=r['operation_id'], issue_id=KEY, status='ATTEMPTED', observed_at=now, jira_provider=provider),
                read_transition=lambda r,o: dict(issue_id=KEY, status=r['to_status_id'], actor='controller', observed_at=now, jira_provider=provider))
            return production_jira_lifecycle(store, **{**args, **overrides})
        import os
        with patch.dict(os.environ, {'AWF_JIRA_TOKEN': 'fixture-token'}):
            self.assertEqual('SUCCEEDED', invoke(event='WORKER_STARTED', state='DISPATCHED',
                facts={'run_registered': True, 'worktree_verified': True},
                read_current_status=lambda b: dict(issue_id=KEY, status_id='10118', observed_at=now, jira_provider=provider))['record']['status'])
            record = store.jira_operations(KEY)[0]['record']
            with store.transaction() as db:
                db.execute('DELETE FROM controller_meta WHERE key=?', ('jira-identity:' + record['operation_id'],))
            self.assertIn('observe_jira_operation_identity', calls)
            with self.assertRaisesRegex(ValidationError, 'jira-identity-adopt'):
                invoke(observe_jira_operation_identity=calls['observe_jira_operation_identity'])
            adopt_history(store, policy)
            self.assertFalse(invoke(observe_jira_operation_identity=calls['observe_jira_operation_identity'])['planned'])
            with store.connection() as db:
                pin = loads(db.execute('SELECT value FROM controller_meta WHERE key=?', ('jira-identity:' + record['operation_id'],)).fetchone()['value'])
            self.assertEqual('ADOPTED_LEGACY_SUCCEEDED', pin['provenance']['kind'])
            # Independent historical envelopes restore unresolved rows; current configuration never does.
            pin.pop('provenance')
            Path(config['observations']['jira_transition_directory'], record['operation_id'] + '.json').write_text(json.dumps(pin))
            with store.transaction() as db:
                db.execute('DELETE FROM controller_meta WHERE key=?', ('jira-identity:' + record['operation_id'],))
                db.execute("UPDATE controller_jira_operation SET status='UNKNOWN' WHERE operation_id=?", (record['operation_id'],))
            self.assertFalse(invoke(observe_jira_operation_identity=adapters()['observe_jira_operation_identity'])['planned'])
            self.assertEqual('SUCCEEDED', store.jira_operations(KEY)[0]['status'])

    def test_second_look_reference_assignment_recovery(self):
        import json
        import os
        from agentic.intake_assignment import assign_intake
        from agentic.continuous_controller import jira_assignment_state
        root, config, clock, http, adapters, policy, now = self.adapter_fixture()
        store = ContinuousControllerStore(root / 'controller.sqlite', ['A'])
        jira = Jira({**snapshot(), 'labels': ['awf-fixture'], 'comments': []})
        write = jira.add_comment
        def lost(*args, **kwargs):
            write(*args, **kwargs)
            raise TimeoutError('response lost after assignment comment')
        jira.add_comment = lost
        with self.assertRaises(TierAssignmentOutcomeError):
            assign_intake(policy, dict(key=KEY, summary='Routine work', write_paths=['src/a.py']), {},
                jira, now=now, controller_actor_id='controller', store=store)
        original = http.request
        def request(method, url, **kwargs):
            status, body = original(method, url, **kwargs)
            if method == 'GET' and '/issue/' in url and 'fields=labels' in url:
                body = json.dumps({'key': KEY, 'fields': {'labels': jira.issue['labels'],
                    'comment': {'comments': [dict(id=c['id'], body=c['body'], author={'accountId': c['author_id']})
                        for c in jira.issue['comments']], 'total': len(jira.issue['comments'])}}})
            return status, body
        http.request = request
        calls = adapters()
        self.assertIn('read_assignment', calls)
        args = dict(config=policy, contract={}, event='BLOCK', facts={}, binding={'issue_id': KEY},
            issue_type='LEAF', state='IN_PROGRESS', producer_id='controller', run_id='fixture',
            now=now, evidence=[], transition_id='3', **{key: calls[key] for key in
                ('observe_provider_identity', 'observe_issue_identity', 'observe_issue_policy',
                 'read_current_status', 'write_transition', 'read_transition', 'read_assignment')})
        with patch.dict(os.environ, {'AWF_JIRA_TOKEN': 'fixture-token'}):
            self.assertFalse(production_jira_lifecycle(store, **args)['planned'])
        self.assertNotIn(KEY, jira_assignment_state(store)['jira_assignment_write_stops'])
        self.assertFalse([call for call in http.calls if call[0] == 'POST'])
        self.assertEqual(1, jira.calls.count('comment'))

    def test_second_look_closeout_observer_uses_the_original_provider_boundary(self):
        import json
        import os
        from pathlib import Path
        root, config, clock, http, adapters, policy, now = self.adapter_fixture()
        clock.value = '2026-10-09T08:05:00Z'
        original, posts = http.request, []
        def request(method, url, **kwargs):
            status, body = original(method, url, **kwargs)
            if method == 'POST':
                posts.append(url)
            if method == 'GET' and '/issue/' in url and 'fields=status' in url:
                value = json.loads(body)
                value['key'] = KEY
                value['fields']['status']['id'] = '10120' if posts else '10117'
                value['fields']['updated'] = now if posts else '2026-10-09T07:59:59Z'
                if 'expand=changelog' in url:
                    for history in value['changelog']['histories']:
                        if history['id'] == '1':
                            history['items'][0]['to'] = '10117'
                        else:
                            history['items'][0].update({'from': '10117', 'to': '10120'})
                body = json.dumps(value)
            return status, body
        http.request = request
        calls = adapters()
        store = ContinuousControllerStore(root / 'controller.sqlite', ['A'])
        with patch.dict(os.environ, {'AWF_JIRA_TOKEN': 'fixture-token'}):
            result = production_jira_lifecycle(store, config=policy, contract={}, event='JIRA_RECONCILED',
                facts={'merge_confirmed': True, 'closeout_valid': True}, binding={'issue_id': KEY},
                issue_type='LEAF', state='MERGED', producer_id='controller', run_id='fixture',
                now=clock.value, evidence=[], transition_id='31', merge_result_id='merge-1',
                **{key: calls[key] for key in ('observe_provider_identity', 'observe_issue_identity',
                    'observe_issue_policy', 'read_current_status', 'write_transition', 'read_transition')})
            self.assertEqual('SUCCEEDED', result['record']['status'])
            record = result['record']
            Path(config['observations']['jira_transition_directory'], record['record_id'] + '.json').write_text(json.dumps({'record': record}))
            observed = adapters()['observe_jira_reconciliation'](dict(operation='JIRA_RECONCILIATION',
                provider_identity=record['jira_provider'], source_identity='jira_issue_transition_and_readback',
                binding=record['binding'], issue_id=KEY, transition_record_id=record['record_id'], expected_status_id='10120'))
            self.assertEqual(record, observed['result']['record'])
            self.assertEqual(1, len(posts))
            def older(method, url, **kwargs):
                status, body = request(method, url, **kwargs)
                if 'expand=changelog' in url:
                    value = json.loads(body)
                    value['changelog']['histories'][0]['created'] = '2026-10-09T07:59:59Z'
                    body = json.dumps(value)
                return status, body
            http.request = older
            with self.assertRaises(ValidationError):
                adapters()['observe_jira_reconciliation'](dict(operation='JIRA_RECONCILIATION',
                    provider_identity=record['jira_provider'], source_identity='jira_issue_transition_and_readback',
                    binding=record['binding'], issue_id=KEY, transition_record_id=record['record_id'], expected_status_id='10120'))
            self.assertEqual(1, len(posts))

    def test_second_look_clock_skew_and_earlier_transition(self):
        import json
        import os
        from datetime import timedelta
        from agentic.canonical import timestamp
        for skew in (-300, -2, 2, 300):
            for scenario in ('success', 'earlier', 'lost'):
                earlier, lost = scenario == 'earlier', scenario == 'lost'
                with self.subTest(skew=skew, scenario=scenario):
                    root, config, clock, http, adapters, policy, jira_now = self.adapter_fixture()
                    clock.value = (timestamp(jira_now) + timedelta(seconds=skew)).isoformat().replace('+00:00', 'Z')
                    original, posted = http.request, []
                    before_time = (timestamp(jira_now) - timedelta(seconds=1)).isoformat().replace('+00:00', 'Z')
                    def request(method, url, **kwargs):
                        status, body = original(method, url, **kwargs)
                        if method == 'POST':
                            posted.append(url)
                        if method == 'GET' and '/issue/' in url and 'fields=status' in url:
                            value = json.loads(body)
                            value['key'] = KEY
                            value['fields']['status']['id'] = '10119' if posted else '10118'
                            value['fields']['updated'] = jira_now if posted else before_time
                            if 'expand=changelog' in url and posted:
                                history = value['changelog']['histories'][0]
                                history['created'] = before_time if earlier else jira_now
                                history['items'][0]['from'] = '10118'
                            body = json.dumps(value)
                        return status, body
                    http.request = request
                    store = ContinuousControllerStore(root / 'controller.sqlite', ['A'])
                    calls = adapters()
                    args = dict(config=policy, contract={}, event='WORKER_STARTED',
                        facts={'run_registered': True, 'worktree_verified': True}, binding={'issue_id': KEY},
                        issue_type='LEAF', state='DISPATCHED', producer_id='controller', run_id='fixture',
                        now=clock.value, evidence=[], transition_id='21', **{key: calls[key] for key in
                        ('observe_provider_identity', 'observe_issue_identity', 'observe_issue_policy',
                         'read_current_status', 'write_transition', 'read_transition')})
                    with patch.dict(os.environ, {'AWF_JIRA_TOKEN': 'fixture-token'}):
                        if lost:
                            def timeout(record, operation):
                                raise TimeoutError('response lost after successful POST')
                            args['read_transition'] = timeout
                        result = production_jira_lifecycle(store, **args)
                        self.assertEqual('UNKNOWN' if earlier or lost else 'SUCCEEDED', result['record']['status'])
                        # Reload the adapter and journal: BLOCK and PR_READY must not reissue.
                        store = ContinuousControllerStore(store.path, ['A'])
                        calls = adapters()
                        args.update(event='BLOCK', facts={}, **{key: calls[key] for key in
                            ('read_current_status', 'write_transition', 'read_transition')})
                        blocked = production_jira_lifecycle(store, **args)
                        self.assertEqual(earlier, blocked.get('writes_stopped', False))
                        self.assertEqual(1, len(posted))
                        if not earlier:
                            # Preserve a read-only no-op when already at the requested target.
                            policy['jira']['status_map']['in_review'] = '10119'
                            args.update(event='PR_READY', facts={'draft_cleared': True}, state='PR_DRAFT')
                            self.assertFalse(production_jira_lifecycle(store, **args)['planned'])
                            self.assertEqual(1, len(posted))


class PreEightClaimRegressions(unittest.TestCase):
    setUp = SecondLookUpgradeRegressions.setUp
    policy = SecondLookUpgradeRegressions.policy
    done = SecondLookUpgradeRegressions.done
    transition_evidence = SecondLookUpgradeRegressions.transition_evidence
    legacy_worker = SecondLookUpgradeRegressions.legacy_worker
    ready = SecondLookUpgradeRegressions.ready

    def test_pre8_explicit_cli_adoption_is_durable_idempotent_and_never_rewrites_history(self):
        import json
        import subprocess
        import sys
        from pathlib import Path
        row = self.legacy_worker()
        config_path = Path(self.temp.name) / 'accepted-config.json'
        config_path.write_text(json.dumps(self.config), encoding='utf-8')
        command = [sys.executable, '-B', str(scope_fixture.ROOT / '.agentic/scripts/continuous_controller.py'),
            '--state', str(self.store.path), '--stream', 'A', '--worktree-root', str(scope_fixture.ROOT),
            '--project-config', str(config_path), 'jira-identity-adopt',
            '--expected-project-id', self.config['project']['id'],
            '--expected-repository-id', str(self.config['github']['repository_id']),
            '--operator', 'fixture-owner', '--now', NOW]
        def run(args):
            return subprocess.run(args, capture_output=True, text=True, timeout=30)
        wrong = command.copy()
        wrong[wrong.index('--expected-repository-id') + 1] = '999999'
        self.assertNotEqual(0, run(wrong).returncode)
        self.assertEqual(row, self.store.jira_operations(KEY)[0])
        first = run(command)
        self.assertEqual(0, first.returncode, first.stderr)
        self.assertEqual([row['operation_id']], json.loads(first.stdout)['adopted_operations'])
        self.store = ContinuousControllerStore(self.store.path, ['A'])
        with self.store.connection() as db:
            pin = db.execute('SELECT value FROM controller_meta WHERE key=?', ('jira-identity:' + row['operation_id'],)).fetchone()['value']
        self.assertEqual('OPERATOR_SUPPLIED_NOT_OBSERVED', json.loads(pin)['provenance']['source'])
        second = run(command)
        self.assertEqual(0, second.returncode, second.stderr)
        self.assertEqual([], json.loads(second.stdout)['adopted_operations'])
        self.assertEqual(row, self.store.jira_operations(KEY)[0])
        changed = copy.deepcopy(self.config)
        changed['github']['repository_id'] = 999999
        config_path.write_text(json.dumps(changed), encoding='utf-8')
        self.assertNotEqual(0, run(wrong).returncode)
        with self.store.connection() as db:
            self.assertEqual(pin, db.execute('SELECT value FROM controller_meta WHERE key=?', ('jira-identity:' + row['operation_id'],)).fetchone()['value'])
        self.assertEqual(row, self.store.jira_operations(KEY)[0])
        self.assertEqual(1, len(self.writes))
    def test_pre8_invalidated_own_claim_never_writes(self):
        from contextlib import contextmanager
        import agentic.continuous_controller as controller
        original = controller._batch_jira_ownership
        self.writes = []
        @contextmanager
        def ownership(store, **kwargs):
            if kwargs.get('issue_id') == KEY and not kwargs.get('operation_id'):
                rows = store.jira_operations(KEY)
                if rows and rows[-1]['status'] == 'IN_FLIGHT':
                    store.mark_jira_unknown(rows[-1]['operation_id'], NOW)
            with original(store, **kwargs) as owned:
                yield owned
        with patch.object(controller, '_batch_jira_ownership', ownership):
            result = self.done()
        self.assertTrue(result['writes_stopped'])
        self.assertEqual([], self.writes)
        self.assertEqual('UNKNOWN', self.store.jira_operations(KEY)[0]['status'])

    def test_pre8_live_waiting_writer_blocks_recovery_without_claim_change(self):
        from contextlib import contextmanager
        import agentic.continuous_controller as controller
        original = controller._batch_jira_ownership
        self.writes, attempted = [], []
        @contextmanager
        def ownership(store, **kwargs):
            if kwargs.get('issue_id') == KEY and not kwargs.get('operation_id') and not attempted:
                rows = store.jira_operations(KEY)
                if rows and rows[-1]['status'] == 'IN_FLIGHT':
                    attempted.append(True)
                    before = rows[-1]
                    result = self.done(event='BLOCK', facts={}, read_transition=lambda r,o: {})
                    self.assertTrue(result['writes_stopped'])
                    self.assertEqual(before, store.jira_operations(KEY)[-1])
            with original(store, **kwargs) as owned:
                yield owned
        with patch.object(controller, '_batch_jira_ownership', ownership):
            result = self.done()
        self.assertEqual([True], attempted)
        self.assertEqual('SUCCEEDED', result['record']['status'])
        self.assertEqual(1, len(self.writes))

    def test_pre8_legacy_requires_explicit_adoption_even_after_foreign_config_change(self):
        row = self.legacy_worker()
        for foreign in (False, True):
            config = copy.deepcopy(self.config)
            if foreign:
                config['project']['id'] = 'foreign-project'
                config['github']['repository_id'] = 999999
            with self.subTest(foreign=foreign), patch.object(self, 'config', config):
                with self.assertRaisesRegex(ValidationError, 'jira-identity-adopt'):
                    self.ready()
        self.assertEqual(row, self.store.jira_operations(KEY)[0])
        self.assertEqual(1, len(self.writes))


class PreEightHistoryRegressions(unittest.TestCase):
    adapter_fixture = SecondLookReferenceRegressions.adapter_fixture

    def test_pre8_fallback_only_for_attempts_durable_before_upgrade(self):
        import json
        import os
        from pathlib import Path
        from agentic.canonical import canonical, sha256
        for historical in (False, True):
            with self.subTest(historical=historical):
                root, config, clock, http, adapters, policy, now = self.adapter_fixture()
                provider = dict(cloud_id='cloud-1', site='https://jira.example.invalid',
                    project_id='project-1', project_key='EX', controller_actor_id='controller')
                record = dict(operation_id='00000000-0000-0000-0000-000000000001',
                    binding={'issue_id': KEY}, jira_provider=provider, from_status_id='10118',
                    to_status_id='10119', created_at=now)
                directory = Path(config['codex']['run_record_directory'])
                directory.mkdir(exist_ok=True)
                path = directory / ('jira-attempt-' + fingerprint('jira-attempt-record', record) + '.json')
                raw = canonical({'record': record, 'jira_updated': None}) + b'\n'
                if historical:
                    path.write_bytes(raw)
                calls = adapters()
                if not historical:
                    path.write_bytes(raw)
                operation = dict(operation_id=record['operation_id'], issue_id=KEY,
                    status='ATTEMPTED', observed_at=now, jira_provider=provider)
                with patch.dict(os.environ, {'AWF_JIRA_TOKEN': 'fixture-token'}):
                    if historical:
                        self.assertEqual('controller', calls['read_transition'](record, operation)['actor'])
                    else:
                        for observer in (calls, adapters()):
                            with self.assertRaisesRegex(ValidationError, 'durably recorded before the upgrade'):
                                observer['read_transition'](record, operation)
                self.assertEqual(raw, path.read_bytes())
                self.assertFalse([call for call in http.calls if call[0] == 'POST'])

    def test_pre8_later_external_transition_refuses(self):
        self.history_probe('external')

    def test_pre8_clock_rollback_refuses(self):
        self.history_probe('rollback')

    def test_pre8_missing_updated_or_foreign_prewrite_identity_never_posts(self):
        for scenario in ('missing', 'mismatch', 'foreign'):
            with self.subTest(scenario=scenario):
                self.history_probe(scenario)

    def history_probe(self, scenario):
        import json
        import os
        root, config, clock, http, adapters, policy, now = self.adapter_fixture()
        original, posts = http.request, []
        def history(identity, created, actor, old, new):
            return dict(id=str(identity), created=created, author={'accountId': actor},
                items=[{'field': 'status', 'from': old, 'to': new}])
        old = history(10, now, 'controller', '10118', '10119')
        boundary = history(11, '2026-10-09T07:59:59Z', 'other', '10119', '10118')
        def request(method, url, **kwargs):
            status, body = original(method, url, **kwargs)
            if method == 'POST':
                posts.append(url)
            if method == 'GET' and '/issue/' in url and 'fields=status' in url:
                value = json.loads(body)
                value['key'] = KEY
                value['fields'].update(status={'id': '10119' if posts else '10118'},
                    updated=now if posts else '2026-10-09T07:59:59Z')
                if 'updated' in url and not posts:
                    if scenario in ('missing', 'mismatch'):
                        value['fields'].pop('updated')
                    if scenario == 'mismatch':
                        value['fields']['status']['id'] = '10120'
                    if scenario == 'foreign':
                        value['key'] = 'EX-99'
                histories = [old, boundary] if scenario == 'rollback' else []
                if posts and scenario == 'external':
                    histories = [old, history(11, '2026-10-09T08:00:01Z', 'other', '10119', '10120'),
                        history(12, '2026-10-09T08:00:02Z', 'other', '10120', '10119')]
                    value['fields']['updated'] = '2026-10-09T08:00:02Z'
                elif posts and scenario != 'rollback':
                    histories = [old]
                value['changelog'] = {'histories': histories}
                body = json.dumps(value)
            return status, body
        http.request = request
        calls = adapters()
        store = ContinuousControllerStore(root / 'controller.sqlite', ['A'])
        with patch.dict(os.environ, {'AWF_JIRA_TOKEN': 'fixture-token'}):
            result = production_jira_lifecycle(store, config=policy, contract={}, event='WORKER_STARTED',
                facts={'run_registered': True, 'worktree_verified': True}, binding={'issue_id': KEY},
                issue_type='LEAF', state='DISPATCHED', producer_id='controller', run_id='fixture',
                now=now, evidence=[], transition_id='21', **{key: calls[key] for key in
                ('observe_provider_identity', 'observe_issue_identity', 'observe_issue_policy',
                 'read_current_status', 'write_transition', 'read_transition')})
        self.assertNotEqual('SUCCEEDED', result.get('record', {}).get('status'))
        if scenario in ('external', 'rollback'):
            self.assertTrue(result['writes_stopped'])
            self.assertEqual('UNKNOWN', store.jira_operations(KEY)[0]['status'])
        else:
            self.assertEqual('NOT_ATTEMPTED', result['status'])
            self.assertFalse(result['planned'])
            self.assertFalse(result['writes_stopped'])
            row = store.jira_operations(KEY)[0]
            self.assertEqual('PENDING', row['status'])
            self.assertIsNone(row['operation_json'])
            self.assertIsNone(row['readback_json'])
        self.assertEqual(1 if scenario in ('external', 'rollback') else 0, len(posts))


class PreNineCliRegressions(unittest.TestCase):
    """Exercise the production CLI with the real pinned adapter and fake HTTP only."""
    adapter_fixture = SecondLookReferenceRegressions.adapter_fixture

    def fixture(self, newest_first=False):
        import importlib.util
        import json
        from pathlib import Path
        root, config, clock, http, _, policy, now = self.adapter_fixture()
        spec = importlib.util.spec_from_file_location('awf243_pre9_cli',
            scope_fixture.ROOT / '.agentic/scripts/continuous_controller.py')
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        self.root, self.config, self.clock, self.http = root, config, clock, http
        self.policy, self.now, self.cli = policy, now, cli
        self.adapter = scope_fixture.ROOT / '.agentic/adapters/reference_controller_adapter.py'
        self.state = root / 'controller.sqlite'
        self.binding = {'project_id': policy['project']['id'],
            'repository_id': policy['github']['repository_id'], 'issue_id': KEY,
            'requirements_hash': 'a' * 64, 'contract_hash': 'b' * 64, 'candidate_id': 'c' * 64}
        from agentic.lifecycle import definition
        from agentic.policy import policy_hash
        self.binding['policy_hash'] = policy_hash(policy, definition())
        self.before_status, self.after_status = '10118', '10119'
        self.posted, self.fail_readback, self.history_problem = [], False, None
        self.histories = [self.history('9', '2026-10-09T07:59:58Z', 'other', '10116', '10118')]
        original = http.request
        def request(method, url, **kwargs):
            if method == 'POST':
                self.posted.append(url)
            if getattr(self, 'historical_protocol', False):
                # Historical implementations intentionally use their historical
                # site/Bearer/tenant shape; this never qualifies modern auth.
                self.assertTrue(url.startswith('https://jira.example.invalid/'))
                self.assertEqual('Bearer fixture-token', kwargs['headers']['Authorization'])
                http.calls.append((method, url, kwargs['headers'], kwargs['body']))
                if url.endswith('/_edge/tenant_info'):
                    status, body = 200, json.dumps({'cloudId': 'cloud-1', 'siteUrl': 'https://jira.example.invalid'})
                else:
                    status, body = http.respond(method, url, body=kwargs['body'])
            else:
                status, body = original(method, url, **kwargs)
            if method == 'GET' and url.endswith('/transitions'):
                body = json.dumps({'transitions': [{'id': '21', 'to': {'id': self.policy['jira']['status_map']['in_progress']}},
                    {'id': '31', 'to': {'id': self.policy['jira']['status_map']['done']}}]})
            if method == 'GET' and '/issue/' in url and 'fields=status' in url:
                if self.fail_readback and self.posted and 'expand=changelog' in url:
                    raise TimeoutError('lost response after POST')
                value = json.loads(body)
                value['key'] = KEY
                value['fields'].update(status={'id': self.after_status if self.posted else self.before_status},
                    updated='2026-10-09T08:00:02Z' if self.posted else '2026-10-09T07:59:59Z')
                histories = copy.deepcopy(self.histories)
                if self.posted:
                    histories.append(self.history('10', now, 'controller', self.before_status, self.after_status))
                    if self.history_problem == 'external':
                        intermediate = '10119' if self.after_status == '10120' else '10120'
                        histories.extend([self.history('11', '2026-10-09T08:00:01Z', 'other', self.after_status, intermediate),
                            self.history('12', '2026-10-09T08:00:02Z', 'other', intermediate, self.after_status)])
                    elif self.history_problem == 'missing':
                        histories[-1].pop('id')
                    elif self.history_problem == 'duplicate':
                        histories[-1]['id'] = '09'
                    elif self.history_problem == 'nonnumeric':
                        histories[-1]['id'] = 'new'
                    elif self.history_problem == 'rollback':
                        histories[0]['created'] = '2026-10-09T08:05:01Z'
                if newest_first:
                    histories.reverse()
                value['changelog'] = {'histories': histories, 'startAt': 0, 'total': len(histories)}
                if self.history_problem == 'truncated' and self.posted:
                    value['changelog']['total'] += 1
                body = json.dumps(value)
            return status, body
        http.request = request
        return self

    @staticmethod
    def history(identity, created, actor, old, new):
        return dict(id=identity, created=created, author={'accountId': actor},
            items=[{'field': 'status', 'from': old, 'to': new}])

    def dump(self, name, value):
        import json
        path = self.root / name
        path.write_text(json.dumps(value), encoding='utf-8')
        return path

    def run_cli(self, arguments, *, adapter=None, legacy=None):
        from accepted_policy_fixture import policy_project
        import contextlib
        import io
        import json
        import os
        from agentic.canonical import sha256
        adapter = adapter or self.adapter
        config_path = self.dump('project.json', self.policy)
        adapter_path = self.dump('adapter.json', self.config)
        original_load = self.cli.load
        def load(path):
            value = original_load(path)
            if path == adapter_path:
                from test_reference_controller_adapter import FakeRunner
                value.update(_http_transport=self.http, _clock=self.clock, _runner=FakeRunner())
            return value
        argv = ['--state', str(self.state), '--stream', 'A', '--worktree-root', str(policy_project(self).root),
            '--project-config', str(config_path), '--adapter-module', str(adapter),
            '--adapter-sha256', sha256(adapter.read_bytes()), '--adapter-config', str(adapter_path), *arguments]
        output = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {'AWF_JIRA_TOKEN': 'fixture-token'}))
            stack.enter_context(patch.object(self, 'historical_protocol', adapter != self.adapter, create=True))
            stack.enter_context(patch.object(self.cli, 'load', side_effect=load))
            if legacy is not None:
                stack.enter_context(patch.object(self.cli, 'ContinuousControllerStore', legacy.ContinuousControllerStore))
                stack.enter_context(patch.object(self.cli, 'production_jira_lifecycle', legacy.production_jira_lifecycle))
            with contextlib.redirect_stdout(output):
                self.assertEqual(0, self.cli.main(argv))
        return json.loads(output.getvalue())

    def lifecycle(self, event='WORKER_STARTED', **kwargs):
        facts = {'WORKER_STARTED': {'run_registered': True, 'worktree_verified': True},
            'PR_READY': {'draft_cleared': True}, 'JIRA_RECONCILED': {'merge_confirmed': True, 'closeout_valid': True}}
        states = {'WORKER_STARTED': 'DISPATCHED', 'PR_READY': 'PR_DRAFT', 'JIRA_RECONCILED': 'MERGED'}
        return self.run_cli(['jira-lifecycle', '--contract', str(self.dump('contract.json', {})),
            '--binding', str(self.dump('binding.json', self.binding)), '--event', event,
            '--facts', str(self.dump('facts.json', facts.get(event, {}))),
            '--lifecycle-state', states.get(event, 'BLOCKED'), '--producer-id', 'controller',
            '--run-id', '10000000-0000-0000-0000-000000000001', '--now', self.now,
            '--evidence', 'urn:awf:fixture:cli-transition',
            '--transition-id', '31' if event == 'JIRA_RECONCILED' else '21', '--merge-result-id', '10000000-0000-0000-0000-000000000002'], **kwargs)

    def adopt(self):
        return self.run_cli(['jira-identity-adopt', '--expected-project-id', self.policy['project']['id'],
            '--expected-repository-id', str(self.policy['github']['repository_id']),
            '--operator', 'fixture-owner', '--now', self.now])

    def rows(self):
        return ContinuousControllerStore(self.state, ['A']).jira_operations(KEY)

    def historical(self, revision, path, *, module=False):
        import types
        raw = historical_bytes(revision, path)
        if not module:
            import shutil
            target = self.root / '.agentic/adapters' / (revision + '-adapter.py')
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(scope_fixture.ROOT / '.agentic/schemas', self.root / '.agentic/schemas', dirs_exist_ok=True)
            target.write_bytes(raw)
            return target
        value = types.ModuleType('agentic._awf243_historical_controller')
        value.__package__ = 'agentic'
        exec(compile(raw, path, 'exec'), value.__dict__)
        return value

    def test_pre9_healthy_multistatus_history_succeeds_in_both_response_orders(self):
        for newest in (False, True):
            with self.subTest(newest_first=newest):
                self.fixture(newest)
                self.assertEqual('SUCCEEDED', self.lifecycle()['record']['status'])
                self.assertEqual(1, len(self.posted))

    def test_pre9_historical_unknown_never_hides_external_transitions_in_either_order(self):
        for newest in (False, True):
            with self.subTest(newest_first=newest):
                self.fixture(newest)
                self.histories = []
                prior_adapter = self.historical('ee33a92f0e49c82ad96f3e46ce9c8d2f178f61d6', '.agentic/adapters/reference_controller_adapter.py')
                self.fail_readback = True
                self.assertEqual('UNKNOWN', self.lifecycle(adapter=prior_adapter)['record']['status'])
                self.fail_readback, self.history_problem = False, 'external'
                self.clock.value = '2026-10-09T08:00:03Z'
                self.assertTrue(self.lifecycle('BLOCK')['writes_stopped'])
                self.assertEqual('UNKNOWN', self.rows()[0]['status'])
                self.assertTrue(self.lifecycle('PR_READY')['writes_stopped'])
                self.assertEqual(1, len(self.posted))

    def test_pre9_ambiguous_or_truncated_history_stays_unknown_in_both_orders(self):
        for newest in (False, True):
            for problem in ('missing', 'duplicate', 'nonnumeric', 'rollback', 'truncated'):
                with self.subTest(newest_first=newest, problem=problem):
                    self.fixture(newest)
                    self.history_problem = problem
                    self.assertEqual('UNKNOWN', self.lifecycle()['record']['status'])
                    self.assertTrue(self.lifecycle('BLOCK')['writes_stopped'])
                    self.assertEqual('UNKNOWN', self.rows()[0]['status'])
                    self.assertTrue(self.lifecycle('PR_READY')['writes_stopped'])
                    self.assertEqual(1, len(self.posted))

    def legacy_done(self, newest_first=True):
        import json
        from pathlib import Path
        self.fixture(newest_first)
        self.before_status, self.after_status = '10117', '10120'
        self.histories[0]['items'][0]['to'] = '10117'
        controller = self.historical('f71ee70f32737bfb02b9b09b1e2e420529e0cc63',
            '.agentic/lib/agentic/continuous_controller.py', module=True)
        adapter = self.historical('f71ee70f32737bfb02b9b09b1e2e420529e0cc63',
            '.agentic/adapters/reference_controller_adapter.py')
        result = self.lifecycle('JIRA_RECONCILED', adapter=adapter, legacy=controller)
        self.assertIn('record', result, result)
        self.assertEqual('SUCCEEDED', result['record']['status'])
        self.assertEqual([], list(Path(self.config['codex']['run_record_directory']).glob('jira-attempt-*')))
        self.record = result['record']
        Path(self.config['observations']['jira_transition_directory'], self.record['record_id'] + '.json').write_text(
            json.dumps({'record': self.record}), encoding='utf-8')
        self.prepare_closeout()
        return self.rows()[0]

    def prepare_closeout(self):
        import subprocess
        from pathlib import Path
        from agentic.closeout import git
        from agentic.canonical import canonical, sha256
        def source_git(*args):
            return subprocess.run(['git', '-C', str(scope_fixture.ROOT), *args],
                capture_output=True, text=True, check=True, timeout=30).stdout.strip()
        head = source_git('rev-parse', 'HEAD')
        # Borrow source objects read-only in a repository owned by this test
        # process. Isolated closeout Git must not depend on ambient safe.directory.
        self.repository = self.root / 'closeout.git'
        subprocess.run(['git', 'init', '--bare', '--quiet', str(self.repository)],
            capture_output=True, check=True, timeout=30)
        (self.repository / 'objects/info/alternates').write_text(
            source_git('rev-parse', '--path-format=absolute', '--git-path', 'objects') + '\n', encoding='utf-8', newline='\n')
        path = 'LICENSE'
        blob = git(self.repository, 'rev-parse', head + ':' + path)
        raw = git(self.repository, 'cat-file', 'blob', blob, binary=True)
        self.closeout = dict(schema_version=3, record_id='20000000-0000-0000-0000-000000000001',
            created_at=self.now, producer_id='fixture-closeout', run_id='20000000-0000-0000-0000-000000000002',
            binding=self.binding, pr_number=42, reviewed_head_sha=head, base_sha=head, merge_commit_sha=head,
            merge_tree_sha=git(self.repository, 'rev-parse', head + '^{tree}'),
            bound_files=[dict(path=path, blob_sha=blob, sha256=sha256(raw))],
            gate_record_id='20000000-0000-0000-0000-000000000003',
            review_record_ids=['20000000-0000-0000-0000-000000000004'],
            jira_transition_record_id=self.record['record_id'], evidence=['urn:awf:fixture:closeout'])
        Path(self.config['observations']['closeout_directory'], self.closeout['record_id'] + '.json').write_bytes(
            canonical(dict(record=self.closeout, merge_result_id=self.record['merge_result_id'], merge_observed_at=self.now)))

    def merge(self):
        # Allow scheduler headroom for counting checks while still failing hangs.
        # test_integration_queue.py test_awf76_observers_are_bounded_and_non_reentrant
        # proves the observer bound with a small injected timeout.
        with patch('agentic.integration_queue.OBSERVER_TIMEOUT_SECONDS', CLI_OBSERVER_TIMEOUT_SECONDS):
            return self.run_cli(['merge-observed', '--lifecycle-state', 'MERGING',
                '--lifecycle-facts', str(self.dump('merge-facts.json', {'merge_confirmed': True, 'candidate_matched': True})),
                '--repository-root', str(self.repository), '--jira-progress', str(self.dump('progress.json',
                    dict(jira_enabled=True, merged_ticket=KEY, scope='project = EX', observed_at=self.now,
                        jira_binding={'cloud_id': 'cloud-1', 'project_id': 'project-1', 'actor_id': 'controller'},
                        count_gate={'closeout_record': self.closeout})))])

    def reconcile(self):
        # Use the real merge-observed CLI and its registered Jira observer; isolate
        # unrelated Git closeout validation after the provider observation.
        from agentic.integration_queue import provider_observation_receipt_sha256
        def progress(**kwargs):
            gate = kwargs['jira_progress']['count_gate']
            registry = gate['jira_observer_registry']
            registration = registry['controller']
            request = dict(operation='JIRA_RECONCILIATION', provider_identity=self.record['jira_provider'],
                source_identity='jira_issue_transition_and_readback', binding=self.record['binding'],
                issue_id=KEY, transition_record_id=self.record['record_id'], expected_status_id='10120')
            observation = registration['observer'](request)
            self.assertEqual({'record': self.record}, observation['result'])
            self.assertEqual(provider_observation_receipt_sha256(registration, request, observation),
                registration['receipts'][observation['observation_id']])
            return {'observed': observation['result']}
        with patch.object(self.cli, 'production_merge_observed', side_effect=progress):
            return self.run_cli(['merge-observed', '--lifecycle-state', 'MERGING',
                '--lifecycle-facts', str(self.dump('merge-facts.json', {'merge_confirmed': True, 'candidate_matched': True})),
                '--repository-root', str(scope_fixture.ROOT), '--jira-progress', str(self.dump('progress.json',
                    dict(jira_enabled=True, merged_ticket=KEY, scope='project = EX', observed_at=self.now,
                        jira_binding={'cloud_id': 'cloud-1', 'project_id': 'project-1', 'actor_id': 'controller'},
                        count_gate={'closeout_record': self.record})))])

    @skip_unless_source_repo()
    @unittest.skipIf(committed_git_tuple(scope_fixture.ROOT) is None, COMMITTED_GIT_REASON)
    def test_pre9_genuine_f71_success_reconciles_after_explicit_adoption_without_write(self):
        for newest in (False, True):
            with self.subTest(newest_first=newest):
                row = self.legacy_done(newest)
                with self.assertRaises(ValidationError):
                    self.reconcile()
                self.assertEqual('UNOBSERVED', self.merge()['jira_progress']['jira_state'])
                self.assertEqual([row['operation_id']], self.adopt()['adopted_operations'])
                self.assertEqual(self.record, self.reconcile()['observed']['record'])
                merged = self.merge()
                self.assertEqual('COUNTED', merged['jira_progress']['jira_state'], merged)
                self.assertEqual((1, 1), (merged['jira_progress']['closed'], merged['jira_progress']['remaining_open']))
                self.assertFalse(self.lifecycle('JIRA_RECONCILED')['planned'])
                self.assertEqual(row, self.rows()[0])
                self.assertEqual(1, len(self.posted))

    @skip_unless_source_repo()
    @unittest.skipIf(committed_git_tuple(scope_fixture.ROOT) is None, COMMITTED_GIT_REASON)
    def test_pre9_adoption_never_clears_unsuccessful_or_corrupt_legacy_success(self):
        for problem in ('UNKNOWN', 'FAILED', 'readback', 'receipt'):
            with self.subTest(problem=problem):
                row = self.legacy_done()
                store = ContinuousControllerStore(self.state, ['A'])
                with store.transaction() as db:
                    if problem in ('UNKNOWN', 'FAILED'):
                        db.execute('UPDATE controller_jira_operation SET status=?', (problem,))
                    else:
                        field = 'readback_json' if problem == 'readback' else 'operation_json'
                        db.execute('UPDATE controller_jira_operation SET ' + field + "='{}'")
                before = self.rows()[0]
                if problem in ('UNKNOWN', 'FAILED'):
                    result = self.adopt()
                    self.assertEqual([], result['adopted_operations'])
                    self.assertEqual([(KEY, row['operation_id'], problem)],
                        [(item['issue_id'], item['operation_id'], item['status']) for item in result['skipped_operations']])
                    with store.connection() as db:
                        self.assertIsNone(db.execute('SELECT value FROM controller_meta WHERE key=?',
                            ('jira-identity:' + row['operation_id'],)).fetchone())
                else:
                    with self.assertRaises(ValidationError):
                        self.adopt()
                with self.assertRaises(ValidationError):
                    self.reconcile()
                self.assertEqual(before, self.rows()[0])
                self.assertEqual(1, len(self.posted))

    @skip_unless_source_repo()
    @unittest.skipIf(committed_git_tuple(scope_fixture.ROOT) is None, COMMITTED_GIT_REASON)
    def test_pre9_adopted_success_revalidates_retained_and_live_evidence(self):
        from pathlib import Path
        for problem in ('UNKNOWN', 'FAILED', 'readback', 'receipt', 'external', 'truncated', 'missing', 'attempt'):
            with self.subTest(problem=problem):
                self.legacy_done()
                self.adopt()
                store = ContinuousControllerStore(self.state, ['A'])
                with store.transaction() as db:
                    if problem in ('UNKNOWN', 'FAILED'):
                        db.execute('UPDATE controller_jira_operation SET status=?', (problem,))
                    elif problem in ('readback', 'receipt'):
                        field = 'readback_json' if problem == 'readback' else 'operation_json'
                        db.execute('UPDATE controller_jira_operation SET ' + field + "='{}'")
                    elif problem == 'attempt':
                        intent = {key: value for key, value in self.record.items() if key not in {'status', 'read_back'}}
                        directory = Path(self.config['codex']['run_record_directory'])
                        directory.mkdir(exist_ok=True)
                        Path(directory,
                            'jira-attempt-' + fingerprint('jira-attempt-record', intent) + '.json').write_bytes(b'{}')
                    else:
                        self.history_problem = problem
                before = self.rows()[0]
                with self.assertRaises(ValidationError):
                    self.reconcile()
                self.assertEqual('UNOBSERVED', self.merge()['jira_progress']['jira_state'])
                self.assertEqual(before, self.rows()[0])
                self.assertEqual(1, len(self.posted))


class RealJiraCliRegressions(unittest.TestCase):
    """Real observed Jira wire shape; only HTTP is fake, CLI/adapter are real."""
    adapter_fixture = SecondLookReferenceRegressions.adapter_fixture
    history = staticmethod(PreNineCliRegressions.history)
    dump = PreNineCliRegressions.dump
    def run_cli(self, arguments, **kwargs):
        arguments = list(arguments)
        if arguments[0] == 'jira-lifecycle':
            event = arguments[arguments.index('--event') + 1]
            arguments[arguments.index('--transition-id') + 1] = '31' if event == 'JIRA_RECONCILED' else '21'
        return PreNineCliRegressions.run_cli(self, arguments, **kwargs)

    lifecycle = PreNineCliRegressions.lifecycle
    adopt = PreNineCliRegressions.adopt
    rows = PreNineCliRegressions.rows

    def fixture(self, count=3):
        import json
        from datetime import datetime, timedelta, timezone
        PreNineCliRegressions.fixture(self, newest_first=True)
        from pathlib import Path
        from agentic.canonical import sha256
        from agentic.lifecycle import definition
        from agentic.policy import policy_hash
        self.policy['jira']['status_map'].update(backlog='10118', ready='10118',
            in_progress='10119', in_review='10119', done='10120')
        accepted = self.config['observations']['accepted_project_config']
        Path(accepted['path']).write_text(json.dumps(self.policy), encoding='utf-8')
        accepted['sha256'] = sha256(Path(accepted['path']).read_bytes())
        self.binding['policy_hash'] = policy_hash(self.policy, definition())
        self.before_status, self.after_status = '10118', '10119'
        self.histories = [self.history(str(i), '2026-10-09T07:59:58Z', 'other', '10119', '10118')
            for i in range(1, count + 1)]
        for entry in self.histories[1:]:
            entry['items'] = [{'field': 'labels', 'from': None, 'to': None}]
        self.pre_timeout, self.total_override, self.post_timeout = False, None, False
        self.post_total_override = None
        original = self.http.request
        def request(method, url, **kwargs):
            expanded = method == 'GET' and 'expand=changelog' in url
            if expanded and self.pre_timeout and not self.posted:
                raise TimeoutError('pre-POST read timeout')
            if method == 'POST' and self.post_timeout:
                original(method, url, **kwargs)
                raise TimeoutError('response lost after POST')
            code, body = original(method, url, **kwargs)
            if expanded:
                value = json.loads(body)
                for index, entry in enumerate(value['changelog']['histories']):
                    if self.posted and entry['author']['accountId'] == 'controller':
                        entry['id'] = str(count + 1)
                    entry['items'].insert(0, {'field': 'resolution', 'fieldtype': 'jira',
                        'fieldId': 'resolution', 'from': None, 'to': '10000', 'toString': 'Done'})
                    entry['created'] = datetime.fromisoformat(entry['created'].replace('Z', '+00:00')).astimezone(
                        timezone(timedelta(minutes=(0, 60, -330)[int(entry['id']) % 3]))).strftime('%Y-%m-%dT%H:%M:%S.000%z')
                value['fields']['updated'] = ('2026-10-09T08:00:02.195+0000' if self.posted
                    else '2026-10-09T08:59:59.195+0100')
                page = value['changelog']
                page['maxResults'] = min(100, len(page['histories']))
                if self.total_override is not None:
                    page['total'] = self.total_override
                    page['histories'] = page['histories'][:100]
                if self.posted and self.post_total_override is not None:
                    page['total'] = self.post_total_override
                    page['histories'] = page['histories'][:100]
                body = json.dumps(value)
            return code, body
        self.http.request = request

    def test_real_shape_full_lifecycle_and_recovery(self):
        import json
        self.fixture()
        for event, old, new in [('WORKER_STARTED', '10118', '10119'),
                ('PR_READY', '10118', '10119'), ('JIRA_RECONCILED', '10119', '10120')]:
            with self.subTest(event=event):
                # Each operation gets independent protected state and its own real-shape history.
                self.fixture()
                self.before_status, self.after_status = old, new
                self.histories[0]['items'][0]['to'] = old
                self.fail_readback = True
                self.assertEqual('UNKNOWN', self.lifecycle(event)['record']['status'])
                self.assertEqual(1, len(self.posted))
                self.fail_readback = False
                self.clock.value = '2026-10-09T08:00:03Z'
                self.assertFalse(self.lifecycle('BLOCK')['writes_stopped'])
                self.assertEqual('SUCCEEDED', self.rows()[0]['status'])
                self.assertFalse(self.lifecycle(event)['planned'])
                self.assertEqual(1, len(self.posted))

    def test_pre_post_timeout_is_unattempted_and_retryable(self):
        self.fixture()
        self.pre_timeout = True
        result = self.lifecycle()
        self.assertFalse(result['planned'])
        self.assertEqual('NOT_ATTEMPTED', result['status'])
        self.assertFalse(result['writes_stopped'])
        self.assertEqual([], self.posted)
        self.assertNotEqual('UNKNOWN', self.rows()[0]['status'])
        self.pre_timeout = False
        self.assertEqual('SUCCEEDED', self.lifecycle()['record']['status'])
        self.assertEqual(1, len(self.posted))

    def test_changelog_limit_reserves_space_before_post(self):
        for count, total in [(100, 100), (100, 150)]:
            with self.subTest(count=count, total=total):
                self.fixture(count)
                self.total_override = total
                result = self.lifecycle()
                self.assertEqual('NOT_ATTEMPTED', result['status'])
                self.assertIn('AWF-175', result['reason'])
                self.assertFalse(result['writes_stopped'])
                self.assertEqual([], self.posted)
                self.assertNotEqual('UNKNOWN', self.rows()[0]['status'])
        self.fixture(99)
        self.assertEqual('SUCCEEDED', self.lifecycle()['record']['status'])
        self.assertEqual(1, len(self.posted))

    def test_initial_status_read_timeout_is_unattempted_without_a_claim(self):
        self.fixture()
        original = self.http.request
        def request(method, url, **kwargs):
            if method == 'GET' and url.endswith('?fields=status'):
                raise TimeoutError('initial status read timeout')
            return original(method, url, **kwargs)
        self.http.request = request
        result = self.lifecycle()
        self.assertEqual('NOT_ATTEMPTED', result['status'])
        self.assertFalse(result['planned'])
        self.assertFalse(result['writes_stopped'])
        self.assertEqual([], self.rows())
        self.assertEqual([], self.posted)
        self.http.request = original
        self.assertEqual('SUCCEEDED', self.lifecycle()['record']['status'])
        self.assertEqual(1, len(self.posted))

    def test_after_post_timeout_remains_unknown(self):
        self.fixture()
        self.post_timeout = True
        self.assertEqual('UNKNOWN', self.lifecycle()['record']['status'])
        self.assertEqual(1, len(self.posted))
        self.post_timeout = False
        self.assertFalse(self.lifecycle('BLOCK')['writes_stopped'])
        self.assertEqual('SUCCEEDED', self.rows()[0]['status'])
        self.assertEqual(1, len(self.posted))

    def test_concurrent_changelog_growth_after_post_remains_unknown(self):
        self.fixture(99)
        self.post_total_override = 101
        result = self.lifecycle()
        self.assertEqual('UNKNOWN', result['record']['status'])
        self.assertTrue(result['writes_stopped'])
        self.assertEqual(1, len(self.posted))
        self.assertTrue(self.lifecycle('BLOCK')['writes_stopped'])
        self.assertEqual('UNKNOWN', self.rows()[0]['status'])
        self.assertEqual(1, len(self.posted))

    def test_issue_lock_oserror_releases_unattempted_claim(self):
        from contextlib import contextmanager
        from agentic import continuous_controller as controller
        self.fixture()
        original = controller._batch_jira_ownership
        calls = []
        @contextmanager
        def ownership(*args, **kwargs):
            calls.append(True)
            if len(calls) == 1:
                raise OSError('cannot open issue lock')
            with original(*args, **kwargs) as owned:
                yield owned
        with patch.object(controller, '_batch_jira_ownership', ownership):
            result = self.lifecycle()
        self.assertEqual('NOT_ATTEMPTED', result['status'])
        self.assertEqual([], self.posted)
        self.assertNotEqual('IN_FLIGHT', self.rows()[0]['status'])
        self.assertEqual('SUCCEEDED', self.lifecycle()['record']['status'])

    def test_adoption_skips_only_unresolved_rows_with_ticket_and_operation(self):
        import json
        self.fixture()
        # Seed a healthy row through the real production path, then simulate upgrade provenance loss.
        self.assertEqual('SUCCEEDED', self.lifecycle()['record']['status'])
        store = ContinuousControllerStore(self.state, ['A'])
        healthy = self.rows()[0]
        skipped = []
        with store.transaction() as db:
            db.execute("DELETE FROM controller_meta WHERE key LIKE 'jira-identity:%'")
            for index, status in enumerate(('UNKNOWN', 'FAILED', 'IN_FLIGHT'), 1):
                row = dict(healthy)
                row.pop('record')
                row['operation_id'] = '10000000-0000-0000-0000-00000000000' + str(index)
                row['issue_id'] = 'EX-' + str(100 + index)
                row['status'] = status
                record = json.loads(row['record_json'])
                record['operation_id'], record['binding']['issue_id'] = row['operation_id'], row['issue_id']
                row['record_json'] = json.dumps(record)
                row['intent_sha256'] = fingerprint('controller-jira-operation',
                    {key: value for key, value in record.items() if key != 'created_at'})
                columns = list(row)
                db.execute('INSERT INTO controller_jira_operation (' + ','.join(columns) + ') VALUES ('
                    + ','.join('?' for _ in columns) + ')', [row[key] for key in columns])
                skipped.append((row['issue_id'], row['operation_id']))
        result = self.adopt()
        self.assertEqual([healthy['operation_id']], result['adopted_operations'])
        self.assertEqual(skipped, [(row['issue_id'], row['operation_id']) for row in result['skipped_operations']])
        with store.connection() as db:
            self.assertEqual(1, db.execute("SELECT count(*) FROM controller_meta WHERE key LIKE 'jira-identity:%'").fetchone()[0])
        self.assertEqual(1, len(self.posted))
        self.assertFalse(self.lifecycle()['planned'])

    def test_missing_stream_cli_refuses_without_traceback(self):
        import subprocess
        self.fixture()
        result = subprocess.run([scope_fixture.sys.executable, '-B', str(scope_fixture.ROOT /
            '.agentic/scripts/continuous_controller.py'), '--state', str(self.state),
            '--worktree-root', str(scope_fixture.ROOT), 'snapshot'], capture_output=True, text=True, timeout=30)
        self.assertEqual(2, result.returncode)
        self.assertIn('--stream', result.stderr)
        self.assertNotIn('Traceback', result.stderr)

    def test_legacy_operator_resolution_retains_uncertainty_without_replay_or_success(self):
        import json
        self.fixture()
        self.fail_readback = True
        self.assertEqual('UNKNOWN', self.lifecycle()['record']['status'])
        store = ContinuousControllerStore(self.state, ['A'])
        original = self.rows()[0]
        with store.transaction() as db:
            db.execute("DELETE FROM controller_meta WHERE key LIKE 'jira-identity:%'")
        result = self.adopt()
        self.assertEqual([original['operation_id']], [row['operation_id'] for row in result['skipped_operations']])
        arguments = ['jira-operation-resolve', '--issue', KEY, '--operation-id', original['operation_id'],
            '--expected-intent-sha256', original['intent_sha256'],
            '--expected-project-id', self.policy['project']['id'],
            '--expected-repository-id', str(self.policy['github']['repository_id']),
            '--operator', 'fixture-owner', '--now', self.now, '--disposition', 'ABANDON_NO_REPLAY',
            '--reason', 'Historical envelope unavailable; operator retires this lifecycle event',
            '--provenance', 'urn:awf:fixture:operator-investigation']
        resolved = self.run_cli(arguments)
        self.assertEqual('ABANDON_NO_REPLAY', resolved['resolution']['disposition'])
        self.assertEqual('OPERATOR_SUPPLIED_NOT_OBSERVED', resolved['resolution']['provenance']['source'])
        self.assertEqual({key: value for key, value in original.items() if key != 'record'}, resolved['resolution']['original_row'])
        held = dict(original, status='HELD')
        self.assertEqual(held, self.rows()[0])
        self.assertEqual(resolved, self.run_cli(arguments))
        from agentic.continuous_controller import adopted_jira_reconciliation
        self.assertIsNone(adopted_jira_reconciliation(store, self.policy,
            {'issue_id': KEY, 'transition_record_id': original['record']['record_id']}))
        # No readback/evidence exists: explicit resolution still cannot count as success or replay this event.
        self.assertFalse(self.lifecycle()['planned'])
        self.assertEqual(held, self.rows()[0])
        self.assertEqual(1, len(self.posted))
        self.fail_readback = False
        first_posts = list(self.posted)
        self.posted.clear()
        self.before_status, self.after_status = '10119', '10120'
        self.histories[0]['items'][0]['to'] = self.before_status
        self.assertEqual('SUCCEEDED', self.lifecycle('JIRA_RECONCILED')['record']['status'])
        self.assertEqual(2, len(first_posts + self.posted))
        changed = copy.deepcopy(self.policy)
        changed['github']['repository_id'] = 99999
        self.policy = changed
        with self.assertRaises(ValidationError):
            self.run_cli(arguments)

    def test_jira_timestamp_boundary_does_not_relax_canonical_records(self):
        from agentic.canonical import jira_timestamp, timestamp
        for value, canonical_value in [('2026-11-05T16:56:31.195+0000', '2026-11-05T16:56:31.195Z'),
                ('2026-10-21T09:57:04.721+0100', '2026-10-21T08:57:04.721Z'),
                ('2026-11-05T11:26:31.195-0530', '2026-11-05T16:56:31.195Z')]:
            self.assertEqual(timestamp(canonical_value), jira_timestamp(value))
            with self.assertRaises(ValidationError):
                timestamp(value)
        for value in ('2026-11-05T16:56:31', '2026-11-05T16:56:31.195+2460',
                '2026-02-30T00:00:00+0000', '2026-11-05 16:56:31+0000'):
            with self.assertRaises(ValidationError):
                jira_timestamp(value)


if __name__ == "__main__":
    unittest.main()
