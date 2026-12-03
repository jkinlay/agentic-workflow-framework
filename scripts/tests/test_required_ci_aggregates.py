"""Stable required checks cover the workflow graph and fail closed by event."""
from __future__ import annotations

import ast
import copy
from contextlib import redirect_stdout
import io
import itertools
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import textwrap
import unittest
from unittest.mock import patch

import yaml


ROOT = Path(__file__).resolve().parents[2]
NAMES = ("ci-required", "manifest-required")
EVENTS = ("pull_request", "push", "workflow_dispatch")


def run_context(event="pull_request", base_ref="main", head_ref="feature/test", draft=False):
    return {"github.event_name": event, "github.base_ref": base_ref,
            "github.head_ref": head_ref, "github.event.pull_request.draft": draft}


def context_env(context):
    return {"EVENT_NAME": context["github.event_name"],
            "BASE_REF": context["github.base_ref"], "HEAD_REF": context["github.head_ref"],
            "PR_DRAFT": json.dumps(context["github.event.pull_request.draft"])}


def run_contexts(events=EVENTS, document=None):
    bases = {"main", "other", "MAIN"}
    heads = {"feature/test", "release/1.9.7", "RELEASE/1.9.7", "release-candidate"}
    # Include the workflow's literals so a newly introduced ref or prefix
    # restriction cannot hide outside a fixed list of regression examples.
    if document is not None:
        domains = {"github.base_ref": bases, "github.head_ref": heads}
        for job in document["jobs"].values():
            for node in ast.walk(condition_tree(job.get("if", "true"))):
                pairs = []
                if isinstance(node, ast.Compare) and len(node.comparators) == 1:
                    pairs = [(node.left, node.comparators[0]), (node.comparators[0], node.left)]
                elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                      and node.func.id == "startsWith" and len(node.args) == 2):
                    pairs = [node.args]
                for field, value in pairs:
                    domain = domains.get(ast.unparse(field))
                    if domain is not None and isinstance(value, ast.Constant) and isinstance(value.value, str):
                        domain.update((value.value, value.value.upper(), value.value + "suffix"))
    for event, base, head, draft in itertools.product(
            sorted(events), sorted(bases), sorted(heads),
            (False, True, None)):
        if event == "pull_request" and draft is None:
            continue  # A real PR supplies a boolean; other events supply null.
        yield run_context(event, base, head, draft)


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


def allow_list(job, context):
    # Probe trusted workflow code with all jobs skipped. Context is environment
    # data, never Python source; the expected list is derived independently.
    env = dict(context_env(context), NEEDS_JSON=json.dumps(
        {name: {"result": "skipped"} for name in job["needs"]}))
    output = io.StringIO()
    with patch.dict(os.environ, env), redirect_stdout(output):
        try:
            exec(compile(step_source(job), "<aggregate-policy>", "exec"), {})
        except SystemExit:
            pass
    return {line.split(":", 1)[0] for line in output.getvalue().splitlines()
            if line.endswith(": result=skipped skip_allowed=True")}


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


def condition_value(node, context):
    """Evaluate the supported Actions subset, refusing every unknown node."""
    if isinstance(node, ast.Expression):
        return condition_value(node.body, context)
    if isinstance(node, ast.BoolOp):
        # Eager evaluation validates even unreachable branches.
        values = [condition_value(value, context) for value in node.values]
        return all(values) if isinstance(node.op, ast.And) else any(values)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return not condition_value(node.operand, context)
    if (isinstance(node, ast.Compare) and len(node.ops) == 1
            and isinstance(node.ops[0], (ast.Eq, ast.NotEq))):
        left, right = (condition_value(value, context) for value in (node.left, node.comparators[0]))
        # Actions compares strings without case sensitivity and coerces null
        # and booleans to numbers when their types differ.
        if type(left) is not type(right):
            if all(value is None or isinstance(value, bool) for value in (left, right)):
                equal = int(left or 0) == int(right or 0)
            else:
                raise AssertionError("unsupported mixed-type condition comparison")
        else:
            equal = left.casefold() == right.casefold() if isinstance(left, str) else left == right
        return equal if isinstance(node.ops[0], ast.Eq) else not equal
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
        if node.func.id == "always" and not node.args:
            return True
        if node.func.id == "startsWith" and len(node.args) == 2:
            value, prefix = [condition_value(arg, context) for arg in node.args]
            if isinstance(value, str) and isinstance(prefix, str):
                return value.casefold().startswith(prefix.casefold())
    if isinstance(node, ast.Attribute) and ast.unparse(node) in context:
        return context[ast.unparse(node)]
    if isinstance(node, ast.Name) and node.id in {"true", "false", "null"}:
        return {"true": True, "false": False, "null": None}[node.id]
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, bool)):
        return node.value
    raise AssertionError("unevaluable job condition: " + ast.unparse(node))


def context_restricted(document, context):
    """Derive exact context exclusions and default-success needs propagation."""
    jobs = document["jobs"]
    restricted = set()
    overrides = set()
    for name, job in jobs.items():
        tree = condition_tree(job.get("if", "true"))
        if not condition_value(tree, context):
            restricted.add(name)
        if any(isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
               and node.func.id in {"always", "success", "failure", "cancelled"}
               for node in ast.walk(tree)):
            overrides.add(name)
    while True:
        previous = copy.deepcopy(restricted)
        for name, job in jobs.items():
            needs = job.get("needs", [])
            needs = [needs] if isinstance(needs, str) else needs
            if name not in overrides and restricted.intersection(needs):
                restricted.add(name)
        if previous == restricted:
            return restricted


class RequiredAggregateTests(unittest.TestCase):
    def assert_graph(self, document, name):
        job = aggregate(document, name)
        self.assertEqual(name, job["name"])
        self.assertEqual("always()", job["if"])
        self.assertEqual(set(document["jobs"]) - {name}, set(job["needs"]))
        self.assertEqual(set(job["needs"]), expected_jobs(job))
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
        for context in run_contexts(workflow_events(document), document):
            expected = context_restricted(document, context).intersection(job["needs"])
            self.assertEqual(expected, allow_list(job, context), context)

    def run_step(self, job, event, results, *, context=None):
        step, = job["steps"]
        self.assertEqual("python", step["shell"])
        self.assertEqual("${{ toJSON(needs) }}", step["env"]["NEEDS_JSON"])
        self.assertEqual("${{ github.event_name }}", step["env"]["EVENT_NAME"])
        if "installed-runtime-self-test" in job["needs"]:
            for key, expression in (("BASE_REF", "github.base_ref"), ("HEAD_REF", "github.head_ref"),
                                    ("PR_DRAFT", "toJSON(github.event.pull_request.draft)")):
                self.assertEqual("${{ " + expression + " }}", step["env"].get(key))
        self.assertNotIn("${{", step_source(job), "context must enter only as environment data")
        env = dict(os.environ, **context_env(context or run_context(event)),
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
            for mutation in ("new", "condition", "ancestor", "base", "head"):
                with self.subTest(filename=filename, mutation=mutation):
                    changed = workflow(filename)
                    if mutation == "new":
                        changed["jobs"]["new-validation"] = {"runs-on": "ubuntu-latest", "steps": []}
                    else:
                        needed = aggregate(changed, name)["needs"][0]
                        if mutation == "condition":
                            changed["jobs"][needed]["if"] = "github.event_name == 'push'"
                        elif mutation in {"base", "head"}:
                            changed["jobs"][needed]["if"] = f"github.{mutation}_ref != 'future/unlisted'"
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
        }}
        for event, expected in {"pull_request": {"dispatch", "dependent"},
                                "push": {"dispatch", "dependent", "conditional"},
                                "workflow_dispatch": {"conditional"}}.items():
            self.assertEqual(expected, context_restricted(document, run_context(event)))
        self.assertEqual({"dispatch", "dependent", "conditional"},
                         context_restricted(document, run_context(draft=True)))

    def test_new_needed_job_with_unevaluable_condition_is_rejected(self):
        for filename, name in (("ci.yml", NAMES[0]), ("manifest-check.yml", NAMES[1])):
            for condition in ("github.ref == 'refs/heads/main'", "true || unknown()",
                              "always(github.head_ref)", "contains(github.head_ref, 'release/')"):
                with self.subTest(filename=filename, condition=condition):
                    document = workflow(filename)
                    document["jobs"]["new-validation"] = {"if": condition}
                    aggregate(document, name)["needs"].append("new-validation")
                    source = step_source(aggregate(document, name))
                    aggregate(document, name)["steps"][0]["run"] = source.replace(
                        "expected_jobs = {", 'expected_jobs = {"new-validation", ')
                    with self.assertRaisesRegex(AssertionError, "unevaluable job condition"):
                        self.assert_graph(document, name)

    def test_installed_runtime_draft_ready_push_and_release_contexts(self):
        document = workflow("ci.yml")
        job = aggregate(document, NAMES[0])
        for context, may_skip in ((run_context(draft=True), True), (run_context(), False),
                                  (run_context("push", "", "", None), False),
                                  (run_context(head_ref="release/1.9.7", draft=True), False),
                                  (run_context(base_ref="other", head_ref="release/1.9.7", draft=True), True)):
            with self.subTest(context=context):
                expected = context_restricted(document, context)
                results = {name: "skipped" if name in expected else "success" for name in job["needs"]}
                self.assertEqual(may_skip, "installed-runtime-self-test" in expected)
                self.assertEqual(0, self.run_step(job, context["github.event_name"], results,
                                                context=context).returncode)
                for result in ("skipped", "failure", "cancelled", "timed_out", "unknown", ""):
                    results["installed-runtime-self-test"] = result
                    run = self.run_step(job, context["github.event_name"], results, context=context)
                    self.assertEqual(0 if may_skip and result == "skipped" else 1,
                                     run.returncode, run.stderr)

    def test_attacker_controlled_head_ref_is_only_environment_data(self):
        job = aggregate(workflow("ci.yml"), NAMES[0])
        for head in ('release/\"); raise RuntimeError("injected") #',
                     "feature/$(exit 27)`exit 28`'\\\nprint('injected')"):
            context = run_context(head_ref=head, draft=True)
            results = dict.fromkeys(job["needs"], "success")
            results["installed-runtime-self-test"] = "skipped"
            run = self.run_step(job, "pull_request", results, context=context)
            self.assertEqual(1 if head.startswith("release/") else 0, run.returncode, run.stderr)
            self.assertNotIn("injected", run.stdout + run.stderr)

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
                            allowed = needed in context_restricted(document, run_context(event)) and result == "skipped"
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
