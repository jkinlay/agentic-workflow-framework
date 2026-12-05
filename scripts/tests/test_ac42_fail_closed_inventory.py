"""AWF-222 slice 2: fail-closed refusal contracts and bound positive controls.

See ac42_gap_inventory.txt for the base-bound inventory and fix boundaries.
The orchestration probes execute main's real row predicates, with local fixture,
Git, installer and child-process dependencies mocked. No Git writes or children
are needed. A passing row is tested directly: the unrelated required
NOT_COVERED admission row must not mask a false PASS elsewhere.
"""
from __future__ import annotations

from contextlib import ExitStack, redirect_stderr, redirect_stdout
import copy
from datetime import datetime, timezone
from functools import lru_cache
import importlib.util
import io
import json
import sqlite3
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import uuid
import yaml

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ".agentic/PROJECT_CONFIG.yaml"
INSTALLED = ".agentic/installed-manifest.json"
BEFORE = (b"template: {expected_workflow_version: 1.9.2}\n"
          b"jira: {cloud_id: KEEP, provider_project_id: KEEP, controller_actor_id: KEEP}\n"
          b"execution: {risk_tiers: {tier3_review: KEEP}}\n"
          b"owner: {retained: KEEP}\n")


def harness():
    spec = importlib.util.spec_from_file_location("ac42_inventory_subject", ROOT / "scripts/ac42_e2e.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@lru_cache(maxsize=1)
def producer_evidence():
    """Obtain real successful install and CLI outputs in inherited-ACL scratch.

    These are orchestration fixtures, not a claimed installed-runtime gate run.
    The smoke interpreter invokes the installed workflow exactly as main does.
    """
    h = harness()
    from upgrade_fixtures import materialize
    from agentic.installer import install
    scratch = Path(tempfile.gettempdir()) / ("ac42-producers-" + uuid.uuid4().hex)
    scratch.mkdir()
    project = scratch / "project"
    materialize("1.9.2", project)
    (project / ".gitignore").write_bytes(b"owner/\n")
    before = (project / CONFIG).read_bytes()
    receipt_before = (project / INSTALLED).read_bytes()
    ledger_before = (project / ".agentic-state/routing/ledger.sqlite").read_bytes()
    pin = h.digest((ROOT / "MANIFEST.json").read_bytes())
    result = install(ROOT, project, pin, mode="upgrade", configure=True, discover=False)
    outputs = {}
    for command in ("verify-installation", "validate-config"):
        step = h.run([sys.executable, "-B", project / ".agentic/scripts/workflow.py",
                      "--root", project, command], project, full_output=True)
        if step["exit_code"] != 0:
            raise AssertionError((command, step))
        outputs[command] = step["stdout"]
    return {"install": result, "outputs": outputs, "before": before,
            "after": (project / CONFIG).read_bytes(), "receipt_before": receipt_before,
            "receipt_after": (project / INSTALLED).read_bytes(), "ledger_before": ledger_before,
            "ledger_after": (project / ".agentic-state/routing/ledger.sqlite").read_bytes()}


class ConfigRefusalTests(unittest.TestCase):
    def setUp(self):
        self.h = harness()
        self.after = BEFORE.replace(b"1.9.2", self.h.VERSION.encode(), 1)
        self.ignore = (ROOT / ".agentic/templates/operating.gitignore").read_bytes()

    def decision(self, before, after):
        return self.h.project_values_preserved(before, after, CONFIG, INSTALLED)[0]

    def pair(self):
        return ({CONFIG: BEFORE, ".gitignore": b"owner/\n", "owner.txt": b"KEEP\n"},
                {CONFIG: self.after, ".gitignore": b"owner/\n" + self.ignore, "owner.txt": b"KEEP\n"})

    def test_valid_exact_preservation(self):
        self.assertEqual(self.after, self.h.expected_project_config(BEFORE))
        self.assertTrue(self.decision(*self.pair()))

    def test_missing_empty_truncated_non_utf8_unparseable_nonmapping_config_refused(self):
        cases = {"missing": None, "empty": b"", "truncated": b"template: {",
                 "not_utf8": b"\xff", "unparseable": b"a: [}",
                 "sequence": b"[one, two]", "scalar": b"owner", "null": b"null"}
        for side in ("before", "after"):
            for label, raw in cases.items():
                with self.subTest(side=side, input=label):
                    before, after = self.pair()
                    target = before if side == "before" else after
                    if raw is None:
                        target.pop(CONFIG)
                    else:
                        target[CONFIG] = raw
                    self.assertFalse(self.decision(before, after))

    def test_non_byte_config_is_refused_by_exception(self):
        with self.assertRaises(TypeError):
            self.h.expected_project_config(None)

    def test_missing_template_and_jira_refused(self):
        for line in BEFORE.splitlines(keepends=True)[:2]:
            with self.subTest(section=line):
                self.assertIsNone(self.h.expected_project_config(BEFORE.replace(line, b"")))

    def test_nonmapping_sections_and_root_duplicate_keys_refused(self):
        for section in (b"template", b"jira", b"execution"):
            for value in (b"[]", b"null", b"owner"):
                lines = [section + b": " + value + b"\n" if line.startswith(section + b":")
                         else line for line in BEFORE.splitlines(keepends=True)]
                with self.subTest(section=section, value=value):
                    self.assertIsNone(self.h.expected_project_config(b"".join(lines)))
        self.assertIsNone(self.h.expected_project_config(BEFORE + b"owner: KEEP\n"))
        self.assertIsNone(self.h.expected_project_config(BEFORE.replace(
            b"risk_tiers: {tier3_review: KEEP}", b"risk_tiers: []")))

    def test_template_jira_and_yaml_execution_duplicates_refused(self):
        mutations = (
            (b"expected_workflow_version: 1.9.2", b"expected_workflow_version: 1.9.2, expected_workflow_version: 1.9.1"),
            (b"cloud_id: KEEP", b"cloud_id: OLD, cloud_id: KEEP"),
            (b"risk_tiers: {tier3_review: KEEP}", b"risk_tiers: {}, risk_tiers: {tier3_review: KEEP}"),
            (b"tier3_review: KEEP", b"tier3_review: OLD, tier3_review: KEEP"),
        )
        for original, replacement in mutations:
            with self.subTest(replacement=replacement):
                self.assertIsNone(self.h.expected_project_config(BEFORE.replace(original, replacement)))

    def test_after_config_extra_and_dropped_owner_keys_refused(self):
        before, after = self.pair()
        for raw in (self.after + b"new_owner: EXTRA\n", self.after.replace(b"owner: {retained: KEEP}\n", b"")):
            with self.subTest(raw=raw):
                after[CONFIG] = raw
                self.assertFalse(self.decision(before, after))

    def test_owner_file_missing_empty_truncated_non_utf8_changes_refused(self):
        for raw in (None, b"", b"KE", b"\xff"):
            with self.subTest(raw=raw):
                before, after = self.pair()
                if raw is None:
                    after.pop("owner.txt")
                else:
                    after["owner.txt"] = raw
                self.assertFalse(self.decision(before, after))

    def test_gitignore_missing_truncated_shrunk_rewritten_outside_block_refused(self):
        for raw in (None, b"", b"own", self.ignore, b"changed/\n" + self.ignore):
            with self.subTest(raw=raw):
                before, after = self.pair()
                if raw is None:
                    after.pop(".gitignore")
                else:
                    after[".gitignore"] = raw
                self.assertFalse(self.decision(before, after))

    def test_gitignore_absent_before_requires_exact_creation(self):
        before, after = self.pair()
        before.pop(".gitignore")
        after[".gitignore"] = self.ignore
        self.assertTrue(self.decision(before, after))
        after[".gitignore"] = b""
        self.assertFalse(self.decision(before, after))

    def test_binary_owner_gitignore_prefix_is_preserved_as_bytes(self):
        before, after = self.pair()
        before[".gitignore"] = b"owner-\xff/\n"
        after[".gitignore"] = before[".gitignore"] + self.ignore
        self.assertTrue(self.decision(before, after))

    def test_g1_nested_owner_duplicate_keys_must_be_refused(self):
        # A2-G1: top-level uniqueness leaves nested owner ambiguity accepted.
        self.assertIsNone(self.h.expected_project_config(BEFORE.replace(
            b"retained: KEEP", b"retained: OLD, retained: KEEP")))

    def test_g2_json_execution_duplicate_keys_must_be_refused(self):
        # A2-G2: the JSON migration bypasses composed execution uniqueness.
        raw = json.dumps({"template": {"expected_workflow_version": "1.9.2"},
                          "jira": {"cloud_id": None, "provider_project_id": None, "controller_actor_id": None},
                          "execution": {"risk_tiers": {"tier3_review": "KEEP"}}}).encode()
        raw = raw.replace(b'"risk_tiers":', b'"risk_tiers": {}, "risk_tiers":')
        self.assertIsNone(self.h.expected_project_config(raw))

    def test_g3_json_tier_duplicate_keys_must_be_refused(self):
        # A2-G3: JSON duplicate tier values are silently collapsed.
        raw = (b'{"template":{"expected_workflow_version":"1.9.2"},'
               b'"jira":{"cloud_id":null,"provider_project_id":null,"controller_actor_id":null},'
               b'"execution":{"risk_tiers":{"tier3_review":"OLD","tier3_review":"KEEP"}}}')
        self.assertIsNone(self.h.expected_project_config(raw))

class RowRefusalTests(unittest.TestCase):
    def setUp(self):
        self.h = harness()

    def main_report(self, *, step_name=None, code=0, output="", self_report="valid",
                    observed=None, requests=None, install_result=None, clone_code=0,
                    timeout=False, external_missing=False, owner_rewrite=False,
                    bootstrap=False, clone_timeout=False, git_failure=None, snapshot=None,
                    self_binding_fault=None, status_binding_fault=None, untracked_owner=False,
                    self_report_fault=None):
        # Retain scratch under the caller's system TEMP; inherit permissions.
        scratch = Path(tempfile.gettempdir()) / ("ac42-inventory-" + uuid.uuid4().hex)
        scratch.mkdir()
        project = scratch / "work/project"
        self.last_project = project
        producer = producer_evidence()
        github = yaml.safe_load(producer["before"])["github"]
        after = producer["after"]
        ignore = (ROOT / ".agentic/templates/operating.gitignore").read_bytes()
        attributes = (ROOT / ".agentic/templates/installed.gitattributes").read_bytes()
        owner_before = {CONFIG: producer["before"], ".gitignore": b"owner/\n", "owner.txt": b"KEEP\n",
                        ".gitattributes": attributes, INSTALLED: producer["receipt_before"]}
        owner_after = {CONFIG: after, ".gitignore": b"owner/\n" + ignore, "owner.txt": b"KEEP\n"}
        owner_after[".gitattributes"] = attributes
        owner_after[INSTALLED] = producer["receipt_after"]
        head = "a" * 40
        from agentic.activation import check, build_capability_matrix
        checks = [check(code, stage, "PASS", "recorded fixture", "repeat observation") for code, stage in (
            ("INSTALLATION_INTEGRITY", "installation"), ("PROJECT_CONFIGURATION", "configuration"),
            ("OPERATING_SNAPSHOT", "operating"), ("HOST_PREFLIGHT", "host"), ("RELEASE_TRUST", "release_trust"),
            ("ADOPTION_MERGE", "adoption"), ("ACCEPTED_CHECKOUT", "checkout"))]
        status = {"version": self.h.VERSION, "project_state": "ACTIVE", "line": "ACTIVE recorded fixture",
                  "checks": checks, "integrity_valid": True, "configuration": {"status": "ACCEPTED"},
                  "adoption": "MERGED_VERIFIED", "accepted_checkout": "VERIFIED", "accepted_head_sha": head,
                  "release_trust": {"manifest_sha256": self.h.digest((ROOT / "MANIFEST.json").read_bytes())},
                  "repository": github["repository"], "repository_id": github["repository_id"],
                  "default_branch": github["base_branch"],
                  "capabilities": build_capability_matrix("ACTIVE", checks)}
        if observed is not None:
            status.update(observed)
        calls = []

        def materialize(version, destination):
            for name, raw in owner_before.items():
                path = destination / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(raw)
            (destination / ".agentic/workflow.yaml").write_bytes((ROOT / ".agentic/workflow.yaml").read_bytes())
            return {"owner_files": [name for name in owner_before
                                    if not (owner_rewrite and name == "owner.txt")]}

        def load(path):
            return yaml.safe_load(Path(path).read_bytes())

        def run(command, cwd, **kwargs):
            command = [str(part) for part in command]
            calls.append(command)
            name = next((part for part in command if part in ("verify-installation", "validate-config", "publication-scan")), None)
            if any(part.endswith("bootstrap_project.py") for part in command):
                name = "upgrade"
            if any(part.endswith("self_test.py") for part in command):
                name = "self_test"
                sidecar = Path(command[command.index("--report") + 1])
                if self_report != "missing":
                    raw = {"status": "PASS", "template_version": self.h.VERSION,
                           "source_manifest_sha256": self.h.digest((ROOT / "MANIFEST.json").read_bytes()),
                           "tests": {"run": 1, "failures": 0, "errors": 0, "skipped": [],
                                     "executed": ["fixture.executed"], "successful": True,
                                     "method_skips": [], "subtest_skips": []},
                           "test_log": "Ran 1 test\nOK"}
                    binding = json.loads(kwargs["extra"]["AWF_AC42_RUN_BINDING"])
                    raw.update(run_id=binding["run_id"], project_id=binding["project_id"],
                               project_sha256=self.h.digest((Path(cwd) / CONFIG).read_bytes()),
                               candidate_head=binding["candidate"], candidate_tree=binding.get("candidate_tree", "a" * 40),
                               created_at=datetime.now(timezone.utc).isoformat())
                    if self_report_fault is not None:
                        self_report_fault(raw)
                    raw = raw if self_report == "valid" else self_report
                    sidecar.write_bytes(raw if isinstance(raw, bytes) else json.dumps(raw).encode())
            selected = name == step_name
            if selected and timeout:
                raise subprocess.TimeoutExpired(command, 1800, output=b"partial output")
            baseline = producer["outputs"].get(name, json.dumps(producer["install"]) if name == "upgrade" else "{}")
            if name == "publication-scan":
                mapping = Path(command[command.index("--mapping") + 1])
                baseline = json.dumps({"schema_version": 3, "base_sha": head, "head_sha": "e" * 40,
                    "mapping_sha256": self.h.digest(json.dumps(json.loads(mapping.read_bytes()), sort_keys=True,
                        separators=(",", ":")).encode()), "commits_scanned": ["d" * 40, "e" * 40],
                    "status": "BLOCKED", "unscanned_count": 0, "unscanned": [], "findings": [{
                    "path": "notes-ac43.md", "source": "patch", "classification": "BLOCKING",
                    "commit": "d" * 40, "change": "added", "line": 1, "detector_id": "declared.literal.1",
                    "redacted_excerpt": "sha256:" + self.h.digest(self.h.SENSITIVE_PLACEHOLDER.encode())}]})
            stdout = output if selected else baseline
            step = {"command": command, "exit_code": code if selected else (2 if name == "publication-scan" else 0),
                    "stdout": stdout, "stdout_tail": stdout, "stderr_tail": "partial output" if selected else ""}
            if "AWF_AC42_RUN_BINDING" in kwargs.get("extra", {}):
                step["capture_binding"] = json.loads(kwargs["extra"]["AWF_AC42_RUN_BINDING"])
                if self_binding_fault:
                    step["capture_binding"][self_binding_fault] = "foreign"
            return step

        import upgrade_fixtures
        import agentic.canonical
        import agentic.installer
        import agentic.handoff

        def install(*args, **kwargs):
            for name, raw in owner_after.items():
                (project / name).write_bytes(raw)
            if owner_rewrite:
                path = project / "owner.txt"
                original = path.read_bytes()
                path.write_bytes(b"REWRITTEN\n")
                owner_after["owner.txt"] = path.read_bytes()
                self.owner_mutation = (original, path.read_bytes())
            return copy.deepcopy(producer["install"]) if install_result is None else install_result

        current_head, commits = "b" * 40, 0
        def git(repo, *arguments):
            nonlocal current_head, commits
            if arguments[0] == git_failure:
                raise RuntimeError("fixture Git failure with partial output")
            if arguments[0] == "commit":
                commits += 1
                current_head = {1: "b", 2: "c", 3: "d", 4: "e"}[commits] * 40
            elif arguments[0] == "merge":
                current_head = head
            elif arguments[0] == "checkout" and arguments[-1] == "main":
                current_head = "b" * 40
            return "true" if arguments[0] == "config" else current_head

        def active_status(python, workflow, root, release, pin, fixture, work):
            binding = fixture.get("_ac42_binding", {})
            entries = [{"endpoint": endpoint, "binding": copy.deepcopy(binding)}
                       for endpoint in ("fixture-request", "graphql")] if requests is None else requests
            capture_binding = copy.deepcopy(binding)
            if status_binding_fault:
                capture_binding[status_binding_fault] = "foreign"
            return status, {"command": [str(python), "-B", str(workflow), "--root", str(root), "status"],
                            "exit_code": 0, "capture": {"binding": capture_binding,
                                "status_sha256": self.h.digest(json.dumps(status, sort_keys=True, ensure_ascii=True,
                                    separators=(",", ":")).encode()),
                                "requests_sha256": self.h.digest(json.dumps(entries, sort_keys=True, ensure_ascii=True,
                                    separators=(",", ":")).encode())}}, entries

        with ExitStack() as stack:
            patches = (
                mock.patch.object(upgrade_fixtures, "materialize", materialize),
                mock.patch.object(upgrade_fixtures, "verify_materialized"),
                mock.patch.object(agentic.canonical, "load", load),
                mock.patch.object(agentic.installer, "install", side_effect=install),
                mock.patch.object(agentic.handoff, "build_snapshot", return_value=snapshot if snapshot is not None else {
                    "awf": {"project_state": {"value": status["project_state"]}}, "repository": {"head": {"value": head}}}),
                mock.patch.object(self.h, "git", side_effect=git),
                mock.patch.object(self.h, "run", run),
                mock.patch.object(self.h, "owner_blob", side_effect=lambda repo, commit, name: None if (
                    untracked_owner and name == "owner.txt") else (
                        owner_before if commit == "b" * 40 else owner_after).get(name)),
                mock.patch.object(self.h, "provider_fixture", return_value={"api": {"fixture-request": {}}, "graphql": {}}),
                mock.patch.object(self.h.shutil, "copytree"),
                mock.patch.object(self.h, "installed_active_status", side_effect=active_status),
                mock.patch.object(self.h, "clone_with_autocrlf", return_value={"exit_code": clone_code, "stderr_tail": "partial output"},
                                  side_effect=subprocess.TimeoutExpired("clone", 1800, output=b"partial") if clone_timeout else None),
                mock.patch.object(Path, "unlink"),
            )
            for patch in patches:
                stack.enter_context(patch)
            if external_missing:
                stack.enter_context(mock.patch.object(self.h, "tree_digest", return_value={}))
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                arguments = ["--work", str(scratch / "work"), "--evidence", str(scratch / "report.json")]
                if bootstrap:
                    arguments += ["--runtime-wheelhouse", str(scratch / "wheelhouse")]
                self.h.main(arguments)
        return json.loads((scratch / "report.json").read_text(encoding="utf-8")), calls

    def refused(self, report, row):
        self.assertNotEqual("PASS", report["rows"].get(row, {}).get("result"), report["rows"])

    def test_control_reaches_every_row_and_not_covered_refuses_gate(self):
        report, _ = self.main_report()
        self.assertNotIn("error", report)
        self.assertEqual(set(self.h.REQUIRED), set(report["rows"]))
        self.assertEqual({"PASS"}, {row["result"] for name, row in report["rows"].items()
                                  if name != "read_only_external_resource_admission"})
        self.assertEqual("NOT_COVERED", report["rows"]["read_only_external_resource_admission"]["result"])
        self.assertEqual("FAIL", report["result"])
        self.assertFalse(report["gate_eligible"])

    def test_missing_row_nonzero_steps_and_timeout_partial_output_refused(self):
        rows = {name: {"result": "PASS", "evidence": {"observed": True}} for name in self.h.REQUIRED}
        for name in self.h.REQUIRED:
            with self.subTest(missing=name):
                missing = copy.deepcopy(rows)
                missing.pop(name)
                self.assertEqual("FAIL", self.h.gate_outcome(missing, execution_eligible=True)["result"])
        for name in ("verify-installation", "validate-config", "self_test", "publication-scan"):
            row = {"verify-installation": "verify_installation", "validate-config": "validate_config",
                   "self_test": "self_test", "publication-scan": "history_sensitive_value_blocked"}[name]
            with self.subTest(step=name, kind="nonzero"):
                report, _ = self.main_report(step_name=name, code=2, output="partial output")
                self.refused(report, row)
            with self.subTest(step=name, kind="timeout"):
                report, _ = self.main_report(step_name=name, timeout=True)
                self.assertIn("TimeoutExpired", report["error"])
                self.refused(report, row)

    def test_bootstrap_clone_and_git_partial_failures_refused(self):
        for timeout in (False, True):
            with self.subTest(step="bootstrap", timeout=timeout):
                report, _ = self.main_report(bootstrap=True, step_name="upgrade", code=2, timeout=timeout, output="partial")
                self.refused(report, "upgrade")
        report, _ = self.main_report(clone_timeout=True)
        self.assertIn("TimeoutExpired", report["error"])
        self.refused(report, "autocrlf_fresh_clone")
        for command, row in (("init", "fixture"), ("merge", "adoption_merge")):
            with self.subTest(git=command):
                report, _ = self.main_report(git_failure=command)
                self.assertIn("error", report)
                self.refused(report, row)

    def test_missing_handoff_fields_and_empty_capabilities_refused(self):
        for snapshot in ({}, {"awf": {"project_state": {"value": "ACTIVE"}}, "repository": {}},
                         {"awf": {"project_state": {"value": "CONFIGURED"}}, "repository": {"head": {"value": "a" * 40}}}):
            with self.subTest(snapshot=snapshot):
                report, _ = self.main_report(snapshot=snapshot)
                self.refused(report, "handoff_snapshot")
        for matrix in (None, {}, [], "unparseable"):
            with self.subTest(matrix=matrix):
                report, _ = self.main_report(observed={"capabilities": matrix})
                self.refused(report, "capability_matrix")

    def test_g8_existing_owner_file_rewrite_outside_declared_inventory_must_be_refused(self):
        # A2-G8: existing bytes are lost, not merely a new file being added.
        report, _ = self.main_report(owner_rewrite=True)
        self.assertNotIn("error", report)
        self.assertEqual((b"KEEP\n", b"REWRITTEN\n"), self.owner_mutation)
        self.assertNotIn("owner.txt", report["rows"]["fixture"]["evidence"]["owner_files"])
        self.refused(report, "project_values_preserved")

    def ignore_producer(self):
        # Real installer producer; materialize() has no added_lines field.
        from agentic.installer import operating_ignore_plan
        before = b"owner/\n"
        required = (ROOT / ".agentic/templates/operating.gitignore").read_bytes()
        after, gitignore = operating_ignore_plan(before, required)
        self.assertEqual(before + required, after)
        self.assertEqual("MERGED", gitignore["status"])
        self.assertEqual(required.decode("utf-8").splitlines(), gitignore["added_lines"])
        self.assertTrue(gitignore["added_lines"])
        return dict(producer_evidence()["install"]["gitignore"], **gitignore)

    def test_g9_real_producer_added_lines_absent_must_be_refused(self):
        # A2-G9 / AWF-228: remove evidence from the real install report shape.
        gitignore = self.ignore_producer()
        gitignore.pop("added_lines")
        report, _ = self.main_report(install_result=dict(producer_evidence()["install"], gitignore=gitignore))
        self.assertNotIn("error", report)
        self.refused(report, "upgrade")

    def test_g9_real_producer_added_lines_empty_for_changed_file_must_be_refused(self):
        gitignore = self.ignore_producer()
        gitignore["added_lines"] = []
        report, _ = self.main_report(install_result=dict(producer_evidence()["install"], gitignore=gitignore))
        self.assertNotIn("error", report)
        self.refused(report, "upgrade")

    def test_g10_failed_install_result_must_be_refused(self):
        # A2-G10: in-process upgrade unconditionally records ok=True.
        report, _ = self.main_report(install_result={"status": "FAILED", "installed": False})
        self.refused(report, "upgrade")

    def test_g10_missing_install_result_must_be_refused(self):
        # A2-G10: absent status and installed fields are accepted too.
        report, _ = self.main_report(install_result={})
        self.refused(report, "upgrade")

    def test_g10_bootstrap_missing_success_evidence_must_be_refused(self):
        # A2-G10: the CLI path also accepts absent output on exit zero.
        report, _ = self.main_report(bootstrap=True, step_name="upgrade", output="")
        self.refused(report, "upgrade")

    def test_g11_verify_missing_output_must_be_refused(self):
        # A2-G11: exit zero alone proves no integrity result.
        report, _ = self.main_report(step_name="verify-installation", output="")
        self.refused(report, "verify_installation")

    def test_g11_verify_negative_output_must_be_refused(self):
        # A2-G11: contradictory structured output is ignored.
        report, _ = self.main_report(step_name="verify-installation", output='{"integrity_valid":false}')
        self.refused(report, "verify_installation")

    def test_g11_verify_unparseable_output_must_be_refused(self):
        # A2-G11: truncated and replacement-decoded evidence is unchecked.
        report, _ = self.main_report(step_name="verify-installation", output="{partial\ufffd")
        self.refused(report, "verify_installation")

    def test_g12_validate_unparseable_output_must_be_refused(self):
        # A2-G12: no accepted configuration evidence is parsed.
        report, _ = self.main_report(step_name="validate-config", output="{partial")
        self.refused(report, "validate_config")

    def test_g12_validate_negative_output_must_be_refused(self):
        # A2-G12: rejected validation output still produces PASS.
        report, _ = self.main_report(step_name="validate-config", output='{"status":"REJECTED"}')
        self.refused(report, "validate_config")

    def test_g12_validate_missing_output_must_be_refused(self):
        # A2-G12: no result bytes are required when the exit is zero.
        report, _ = self.main_report(step_name="validate-config", output="")
        self.refused(report, "validate_config")

    def slice4_skip_report(self, raw, *, only_skipped=False):
        entry = SelfTestProducerTests().entry()
        class Cases(unittest.TestCase):
            def test_pass(self):
                self.assertTrue(True)
            def test_subtests(self):
                for index in range(3):
                    with self.subTest(index=index):
                        self.skipTest("symlink privilege unavailable")
            @unittest.skip("method unavailable")
            def test_skipped(self):
                self.fail("must remain skipped")
        names = ("test_skipped",) if only_skipped else ("test_pass", "test_subtests")
        result, log = entry.execute_test_suite(unittest.TestSuite(Cases(name) for name in names),
                                               entry.SelfTestProgress(stream=io.StringIO()))
        skipped = [{"test": str(test), "reason": reason} for test, reason in result.skipped]
        method_skips = skipped if only_skipped else []
        subtest_skips = [] if only_skipped else [dict(row, method=result.started_tests[1]) for row in skipped]
        executed = [] if only_skipped else result.started_tests
        raw["tests"].update(run=result.testsRun, skipped=skipped, method_skips=method_skips,
                            subtest_skips=subtest_skips, executed=executed,
                            successful=result.wasSuccessful())
        raw["test_log"] = log
        self.assertEqual({key: raw["tests"][key] for key in ("method_skips", "subtest_skips", "executed")},
                         entry.ac42_execution_inventory(result))
        return entry, result

    def test_slice4_valid_two_methods_with_three_skipped_subtests_passes(self):
        def mutate(raw):
            self.slice4_skip_report(raw)
            self.assertEqual(2, raw["tests"]["run"])
            self.assertEqual(3, len(raw["tests"]["skipped"]))
            self.assertEqual(2, len(raw["tests"]["executed"]))
            self.assertTrue(raw["tests"]["successful"])
        report, _ = self.main_report(self_report_fault=mutate)
        self.assertNotIn("error", report)
        self.assertEqual("PASS", report["rows"]["self_test"]["result"])

    def test_slice4_only_skipped_method_still_refused(self):
        report, _ = self.main_report(self_report_fault=lambda raw: self.slice4_skip_report(raw, only_skipped=True))
        self.assertNotIn("error", report)
        self.refused(report, "self_test")

    def test_slice4_inconsistent_split_skip_inventories_refused(self):
        def mutate(raw, fault):
            self.slice4_skip_report(raw)
            tests = raw["tests"]
            if fault == "missing_method_skips":
                tests.pop("method_skips")
            elif fault == "missing_subtest_skips":
                tests.pop("subtest_skips")
            elif fault == "wrong_type":
                tests["method_skips"] = None
            elif fault == "lost_subtest":
                tests["subtest_skips"].pop()
            elif fault == "duplicate":
                tests["subtest_skips"].append(copy.deepcopy(tests["subtest_skips"][0]))
            elif fault == "reason":
                tests["subtest_skips"][0]["reason"] = "different reason"
            elif fault == "missing_parent":
                tests["subtest_skips"][0].pop("method")
            elif fault == "foreign_parent":
                tests["subtest_skips"][0]["method"] = "foreign method"
            elif fault == "method_count":
                row = tests["subtest_skips"].pop()
                row.pop("method")
                tests["method_skips"].append(row)
            elif fault == "overlap":
                tests["method_skips"].append({"test": tests["executed"][0], "reason": "unavailable"})
                tests["skipped"].append(copy.deepcopy(tests["method_skips"][0]))
                tests["run"] += 1
                raw["test_log"] = "Ran 3 tests\nOK (skipped=4)"
        for fault in ("missing_method_skips", "missing_subtest_skips", "wrong_type", "lost_subtest",
                      "duplicate", "reason", "missing_parent", "foreign_parent", "method_count", "overlap"):
            with self.subTest(fault=fault):
                report, _ = self.main_report(self_report_fault=lambda raw: mutate(raw, fault))
                self.assertNotIn("error", report)
                self.refused(report, "self_test")

    def test_slice3_report_identity_mismatch_refused(self):
        for key in ("run_id", "project_id", "project_sha256", "candidate_head", "candidate_tree"):
            with self.subTest(key=key):
                report, _ = self.main_report(self_report_fault=lambda raw: raw.update({key: "foreign"}))
                self.assertNotIn("error", report)
                self.refused(report, "self_test")

    def test_slice3_missing_report_identity_refused(self):
        for key in ("run_id", "project_id", "project_sha256", "candidate_head", "candidate_tree", "created_at"):
            with self.subTest(key=key):
                report, _ = self.main_report(self_report_fault=lambda raw: raw.pop(key))
                self.assertNotIn("error", report)
                self.refused(report, "self_test")

    def test_slice3_report_time_window_refused(self):
        for value in ("1999-01-01T00:00:00+00:00", "2999-01-01T00:00:00+00:00",
                      "not-a-date", "2026-12-05T00:00:00", None, 0):
            with self.subTest(created_at=value):
                report, _ = self.main_report(self_report_fault=lambda raw: raw.update(created_at=value))
                self.assertNotIn("error", report)
                self.refused(report, "self_test")

    def test_slice3_skipped_only_report_refused(self):
        def mutate(raw):
            raw["tests"].update(executed=[], skipped=[{"test": "fixture.skipped", "reason": "unavailable"}])
            raw["test_log"] = "Ran 1 test\nOK (skipped=1)"
        report, _ = self.main_report(self_report_fault=mutate)
        self.assertNotIn("error", report)
        self.refused(report, "self_test")

    def test_valid_execution_with_documented_skip_passes(self):
        def mutate(raw):
            raw["tests"].update(run=2, skipped=[{"test": "fixture.skipped", "reason": "unavailable"}])
            raw["tests"]["method_skips"] = copy.deepcopy(raw["tests"]["skipped"])
            raw["test_log"] = "Ran 2 tests\nOK (skipped=1)"
        report, _ = self.main_report(self_report_fault=mutate)
        self.assertNotIn("error", report)
        self.assertEqual("PASS", report["rows"]["self_test"]["result"])

    def test_slice3_skip_inventory_refused(self):
        for skipped in (None, 1, {}, [None], [{}], [{"test": "", "reason": "why"}],
                        [{"test": "fixture.skipped", "reason": ""}],
                        [{"test": "fixture.skipped", "reason": "why"}] * 2):
            with self.subTest(skipped=skipped):
                report, _ = self.main_report(self_report_fault=lambda raw: raw["tests"].update(skipped=skipped))
                self.assertNotIn("error", report)
                self.refused(report, "self_test")
        report, _ = self.main_report(self_report_fault=lambda raw: raw["tests"].pop("skipped"))
        self.assertNotIn("error", report)
        self.refused(report, "self_test")

    def test_slice3_execution_inventory_refused(self):
        for executed in (None, 1, {}, [], [None], [""], ["fixture.executed"] * 2):
            with self.subTest(executed=executed):
                report, _ = self.main_report(self_report_fault=lambda raw: raw["tests"].update(executed=executed))
                self.assertNotIn("error", report)
                self.refused(report, "self_test")
        report, _ = self.main_report(self_report_fault=lambda raw: raw["tests"].pop("executed"))
        self.assertNotIn("error", report)
        self.refused(report, "self_test")

    def test_slice3_skip_log_and_execution_overlap_refused(self):
        def mutate(raw, overlap=False):
            raw["tests"].update(run=2, skipped=[{"test": "fixture.executed" if overlap else "fixture.skipped",
                                               "reason": "unavailable"}])
            raw["test_log"] = "Ran 2 tests\nOK (skipped=1)" if overlap else "Ran 2 tests\nOK"
        for overlap in (False, True):
            with self.subTest(overlap=overlap):
                report, _ = self.main_report(self_report_fault=lambda raw: mutate(raw, overlap))
                self.assertNotIn("error", report)
                self.refused(report, "self_test")
        report, _ = self.main_report(self_report_fault=lambda raw: raw.update(test_log="Ran 1 test\nOK (skipped=1)"))
        self.assertNotIn("error", report)
        self.refused(report, "self_test")

    def test_g13_missing_self_test_report_must_be_refused(self):
        # A2-G13: the UNREADABLE summary does not affect row success.
        report, _ = self.main_report(self_report="missing")
        self.refused(report, "self_test")

    def test_g13_truncated_self_test_report_must_be_refused(self):
        # A2-G13: partial report with a zero exit is still PASS.
        report, _ = self.main_report(self_report=b'{"status":')
        self.refused(report, "self_test")

    def test_g13_non_utf8_self_test_report_must_be_refused(self):
        # A2-G13: UnicodeDecodeError is caught as ValueError, then ignored.
        report, _ = self.main_report(self_report=b"\xff")
        self.refused(report, "self_test")

    def test_g13_empty_self_test_report_must_be_refused(self):
        # A2-G13: empty report bytes become an ignored UNREADABLE summary.
        report, _ = self.main_report(self_report=b"")
        self.refused(report, "self_test")

    def test_g28_foreign_self_test_manifest_must_be_refused(self):
        # A2-G28: producer's source identity differs from this run's pin.
        foreign = {"status": "PASS", "template_version": self.h.VERSION,
                   "source_manifest_sha256": "0" * 64,
                   "tests": {"run": 1, "failures": 0, "errors": 0}, "test_log": "Ran 1 test\nOK"}
        report, _ = self.main_report(self_report=foreign)
        self.assertNotEqual(foreign["source_manifest_sha256"], report["source_manifest_sha256"])
        self.assertNotIn("error", report)
        self.refused(report, "self_test")

    def test_g28_stale_self_test_version_must_be_refused(self):
        # A2-G28: use real producer identity fields, not invented binding keys.
        stale = {"status": "PASS", "template_version": "1.9.1",
                 "source_manifest_sha256": self.h.digest((ROOT / "MANIFEST.json").read_bytes()),
                 "tests": {"run": 1, "failures": 0, "errors": 0}, "test_log": "Ran 1 test\nOK"}
        report, _ = self.main_report(self_report=stale)
        self.assertEqual(stale["source_manifest_sha256"], report["source_manifest_sha256"])
        self.assertNotEqual(stale["template_version"], report["awf_version"])
        self.assertNotIn("error", report)
        self.refused(report, "self_test")

    def test_g14_failed_self_test_summary_must_be_refused(self):
        # A2-G14: report status/failures/errors are diagnostic only.
        report, _ = self.main_report(self_report={"status": "FAILED", "tests": {"run": 1, "failures": 1, "errors": 1}})
        self.refused(report, "self_test")

    def test_g15_missing_self_test_counts_and_log_must_be_refused(self):
        # A2-G15: absent run/count/log fields do not prevent PASS.
        report, _ = self.main_report(self_report={"status": "PASS"})
        self.refused(report, "self_test")

    def test_g15_zero_self_test_count_and_failure_log_must_be_refused(self):
        # A2-G15: zero executed tests and a contradictory log still pass.
        report, _ = self.main_report(self_report={"status": "PASS", "tests": {"run": 0, "failures": 0, "errors": 0},
                                                  "test_log": "FAIL: retained failure"})
        self.refused(report, "self_test")

    def test_g16_missing_installed_interpreter_must_be_refused(self):
        # A2-G16: bootstrap must refuse absence of its promised installed runtime.
        report, calls = self.main_report(bootstrap=True)
        self.assertEqual("bootstrap_cli", report["mode"])
        installed_python = self.last_project / ".agentic/.venv" / (
            "Scripts/python.exe" if sys.platform == "win32" else "bin/python")
        self.assertFalse(installed_python.is_file())
        self.refused(report, "verify_installation")

    def test_in_process_smoke_retains_documented_interpreter_fallback(self):
        report, calls = self.main_report()
        self.assertEqual("in_process_installer", report["mode"])
        self.assertFalse(report["execution_gate_eligible"])
        self.assertTrue(any("verify-installation" in call and call[0] == sys.executable for call in calls))
        self.assertEqual("PASS", report["rows"]["verify_installation"]["result"])

    def test_g17_active_missing_line_and_checks_must_be_refused(self):
        # A2-G17: ACTIVE with no supporting checks or status line passes.
        report, _ = self.main_report(observed={"checks": [], "line": None}, requests=[])
        self.refused(report, "active_single_status_run")

    def test_g18_active_contradictory_blocker_must_be_refused(self):
        # A2-G18: blockers are collected but ignored by the row predicate.
        report, _ = self.main_report(observed={"checks": [{"name": "receipt", "state": "FAIL"}]})
        self.refused(report, "active_single_status_run")

    def test_g19_incomplete_capability_matrix_must_be_refused(self):
        # A2-G19: any nonempty dict, including a null row, is accepted.
        report, _ = self.main_report(observed={"capabilities": {"missing": None}})
        self.refused(report, "capability_matrix")

    def test_g20_clone_failure_with_partial_output_must_be_refused(self):
        # A2-G20: clone exit is discarded before the later verify result.
        report, _ = self.main_report(clone_code=2)
        self.refused(report, "autocrlf_fresh_clone")

    def test_g21_history_operational_error_naming_file_must_be_refused(self):
        # A2-G21: nonzero plus filename is not a scan finding.
        report, _ = self.main_report(step_name="publication-scan", code=2, output="cannot read notes-ac43.md")
        self.refused(report, "history_sensitive_value_blocked")

    def test_g23_gate_record_missing_evidence_must_be_refused(self):
        # A2-G23: a truthy ok can create PASS with absent evidence.
        gate = self.h.Gate()
        with redirect_stderr(io.StringIO()):
            gate.record("fixture", True, None)
        self.assertNotEqual("PASS", gate.rows["fixture"]["result"])

    def test_g23_truthy_nonboolean_ok_must_be_refused(self):
        # A2-G23: a string meaning false is treated as successful evidence.
        gate = self.h.Gate()
        with redirect_stderr(io.StringIO()):
            gate.record("fixture", "false", {"observed": False})
        self.assertNotEqual("PASS", gate.rows["fixture"]["result"])

    def test_g24_duplicate_row_must_not_erase_failure(self):
        # A2-G24: second record silently overwrites an earlier refusal.
        gate = self.h.Gate()
        with redirect_stderr(io.StringIO()):
            gate.record("fixture", False, {"error": "missing"})
            gate.record("fixture", True, {"observed": True})
        self.assertNotEqual("PASS", gate.rows["fixture"]["result"])

    def test_g25_empty_external_inventory_must_be_refused(self):
        # A2-G25: equality of empty inventories proves no file was checked.
        report, _ = self.main_report(external_missing=True)
        self.refused(report, "external_data_unchanged")

    def test_g26_oracle_must_report_own_coverage(self):
        # A2-G26: rows exist, but no explicit coverage inventory is emitted.
        report, _ = self.main_report()
        self.assertIn("oracle_coverage", report)
        self.assertEqual(set(self.h.REQUIRED), set(report["oracle_coverage"]))

    def test_nonmapping_self_test_report_refused(self):
        report, _ = self.main_report(self_report=b"[]")
        self.assertIn("error", report)
        self.refused(report, "self_test")

    def test_self_test_and_status_capture_refuse_foreign_run_project_and_candidate(self):
        for key in ("run_id", "project_id", "project_sha256", "candidate", "source_manifest_sha256"):
            with self.subTest(kind="self_test", key=key):
                report, _ = self.main_report(self_binding_fault=key)
                self.refused(report, "self_test")
            with self.subTest(kind="status", key=key):
                report, _ = self.main_report(status_binding_fault=key)
                self.refused(report, "active_single_status_run")

    def test_status_refuses_each_missing_check_or_foreign_candidate(self):
        for code in ("INSTALLATION_INTEGRITY", "PROJECT_CONFIGURATION", "OPERATING_SNAPSHOT", "HOST_PREFLIGHT",
                     "RELEASE_TRUST", "ADOPTION_MERGE", "ACCEPTED_CHECKOUT"):
            baseline, _ = self.main_report()
            checks = baseline["rows"]["active_single_status_run"]["evidence"]["checks"]
            with self.subTest(code=code):
                report, _ = self.main_report(observed={"checks": [row for row in checks if row["code"] != code]})
                self.refused(report, "active_single_status_run")
        report, _ = self.main_report(observed={"accepted_head_sha": "b" * 40})
        self.refused(report, "active_single_status_run")
        report, _ = self.main_report(observed={"release_trust": {"manifest_sha256": "0" * 64}})
        self.refused(report, "active_single_status_run")

    def test_coverage_rejects_removed_rows_probes_logs_and_foreign_identities(self):
        baseline, _ = self.main_report()
        self.assertTrue(self.h.validate_oracle_coverage(baseline["oracle_coverage"], baseline))
        for kind in ("row", "coverage", "probe", "requests", "source", "scenario", "binding"):
            report = copy.deepcopy(baseline)
            coverage = report["oracle_coverage"]
            name = "active_single_status_run"
            if kind == "row":
                report["rows"].pop(name)
            elif kind == "coverage":
                coverage.pop(name)
            elif kind == "probe":
                coverage[name]["executed_probes"].clear()
            elif kind == "requests":
                report["rows"][name]["evidence"]["provider_requests"].pop()
            elif kind == "source":
                coverage[name]["source_sha256"] = "0" * 64
            elif kind == "scenario":
                coverage[name]["scenario_version"] = "0" * 64
            else:
                coverage[name]["executed_probes"][0]["binding"]["candidate"] = "foreign"
            report["oracle_coverage_sha256"] = self.h.object_digest(coverage)
            with self.subTest(kind=kind):
                self.assertFalse(self.h.validate_oracle_coverage(coverage, report))

    def test_untracked_owner_bytes_preserved_and_rewrite_refused(self):
        report, _ = self.main_report(untracked_owner=True)
        self.assertNotIn("error", report)
        self.assertEqual("PASS", report["rows"]["project_values_preserved"]["result"])
        report, _ = self.main_report(untracked_owner=True, owner_rewrite=True)
        self.assertNotIn("error", report)
        self.refused(report, "project_values_preserved")

    def test_structured_cli_outputs_refuse_duplicate_keys_and_wrong_types(self):
        for command, row in (("verify-installation", "verify_installation"), ("validate-config", "validate_config")):
            valid = producer_evidence()["outputs"][command]
            report, _ = self.main_report(step_name=command, output=valid)
            self.assertEqual("PASS", report["rows"][row]["result"])
            key = '"integrity_valid": true' if command == "verify-installation" else '"status": "ACCEPTED"'
            duplicate = valid.replace(key, key + ", " + key, 1)
            for raw in (duplicate, "{}", "[]", "null", "false", '"string"', "0", "{partial\ufffd"):
                with self.subTest(command=command, raw=raw):
                    report, _ = self.main_report(step_name=command, output=raw)
                    self.refused(report, row)


class StrictEvidenceTests(unittest.TestCase):
    def test_ledger_migration_refuses_rowid_rewrites_and_unapproved_current_schema_rewrites(self):
        h = harness()
        evidence = producer_evidence()
        name = ".agentic-state/routing/ledger.sqlite"
        before, after = evidence["ledger_before"], evidence["ledger_after"]
        connection = sqlite3.connect(":memory:")
        try:
            connection.deserialize(after)
            self.assertGreater(connection.execute("SELECT COUNT(*) FROM model_runs").fetchone()[0], 0)
            connection.execute("UPDATE model_runs SET rowid=rowid+1000")
            connection.commit()
            rewritten = connection.serialize()
            self.assertFalse(h.routing_data_preserved(name, before, rewritten))
            self.assertFalse(h.routing_data_preserved(name, after, rewritten))
        finally:
            connection.close()

    def test_additive_ledger_migration_retains_every_prior_row_and_refuses_data_loss(self):
        h = harness()
        evidence = producer_evidence()
        name = ".agentic-state/routing/ledger.sqlite"
        before, after = evidence["ledger_before"], evidence["ledger_after"]
        self.assertNotEqual(before, after)
        self.assertTrue(h.routing_data_preserved(name, before, after))
        connection = sqlite3.connect(":memory:")
        try:
            connection.deserialize(after)
            self.assertGreater(connection.execute("SELECT COUNT(*) FROM model_runs").fetchone()[0], 0)
            connection.execute("DELETE FROM model_runs")
            connection.commit()
            self.assertFalse(h.routing_data_preserved(name, before, connection.serialize()))
        finally:
            connection.close()
        for raw in (None, b"", b"partial", b"\xff"):
            with self.subTest(raw=raw):
                self.assertFalse(h.routing_data_preserved(name, before, raw))
    def test_owner_inventory_includes_unreceipted_files_inside_agentic(self):
        h = harness()
        root = Path(tempfile.gettempdir()) / ("ac42-owner-inventory-" + uuid.uuid4().hex)
        (root / ".agentic").mkdir(parents=True)
        (root / INSTALLED).write_text(json.dumps({"immutable_files": {".agentic/managed.py": "a" * 64}}), encoding="utf-8")
        (root / ".agentic/managed.py").write_bytes(b"managed")
        (root / ".agentic/owner.txt").write_bytes(b"KEEP")
        inventory = h.owner_inventory(root)
        self.assertEqual(b"KEEP", inventory[".agentic/owner.txt"])
        self.assertNotIn(".agentic/managed.py", inventory)
    def test_slice3_json_numeric_overflow_refused(self):
        h = harness()
        for number in ("1e999", "-1e999", "1.0e+9999", "-9.99E9999", "NaN", "Infinity", "-Infinity"):
            with self.subTest(number=number), self.assertRaises(ValueError):
                h.strict_json('{"nested":[' + number + ']}')

    def test_json_rejects_empty_truncated_non_utf8_duplicate_nonfinite_and_wrong_type(self):
        h = harness()
        for raw in (None, "", "{", b"\xff", '{"nested":{"key":1,"key":2}}', '{"key":NaN}', "{partial\ufffd"):
            with self.subTest(raw=raw), self.assertRaises((TypeError, ValueError)):
                h.strict_json(raw)
        for raw in ("[]", "null", "false", '"string"', "0", "{}"):
            with self.subTest(raw=raw):
                self.assertIsNone(h.step_object({"stdout": raw}))

    def test_gitignore_unchanged_empty_delta_is_valid_but_changed_empty_delta_refuses(self):
        h = harness()
        from agentic.installer import operating_ignore_plan
        required = (ROOT / ".agentic/templates/operating.gitignore").read_bytes()
        for before in (None, b"owner/\n", required, b"owner/\n" + required):
            _, report = operating_ignore_plan(before, required)
            report.update(path=".gitignore", project_owned=True)
            with self.subTest(before=before):
                self.assertTrue(h.gitignore_evidence({"gitignore": report}, before))
                if before != h.expected_gitignore(before):
                    report["added_lines"] = []
                    self.assertFalse(h.gitignore_evidence({"gitignore": report}, before))


class SelfTestProducerTests(unittest.TestCase):
    def entry(self):
        spec = importlib.util.spec_from_file_location("ac42_self_test_producer", ROOT / ".agentic/scripts/self_test.py")
        entry = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(entry)
        return entry

    def test_report_identity_observes_project_head_and_tree_instead_of_environment_claims(self):
        entry = self.entry()
        project = Path(tempfile.gettempdir()) / ("ac42-identity-" + uuid.uuid4().hex)
        (project / ".agentic").mkdir(parents=True)
        config = b'project: {id: observed-project}\n'
        (project / CONFIG).write_bytes(config)
        replies = [subprocess.CompletedProcess([], 0, stdout=value, stderr="") for value in ("a" * 40, "b" * 40)]
        with mock.patch.object(entry.subprocess, "run", side_effect=replies) as run:
            identity = entry.ac42_report_identity(project, "this-run")
        self.assertEqual({"run_id": "this-run", "project_id": "observed-project",
                          "project_sha256": harness().digest(config), "candidate_head": "a" * 40,
                          "candidate_tree": "b" * 40}, identity)
        self.assertEqual(["HEAD", "HEAD^{tree}"], [call.args[0][-1] for call in run.call_args_list])
        for reply in (subprocess.CompletedProcess([], 0, stdout="foreign", stderr=""),):
            with mock.patch.object(entry.subprocess, "run", return_value=reply), self.assertRaises(ValueError):
                entry.ac42_report_identity(project, "this-run")

    def test_producer_execution_inventory_distinguishes_executed_and_skipped_tests(self):
        entry = self.entry()
        class Cases(unittest.TestCase):
            def test_executed(self):
                self.assertTrue(True)
            @unittest.skip("declared restriction")
            def test_skipped(self):
                self.fail("must remain skipped")
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(Cases)
        result, log = entry.execute_test_suite(suite, entry.SelfTestProgress(stream=io.StringIO()))
        skipped = {str(test) for test, _reason in result.skipped}
        executed = [test for test in result.started_tests if test not in skipped]
        self.assertEqual(2, result.testsRun)
        self.assertEqual(1, len(executed))
        self.assertEqual(1, len(skipped))
        self.assertTrue(set(executed).isdisjoint(skipped))
        self.assertIn("OK (skipped=1)", log)


class SetupSkipInventoryTests(unittest.TestCase):
    """Slice 5: real unittest fixture holders must never become subtests."""
    def replay(self, fixture="setUpClass", exception=unittest.SkipTest, *, passing=True,
               host_setup=False):
        from types import ModuleType
        entry = SelfTestProducerTests().entry()
        skipped_module = ModuleType("ac42_setup_fixture")
        passing_module = ModuleType("ac42_passing_fixture")
        reason = "fixture unavailable"

        def outcome(*args):
            raise exception(reason)

        def test_method(case):
            case.assertTrue(True)

        attrs = {"__module__": skipped_module.__name__, "test_one": test_method,
                 "test_two": test_method}
        if fixture == "class_cleanup":
            attrs["setUpClass"] = classmethod(lambda cls: cls.addClassCleanup(outcome))
        elif fixture == "module_cleanup":
            skipped_module.setUpModule = lambda: unittest.addModuleCleanup(outcome)
        elif fixture.endswith("Class"):
            attrs[fixture] = classmethod(outcome)
        else:
            setattr(skipped_module, fixture, outcome)
        if host_setup:
            import test_host_process as host
            reason = "Native synthetic process fixtures need the Windows .NET C# compiler"
            def setup(cls):
                missing = mock.MagicMock()
                missing.__truediv__.return_value = missing
                missing.is_file.return_value = False
                shared = mock.Mock(name="fixture directory")
                with mock.patch.object(host.os, "name", "nt"), \
                        mock.patch.object(host, "Path", return_value=missing), \
                        mock.patch.object(host.tempfile, "TemporaryDirectory", return_value=shared):
                    host.HostProcessTests.setUpClass.__func__(cls)
            attrs["setUpClass"] = classmethod(setup)
        skipped_class = type("FixtureCases", (unittest.TestCase,), attrs)
        passing_class = type("PassingCases", (unittest.TestCase,), {
            "__module__": passing_module.__name__, "test_pass": test_method})
        cases = [skipped_class("test_one"), skipped_class("test_two")]
        if passing:
            cases.append(passing_class("test_pass"))
        inventory = [{"test": str(case), "class": case.__class__.__module__ + "." + case.__class__.__qualname__,
                      "module": case.__class__.__module__} for case in cases]
        with mock.patch.dict(sys.modules, {skipped_module.__name__: skipped_module,
                                          passing_module.__name__: passing_module}):
            result, log = entry.execute_test_suite(unittest.TestSuite(cases),
                                                  entry.SelfTestProgress(stream=io.StringIO()))
        tests = {"run": result.testsRun, "failures": len(result.failures), "errors": len(result.errors),
                 "successful": result.wasSuccessful(),
                 "skipped": [{"test": str(test), "reason": why} for test, why in result.skipped]}
        tests.update(entry.ac42_execution_inventory(result))
        binding = {"run_id": "this-run", "project_id": "this-project", "project_sha256": "a" * 64,
                   "candidate": "b" * 40, "candidate_tree": "c" * 40}
        created = datetime.now(timezone.utc)
        raw = {"status": "PASS" if result.wasSuccessful() else "FAILED", "template_version": harness().VERSION,
               "source_manifest_sha256": "d" * 64, "tests": tests, "test_log": log,
               "run_id": binding["run_id"], "project_id": binding["project_id"],
               "project_sha256": binding["project_sha256"], "candidate_head": binding["candidate"],
               "candidate_tree": binding["candidate_tree"], "created_at": created.isoformat()}
        return raw, binding, created.timestamp(), inventory, reason

    def accepted(self, raw, binding, created):
        return harness().self_test_ok(raw, "d" * 64, binding=binding,
                                     started=created - 1, finished=created + 1)

    def corrected_setup(self, fixture="setUpClass"):
        raw, binding, created, inventory, reason = self.replay(fixture)
        scope = "class" if fixture.endswith("Class") else "module"
        identity = inventory[0][scope]
        raw["tests"].update(subtest_skips=[], method_inventory=inventory, setup_skips=[{
            "test": fixture + " (" + identity + ")", "reason": reason, "scope": scope,
            "identity": identity, "method_count": 2,
            "methods": [row["test"] for row in inventory[:2]]}])
        self.assertTrue(self.accepted(raw, binding, created))
        return raw, binding, created

    def test_slice5_actual_host_class_setup_skip_and_pass_is_accepted(self):
        raw, binding, created, inventory, reason = self.replay(host_setup=True)
        self.assertEqual(1, raw["tests"]["run"])
        self.assertTrue(raw["tests"]["successful"])
        self.assertEqual(1, len(raw["tests"]["skipped"]))
        self.assertEqual(1, len(raw["tests"]["executed"]))
        self.assertTrue(self.accepted(raw, binding, created))
        self.assertEqual([], raw["tests"]["subtest_skips"])
        self.assertEqual(inventory, raw["tests"]["method_inventory"])
        row = raw["tests"]["setup_skips"][0]
        self.assertEqual(("class", inventory[0]["class"], reason, 2),
                         (row["scope"], row["identity"], row["reason"], row["method_count"]))

    def test_slice5_module_setup_skip_and_pass_is_accepted(self):
        raw, binding, created, inventory, reason = self.replay("setUpModule")
        self.assertEqual(1, raw["tests"]["run"])
        self.assertTrue(self.accepted(raw, binding, created))
        self.assertEqual([], raw["tests"]["subtest_skips"])
        row = raw["tests"]["setup_skips"][0]
        self.assertEqual(("module", inventory[0]["module"], reason, 2),
                         (row["scope"], row["identity"], row["reason"], row["method_count"]))

    def test_slice5_setup_skip_integrates_with_main_row(self):
        for fixture in ("setUpClass", "setUpModule"):
            with self.subTest(fixture=fixture):
                raw, _binding, _created, _inventory, _reason = self.replay(fixture)
                rows = RowRefusalTests()
                rows.setUp()
                report, _ = rows.main_report(self_report_fault=lambda report: report.update(
                    tests=raw["tests"], test_log=raw["test_log"]))
                self.assertNotIn("error", report)
                self.assertEqual("PASS", report["rows"]["self_test"]["result"])

    def test_slice5_skipped_only_and_zero_execution_still_refused(self):
        for fixture in ("setUpClass", "setUpModule"):
            with self.subTest(fixture=fixture):
                raw, binding, created, _inventory, _reason = self.replay(fixture, passing=False)
                self.assertEqual(0, raw["tests"]["run"])
                self.assertFalse(self.accepted(raw, binding, created))

    def test_slice5_inconsistent_setup_inventory_is_refused(self):
        for fixture in ("setUpClass", "setUpModule"):
            for fault in ("missing_category", "missing_inventory", "lost", "duplicate", "reason", "scope",
                          "identity", "holder", "count", "unknown_count", "method", "overlap", "extra",
                          "missing_discovered", "duplicate_discovered", "foreign_class", "foreign_module"):
                with self.subTest(fixture=fixture, fault=fault):
                    raw, binding, created = self.corrected_setup(fixture)
                    tests = raw["tests"]
                    row = tests["setup_skips"][0]
                    if fault == "missing_category": tests.pop("setup_skips")
                    elif fault == "missing_inventory": tests.pop("method_inventory")
                    elif fault == "lost": tests["setup_skips"] = []
                    elif fault == "duplicate": tests["setup_skips"].append(copy.deepcopy(row))
                    elif fault == "reason": row["reason"] = "different"
                    elif fault == "scope": row["scope"] = "teardown"
                    elif fault == "identity": row["identity"] = "foreign"
                    elif fault == "holder": row["test"] = "tearDownClass (foreign)"
                    elif fault == "count": row["method_count"] = 1
                    elif fault == "unknown_count": row["method_count"] = None
                    elif fault == "method": row["methods"][0] = "foreign"
                    elif fault == "overlap": row["methods"][0] = tests["executed"][0]
                    elif fault == "extra": tests["executed"].append("foreign")
                    elif fault == "missing_discovered": tests["method_inventory"].pop()
                    elif fault == "duplicate_discovered": tests["method_inventory"].append(
                        copy.deepcopy(tests["method_inventory"][0]))
                    elif fault == "foreign_class": tests["method_inventory"][0]["class"] = "foreign"
                    elif fault == "foreign_module": tests["method_inventory"][0]["module"] = "foreign"
                    self.assertFalse(self.accepted(raw, binding, created))

    def test_slice5_foreign_and_stale_report_identity_is_refused(self):
        for field in ("run_id", "project_id", "project_sha256", "candidate_head", "candidate_tree", "created_at"):
            with self.subTest(field=field):
                raw, binding, created = self.corrected_setup()
                raw[field] = "2000-01-01T00:00:00+00:00" if field == "created_at" else "foreign"
                self.assertFalse(self.accepted(raw, binding, created))

    def test_slice5_setup_errors_and_teardown_skips_or_errors_explicitly_refused(self):
        for fixture in ("setUpClass", "setUpModule", "tearDownClass", "tearDownModule",
                        "class_cleanup", "module_cleanup"):
            for exception in (unittest.SkipTest, RuntimeError):
                if fixture.startswith("setUp") and exception is unittest.SkipTest:
                    continue
                with self.subTest(fixture=fixture, exception=exception):
                    raw, binding, created, _inventory, _reason = self.replay(fixture, exception)
                    self.assertFalse(self.accepted(raw, binding, created))
                    self.assertEqual([], raw["tests"]["subtest_skips"])
                    self.assertEqual(1, len(raw["tests"].get("unsupported_results", [])))

    def test_slice5_unknown_skip_holder_explicitly_refused(self):
        entry = SelfTestProducerTests().entry()
        result = entry.ProgressTestResult(unittest.runner._WritelnDecorator(io.StringIO()), False, 0,
                                          entry.SelfTestProgress(stream=io.StringIO()))
        result.addSkip(unittest.suite._ErrorHolder("unknown fixture (foreign)"), "unavailable")
        inventory = entry.ac42_execution_inventory(result)
        self.assertEqual([], inventory["subtest_skips"])
        self.assertEqual(1, len(inventory.get("unsupported_results", [])))


class InstalledStatusRefusalTests(unittest.TestCase):
    def setUp(self):
        self.h = harness()

    def fixture(self):
        return {"api": {"fixture": {}}, "graphql": {}, "_ac42_binding": {
            "run_id": "fixture-run", "project_id": "fixture-project", "candidate": "a" * 40,
            "source_manifest_sha256": "a" * 64}}

    def complete_log(self):
        binding = self.fixture()["_ac42_binding"]
        rows = [{"endpoint": endpoint, "binding": binding, "sequence": index}
                for index, endpoint in enumerate(("fixture", "graphql"))]
        trailer = {"complete": True, "binding": binding, "count": len(rows),
                   "sha256": self.h.object_digest(rows)}
        return rows, trailer

    def invoke(self, code=0, stdout='{"project_state":"ACTIVE"}', timeout=False, request_log=None):
        work = Path(tempfile.gettempdir()) / ("ac42-status-" + uuid.uuid4().hex)
        work.mkdir()
        step = {"exit_code": code, "stdout": stdout, "stderr": "partial", "stderr_tail": "partial"}

        def run(*args, **kwargs):
            if timeout:
                raise subprocess.TimeoutExpired("fixture", 1800, output=b"partial")
            if request_log is not None:
                path = Path(kwargs["extra"]["AWF_AC42_PROVIDER_REQUEST_LOG"])
                if isinstance(request_log, bytes):
                    path.write_bytes(request_log)
                else:
                    path.write_text(request_log, encoding="utf-8", newline="\n")
            return step

        with mock.patch.object(self.h, "run", side_effect=run):
            return self.h.installed_active_status(Path(sys.executable), Path("workflow.py"),
                                                  work, work, "a" * 64, self.fixture(), work)

    def test_complete_request_log_control_and_removed_foreign_malformed_entries(self):
        rows, trailer = self.complete_log()
        encode = lambda entries: "".join(json.dumps(entry) + "\n" for entry in entries)
        observed, step, requests = self.invoke(request_log=encode(rows + [trailer]))
        self.assertEqual("ACTIVE", observed["project_state"])
        self.assertEqual(rows, requests)
        self.assertEqual(self.fixture()["_ac42_binding"], step["capture"]["binding"])
        foreign = copy.deepcopy(rows)
        foreign[0]["binding"]["run_id"] = "foreign"
        for raw in (b"\xff", "", "\n", "{", encode(rows), encode(rows[1:] + [trailer]),
                    encode(rows + [trailer, trailer]), encode(foreign + [trailer]),
                    encode([None] + rows[1:] + [trailer]), encode([{}] + rows[1:] + [trailer])):
            with self.subTest(raw=raw), self.assertRaises(RuntimeError):
                self.invoke(request_log=raw)
        with self.assertRaises(RuntimeError):
            self.invoke(stdout='{"project_state":"FAILED","project_state":"ACTIVE"}',
                        request_log=encode(rows + [trailer]))

    def test_failed_timed_out_empty_truncated_non_utf8_status_refused(self):
        for kwargs, error in (({"code": 2}, RuntimeError), ({"timeout": True}, subprocess.TimeoutExpired),
                              ({"stdout": ""}, RuntimeError), ({"stdout": "{"}, RuntimeError),
                              ({"stdout": b"\xff"}, RuntimeError)):
            with self.subTest(kwargs=kwargs), self.assertRaises(error):
                self.invoke(**kwargs)

    def test_g27_missing_provider_request_log_must_be_refused(self):
        # A2-G27: a missing requests.jsonl is silently replaced with [].
        with self.assertRaises(RuntimeError):
            self.invoke()

    def test_g27_null_provider_request_must_be_refused(self):
        # Real log reader accepts null as a request without a provider identity.
        with self.assertRaises(RuntimeError):
            self.invoke(request_log="null\n")

    def test_g27_empty_object_provider_request_must_be_refused(self):
        with self.assertRaises(RuntimeError):
            self.invoke(request_log="{}\n")


class OwnerBlobRefusalTests(unittest.TestCase):
    def test_missing_unreadable_truncated_and_invalid_metadata_blobs_refused(self):
        h = harness()
        def result(raw=b"", code=0):
            return subprocess.CompletedProcess([], code, stdout=raw, stderr=b"partial")
        listing = b"100644 blob " + b"a" * 40 + b"\towner.txt\0"
        with mock.patch.object(h.subprocess, "run", return_value=result()):
            self.assertIsNone(h.owner_blob(ROOT, "fixture", "owner.txt"))
        cases = (([result(code=2)], RuntimeError),
                 ([result(listing), result(b"4"), result(b"KE")], RuntimeError),
                 ([result(listing), result(code=2)], RuntimeError),
                 ([result(listing), result(b"4"), result(code=2)], RuntimeError),
                 ([result(b"malformed\0")], ValueError),
                 ([result(listing), result(b"999999999")], RuntimeError))
        for replies, error in cases:
            with self.subTest(replies=replies), mock.patch.object(h.subprocess, "run", side_effect=replies), self.assertRaises(error):
                h.owner_blob(ROOT, "fixture", "owner.txt")
        with mock.patch.object(h.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 60, output=b"partial")), self.assertRaises(subprocess.TimeoutExpired):
            h.owner_blob(ROOT, "fixture", "owner.txt")

    def test_empty_and_non_utf8_blobs_are_bytes_not_config_acceptance(self):
        h = harness()
        listing = b"100644 blob " + b"a" * 40 + b"\towner.txt\0"
        for raw in (b"", b"\xff"):
            replies = [subprocess.CompletedProcess([], 0, stdout=value, stderr=b"")
                       for value in (listing, str(len(raw)).encode(), raw)]
            with self.subTest(raw=raw), mock.patch.object(h.subprocess, "run", side_effect=replies):
                self.assertEqual(raw, h.owner_blob(ROOT, "fixture", "owner.txt"))
                self.assertIsNone(h.expected_project_config(raw))


if __name__ == "__main__":
    unittest.main()
