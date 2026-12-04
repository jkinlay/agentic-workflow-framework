"""AWF-305: the installed self-test must not read the adopter's own configuration.

An adopted project keeps its own PROJECT_CONFIG.yaml, routing.yaml,
OPERATING_CONFIG.yaml and project scripts. Installed tests that once treated
those live files as fixtures failed on a real 1.9.6 upgrade (78 failures, 6
errors) while a clean install passed. This regression installs the release
manifest-only, gives the install realistic non-default adopter values, and
runs every installed test that read the live configuration.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".agentic/lib"))
from agentic.child_process import child_env, isolated_git_env  # noqa: E402
from agentic.contracts import Contracts  # noqa: E402
from agentic.installer import install  # noqa: E402
from agentic.launch_surfaces import validate_repository_launch_surfaces  # noqa: E402
from agentic.model_routing import load_routing, policy_from_config, routing_context  # noqa: E402
from agentic.operating import default_operating, validate_operating  # noqa: E402
from agentic.configuration import inspect_config  # noqa: E402
from agentic.canonical import load  # noqa: E402
from agentic.git_isolation import independent_policy_read  # noqa: E402
from agentic.shared_owner_policy import observe_accepted_owner_policy  # noqa: E402

# Every installed module or case that read ROOT's live configuration or tree.
AFFECTED = (
    "test_merge_train_controller",
    "test_merge_train_closeout",
    "test_awf243_review_regressions",
    "test_awf244_persistence",
    "test_plan_streams",
    "test_awf107_routing_config",
    "test_approved_models_awf82",
    "test_launch_surfaces",
    "test_upgrade_source_independence",
    "test_controller_switches_195",
    "test_continuous_controller_planning",
    "test_routing_cli",
    "test_awf154_large_file_allowances",
    "test_planning",
    "test_streams",
    "test_intake_assignment.RuleDefaults.test_multi_file_tools_change_is_not_tier_one",
    "test_intake_assignment.ConfigDefaultsAndOverrides"
    ".test_existing_project_schema_accepts_review_tiers_and_rejects_invalid_cap",
    "test_continuous_controller.ReviewBatchingCliTests"
    ".test_cycle_forwards_injected_review_ports_without_requiring_a_transport",
    "test_shipped_defaults",
)
ADOPTER_MODELS = ["gpt-6.1-sol"]
POLICY_METHODS = (
    "test_awf243_jira_protocol.JiraProtocolTests.test_three_status_shared_mapping_and_explicit_review_opt_out",
    "test_awf243_review_regressions.PreNineCliRegressions.test_pre9_ambiguous_or_truncated_history_stays_unknown_in_both_orders",
    "test_awf243_review_regressions.PreNineCliRegressions.test_pre9_healthy_multistatus_history_succeeds_in_both_response_orders",
    "test_awf243_review_regressions.PreNineCliRegressions.test_pre9_historical_unknown_never_hides_external_transitions_in_either_order",
    "test_awf243_review_regressions.RealJiraCliRegressions.test_adoption_skips_only_unresolved_rows_with_ticket_and_operation",
    "test_awf243_review_regressions.RealJiraCliRegressions.test_after_post_timeout_remains_unknown",
    "test_awf243_review_regressions.RealJiraCliRegressions.test_changelog_limit_reserves_space_before_post",
    "test_awf243_review_regressions.RealJiraCliRegressions.test_concurrent_changelog_growth_after_post_remains_unknown",
    "test_awf243_review_regressions.RealJiraCliRegressions.test_initial_status_read_timeout_is_unattempted_without_a_claim",
    "test_awf243_review_regressions.RealJiraCliRegressions.test_issue_lock_oserror_releases_unattempted_claim",
    "test_awf243_review_regressions.RealJiraCliRegressions.test_legacy_operator_resolution_retains_uncertainty_without_replay_or_success",
    "test_awf243_review_regressions.RealJiraCliRegressions.test_pre_post_timeout_is_unattempted_and_retryable",
    "test_awf243_review_regressions.RealJiraCliRegressions.test_real_shape_full_lifecycle_and_recovery",
    "test_cli_awf98.DispositionRequestCliTests.test_cap_plan_rejects_mutually_consistent_foreign_ticket_and_candidate",
    "test_cli_awf98.DispositionRequestCliTests.test_cap_request_outputs_exact_owner_line_and_bound_verdict",
    "test_provider_identity.ProviderIdentityTests.test_workflow_jira_bind_creates_new_proposal_only_after_confirmation",
    "test_awf243_owner_closure_http.OwnerClosureHttpTests.test_incomplete_or_controller_history_never_releases_owner_hold",
    "test_awf307_excluded_refusal_proofs.RootlessIdentityRefusalTests.test_cli_supplied_config_reports_without_authority",
    "test_awf243_operator_recovery.OperatorRecoveryTests.test_adopt_mixed_pending_and_held_has_named_no_replay_exits",
    "test_awf243_operator_recovery.OperatorRecoveryTests.test_corrupt_adoption_names_ticket_and_operation",
    "test_awf243_operator_recovery.OperatorRecoveryTests.test_missing_envelope_names_operation_and_no_replay_resolution",
    "test_awf243_operator_recovery.OperatorRecoveryTests.test_owner_hold_never_trusts_status_or_controller_or_incomplete_history",
    "test_awf243_operator_recovery.OperatorRecoveryTests.test_resolution_survives_reviewed_policy_edit_and_real_identity_still_refuses",
    "test_awf243_operator_recovery.OwnerClosureIdentityTests.test_r1_owner_only_history_refuses_another_closure_after_identity_drift",
    "test_awf243_operator_recovery.OwnerClosureIdentityTests.test_r1_owner_only_history_refuses_reopened_worker_write_after_identity_drift",
)
ADOPTER_EFFORT = "medium"
SWITCHES = ("dispatch_enabled", "auto_dispatch", "auto_request_critic",
            "auto_resume_amendments", "auto_transition_jira")
# Maximum seconds without a new child output line; a hung child still fails
# after 1800 seconds, while a progressing child is not killed for being slow.
SUITE_STALL_SECONDS = 1800

# These modules include all 25 methods that previously observed the adopter's
# accepted policy through the AWF-243 CLI helpers and the local owner commands.
POLICY_MODULES = (
    "test_awf243_jira_protocol", "test_awf243_review_regressions",
    "test_cli_awf98", "test_provider_identity", "test_awf243_owner_closure_http",
    "test_awf307_excluded_refusal_proofs", "test_awf243_operator_recovery",
)


def _run_with_progress_watchdog(command, *, cwd, env):
    proc = subprocess.Popen(command, cwd=cwd, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)
    lock = threading.Lock()
    last_progress = time.monotonic()
    stdout_lines, stderr_lines = [], []

    def read_lines(stream, lines):
        nonlocal last_progress
        for line in stream:
            with lock:
                lines.append(line)
                last_progress = time.monotonic()

    readers = [threading.Thread(target=read_lines, args=(stream, lines), daemon=True)
               for stream, lines in ((proc.stdout, stdout_lines), (proc.stderr, stderr_lines))]
    for reader in readers:
        reader.start()
    while True:
        try:
            proc.wait(timeout=1.0)
            break
        except subprocess.TimeoutExpired:
            with lock:
                stalled = time.monotonic() - last_progress > SUITE_STALL_SECONDS
            if stalled:
                proc.kill()
                proc.wait()
                for reader in readers:
                    reader.join()
                proc.stdout.close()
                proc.stderr.close()
                raise AssertionError(f'child suite made no progress for {SUITE_STALL_SECONDS} seconds: '
                                     + ''.join(stderr_lines[-20:]))
    for reader in readers:
        reader.join()
    proc.stdout.close()
    proc.stderr.close()
    return subprocess.CompletedProcess(command, proc.returncode, ''.join(stdout_lines), ''.join(stderr_lines))


def accept_installed_policy(project, shared):
    """Establish real local default refs; no provider or adapter is invoked."""
    config = _read(project / ".agentic/examples/PROJECT_CONFIG.yaml")
    if shared:
        config["merge_gate"].update(trusted_owner_ids=[1001, 1002],
                                   shared_owner_automation_actor_id=1002)
        config["jira"]["shared_owner_controller_actor_id"] = config["jira"]["controller_actor_id"]
    _write(project / ".agentic/PROJECT_CONFIG.yaml", config)
    env = isolated_git_env(os.environ)
    def git(*args):
        return subprocess.run(["git", "-C", str(project), *args], env=env,
                              check=True, capture_output=True, timeout=180).stdout.strip()
    git("init", "-q", "-b", "main")
    # Pin the policy the production observer reads. The verified distribution
    # remains available without indexing its deeply nested history fixtures.
    git("-c", "core.autocrlf=false", "add", ".agentic/PROJECT_CONFIG.yaml",
        ".agentic/workflow.yaml", ".agentic/routing.yaml")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "-qm", "Accepted test policy")
    git("remote", "add", "origin", config["github"]["host"] + "/" + config["github"]["repository"] + ".git")
    git("update-ref", "refs/remotes/origin/main", git("rev-parse", "HEAD").decode("ascii"))
    git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    return config


def _remove_readonly(function, path, _error):
    os.chmod(path, stat.S_IWRITE)
    function(path)


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def adopt_non_default_configuration(project):
    """Give an install the kind of preserved values a real adopter carries."""
    config_path = project / ".agentic/PROJECT_CONFIG.yaml"
    config = _read(config_path)
    config["jira"]["status_map"].update(in_review="Code Review", done="Resolved")
    for role in config["execution"]["roles"].values():
        role["approved_model_ids"] = list(ADOPTER_MODELS)
        role.update(model=ADOPTER_MODELS[0], reasoning_effort=ADOPTER_EFFORT)
    config["controller"].update(dict.fromkeys(SWITCHES, True))
    config["execution"]["model_routing"]["escalation"]["effort_ceiling"] = ADOPTER_EFFORT
    _write(config_path, config)

    routing_path = project / ".agentic/routing.yaml"
    routing = _read(routing_path)
    routing["catalog"] = {model: {"efforts": [ADOPTER_EFFORT]} for model in ADOPTER_MODELS}
    pair = {"model": ADOPTER_MODELS[0], "effort": ADOPTER_EFFORT}
    for tier in routing["tiers"].values():
        for role in tier:
            tier[role] = dict(pair)
    for role in routing["role_defaults"]:
        routing["role_defaults"][role] = dict(pair)
    for field in ("simple_worker", "review_floor", "risk_route"):
        routing[field] = dict(pair)
    _write(routing_path, routing)

    operating_path = project / "OPERATING_CONFIG.yaml"
    with routing_context(routing_path.read_bytes(), routing_path):
        operating = default_operating(policy_from_config(config), count=12)
    operating.pop("operating_calendar")  # A legacy upgrade retains no calendar.
    _write(operating_path, operating)

    scripts = project / "scripts"
    scripts.mkdir()
    (scripts / "benchmark_project.py").write_text("print('benchmark')\n", encoding="utf-8")
    (scripts / "project_smoke.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    _write(project / "PROJECT_LAUNCH_SURFACES.json", {"version": 1, "scripts": [{
        "path": "scripts/project_smoke.sh", "mechanism": "sanitized_process_start",
        "entry_point": "scripts/benchmark_project.py"}]})
    return config


@unittest.skipUnless((ROOT / "MANIFEST.json").is_file(), "source repository only")
class InstalledAdopterConfigurationTests(unittest.TestCase):
    def test_installed_tests_isolate_accepted_shared_owner_policy(self):
        env = child_env(dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
        for shared in (False, True):
            with self.subTest(shared=shared):
                # mkdir preserves the parent's ACL, including in sandbox runs.
                folder = Path(tempfile.gettempdir()) / ("awf-policy-" + uuid.uuid4().hex)
                project = folder / "project"
                project.mkdir(parents=True)
                self.addCleanup(shutil.rmtree, folder, onerror=_remove_readonly)
                pin = hashlib.sha256((ROOT / "MANIFEST.json").read_bytes()).hexdigest()
                install(ROOT, project, pin, mode="install", discover=False)
                config = accept_installed_policy(project, shared)
                workflow = load(project / ".agentic/workflow.yaml")
                contracts = Contracts(project / ".agentic/schemas")
                report = inspect_config(config, workflow, contracts, project_root=project)
                self.assertEqual("ACCEPTED", report["status"], report)
                def observe():
                    with independent_policy_read(project):
                        return observe_accepted_owner_policy(project, config, workflow, contracts,
                            policy_sha256=report["policy_sha256"])
                before = observe()
                self.assertEqual("OBSERVED", before["status"])
                self.assertFalse(before["execution_authority"])
                codes = {item["code"] for item in report["warnings"]}
                for code in ("SHARED_OWNER_AUTOMATION_ACCOUNT", "SHARED_OWNER_CONTROLLER_JIRA_ACCOUNT"):
                    self.assertEqual(shared, code in codes)
                config_bytes = (project / ".agentic/PROJECT_CONFIG.yaml").read_bytes()
                # Full modules include the named regressions. Require an explicit
                # success for each so missing or skipped methods cannot hide behind exit 0.
                # Buffer test diagnostics to keep verbose status lines intact.
                for module in POLICY_MODULES:
                    with self.subTest(module=module):
                        done = _run_with_progress_watchdog([sys.executable, "-B", "-m", "unittest", "-v", "-b", module],
                            cwd=project / ".agentic/tests", env=env)
                        self.assertEqual(0, done.returncode, done.stderr)
                        lines = done.stderr.splitlines()
                        for name in POLICY_METHODS:
                            if name.split(".")[0] == module:
                                method = name.rsplit(".", 1)[1]
                                self.assertIn(f"{method} ({name}) ... ok", lines, done.stderr)
                self.assertEqual(config_bytes, (project / ".agentic/PROJECT_CONFIG.yaml").read_bytes())
                self.assertEqual(before, observe())

    def test_installed_tests_pass_with_non_default_adopter_configuration(self):
        env = child_env(dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
        with tempfile.TemporaryDirectory(prefix="awf-adopter-config-") as raw:
            project = Path(raw) / "project"
            project.mkdir()
            pin = hashlib.sha256((ROOT / "MANIFEST.json").read_bytes()).hexdigest()
            install(ROOT, project, pin, mode="install", discover=False)
            config = adopt_non_default_configuration(project)
            subprocess.run(["git", "-C", str(project), "init", "-q", "-b", "main"],
                           check=True, capture_output=True, env=isolated_git_env(env), timeout=180)

            # The fixture is a valid adopter, not a broken one: the schema
            # accepts it, routing loads, and the declared scripts validate.
            Contracts(project / ".agentic/schemas").validate("project-config", config)
            self.assertEqual(ADOPTER_MODELS, list(load_routing(project / ".agentic/routing.yaml")["catalog"]))
            with routing_context((project / ".agentic/routing.yaml").read_bytes(), "adopter fixture"):
                snapshot = validate_operating(_read(project / "OPERATING_CONFIG.yaml"), config)
            self.assertEqual(ADOPTER_EFFORT, snapshot.config["streams"]["A"]["worker"]["reasoning_effort"])
            shipped_routing = _read(project / ".agentic/defaults/routing.yaml")
            adopter_routing = _read(project / ".agentic/routing.yaml")
            self.assertNotEqual(shipped_routing["catalog"], adopter_routing["catalog"])
            self.assertNotEqual(shipped_routing["role_defaults"], adopter_routing["role_defaults"])
            self.assertNotIn("operating_calendar", _read(project / "OPERATING_CONFIG.yaml"))
            surfaces = validate_repository_launch_surfaces(project)
            self.assertEqual(1, surfaces["project_non_python_scripts"])

            done = _run_with_progress_watchdog(
                [sys.executable, "-B", "-m", "unittest", "-v", *AFFECTED],
                cwd=project / ".agentic/tests", env=env)
            failed = [line for line in done.stderr.splitlines()
                      if line.startswith(("FAIL:", "ERROR:"))]
            self.assertEqual([], failed, done.stderr[-6000:])
            self.assertEqual(0, done.returncode, done.stderr[-6000:])
            self.assertRegex(done.stderr, r"\nOK(?: \(|\n|$)")
            # The tests passed against shipped defaults that differ from the adopter's.
            shipped = _read(project / ".agentic/defaults/PROJECT_CONFIG.yaml")
            self.assertEqual("Done", shipped["jira"]["status_map"]["done"])
            self.assertNotEqual(shipped["jira"]["status_map"], config["jira"]["status_map"])


if __name__ == "__main__":
    unittest.main()
