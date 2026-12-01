"""Stable required checks cover the workflow graph and fail closed by event."""
from __future__ import annotations

import ast
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]
NAMES = ("ci-required", "manifest-required")


def workflow(name):
    return yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))


def aggregate(document, name):
    return document["jobs"][name]


def step_source(job):
    step, = job["steps"]
    return textwrap.dedent(step["run"])


def allow_list(job):
    tree = ast.parse(step_source(job))
    assignment, = [node for node in tree.body if isinstance(node, ast.Assign)
                   and any(isinstance(target, ast.Name) and target.id == "allowed_skips"
                           for target in node.targets)]
    return set(ast.literal_eval(assignment.value))


def expected_jobs(job):
    tree = ast.parse(step_source(job))
    assignment, = [node for node in tree.body if isinstance(node, ast.Assign)
                   and any(isinstance(target, ast.Name) and target.id == "expected_jobs"
                           for target in node.targets)]
    return set(ast.literal_eval(assignment.value))


def pr_restricted(document):
    """Find PR-only jobs and dependents without an always() override."""
    jobs = document["jobs"]
    restricted = {name for name, job in jobs.items()
                  if job.get("if") == "github.event_name == 'pull_request'"}
    while True:
        previous = set(restricted)
        for name, job in jobs.items():
            needs = job.get("needs", [])
            needs = [needs] if isinstance(needs, str) else needs
            if not job.get("if", "").startswith("always()") and restricted.intersection(needs):
                restricted.add(name)
        if previous == restricted:
            return restricted


class RequiredAggregateTests(unittest.TestCase):
    def run_step(self, job, event, results):
        step, = job["steps"]
        self.assertEqual("python", step["shell"])
        self.assertEqual("${{ toJSON(needs) }}", step["env"]["NEEDS_JSON"])
        self.assertEqual("${{ github.event_name }}", step["env"]["EVENT_NAME"])
        env = dict(os.environ, EVENT_NAME=event,
                   NEEDS_JSON=json.dumps({name: {"result": value} for name, value in results.items()}))
        return subprocess.run([sys.executable, "-B", "-c", step_source(job)],
                              env=env, capture_output=True, text=True, check=False)

    def test_aggregate_graph_and_explicit_event_allow_lists(self):
        ci = workflow("ci.yml")
        manifest = workflow("manifest-check.yml")
        for document, name, excluded in ((ci, NAMES[0], set()),
                                         (manifest, NAMES[1], {"sync-pull-request"})):
            with self.subTest(name=name):
                job = aggregate(document, name)
                self.assertEqual(name, job["name"])
                self.assertEqual("always()", job["if"])
                self.assertEqual(set(document["jobs"]) - {name} - excluded, set(job["needs"]))
                self.assertEqual(set(job["needs"]), expected_jobs(job))
        self.assertEqual(pr_restricted(ci), allow_list(aggregate(ci, NAMES[0])))
        # Manual synchronization deliberately skips the validation matrix.
        self.assertEqual("github.event_name != 'workflow_dispatch'", manifest["jobs"]["manifest"]["if"])
        self.assertEqual("github.event_name == 'workflow_dispatch'", manifest["jobs"]["sync-pull-request"]["if"])
        self.assertEqual(set(), allow_list(aggregate(manifest, NAMES[1])))

    def test_all_results_are_checked_on_every_event(self):
        for filename, name in (("ci.yml", NAMES[0]), ("manifest-check.yml", NAMES[1])):
            job = aggregate(workflow(filename), name)
            for event in ("pull_request", "push", "workflow_dispatch"):
                results = dict.fromkeys(job["needs"], "success")
                passing = self.run_step(job, event, results)
                self.assertEqual(0, passing.returncode, passing.stderr)
                self.assertIn("event=" + event, passing.stdout)
                for needed in job["needs"]:
                    for result in ("failure", "cancelled", "skipped", "timed_out", "unknown", ""):
                        with self.subTest(name=name, event=event, needed=needed, result=result):
                            observed = dict(results, **{needed: result})
                            run = self.run_step(job, event, observed)
                            allowed = (event in {"push", "workflow_dispatch"}
                                       and needed in allow_list(job) and result == "skipped")
                            self.assertEqual(0 if allowed else 1, run.returncode, run.stderr)
                            self.assertIn(f"{needed}: result={result} skip_allowed={allowed}", run.stdout)
                missing = dict(results)
                missing.pop(job["needs"][0])
                self.assertNotEqual(0, self.run_step(job, event, missing).returncode)

    def test_shard_additions_and_renames_keep_required_check_names(self):
        for filename, name, matrix_job in (("ci.yml", NAMES[0], "windows_unittests"),
                                           ("manifest-check.yml", NAMES[1], "manifest")):
            document = workflow(filename)
            changed = copy.deepcopy(document)
            matrix = changed["jobs"][matrix_job]["strategy"]["matrix"]
            axis = "shard" if "shard" in matrix else next(iter(matrix))
            matrix[axis] = ["renamed-shard", "new-shard"]
            self.assertEqual(aggregate(document, name), aggregate(changed, name))
            self.assertEqual(0, self.run_step(aggregate(changed, name), "pull_request",
                                            dict.fromkeys(aggregate(changed, name)["needs"], "success")).returncode)

    def test_empty_config_defaults_and_strict_shipped_ruleset(self):
        for path in (".agentic/PROJECT_CONFIG.yaml", ".agentic/templates/source-config/PROJECT_CONFIG.yaml"):
            config = json.loads((ROOT / path).read_bytes())
            self.assertEqual([], config["validation"]["required_ci_checks"])
            self.assertEqual([], config["merge_gate"]["trusted_owner_ids"])
        ruleset = json.loads((ROOT / ".agentic/templates/awf-main-ruleset.json").read_bytes())
        checks, = [rule["parameters"] for rule in ruleset["rules"] if rule["type"] == "required_status_checks"]
        self.assertTrue(checks["strict_required_status_checks_policy"])
        self.assertEqual(list(NAMES), [check["context"] for check in checks["required_status_checks"]])


if __name__ == "__main__":
    unittest.main()
