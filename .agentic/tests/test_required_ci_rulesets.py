"""Configured CI requirements bind ruleset offers and live observations."""
from __future__ import annotations

import copy
import importlib.util
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".agentic/lib"))
from agentic.canonical import canonical, load, sha256
from agentic.configuration import inspect_config
from agentic.contracts import Contracts
from agentic.providers import github
from agentic.rules_activation import activation_rules_decision
from source_only import skip_unless_source_repo
from test_rules_activation import accepted_config, observation, NOW, AFTER


def with_checks(value, checks):
    value = copy.deepcopy(value)
    for rules in (value["rulesets"][0]["rules"], value["branch_pages"][0]["rules"]):
        rule, = [item for item in rules if item["type"] == "required_status_checks"]
        rule["parameters"]["required_status_checks"] = copy.deepcopy(checks)
    return value


def check_parameters(ruleset):
    rule, = [item for item in ruleset["rules"] if item["type"] == "required_status_checks"]
    return rule["parameters"]


class RequiredCIRulesetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = load(ROOT / ".agentic/workflow.yaml")
        cls.contracts = Contracts(ROOT / ".agentic/schemas")

    def decide(self, config, before, **kwargs):
        return activation_rules_decision(config, self.workflow, self.contracts,
                                         before_observation=before, now=NOW, **kwargs)

    def test_empty_configuration_offers_no_checks_and_keeps_adoption_warning(self):
        config = accepted_config()
        config["validation"]["required_ci_checks"] = []
        report = inspect_config(config, self.workflow, self.contracts)
        self.assertEqual(("ACCEPTED", "NOT_CONFIGURED"), (report["status"], report["ci_gate"]))
        self.assertIn("CI_NOT_CONFIGURED", [item["code"] for item in report["warnings"]])
        result = self.decide(config, observation(["squash"]))
        self.assertEqual("APPLIED", result["observed_rules_state"])
        self.assertEqual("RULES_OBSERVED", result["status"])
        parameters = check_parameters(result["proposed_ruleset"])
        self.assertTrue(parameters["strict_required_status_checks_policy"])
        self.assertEqual([], parameters["required_status_checks"])

    def test_aggregate_configuration_renders_exact_names_and_app_bindings(self):
        config = accepted_config()
        descriptor = config["validation"]["required_ci_checks"][0]
        config["validation"]["required_ci_checks"] = [
            dict(descriptor, name=name) for name in ("ci-required", "manifest-required")]
        expected = [{"context": name, "integration_id": descriptor["app_id"]}
                    for name in ("ci-required", "manifest-required")]
        result = self.decide(config, observation())
        self.assertEqual(expected, check_parameters(result["proposed_ruleset"])["required_status_checks"])
        self.assertEqual(sha256(canonical(result["proposed_ruleset"])), result["proposed_ruleset_sha256"])
        self.assertTrue(result["observed_rules"]["adoption_allowed"])

    def test_live_ruleset_missing_configured_check_is_missing(self):
        result = self.decide(accepted_config(), with_checks(observation(["squash"]), []))
        self.assertEqual("MISSING", result["observed_rules_state"])
        self.assertEqual("BLOCKED", result["status"])
        self.assertTrue(result["observed_rules"]["adoption_allowed"])

    def test_same_live_ruleset_with_configured_check_is_applied(self):
        before = with_checks(observation(["squash"]), [{"context": "unit-tests", "integration_id": 42}])
        result = self.decide(accepted_config(), before)
        self.assertEqual("APPLIED", result["observed_rules_state"])
        self.assertEqual("RULES_OBSERVED", result["status"])

    def test_wrong_app_or_case_cannot_satisfy_configured_check(self):
        for check in ({"context": "unit-tests", "integration_id": 43},
                      {"context": "unit-tests"}, {"context": "Unit-Tests", "integration_id": 42}):
            with self.subTest(check=check):
                result = self.decide(accepted_config(), with_checks(observation(["squash"]), [check]))
                self.assertEqual("MISSING", result["observed_rules_state"])

    def test_every_configured_check_must_be_observed(self):
        config = accepted_config()
        descriptor = config["validation"]["required_ci_checks"][0]
        config["validation"]["required_ci_checks"] = [dict(descriptor, name=name)
                                                    for name in ("ci-required", "manifest-required")]
        checks = [{"context": name, "integration_id": 42} for name in ("ci-required", "manifest-required")]
        for supplied, expected in ((checks[:1], "MISSING"), (checks, "APPLIED")):
            with self.subTest(supplied=supplied):
                result = self.decide(config, with_checks(observation(["squash"]), supplied))
                self.assertEqual(expected, result["observed_rules_state"])

    def test_duplicate_observed_contexts_refuse_ambiguous_app_bindings(self):
        correct = {"context": "unit-tests", "integration_id": 42}
        for duplicate in (correct, {"context": "unit-tests", "integration_id": 43},
                          {"context": "unit-tests"}, {"context": "unit-tests", "integration_id": None}):
            for checks in ([correct, duplicate], [duplicate, correct]):
                with self.subTest(checks=checks):
                    result = self.decide(accepted_config(), with_checks(observation(["squash"]), checks))
                    self.assertEqual("UNOBSERVED", result["observed_rules_state"])
                    self.assertEqual("BLOCKED", result["status"])
                    self.assertTrue(result["observed_rules"]["adoption_allowed"])
                    post = with_checks(observation(["squash"], observed_at=AFTER), checks)
                    result = self.decide(accepted_config(), observation(),
                                         owner_outcome="APPLIED", post_observation=post)
                    self.assertEqual("UNOBSERVED", result["post_action_observation"]["state"])
                    self.assertEqual("MISSING", result["final_rules_state"])
                    self.assertEqual("BLOCKED", result["status"])

    @skip_unless_source_repo()
    def test_adoption_output_offers_project_checks_without_a_rules_precondition(self):
        from agentic import adoption_config, installer
        with tempfile.TemporaryDirectory() as directory:
            for names in ([], ["ci-required", "manifest-required"]):
                with self.subTest(names=names):
                    config = accepted_config()
                    descriptor = config["validation"]["required_ci_checks"][0]
                    config["validation"]["required_ci_checks"] = [dict(descriptor, name=name) for name in names]
                    with patch.object(adoption_config, "prepare_config", return_value={"config": config}):
                        result = installer.install(ROOT, Path(directory) / "project", sha256((ROOT / "MANIFEST.json").read_bytes()),
                                                   dry_run=True, configure=True, discover=False)
                    self.assertEqual("PLAN", result["status"])
                    self.assertEqual("ACCEPTED", result["configuration"]["status"])
                    self.assertTrue(result["adoption_allowed"])
                    self.assertEqual("UNOBSERVED", result["repository_rules"])
                    self.assertEqual([{"context": name, "integration_id": 42} for name in names],
                                     check_parameters(result["offered_ruleset"])["required_status_checks"])
                    self.assertEqual(["No bound repository-rules observation was supplied"], result["warnings"])
                    if not names:
                        self.assertEqual("NOT_CONFIGURED", result["configuration"]["ci_gate"])

    def test_post_action_observation_also_requires_configured_check(self):
        for checks, expected in (([], "MISSING"),
                                 ([{"context": "unit-tests", "integration_id": 42}], "APPLIED")):
            with self.subTest(checks=checks):
                post = with_checks(observation(["squash"], observed_at=AFTER), checks)
                result = self.decide(accepted_config(), observation(),
                                     owner_outcome="APPLIED", post_observation=post)
                self.assertEqual(expected, result["post_action_observation"]["state"])
                self.assertEqual(expected, result["final_rules_state"])

    def test_observation_cli_reads_project_configured_checks(self):
        spec = importlib.util.spec_from_file_location("required_ci_rules_cli", ROOT / ".agentic/scripts/repository_rules.py")
        cli = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cli)
        config = accepted_config()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "observation.json"
            for checks, expected in (([], "MISSING"),
                                     ([{"context": "unit-tests", "integration_id": 42}], "APPLIED")):
                raw = canonical(with_checks(observation(["squash"]), checks))
                path.write_bytes(raw)
                out = io.StringIO()
                with patch.object(cli, "verify_installed"), patch.object(cli, "load", return_value=config), \
                        patch.object(github, "now_text", return_value=NOW), redirect_stdout(out):
                    code = cli.main(["--repository", config["github"]["repository"], "--observation", str(path),
                                     "--expected-observation-sha256", sha256(raw)])
                self.assertEqual(0, code)
                self.assertEqual(expected, json.loads(out.getvalue())["repository_rules"])


if __name__ == "__main__":
    unittest.main()
