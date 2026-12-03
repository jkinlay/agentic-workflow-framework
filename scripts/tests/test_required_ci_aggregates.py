"""Stable required checks cover the workflow graph and fail closed by event."""
from __future__ import annotations

import ast
import copy
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import textwrap
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]
NAMES = ("ci-required", "manifest-required")
EVENTS = ("pull_request", "push", "workflow_dispatch")


def workflow(name):
    return yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8"))


def aggregate(document, name):
    return document["jobs"][name]


def workflow_events(document):
    # PyYAML's YAML 1.1 loader reads the unquoted Actions `on` key as True.
    return set(document.get("on", document.get(True)))


def step_source(job):
    step, = job["steps"]
    return textwrap.dedent(step["run"])


def allow_list(job):
    tree = ast.parse(step_source(job))
    assignment, = [node for node in tree.body if isinstance(node, ast.Assign)
                   and any(isinstance(target, ast.Name) and target.id == "allowed_skips"
                           for target in node.targets)]
    return ast.literal_eval(assignment.value)


def expected_jobs(job):
    tree = ast.parse(step_source(job))
    assignment, = [node for node in tree.body if isinstance(node, ast.Assign)
                   and any(isinstance(target, ast.Name) and target.id == "expected_jobs"
                           for target in node.targets)]
    return set(ast.literal_eval(assignment.value))


def condition_tree(condition):
    condition = condition.removeprefix("${{").removesuffix("}}").strip()
    condition = condition.replace("&&", " and ").replace("||", " or ")
    condition = re.sub(r"!(?!=)", " not ", condition)
    return ast.parse(condition.strip(), mode="eval")


def event_possibilities(node, event):
    """Only event predicates prove a skip; other inputs remain unknown."""
    if isinstance(node, ast.Expression):
        return event_possibilities(node.body, event)
    if isinstance(node, ast.BoolOp):
        values = [event_possibilities(value, event) for value in node.values]
        result = values[0]
        for value in values[1:]:
            operation = (lambda a, b: a and b) if isinstance(node.op, ast.And) else (lambda a, b: a or b)
            result = {operation(a, b) for a in result for b in value}
        return result
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return {not value for value in event_possibilities(node.operand, event)}
    if isinstance(node, ast.Compare) and len(node.ops) == 1:
        left, right = node.left, node.comparators[0]
        if isinstance(left, ast.Constant):
            left, right = right, left
        if (ast.unparse(left) == "github.event_name" and isinstance(right, ast.Constant)
                and isinstance(right.value, str) and isinstance(node.ops[0], (ast.Eq, ast.NotEq))):
            equal = event == right.value
            return {equal if isinstance(node.ops[0], ast.Eq) else not equal}
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "always":
        return {True}
    if isinstance(node, ast.Name) and node.id in {"true", "false"}:
        return {node.id == "true"}
    return {False, True}


def event_restricted(document):
    """Derive event exclusions, including default-success needs propagation."""
    jobs = document["jobs"]
    restricted = {event: set() for event in EVENTS}
    overrides = set()
    for name, job in jobs.items():
        tree = condition_tree(job.get("if", "true"))
        possible = {event for event in EVENTS if True in event_possibilities(tree, event)}
        if possible:
            for event in set(EVENTS) - possible:
                restricted[event].add(name)
        if any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
               and node.func.id in {"always", "success", "failure", "cancelled"}
               for node in ast.walk(tree)):
            overrides.add(name)
    while True:
        previous = copy.deepcopy(restricted)
        for name, job in jobs.items():
            needs = job.get("needs", [])
            needs = [needs] if isinstance(needs, str) else needs
            for event in EVENTS:
                if name not in overrides and restricted[event].intersection(needs):
                    restricted[event].add(name)
        if previous == restricted:
            return restricted


class RequiredAggregateTests(unittest.TestCase):
    def assert_graph(self, document, name):
        job = aggregate(document, name)
        self.assertEqual(name, job["name"])
        self.assertEqual("always()", job["if"])
        self.assertEqual(set(document["jobs"]) - {name}, set(job["needs"]))
        self.assertEqual(set(job["needs"]), expected_jobs(job))
        derived = event_restricted(document)
        expected = {event: derived[event].intersection(job["needs"])
                    for event in workflow_events(document)}
        declared = allow_list(job)
        # ci-required's set is shared across its non-PR events; the execution
        # regression below verifies its per-event behavior against the same
        # derivation as the manifest aggregate's event-indexed allow-list.
        self.assertEqual(set().union(*expected.values()) if isinstance(declared, set) else expected,
                         declared)
        for needed in job["needs"]:
            matrix = document["jobs"][needed].get("strategy", {}).get("matrix")
            if matrix is not None:
                # No exclusions or include-based coverage changes are documented.
                # Require reviewed coverage documentation before replacing axes.
                self.assertIsInstance(matrix, dict)
                self.assertNotIn("exclude", matrix)
                self.assertNotIn("include", matrix)
                axes = {key: value for key, value in matrix.items() if key != "include"}
                self.assertTrue(axes, "include-only coverage needs explicit documentation")
                self.assertTrue(all(isinstance(values, list) and values for values in axes.values()))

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
        for document, name in ((ci, NAMES[0]), (manifest, NAMES[1])):
            with self.subTest(name=name):
                self.assert_graph(document, name)
        # Manual synchronization deliberately skips the validation matrix.
        self.assertEqual("github.event_name != 'workflow_dispatch'", manifest["jobs"]["manifest"]["if"])
        self.assertEqual("github.event_name == 'workflow_dispatch'", manifest["jobs"]["sync-pull-request"]["if"])

    def test_graph_rejects_new_jobs_and_event_condition_drift(self):
        for filename, name in (("ci.yml", NAMES[0]), ("manifest-check.yml", NAMES[1])):
            for mutation in ("new", "condition", "ancestor"):
                with self.subTest(filename=filename, mutation=mutation):
                    changed = workflow(filename)
                    if mutation == "new":
                        changed["jobs"]["new-validation"] = {"runs-on": "ubuntu-latest", "steps": []}
                    else:
                        needed = aggregate(changed, name)["needs"][0]
                        if mutation == "condition":
                            changed["jobs"][needed]["if"] = "github.event_name == 'push'"
                        else:
                            ancestor = aggregate(changed, name)["needs"][-1]
                            changed["jobs"][needed]["needs"] = [ancestor]
                            changed["jobs"][ancestor]["if"] = "github.event_name == 'push'"
                    with self.assertRaises(AssertionError):
                        self.assert_graph(changed, name)

    def test_event_restrictions_follow_conditions_and_needs_overrides(self):
        document = {"jobs": {
            "dispatch": {"if": "github.event_name == 'workflow_dispatch'"},
            "dependent": {"needs": "dispatch"},
            "always": {"needs": "dependent", "if": "always()"},
            "conditional": {"if": "github.event_name == 'pull_request' && github.event.pull_request.draft == false"},
            "unknown": {"if": "github.ref == 'refs/heads/main'"},
        }}
        self.assertEqual({"pull_request": {"dispatch", "dependent"},
                          "push": {"dispatch", "dependent", "conditional"},
                          "workflow_dispatch": {"conditional"}}, event_restricted(document))

    def test_matrix_coverage_reductions_are_rejected_for_every_needed_job(self):
        for filename, name in (("ci.yml", NAMES[0]), ("manifest-check.yml", NAMES[1])):
            document = workflow(filename)
            for needed in aggregate(document, name)["needs"]:
                matrix = document["jobs"][needed].get("strategy", {}).get("matrix")
                if matrix is None:
                    continue
                cell = {axis: values[0] for axis, values in matrix.items()}
                axis = next(iter(matrix))
                partial = {key: value for key, value in matrix.items() if key != axis}
                partial["include"] = [{axis: matrix[axis][0]}]
                for reduced in (dict(matrix, exclude=[cell]), {"include": [cell]}, partial):
                    with self.subTest(filename=filename, needed=needed, reduced=reduced):
                        changed = copy.deepcopy(document)
                        changed["jobs"][needed]["strategy"]["matrix"] = reduced
                        with self.assertRaises(AssertionError):
                            self.assert_graph(changed, name)

    def test_all_results_are_checked_on_every_event(self):
        for filename, name in (("ci.yml", NAMES[0]), ("manifest-check.yml", NAMES[1])):
            document = workflow(filename)
            job = aggregate(document, name)
            for event in sorted(workflow_events(document)):
                results = dict.fromkeys(job["needs"], "success")
                passing = self.run_step(job, event, results)
                self.assertEqual(0, passing.returncode, passing.stderr)
                self.assertIn("event=" + event, passing.stdout)
                for needed in job["needs"]:
                    for result in ("failure", "cancelled", "skipped", "timed_out", "unknown", ""):
                        with self.subTest(name=name, event=event, needed=needed, result=result):
                            observed = dict(results, **{needed: result})
                            run = self.run_step(job, event, observed)
                            allowed = needed in event_restricted(document)[event] and result == "skipped"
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
        self.assertEqual([], checks["required_status_checks"])


if __name__ == "__main__":
    unittest.main()
