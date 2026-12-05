#!/usr/bin/env python3
"""AC42 end-to-end upgrade gate harness (AWF-11).

Upgrades a recorded historical installation fixture (default 1.9.1, as AC42
specifies) to this 1.9.6 source in a fresh Git repository, then records one
PASS / FAIL / NOT_COVERED row per AC42 clause in an evidence JSON file.

The adoption-PR merge and the GitHub observations are a recorded synthetic
fixture built from the local Git objects; nothing contacts a provider, writes
outside --work, or uses credentials. Exit 0 only when every required row
passes. The real gate run is on Windows via tools/windows/Invoke-AC42.ps1;
on other hosts the same harness is a smoke test.

On Windows and POSIX, the synthetic project stores ``core.autocrlf=true`` only
in that throwaway repository.  The fresh-clone regression applies the setting
with ``git -c`` to the clone command, so neither a caller repository nor global
Git configuration is changed.
"""
from __future__ import annotations
import argparse
import ast
import base64
from collections import Counter
import copy
import difflib
from datetime import datetime
import hashlib
import inspect
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".agentic/lib"))
sys.path.insert(0, str(ROOT / ".agentic/tests"))

from agentic import VERSION  # noqa: E402
from agentic.child_process import child_env, isolated_git_env  # noqa: E402

REQUIRED = ("fixture", "upgrade", "verify_installation", "validate_config", "self_test",
            "adoption_merge", "active_single_status_run", "handoff_snapshot",
            "project_values_preserved", "external_data_unchanged", "autocrlf_fresh_clone",
            "history_sensitive_value_blocked", "capability_matrix",
            "read_only_external_resource_admission")
SENSITIVE_PLACEHOLDER = "<external-estate>/positions.csv"


STATUS_FIXTURE_SITE = r'''"""AC42-only provider fixture for the installed status subprocess."""
import atexit
import copy
import hashlib
import json
import os
from pathlib import Path
import sys

from agentic.providers import github_status as status

fixture = json.loads(Path(os.environ["AWF_AC42_PROVIDER_FIXTURE"]).read_text(encoding="utf-8"))
request_log = Path(os.environ["AWF_AC42_PROVIDER_REQUEST_LOG"])
original_host_executable = status.host_executable
recorded = []


def record(value):
    row = {"endpoint": value, "binding": fixture["_ac42_binding"], "sequence": len(recorded)}
    recorded.append(row)
    with request_log.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(row, ensure_ascii=True) + "\n")


def complete():
    raw = json.dumps(recorded, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    with request_log.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps({"complete": True, "binding": fixture["_ac42_binding"],
                                "count": len(recorded), "sha256": hashlib.sha256(raw).hexdigest()}) + "\n")


atexit.register(complete)


def count(value):
    return len(json.dumps(value, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=True).encode("utf-8"))


def host_executable(name, root):
    if name == "ac42-recorded-provider":
        return sys.executable
    return original_host_executable(name, root)


def read(endpoint, deadline, gh, pr_file_metadata=False):
    record(endpoint)
    if endpoint not in fixture["api"]:
        raise KeyError("unrecorded provider endpoint: " + endpoint)
    value = copy.deepcopy(fixture["api"][endpoint])
    return value, count(value)


def read_graphql(query, variables, deadline, gh):
    record("graphql")
    value = copy.deepcopy(fixture["graphql"])
    return value, count(value)


status.host_executable = host_executable
status._gh_get = read
status._gh_get_pr_files = read
status._gh_graphql = read_graphql
'''


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def strict_json(raw):
    """Parse complete UTF-8 JSON without duplicate keys or nonfinite numbers."""
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key: " + key)
            result[key] = value
        return result
    def constant(value):
        raise ValueError("nonfinite JSON number: " + value)
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "strict")
    if not isinstance(raw, str) or not raw.strip() or "\ufffd" in raw:
        raise ValueError("missing or lossy JSON evidence")
    def finite_float(value):
        parsed = float(value)
        if not math.isfinite(parsed):
            constant(value)
        return parsed
    return json.loads(raw, object_pairs_hook=pairs, parse_constant=constant, parse_float=finite_float)


def step_object(step):
    try:
        value = strict_json(step.get("stdout", step.get("stdout_tail")))
    except (TypeError, ValueError, UnicodeError):
        return None
    return value if isinstance(value, dict) and value else None


def successful_step(step):
    return type(step.get("exit_code")) is int and step["exit_code"] == 0


def object_digest(value):
    return digest(json.dumps(value, sort_keys=True, ensure_ascii=True,
                             separators=(",", ":"), allow_nan=False).encode("utf-8"))


def owner_inventory(project):
    """Inventory every pre-upgrade file independently of fixture declarations.

    Release-managed immutable bytes have a separate integrity oracle. Everything
    else, including operating history and undeclared owner files, is retained.
    Refuse links rather than following data outside the disposable fixture.
    """
    from agentic.installer import CONFIG, INSTALLED, PROVENANCE, CODEOWNERS
    try:
        receipt = strict_json((project / INSTALLED).read_bytes())
        immutable = receipt["immutable_files"]
        if (not isinstance(immutable, dict) or not immutable
                or any(not isinstance(name, str) or not name or not isinstance(sha, str)
                       or re.fullmatch("[0-9a-f]{64}", sha) is None for name, sha in immutable.items())):
            raise ValueError("invalid immutable inventory")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("owner inventory requires a readable installation receipt") from exc
    mutable = {CONFIG, INSTALLED, PROVENANCE, CODEOWNERS, ".agentic/routing.yaml", "OPERATING_CONFIG.yaml"}
    owners = {}
    for path in sorted(project.rglob("*")):
        name = path.relative_to(project).as_posix()
        if name == ".git" or name.startswith(".git/"):
            continue
        if path.is_symlink():
            raise RuntimeError("linked owner path: " + name)
        if path.is_file() and (name not in immutable or name in mutable):
            owners[name] = path.read_bytes()
    if not owners:
        raise RuntimeError("empty owner inventory")
    return owners


def gitignore_evidence(result, before):
    """Check AWF-228's real added_lines field independently of its producer."""
    expected = expected_gitignore(before)
    report = result.get("gitignore")
    if expected is None or not isinstance(report, dict):
        return False
    # The producer reports the full template for changed files, in order.
    required = (ROOT / ".agentic/templates/operating.gitignore").read_bytes().decode("utf-8").splitlines()
    added = required if expected != before else []
    return (report.get("path") == ".gitignore" and report.get("project_owned") is True
            and report.get("status") == ("SEEDED" if before is None else "UNCHANGED" if expected == before else "MERGED")
            and report.get("previous_sha256") == (digest(before) if before is not None else None)
            and report.get("proposed_sha256") == digest(expected)
            and type(report.get("added_lines")) is list and report["added_lines"] == added)


def verification_ok(step, pin):
    value = step_object(step)
    return (successful_step(step) and value is not None and value.get("integrity_valid") is True
            and value.get("source_manifest_sha256") == pin)


def configuration_ok(step, project):
    value = step_object(step)
    from agentic.policy import policy_hash
    config = _compose_mapping((project / ".agentic/PROJECT_CONFIG.yaml").read_bytes().decode("utf-8"))
    workflow = _compose_mapping((project / ".agentic/workflow.yaml").read_bytes().decode("utf-8"))
    return (successful_step(step) and value is not None and value.get("status") == "ACCEPTED"
            and config is not None and workflow is not None and value.get("unresolved") == []
            and value.get("policy_sha256") == value.get("policy_hash") == policy_hash(config[3], workflow[3]))


def self_test_identity_ok(value, binding, started, finished):
    """Authenticate report fields against this invocation, not copied capture metadata."""
    fields = {"run_id": "run_id", "project_id": "project_id", "project_sha256": "project_sha256",
              "candidate_head": "candidate", "candidate_tree": "candidate_tree"}
    if (not isinstance(value, dict) or not isinstance(binding, dict)
            or any(not isinstance(binding.get(expected), str) or not binding[expected]
                   or value.get(field) != binding[expected] for field, expected in fields.items())
            or not isinstance(value.get("created_at"), str)):
        return False
    try:
        created = datetime.fromisoformat(value["created_at"])
        return (created.utcoffset() is not None and math.isfinite(started) and math.isfinite(finished)
                and started <= created.timestamp() <= finished)
    except (TypeError, ValueError, OverflowError, OSError):
        return False


def self_test_ok(value, pin, *, binding=None, started=None, finished=None):
    if not self_test_identity_ok(value, binding, started, finished):
        return False
    tests = value.get("tests")
    log = value.get("test_log")
    if (value.get("status") != "PASS" or value.get("template_version") != VERSION
            or value.get("source_manifest_sha256") != pin or value.get("error")
            or not isinstance(tests, dict) or type(tests.get("run")) is not int or tests["run"] <= 0
            or type(tests.get("failures")) is not int or tests["failures"] != 0
            or type(tests.get("errors")) is not int or tests["errors"] != 0
            or tests.get("successful") is not True
            or not isinstance(tests.get("skipped"), list) or not isinstance(tests.get("executed"), list)
            or not isinstance(log, str) or not log.strip()):
        return False
    skipped, executed = tests["skipped"], tests["executed"]
    if (any(not isinstance(row, dict) or set(row) != {"test", "reason"}
            or any(not isinstance(row[key], str) or not row[key].strip() for key in ("test", "reason"))
            for row in skipped)
            or not executed or any(not isinstance(test, str) or not test.strip() for test in executed)):
        return False
    skipped_ids = [row["test"] for row in skipped]
    if (len(set(skipped_ids)) != len(skipped_ids) or len(set(executed)) != len(executed)
            or set(skipped_ids) & set(executed)):
        return False
    method_skips, subtest_skips = tests.get("method_skips"), tests.get("subtest_skips")
    if not isinstance(method_skips, list) or not isinstance(subtest_skips, list):
        return False
    for rows, fields in ((method_skips, {"test", "reason"}),
                         (subtest_skips, {"test", "reason", "method"})):
        if any(not isinstance(row, dict) or set(row) != fields
               or any(not isinstance(row[key], str) or not row[key].strip() for key in fields)
               for row in rows):
            return False
    # Teardown/cleanup skips, fixture errors and unknown holders cannot certify PASS.
    if tests.get("unsupported_results", []) != []:
        return False
    setup_skips = tests.get("setup_skips", [])
    if not isinstance(setup_skips, list):
        return False
    covered = []
    if setup_skips or "method_inventory" in tests:
        inventory = tests.get("method_inventory")
        fields = {"test", "class", "module"}
        if (not isinstance(inventory, list) or not inventory
                or any(not isinstance(row, dict) or set(row) != fields
                       or any(not isinstance(row[key], str) or not row[key].strip() for key in fields)
                       or not row["class"].startswith(row["module"] + ".")
                       or re.fullmatch(r"([^\s()]+) \(" + re.escape(row["class"])
                                       + r"(?:\.\1)?\)", row["test"]) is None
                       for row in inventory)
                or len({row["test"] for row in inventory}) != len(inventory)):
            return False
        setup_fields = {"test", "reason", "scope", "identity", "methods", "method_count"}
        for row in setup_skips:
            if (not isinstance(row, dict) or set(row) != setup_fields
                    or any(not isinstance(row[key], str) or not row[key].strip()
                           for key in ("test", "reason", "scope", "identity"))
                    or row["scope"] not in {"class", "module"}
                    or type(row["method_count"]) is not int or row["method_count"] <= 0
                    or not isinstance(row["methods"], list)
                    or any(not isinstance(method, str) or not method.strip() for method in row["methods"])):
                return False
            fixture = "setUpClass" if row["scope"] == "class" else "setUpModule"
            expected = [method["test"] for method in inventory if method[row["scope"]] == row["identity"]]
            if (row["test"] != fixture + " (" + row["identity"] + ")"
                    or row["methods"] != expected or row["method_count"] != len(expected)):
                return False
            covered.extend(expected)
        method_ids = [row["test"] for row in method_skips]
        accounted = executed + method_ids + covered
        if (len(set(accounted)) != len(accounted)
                or set(accounted) != {row["test"] for row in inventory}):
            return False
    # The split must account for every skip exactly once, including its reason.
    classified = [{"test": row["test"], "reason": row["reason"]}
                  for row in method_skips + subtest_skips + setup_skips]
    if (len(classified) != len(skipped)
            or len({row["test"] for row in classified}) != len(classified)
            or {row["test"]: row["reason"] for row in classified}
               != {row["test"]: row["reason"] for row in skipped}
            or any(row["method"] not in executed for row in subtest_skips)
            or tests["run"] - len(method_skips) != len(executed)):
        return False
    ran = re.findall(r"(?m)^Ran ([0-9]+) tests?(?: in [0-9.]+s)?[ \t]*$", log)
    summaries = re.findall(r"(?m)^OK(?: \(([^()\r\n]+)\))?[ \t]*$", log)
    if (ran != [str(tests["run"])] or len(summaries) != 1
            or re.search(r"(?m)^(FAIL:|ERROR:|FAILED\b)", log) is not None):
        return False
    counts = {}
    for item in summaries[0].split(", ") if summaries[0] else []:
        match = re.fullmatch(r"(skipped|expected failures)=([0-9]+)", item)
        if match is None or match[1] in counts:
            return False
        counts[match[1]] = int(match[2])
    return counts.get("skipped", 0) == len(skipped)


def capabilities_ok(matrix):
    from agentic.activation import CAPABILITY_NAMES, CAPABILITY_STATES
    return (isinstance(matrix, dict) and set(matrix) == set(CAPABILITY_NAMES)
            and all(isinstance(row, dict) and row.get("state") in CAPABILITY_STATES
                    and all(isinstance(row.get(key), str) and row[key].strip()
                            for key in ("evidence", "observed_at")) for row in matrix.values()))


def tree_digest(root):
    return {path.relative_to(root).as_posix(): digest(path.read_bytes())
            for path in sorted(root.rglob("*")) if path.is_file()}


def run(command, cwd, timeout=1800, extra=None, full_output=False):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", GIT_TERMINAL_PROMPT="0", **(extra or {}))
    started = time.monotonic()
    done = subprocess.run([str(part) for part in command], cwd=str(cwd), capture_output=True,
                          text=True, encoding="utf-8", errors="strict", timeout=timeout,
                          env=child_env(env), stdin=subprocess.DEVNULL)
    result = {"command": [str(part) for part in command], "exit_code": done.returncode,
              "seconds": round(time.monotonic() - started, 1),
              "stdout_tail": done.stdout[-2000:], "stderr_tail": done.stderr[-2000:]}
    if full_output:
        result["stdout"] = done.stdout
        result["stderr"] = done.stderr
    if extra and "AWF_AC42_RUN_BINDING" in extra:
        result["capture_binding"] = strict_json(extra["AWF_AC42_RUN_BINDING"])
    return result


def gate_outcome(rows, *, execution_eligible, has_error=False):
    """Return a fail-closed AC42 outcome and name every required failure."""
    failures = []
    for name in REQUIRED:
        result = rows.get(name, {}).get("result", "MISSING")
        if result != "PASS":
            failures.append({"check": name, "result": result})
    result = "PASS" if not failures and not has_error else "FAIL"
    return {"result": result,
            "gate_eligible": bool(execution_eligible and result == "PASS"),
            "required_check_failures": failures}


OWNER_BLOB_MAX_BYTES = 8 * 1024 * 1024


def owner_blob(project, commit, name, max_bytes=OWNER_BLOB_MAX_BYTES):
    """Committed bytes of one owner file, or None when the path is absent.

    Git runs isolated (no ambient config, replace refs disabled). Any other
    failure or an oversized blob raises, so the check fails closed.
    """
    def call(*args):
        return subprocess.run(["git", "--no-replace-objects", "-c", "core.useReplaceRefs=false",
                               "-C", str(project), *args], capture_output=True, timeout=60,
                              env=child_env(isolated_git_env(dict(os.environ))))
    listed = call("ls-tree", "-z", "--full-tree", commit, "--", name)
    if listed.returncode != 0:
        raise RuntimeError(f"git ls-tree {commit}:{name} failed")
    entries = [item for item in listed.stdout.split(b"\0") if item]
    if not entries:
        return None
    meta, _, path = entries[0].partition(b"\t")
    mode, kind, oid = meta.split()
    if len(entries) != 1 or kind != b"blob" or path.decode("utf-8") != name:
        raise RuntimeError(f"{name} at {commit} is not a single blob")
    size = call("cat-file", "-s", oid.decode())
    if size.returncode != 0 or int(size.stdout) > max_bytes:
        raise RuntimeError(f"{name} at {commit} is unreadable or exceeds {max_bytes} bytes")
    done = call("cat-file", "blob", oid.decode())
    if done.returncode != 0 or len(done.stdout) != int(size.stdout):
        raise RuntimeError(f"{name} at {commit} could not be read completely")
    return done.stdout


def _mapping_entries(node, yaml):
    """Return unique scalar-key entries from one composed YAML mapping."""
    if not isinstance(node, yaml.MappingNode):
        return None
    entries = {}
    for key, value in node.value:
        if not isinstance(key, yaml.ScalarNode) or key.value in entries:
            return None
        entries[key.value] = (key, value)
    return entries


def _line_start(text, index):
    return max(text.rfind("\n", 0, index), text.rfind("\r", 0, index)) + 1


def _insert_mapping_entry(text, node, flow_entry, block_lines, newline, yaml):
    """Insert into one structurally identified mapping without re-emitting it."""
    entries = _mapping_entries(node, yaml)
    if entries is None:
        return None
    if node.flow_style:
        openings = [token.start_mark.index for token in yaml.scan(text)
                    if isinstance(token, yaml.tokens.FlowMappingStartToken)
                    and node.start_mark.index <= token.start_mark.index < node.end_mark.index]
        if not openings:
            return None
        opening = min(openings)
        separator = ", " if entries else ""
        return text[:opening + 1] + flow_entry + separator + text[opening + 1:]

    insertion = node.end_mark.index
    if not (0 <= insertion <= len(text)):
        return None
    if entries:
        indent = next(iter(entries.values()))[0].start_mark.column
    else:
        indent = node.start_mark.column
    insertion_line = _line_start(text, insertion)
    if insertion < len(text) and not text[insertion_line:insertion].strip(" \t"):
        insertion = insertion_line
    prefix = "" if insertion == 0 or text[insertion - 1] in "\r\n" else newline
    rendered = prefix + "".join(" " * indent + line + newline for line in block_lines)
    return text[:insertion] + rendered + text[insertion:]


def _compose_mapping(text):
    import yaml
    class UniqueLoader(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            entries = _mapping_entries(node, yaml)
            if entries is None:
                raise ValueError("ambiguous YAML mapping")
            result = {}
            for key, value in node.value:
                actual = self.construct_object(key, deep=deep)
                if actual in result:
                    raise ValueError("duplicate YAML key")
                result[actual] = self.construct_object(value, deep=deep)
            return result
    try:
        root = yaml.compose(text)
        value = yaml.load(text, Loader=UniqueLoader)
    except (TypeError, ValueError, UnicodeError, yaml.YAMLError):
        return None
    entries = _mapping_entries(root, yaml)
    if entries is None or not isinstance(value, dict):
        return None
    return yaml, root, entries, value


def expected_project_config(raw):
    """Derive the exact bytes after the documented additive config edits."""
    try:
        text = bytes(raw).decode("utf-8")
    except UnicodeDecodeError:
        return None

    composed = _compose_mapping(text)
    if composed is None:
        return None
    yaml, _, root_entries, value = composed
    template = root_entries.get("template")
    template_entries = _mapping_entries(template[1], yaml) if template else None
    version_entry = template_entries.get("expected_workflow_version") if template_entries else None
    version_node = version_entry[1] if version_entry else None
    if (not isinstance(version_node, yaml.ScalarNode)
            or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version_node.value)):
        return None
    start, end = version_node.start_mark.index, version_node.end_mark.index
    scalar_source = text[start:end]
    matches = list(re.finditer(re.escape(version_node.value), scalar_source))
    if len(matches) != 1:
        return None
    match = matches[0]
    text = (text[:start + match.start()] + VERSION
            + text[start + match.end():])
    expected_value = copy.deepcopy(value)
    expected_value["template"]["expected_workflow_version"] = VERSION
    recomposed = _compose_mapping(text)
    if recomposed is None or recomposed[3] != expected_value:
        return None

    newline = "\r\n" if "\r\n" in text else "\r" if "\r" in text else "\n"
    yaml, _, root_entries, value = recomposed
    jira_entry = root_entries.get("jira")
    jira_entries = _mapping_entries(jira_entry[1], yaml) if jira_entry else None
    if jira_entries is None or not isinstance(value.get("jira"), dict):
        return None
    identity_fields = ("cloud_id", "provider_project_id", "controller_actor_id")
    missing = [name for name in identity_fields if name not in jira_entries]
    if missing:
        site_entry = jira_entries.get("site")
        if site_entry is None:
            return None
        insertion = _line_start(text, site_entry[0].start_mark.index)
        leading = text[insertion:site_entry[0].start_mark.index]
        if leading.strip(" \t"):
            return None
        block = "".join(leading + '"' + name + '": null,' + newline
                        for name in missing)
        text = text[:insertion] + block + text[insertion:]
        for name in missing:
            expected_value["jira"][name] = None
        recomposed = _compose_mapping(text)
        if recomposed is None or recomposed[3] != expected_value:
            return None

    # The review-tier migration serializes strict JSON; YAML retains all bytes
    # except the one structurally scoped insertion.
    json_value = None
    if text.lstrip().startswith(("{", "[")):
        try:
            json_value = strict_json(text)
        except (TypeError, ValueError):
            pass
    tier_default = {"roles": ["critic", "specialist"],
                    "findings": "blocking", "max_rounds": 3}
    if json_value is not None:
        if not isinstance(json_value, dict):
            return None
        execution = json_value.setdefault("execution", {})
        if not isinstance(execution, dict):
            return None
        tiers = execution.setdefault("risk_tiers", {})
        if not isinstance(tiers, dict):
            return None
        tiers.setdefault("tier3_review", copy.deepcopy(tier_default))
        return (json.dumps(json_value, indent=2, ensure_ascii=False) + "\n").encode("utf-8")

    recomposed = _compose_mapping(text)
    if recomposed is None:
        return None
    yaml, root, root_entries, value = recomposed
    expected_value = copy.deepcopy(value)
    execution_entry = root_entries.get("execution")
    tier_flow = ("tier3_review: {roles: [critic, specialist], findings: blocking, "
                 "max_rounds: 3}")
    if execution_entry is None:
        text = _insert_mapping_entry(
            text, root,
            "execution: {risk_tiers: {" + tier_flow + "}}",
            ["execution:", "  risk_tiers:", "    tier3_review:",
             "      roles: [critic, specialist]", "      findings: blocking",
             "      max_rounds: 3"], newline, yaml)
        expected_value["execution"] = {"risk_tiers": {"tier3_review": tier_default}}
    else:
        execution_entries = _mapping_entries(execution_entry[1], yaml)
        if execution_entries is None or not isinstance(value.get("execution"), dict):
            return None
        risk_entry = execution_entries.get("risk_tiers")
        if risk_entry is None:
            text = _insert_mapping_entry(
                text, execution_entry[1],
                "risk_tiers: {" + tier_flow + "}",
                ["risk_tiers:", "  tier3_review:",
                 "    roles: [critic, specialist]", "    findings: blocking",
                 "    max_rounds: 3"], newline, yaml)
            expected_value["execution"]["risk_tiers"] = {"tier3_review": tier_default}
        else:
            risk_entries = _mapping_entries(risk_entry[1], yaml)
            if risk_entries is None or not isinstance(value["execution"].get("risk_tiers"), dict):
                return None
            if "tier3_review" not in risk_entries:
                text = _insert_mapping_entry(
                    text, risk_entry[1], tier_flow,
                    ["tier3_review:", "  roles: [critic, specialist]",
                     "  findings: blocking", "  max_rounds: 3"], newline, yaml)
                expected_value["execution"]["risk_tiers"]["tier3_review"] = tier_default
    if text is None:
        return None
    recomposed = _compose_mapping(text)
    if recomposed is None or recomposed[3] != expected_value:
        return None
    return text.encode("utf-8")


def expected_gitignore(existing):
    """Derive the exact N1 .gitignore bytes without using installer code."""
    try:
        required = (ROOT / ".agentic/templates/operating.gitignore").read_bytes()
    except OSError:
        return None
    if not required.endswith(b"\n") or b"\x00" in required:
        return None
    if existing is None:
        return required

    header = b"# AWF operating recovery files are local; changes/ is versioned audit evidence."
    terminal = b".awf-*.tmp"
    spans = []
    start = None
    for match in re.finditer(rb"[^\n]*\n|[^\n]+$", existing):
        raw = match.group()
        line = raw[:-1].removesuffix(b"\r") if raw.endswith(b"\n") else raw
        if line == header:
            if start is not None:
                return None
            start = match.start()
        elif line.startswith(header) or (line.startswith(b"# AWF ") and header.startswith(line)):
            return None
        elif line == terminal and start is not None:
            spans.append((start, match.end()))
            start = None
    if start is not None:
        return None
    if not spans:
        separator = b"\n" if existing and not existing.endswith(b"\n") else b""
        return existing + separator + required

    outside = []
    previous = 0
    for index, (span_start, span_end) in enumerate(spans):
        outside.append(existing[previous:span_start])
        if index == 0:
            outside.append(required)
        previous = span_end
    outside.append(existing[previous:])
    return b"".join(outside)


def routing_data_preserved(name, before, after):
    """Check the documented additive ledger migration without trusting its plan.

    Use the published schema recognizer, but independently compare every old
    table/column/row. Only the new attribution columns may acquire derived
    values; never accept a migration report as proof of retained owner data.
    No database on disk is opened or modified.
    """
    if (not name.startswith(".agentic-state/routing/") or not name.endswith((".sqlite", ".sqlite3", ".db"))
            or not isinstance(before, bytes) or not isinstance(after, bytes)):
        return False
    from agentic.upgrade import state_schema
    if (state_schema(name, before) != "routing-ledger:model_runs-v1-legacy"
            or state_schema(name, after) != "routing-ledger:model_runs-v1"):
        return False
    connections = []
    try:
        for raw in (before, after):
            connection = sqlite3.connect(":memory:")
            connections.append(connection)
            connection.deserialize(raw)
            connection.execute("PRAGMA query_only=ON")
            connection.execute("PRAGMA trusted_schema=OFF")
        old, new = connections
        quote = lambda name: '"' + "".join('""' if char == '"' else char for char in name) + '"'
        for (table,) in old.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            columns = [row[1] for row in old.execute("PRAGMA table_info(" + quote(table) + ")")]
            projection = "rowid," + ",".join(quote(column) for column in columns)
            query = "SELECT " + projection + " FROM " + quote(table)
            if Counter(old.execute(query).fetchall()) != Counter(new.execute(query).fetchall()):
                return False
            if table == "model_runs":
                for outcome, closed_day, operating_hash in new.execute("SELECT outcome,closed_day,operating_hash FROM model_runs"):
                    if "operating_hash" not in columns and operating_hash is not None:
                        return False
                    if "closed_day" not in columns:
                        settled = strict_json(outcome).get("settled_at") if outcome is not None else None
                        if outcome is not None and (not isinstance(settled, str) or len(settled) < 10):
                            return False
                        if closed_day != (settled[:10] if settled is not None else None):
                            return False
        return True
    except (sqlite3.DatabaseError, TypeError, ValueError, AttributeError):
        return False
    finally:
        for connection in connections:
            connection.close()


def project_values_preserved(owner_before, owner_after, config, installed):
    """Return the exact owner-file preservation result and diagnostic evidence."""
    changed = {}
    for name, raw in owner_before.items():
        after = owner_after.get(name)
        if after != raw:
            changed[name] = list(difflib.unified_diff(
                (raw or b"").decode("utf-8", "replace").splitlines(),
                (after or b"").decode("utf-8", "replace").splitlines(),
                lineterm="", n=0))[2:40]
    # AWF-managed records and the byte-exact N1 .gitignore transformation.
    allowed = {config, installed, ".agentic/workflow-version.yaml", ".gitignore"}
    ledger_migrations = [name for name in changed if routing_data_preserved(
        name, owner_before[name], owner_after.get(name))]
    allowed.update(ledger_migrations)
    expected_ignore = expected_gitignore(owner_before.get(".gitignore"))
    ignore_ok = expected_ignore is not None and owner_after.get(".gitignore") == expected_ignore
    expected_config = expected_project_config(owner_before.get(config, b""))
    config_ok = expected_config is not None and owner_after.get(config) == expected_config
    ok = set(changed) <= allowed and config_ok and ignore_ok
    return ok, {"changed": changed, "project_config_exact": config_ok,
                "gitignore_prefix_preserved": ignore_ok, "gitignore_exact": ignore_ok,
                "routing_data_preserved": ledger_migrations}


class Gate:
    def __init__(self):
        self.rows = {}
        self.probes = {}
        self.binding = {}

    def record(self, name, ok, evidence, covered=True):
        valid = type(ok) is bool and type(covered) is bool and bool(evidence)
        if name in self.rows:
            self.rows[name]["result"] = "FAIL"
            self.rows[name]["duplicate"] = True
            return False
        self.rows[name] = {"result": ("PASS" if ok is True and valid else "FAIL") if covered else "NOT_COVERED",
                           "evidence": evidence}
        print(f"[AC42] {name}: {self.rows[name]['result']}", file=sys.stderr, flush=True)
        return ok is True and valid and covered is True

    def evaluate(self, name, ok, evidence, covered=True):
        """Retain an execution of the source assertion, separately from its row."""
        line = inspect.currentframe().f_back.f_lineno
        source = coverage_catalog()[name]
        if source["line"] != line or name in self.probes:
            raise RuntimeError("unregistered or repeated oracle assertion")
        passed = self.record(name, ok, evidence, covered)
        self.probes[name] = dict(source, outcome=self.rows[name]["result"],
                                 evidence_sha256=object_digest(evidence),
                                 binding=copy.deepcopy(self.binding))
        return passed


def coverage_catalog():
    """Discover clause assertions in source; there is no parallel scenario list."""
    source = Path(__file__).read_text(encoding="utf-8")
    result = {}
    for node in ast.walk(ast.parse(source)):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "gate"
                and node.func.attr == "evaluate"):
            name = ast.literal_eval(node.args[0])
            if name in result:
                raise RuntimeError("duplicate source clause")
            expression = ast.get_source_segment(source, node)
            sha = digest(expression.encode("utf-8"))
            result[name] = {"source_check": "scripts/ac42_e2e.py", "line": node.lineno,
                            "scenario_id": name + ":" + sha, "assertion_sha256": sha}
    if set(result) != set(REQUIRED):
        raise RuntimeError("oracle source clauses differ from REQUIRED")
    return result


def oracle_coverage(gate, report):
    catalog = coverage_catalog()
    core = {k: v for k, v in report.items() if k not in {
        "oracle_coverage", "oracle_coverage_sha256", "result", "gate_eligible", "required_check_failures"}}
    binding = {"source_sha256": digest(Path(__file__).read_bytes()),
               "scenario_version": object_digest(catalog), "report_sha256": object_digest(core)}
    coverage = {}
    for name in REQUIRED:
        probe = gate.probes.get(name)
        covered = probe is not None and probe["outcome"] != "NOT_COVERED"
        coverage[name] = dict(catalog[name], **binding, executed_probes=[probe] if probe else [],
                             coverage_state="EXECUTED" if covered else "NOT_COVERED",
                             reason="" if covered else (str(gate.rows[name]["evidence"]) if probe
                                                       else "assertion not reached; see error and missing rows"))
    return coverage


def validate_oracle_coverage(coverage, report):
    """Recompute membership, source and report bindings before aggregation."""
    if (not isinstance(coverage, dict) or set(coverage) != set(REQUIRED)
            or report.get("oracle_coverage_sha256") != object_digest(coverage)):
        return False
    core = {k: v for k, v in report.items() if k not in {
        "oracle_coverage", "oracle_coverage_sha256", "result", "gate_eligible", "required_check_failures"}}
    catalog = coverage_catalog()
    for name, source in catalog.items():
        row = coverage[name]
        if (not isinstance(row, dict) or any(row.get(k) != v for k, v in source.items())
                or row.get("source_sha256") != digest(Path(__file__).read_bytes())
                or row.get("scenario_version") != object_digest(catalog)
                or row.get("report_sha256") != object_digest(core)):
            return False
        probes = row.get("executed_probes")
        observed = report["rows"].get(name)
        if row.get("coverage_state") == "EXECUTED":
            if not isinstance(probes, list) or len(probes) != 1 or not isinstance(observed, dict):
                return False
            probe = probes[0]
            if (any(probe.get(k) != v for k, v in source.items())
                    or probe.get("outcome") != observed["result"]
                    or probe.get("evidence_sha256") != object_digest(observed["evidence"])
                    or probe.get("binding") not in [report.get(key) for key in (
                        "identity", "upgrade_candidate", "accepted_candidate")]):
                return False
        elif row.get("coverage_state") != "NOT_COVERED" or not row.get("reason"):
            return False
        elif observed and observed.get("result") == "PASS":
            return False
    return True


def git(repo, *arguments):
    done = run(["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=" + os.devnull,
                "-c", "user.name=AWF AC42 Fixture", "-c", "user.email=ac42@example.invalid",
                "-C", repo, *arguments], repo, timeout=300)
    if done["exit_code"] != 0:
        raise RuntimeError("git " + " ".join(arguments) + ": " + done["stderr_tail"])
    return done["stdout_tail"].strip()


def clone_with_autocrlf(repository, destination, cwd, *, extra=None):
    """Clone with Windows conversion command-scoped to the disposable clone."""
    return run(["git", "-c", "core.autocrlf=true", "clone", "-q",
                repository, destination], cwd, extra=extra)


def provider_fixture(project, head, upgrade_commit, receipt, installed_files, full_name, repository_id, branch):
    """Recorded GitHub answers for a merged adoption PR #7 whose merge commit is head."""
    from agentic.installer import CONFIG, INSTALLED, PROVENANCE
    from agentic.providers import github_status as status
    repository = {"id": repository_id, "node_id": "R_ac42", "full_name": full_name}
    base = "repos/" + full_name
    entry = lambda name, raw: {"path": name, "type": "blob", "mode": "100644", "sha": status.blob_sha(raw)}
    accepted = set(receipt["immutable_files"]) | {CONFIG, INSTALLED, PROVENANCE, ".github/CODEOWNERS"}
    groups = sorted({name.split("/", 1)[0] for name in accepted if "/" in name})
    group_shas = {name: format(index + 11, "x")[-1] * 40 for index, name in enumerate(groups)}
    root_entries = [entry(name, installed_files[name]) for name in sorted(accepted) if "/" not in name]
    root_entries += [{"path": name, "type": "tree", "mode": "040000", "sha": group_shas[name]} for name in groups]
    api = {
        base: dict(repository, default_branch=branch),
        base + "/branches/" + branch: {"name": branch, "commit": {"sha": head}},
        base + "/pulls/7": {"number": 7, "node_id": "PR_ac42", "state": "closed", "merged": True,
                            "merged_at": "2026-10-07T12:00:00+00:00", "merge_commit_sha": None,
                            "base": {"ref": branch, "repo": dict(repository)},
                            "head": {"ref": "awf/upgrade-1.9.4", "sha": "d" * 40, "repo": dict(repository)}},
        base + "/pulls/7/files?per_page=50&page=1": [
            {"filename": INSTALLED, "status": "modified", "sha": status.blob_sha(installed_files[INSTALLED])}],
        base + f"/commits/{upgrade_commit}/pulls?per_page=100": [
            {"number": 7, "merged_at": "2026-10-07T12:00:00Z", "base": {"ref": branch, "repo": {"id": repository_id}}}],
        base + f"/commits/{head}/pulls?per_page=100": [
            {"number": 7, "merged_at": "2026-10-07T12:00:00Z", "base": {"ref": branch, "repo": {"id": repository_id}}}],
        base + f"/contents/{INSTALLED}?ref={head}": {
            "type": "file", "path": INSTALLED, "sha": status.blob_sha(installed_files[INSTALLED]),
            "encoding": "base64", "content": base64.b64encode(installed_files[INSTALLED]).decode()},
        base + f"/git/commits/{head}": {"sha": head, "tree": {"sha": "a" * 40}},
        base + "/git/trees/" + "a" * 40: {"truncated": False, "tree": root_entries},
    }
    for group in groups:
        prefix = group + "/"
        api[base + "/git/trees/" + group_shas[group] + "?recursive=1"] = {
            "truncated": False, "tree": [entry(name.removeprefix(prefix), installed_files[name])
                                         for name in sorted(accepted) if name.startswith(prefix)]}
    graph_repo = {"id": "R_ac42", "databaseId": repository_id, "nameWithOwner": full_name}
    graphql = {"data": {"repository": dict(graph_repo,
        defaultBranchRef={"name": branch, "target": {"oid": head}},
        pullRequest={"id": "PR_ac42", "number": 7, "baseRefName": branch, "headRefName": "awf/upgrade-1.9.4",
                     "headRefOid": "d" * 40, "headRepository": graph_repo, "state": "MERGED", "merged": True,
                     "mergedAt": "2026-10-07T12:00:00Z", "mergeCommit": {"oid": head, "repository": graph_repo}})}}
    return {"api": api, "graphql": graphql}


def installed_active_status(python, workflow, project, release, pin, fixture, work):
    """Run ACTIVE through the installed workflow CLI with recorded provider answers."""
    fixture_root = work / "active-status-fixture"
    fixture_root.mkdir()
    fixture_path = fixture_root / "provider.json"
    request_log = fixture_root / "requests.jsonl"
    (fixture_root / "sitecustomize.py").write_text(STATUS_FIXTURE_SITE, encoding="utf-8", newline="\n")
    fixture_path.write_text(json.dumps(fixture, ensure_ascii=True), encoding="utf-8", newline="\n")
    environment = {
        "AWF_AC42_PROVIDER_FIXTURE": str(fixture_path),
        "AWF_AC42_PROVIDER_REQUEST_LOG": str(request_log),
        "PYTHONPATH": os.pathsep.join((str(fixture_root), str(project / ".agentic/lib"))),
    }
    step = run([python, "-B", workflow, "--root", project, "status", "--json", "--require-active",
                "--adoption-pr", "7", "--gh", "ac42-recorded-provider",
                "--release-source", release, "--expected-manifest-sha256", pin],
               project, extra=environment, full_output=True)
    stdout = step.pop("stdout")
    step.pop("stderr")
    if step["exit_code"] != 0:
        raise RuntimeError("installed workflow.py status failed: " + step["stderr_tail"])
    try:
        observed = strict_json(stdout)
        binding = fixture["_ac42_binding"]
        entries = [strict_json(line) for line in request_log.read_bytes().decode("utf-8").splitlines()]
        requests, trailer = entries[:-1], entries[-1] if entries else None
        expected = set(fixture["api"]) | {"graphql"}
        if (not isinstance(observed, dict) or not requests
                or any(not isinstance(row, dict) or set(row) != {"endpoint", "binding", "sequence"}
                       or not isinstance(row["endpoint"], str) or not row["endpoint"].strip()
                       or row["endpoint"] not in expected or row["binding"] != binding
                       or type(row["sequence"]) is not int or row["sequence"] != index
                       for index, row in enumerate(requests))
                or not isinstance(trailer, dict) or set(trailer) != {"complete", "binding", "count", "sha256"}
                or trailer["complete"] is not True or trailer["binding"] != binding
                or type(trailer["count"]) is not int or trailer["count"] != len(requests)
                or trailer["sha256"] != object_digest(requests)):
            raise ValueError("incomplete or foreign status/request evidence")
    except (OSError, KeyError, TypeError, ValueError, UnicodeError) as exc:
        raise RuntimeError("installed workflow.py status returned invalid JSON") from exc
    step["capture"] = {"binding": binding, "status_sha256": object_digest(observed),
                       "requests_sha256": object_digest(requests)}
    return observed, step, requests


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from-version", default="1.9.1", choices=("1.8.3", "1.8.9", "1.9.1", "1.9.2", "1.9.3"))
    parser.add_argument("--work", type=Path, help="Empty scratch directory outside this repository (default: new temp dir)")
    parser.add_argument("--evidence", type=Path, required=True, help="Evidence JSON to create; never overwritten")
    parser.add_argument("--runtime-wheelhouse", type=Path,
                        help="Upgrade through scripts/bootstrap_project.py with this verified offline wheelhouse "
                             "(the real Windows gate); omitted = in-process installer (smoke run)")
    parser.add_argument("--skip-self-test", action="store_true", help="Smoke runs only; the gate requires the self-test")
    args = parser.parse_args(argv)
    if args.evidence.exists():
        parser.error("--evidence already exists")
    work = (args.work or Path(tempfile.mkdtemp(prefix="awf-ac42-"))).resolve()
    work.mkdir(parents=True, exist_ok=True)
    if any(work.iterdir()) or work.is_relative_to(ROOT.resolve()):
        parser.error("--work must be an empty directory outside the AWF source tree")
    from upgrade_fixtures import materialize, verify_materialized
    from agentic.canonical import load
    from agentic.installer import CONFIG, INSTALLED, install
    from agentic.handoff import build_snapshot
    gate, started = Gate(), time.monotonic()
    pin = digest((ROOT / "MANIFEST.json").read_bytes())
    execution_eligible = platform.system() == "Windows" and bool(args.runtime_wheelhouse) and not args.skip_self_test
    report = {"format": "awf-ac42-evidence-1", "awf_version": VERSION, "from_version": args.from_version,
              "run_id": str(uuid.uuid4()),
              "source_manifest_sha256": pin, "host": {"system": platform.system(), "release": platform.release(),
              "python": sys.version.split()[0], "git": run(["git", "--version"], work)["stdout_tail"].strip()},
              "mode": "bootstrap_cli" if args.runtime_wheelhouse else "in_process_installer",
              "execution_gate_eligible": execution_eligible, "gate_eligible": False,
              "provider_observations": "recorded synthetic fixture (no network)", "execution_authority": False}
    project, external = work / "project", work / "raw_estate"
    try:
        evidence = materialize(args.from_version, project)
        verify_materialized(args.from_version, project)
        external.mkdir()
        (external / "positions.csv").write_bytes(b"synthetic,read-only\r\n1,2\r\n")
        external_before = tree_digest(external)
        # Documented adoption step: the owner merges the scoped installed-path
        # attributes into the project's root .gitattributes (the installer never does).
        attributes = (ROOT / ".agentic/templates/installed.gitattributes").read_bytes()
        if not (project / ".gitattributes").exists():
            (project / ".gitattributes").write_bytes(attributes)
        github = load(project / CONFIG)["github"]
        full_name, repository_id, branch = github["repository"], github["repository_id"], github["base_branch"]
        git(project, "init", "-q", "-b", branch)
        git(project, "remote", "add", "origin", f"https://github.com/{full_name}.git")
        # This repository was just created under --work and is wholly
        # disposable.  Be explicit about the local scope: never select a
        # global/system write target or mutate the AWF source repository.
        git(project, "config", "--local", "core.autocrlf", "true")
        git(project, "add", "-A")
        git(project, "commit", "-q", "-m", f"AWF {args.from_version} installation with operating history")
        base_commit = git(project, "rev-parse", "HEAD")
        owner_before = owner_inventory(project)
        gate.binding = {"run_id": report["run_id"], "source_manifest_sha256": pin,
                        "project_sha256": digest(owner_before[CONFIG]), "candidate": base_commit,
                        "project_id": _compose_mapping(owner_before[CONFIG].decode("utf-8"))[3]["project"]["id"]}
        report["identity"] = copy.deepcopy(gate.binding)
        autocrlf = git(project, "config", "core.autocrlf")
        gate.evaluate("fixture", bool(owner_before) and re.fullmatch("[0-9a-f]{40}", base_commit) is not None
                      and autocrlf == "true", {"files": len(tree_digest(project)), "base_commit": base_commit,
                    "project": str(project), "owner_files": sorted(evidence["owner_files"]),
                    "inventoried_owner_files": sorted(owner_before),
                    "core.autocrlf": autocrlf,
                    "codeowners_project_owned": ".github/CODEOWNERS" in owner_before})

        git(project, "checkout", "-q", "-b", "awf/upgrade-1.9.4")
        if args.runtime_wheelhouse:
            step = run([sys.executable, "-B", ROOT / "scripts/bootstrap_project.py", "--mode", "upgrade",
                        "--dest", project, "--expected-manifest-sha256", pin,
                        "--runtime-wheelhouse", args.runtime_wheelhouse.resolve()], ROOT, full_output=True)
            result = step_object(step)
            ok = successful_step(step)
        else:
            result = install(ROOT, project, pin, mode="upgrade", configure=True, discover=False)
            step, ok = {"producer": result}, True
        ok = (ok and isinstance(result, dict) and result.get("status") == "UPGRADED"
              and result.get("template_version") == VERSION and result.get("source_manifest_sha256") == pin
              and isinstance(result.get("install_id"), str) and bool(result["install_id"])
              and gitignore_evidence(result, owner_before.get(".gitignore")))
        gate.evaluate("upgrade", ok, step)
        python = project / ".agentic/.venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if args.runtime_wheelhouse and not python.is_file():
            raise RuntimeError("bootstrap installed interpreter is absent; refusing ambient fallback")
        python = python if python.is_file() else Path(sys.executable)
        runtime_flags = ["-B", "-I"] if args.runtime_wheelhouse else ["-B"]
        workflow = project / ".agentic/scripts/workflow.py"
        step = run([python, *runtime_flags, workflow, "--root", project, "verify-installation"], project, full_output=True)
        gate.evaluate("verify_installation", verification_ok(step, pin), step)
        step = run([python, *runtime_flags, workflow, "--root", project, "validate-config"], project, full_output=True)
        gate.evaluate("validate_config", configuration_ok(step, project), step)
        # Self-test runs on the committed upgrade, as owner CI does: heavy-validation
        # tests require a clean checkout whose reviewed bytes match HEAD.
        git(project, "add", "-A")
        git(project, "commit", "-q", "-m", "Upgrade AWF to " + VERSION)
        upgrade_commit = git(project, "rev-parse", "HEAD")
        gate.binding["candidate"] = upgrade_commit
        report["upgrade_candidate"] = copy.deepcopy(gate.binding)
        if args.skip_self_test:
            step, self_ok = {"reason": "skipped (--skip-self-test)"}, False
        else:
            sidecar = Path(str(args.evidence) + ".self-test.json")
            if sidecar.exists():
                raise RuntimeError("self-test report already exists")
            self_binding = copy.deepcopy(gate.binding)
            self_binding["project_sha256"] = digest((project / CONFIG).read_bytes())
            self_binding["candidate_tree"] = git(project, "rev-parse", "HEAD^{tree}")
            capture_started = time.time()
            step = run([python, *runtime_flags, project / ".agentic/scripts/self_test.py", "--checks-only",
                        "--report", sidecar, "--ac42-run-id", report["run_id"]], project, timeout=5400,
                       extra={"AWF_AC42_RUN_BINDING": json.dumps(self_binding)})
            capture_finished = time.time()
            step["capture_window"] = {"started": capture_started, "finished": capture_finished}
            self_ok = False
            try:
                raw = sidecar.read_bytes()
                st_report = strict_json(raw)
                if not isinstance(st_report, dict):
                    raise TypeError("self-test report is not an object")
                tests = st_report.get("tests", {})
                step["full_report"] = {"path": sidecar.name, "sha256": digest(raw), "binding": self_binding}
                step["summary"] = {"status": st_report.get("status"), "error": st_report.get("error"),
                                   "run": tests.get("run"), "failures": tests.get("failures"),
                                   "errors": tests.get("errors"),
                                   "failed_tests": [line for line in str(st_report.get("test_log", "")).splitlines()
                                                    if line.startswith(("FAIL:", "ERROR:"))][:60]}
                self_ok = (successful_step(step) and self_test_ok(st_report, pin, binding=self_binding,
                                                               started=capture_started, finished=capture_finished)
                           and step.get("capture_binding") == self_binding
                           and git(project, "rev-parse", "HEAD") == self_binding["candidate"]
                           and git(project, "rev-parse", "HEAD^{tree}") == self_binding["candidate_tree"]
                           and digest((project / CONFIG).read_bytes()) == self_binding["project_sha256"])
            except (OSError, ValueError) as exc:
                step["summary"] = {"status": "UNREADABLE", "error": type(exc).__name__}
        gate.evaluate("self_test", self_ok, step, covered=not args.skip_self_test)

        git(project, "checkout", "-q", branch)
        git(project, "merge", "-q", "--no-ff", "-m", f"Merge pull request #7 from {full_name.split('/')[0]}/awf/upgrade-1.9.4",
            "awf/upgrade-1.9.4")
        head = git(project, "rev-parse", "HEAD")
        gate.binding["candidate"] = head
        report["accepted_candidate"] = copy.deepcopy(gate.binding)
        gate.evaluate("adoption_merge", bool(re.fullmatch("[0-9a-f]{40}", head)), {"merge_commit": head, "pr": 7, "fixture": "local merge, recorded provider answers"})

        receipt = load(project / INSTALLED)
        installed_files = {p.relative_to(project).as_posix(): p.read_bytes()
                           for p in project.rglob("*") if p.is_file() and ".git" not in p.parts}
        fixture = provider_fixture(project, head, upgrade_commit, receipt, installed_files,
                                   full_name, repository_id, branch)
        fixture["_ac42_binding"] = copy.deepcopy(gate.binding)
        release = work / "release-source"
        shutil.copytree(ROOT, release, ignore=shutil.ignore_patterns(".git", ".tmp-tests", "__pycache__", "*.pyc"))
        observed, status_step, requests = installed_active_status(
            python, workflow, project, release, pin, fixture, work)
        checks = observed.get("checks")
        blockers = [c for c in checks if not isinstance(c, dict) or c.get("state") not in ("PASS", "NOT_APPLICABLE")] if isinstance(checks, list) else ["missing checks"]
        capture = status_step.get("capture", {})
        status_ok = (successful_step(status_step) and observed.get("project_state") == "ACTIVE"
                     and observed.get("version") == VERSION and observed.get("integrity_valid") is True
                     and observed.get("configuration", {}).get("status") == "ACCEPTED"
                     and observed.get("adoption") == "MERGED_VERIFIED"
                     and observed.get("release_trust", {}).get("manifest_sha256") == pin
                     and observed.get("accepted_checkout") == "VERIFIED" and observed.get("accepted_head_sha") == head
                     and (observed.get("repository"), observed.get("repository_id"), observed.get("default_branch"))
                         == (full_name, repository_id, branch)
                     and isinstance(observed.get("line"), str) and "ACTIVE" in observed["line"]
                     and isinstance(checks, list) and bool(checks) and not blockers
                     and all(isinstance(c, dict) and c.get("state") == "PASS"
                             and all(isinstance(c.get(k), str) and c[k].strip()
                                     for k in ("code", "stage", "evidence", "remedy", "observed_at")) for c in checks)
                     and len(checks) == 7 and {c["code"] for c in checks} == {
                         "INSTALLATION_INTEGRITY", "PROJECT_CONFIGURATION", "OPERATING_SNAPSHOT", "HOST_PREFLIGHT",
                         "RELEASE_TRUST", "ADOPTION_MERGE", "ACCEPTED_CHECKOUT"}
                     and capture.get("binding") == gate.binding
                     and capture.get("status_sha256") == object_digest(observed)
                     and capture.get("requests_sha256") == object_digest(requests)
                     and bool(requests) and all(isinstance(row, dict) and row.get("binding") == gate.binding
                         and isinstance(row.get("endpoint"), str) and row["endpoint"].strip() for row in requests))
        gate.evaluate("active_single_status_run", status_ok,
                    {"project_state": observed["project_state"], "line": observed.get("line"),
                     "blockers": blockers, "provider_requests": requests,
                     "command": status_step["command"], "exit_code": status_step["exit_code"],
                     "capture": capture, "checks": checks})
        matrix = observed.get("capabilities")
        gate.evaluate("capability_matrix", status_ok and capabilities_ok(matrix), matrix)
        snapshot = build_snapshot(project, status=observed)
        gate.evaluate("handoff_snapshot", status_ok and snapshot["awf"]["project_state"]["value"] == observed["project_state"]
                    and snapshot["repository"]["head"]["value"] == head, snapshot)

        # Compare committed blobs: core.autocrlf=true rewrites working-tree line
        # endings on checkout/merge, which is not an upgrader byte change.
        def blob(commit, name):
            return owner_blob(project, commit, name)
        committed_before = {name: blob(base_commit, name) for name in owner_before}
        local_names = {name for name, raw in committed_before.items() if raw is None}
        owner_before = {name: committed_before[name] if name not in local_names else raw
                        for name, raw in owner_before.items()}
        owner_after = {}
        for name in owner_before:
            path = project / name
            if name not in local_names:
                owner_after[name] = blob("HEAD", name)
            elif path.is_symlink():
                raise RuntimeError("owner path replaced by a link: " + name)
            else:
                owner_after[name] = path.read_bytes() if path.is_file() else None
        values_ok, values_evidence = project_values_preserved(
            owner_before, owner_after, CONFIG, INSTALLED)
        values_evidence["owner_inventory"] = {
            "untracked": sorted(local_names),
            "before": {name: digest(raw) for name, raw in owner_before.items()},
            "after": {name: digest(raw) if raw is not None else None for name, raw in owner_after.items()}}
        gate.evaluate("project_values_preserved", values_ok, values_evidence)
        gate.evaluate("external_data_unchanged", set(external_before) == {"positions.csv"}
                      and external_before["positions.csv"] == digest(b"synthetic,read-only\r\n1,2\r\n")
                      and tree_digest(external) == external_before, external_before)

        clone = work / "fresh-clone"
        clone_step = clone_with_autocrlf(project, clone, work)
        step = run([python, *runtime_flags, clone / ".agentic/scripts/workflow.py", "--root", clone, "verify-installation"], clone, full_output=True)
        gate.evaluate("autocrlf_fresh_clone", successful_step(clone_step) and verification_ok(step, pin),
                      {"clone": clone_step, "verification": step})

        git(project, "checkout", "-q", "-b", "awf/ac43-history")
        (project / "notes-ac43.md").write_text(
            "estate: " + SENSITIVE_PLACEHOLDER + "\n", encoding="utf-8")
        git(project, "add", "notes-ac43.md")
        git(project, "commit", "-q", "-m", "Add estate note")
        (project / "notes-ac43.md").unlink()
        git(project, "add", "-A")
        git(project, "commit", "-q", "-m", "Remove estate note")
        history_head = git(project, "rev-parse", "HEAD")
        mapping = work / "publication-mapping.json"
        mapping.write_text(json.dumps({"version": 1, "aliases": {},
            "deny_literals": [SENSITIVE_PLACEHOLDER], "deny_regexes": [],
            "internal_hostnames": [], "builtin_allow": []}), encoding="utf-8")
        step = run([python, "-B", workflow, "--root", project, "publication-scan", "--base", branch,
                    "--head", "awf/ac43-history", "--mapping", mapping, "--json"], project, full_output=True)
        scan = step_object(step)
        scan_ok = (type(step.get("exit_code")) is int and step["exit_code"] == 2 and scan is not None
                   and type(scan.get("schema_version")) is int and scan["schema_version"] == 3 and scan.get("base_sha") == head
                   and scan.get("head_sha") == history_head
                   and scan.get("mapping_sha256") == object_digest(strict_json(mapping.read_bytes()))
                   and scan.get("status") == "BLOCKED" and type(scan.get("unscanned_count")) is int
                   and scan["unscanned_count"] == 0 and scan.get("unscanned") == []
                   and isinstance(scan.get("commits_scanned"), list) and bool(scan["commits_scanned"])
                   and all(isinstance(c, str) and re.fullmatch("[0-9a-f]{40}", c) for c in scan["commits_scanned"])
                   and history_head in scan["commits_scanned"]
                   and isinstance(scan.get("findings"), list) and any(
                       isinstance(f, dict) and f.get("path") == "notes-ac43.md"
                       and f.get("classification") == "BLOCKING" and f.get("source") == "patch"
                       and f.get("commit") in scan["commits_scanned"] and f.get("change") in {"added", "deleted"}
                       and type(f.get("line")) is int and f["line"] > 0
                       and isinstance(f.get("detector_id"), str) and re.fullmatch(r"declared\.literal\.[0-9]+", f["detector_id"])
                       and f.get("redacted_excerpt") == "sha256:" + digest(SENSITIVE_PLACEHOLDER.encode("utf-8"))
                       for f in scan["findings"]))
        gate.evaluate("history_sensitive_value_blocked", scan_ok, step)
        gate.evaluate("read_only_external_resource_admission", False,
                    "AC48-AC51 per-stream admission of a declared read-only resource is not exercised by this harness",
                    covered=False)
    except Exception as exc:  # recorded, never hidden
        report["error"] = f"{type(exc).__name__}: {exc}"
    report["rows"] = gate.rows
    report["seconds"] = round(time.monotonic() - started, 1)
    report["oracle_coverage"] = oracle_coverage(gate, report)
    report["oracle_coverage_sha256"] = object_digest(report["oracle_coverage"])
    coverage_valid = validate_oracle_coverage(report["oracle_coverage"], report)
    report.update(gate_outcome(gate.rows, execution_eligible=execution_eligible,
                               has_error="error" in report or not coverage_valid))
    args.evidence.parent.mkdir(parents=True, exist_ok=True)
    with args.evidence.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(report, stream, indent=2, ensure_ascii=True, default=str)
        stream.write("\n")
    print(json.dumps({"result": report["result"], "gate_eligible": report["gate_eligible"],
                      "evidence": str(args.evidence), "evidence_sha256": digest(args.evidence.read_bytes()),
                      "work": str(work)}))
    return 0 if report["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
