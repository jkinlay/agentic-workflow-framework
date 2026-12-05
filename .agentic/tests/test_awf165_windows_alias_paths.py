"""AWF-165 portable repository paths at intake and planning boundaries."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".agentic/lib"))

from agentic import ValidationError, planning
from agentic.canonical import fingerprint
from agentic.intake_assignment import _canonical_repo_path, classify_ticket

NOW = "2026-12-05T12:00:00Z"
UNSAFE = (
    "src/file.py.", "src/file.py ", "src./file.py", "src /file.py",
    "src/file.py:stream", "src/file.py::$DATA",
    "src/a<b.py", "src/a>b.py", 'src/a"b.py', "src/a|b.py",
    "src/a?b.py", "src/a*b.py", "src/a\x01b.py", "src/a\nb.py",
    *(f"src/{name}{extension}" for name in
      ("CON", "PRN", "AUX", "NUL", *(f"{p}{n}" for p in ("COM", "LPT") for n in range(1, 10)))
      for extension in ("", ".py")),
    "src/con.Py", "src/lPt9.txt", "src/CON/file.py",
)
CONTROLS = (
    ".github/x.yml", "src/a.b.c.py", "src/file.py", "src/.hidden",
    "src/name with spaces.py", "src/COM0.py", "src/COM10.py", "src/LPT0.py",
    "src/CONSOLE.py", "src/auxiliary.py", "src/caf\u00e9.py", "src/a_b-2.py",
)


def config():
    return {"project": {"id": "portable-path-test"}, "github": {"repository_id": 123},
            "execution": {"risk_tiers": {}}, "scope": {"protected_paths": []}}


def ticket(key, path, **extra):
    return {"key": key, "write_paths": [path], **extra}


def snapshot(paths, kind="brief"):
    cfg = config()
    binding = {"project_id": cfg["project"]["id"], "repository_id": "123",
               "scope_sha256": "a" * 64, "repository_head_sha": "b" * 40,
               "project_config_sha256": fingerprint("accepted-project-config", cfg),
               "cycle_id": "portable-path-cycle"}
    provider = {"provider_id": "portable-path-provider", "implementation_sha256": "c" * 64,
                "verifier_implementation_sha256": "d" * 64}
    body = {"format": "awf-backlog-provider-snapshot-1", "complete": True,
            "provider": provider, "binding": binding, "observed_at": NOW, "tickets": []}
    for index, path in enumerate(paths, 1):
        key = f"AWF-{index}"
        body["tickets"].append({"ticket": {"key": key}, "components": [
            {"kind": source, "ticket_key": key, "binding": deepcopy(binding),
             "observed_at": NOW, "files": [path] if source == kind else []}
            for source in ("brief", "open_pr", "worktree_diff")]})
    value = {**deepcopy(body), "authentication": {"evidence_id": "path-evidence"}}

    def verify(authentication, request):
        if authentication != {"evidence_id": "path-evidence"} or request != {
                "provider": provider, "binding": binding, "observed_at": NOW}:
            raise AssertionError("unexpected authentication request")
        return {"status": "VERIFIED", "evidence_id": "path-evidence", "snapshot": deepcopy(body)}

    return value, dict(expected_binding=binding, expected_provider=provider, now=NOW,
                       verify_provider_snapshot=verify)


class PortableRepositoryPathTests(unittest.TestCase):
    def assert_unsafe(self, operation):
        with self.assertRaisesRegex(ValidationError, r"^TICKET_PATH_UNSAFE:") as caught:
            operation()
        self.assertLessEqual(len(str(caught.exception)), 160)

    def test_shared_validator_rejects_windows_ambiguities_after_separator_normalization(self):
        for path in UNSAFE:
            for spelling in (path, "./" + path, ".\\" + path.replace("/", "\\")):
                with self.subTest(path=spelling):
                    self.assert_unsafe(lambda: _canonical_repo_path(spelling))

    def test_intake_rejects_windows_ambiguities_before_classification(self):
        for path in UNSAFE:
            with self.subTest(path=path):
                self.assert_unsafe(lambda: classify_ticket(config(), ticket("AWF-1", path)))

    def test_verified_two_ticket_snapshots_reject_windows_ambiguities_in_all_sources(self):
        for kind in ("brief", "open_pr", "worktree_diff"):
            for path in UNSAFE:
                with self.subTest(kind=kind, path=path):
                    value, kwargs = snapshot(["src/file.py", path], kind)
                    original = deepcopy(value)
                    self.assert_unsafe(lambda: planning.build_backlog_graph(
                        planning.tickets_from_provider_snapshot(value, config(), **kwargs), config()))
                    self.assertEqual(original, value)

    def test_graph_validates_every_path_source_including_generated_outputs(self):
        for field in ("write_paths", "open_pr_files", "worktree_diff", "generated_outputs", "generates"):
            with self.subTest(field=field):
                second = ticket("AWF-2", "src/other.py")
                second[field] = ["src/file.py."]
                self.assert_unsafe(lambda: planning.build_backlog_graph(
                    [ticket("AWF-1", "src/file.py"), second], config()))
        for field, member in (("brief", "write_paths"), ("open_pr", "files")):
            with self.subTest(field=field):
                second = ticket("AWF-2", "src/other.py", **{field: {member: ["src/file.py."]}})
                self.assert_unsafe(lambda: planning.build_backlog_graph(
                    [ticket("AWF-1", "src/file.py"), second], config()))

    def test_case_aliases_in_verified_snapshots_have_a_bounded_coded_refusal(self):
        for paths in (("src/File.py", "src/file.py"), ("SRC/file.py", "src/file.py")):
            for kind in ("brief", "open_pr", "worktree_diff"):
                with self.subTest(paths=paths, kind=kind):
                    value, kwargs = snapshot(paths, kind)
                    with self.assertRaisesRegex(ValidationError, r"^PLANNING_PATH_CASE_ALIAS:") as caught:
                        planning.build_backlog_graph(planning.tickets_from_provider_snapshot(
                            value, config(), **kwargs), config())
                    self.assertLessEqual(len(str(caught.exception)), 160)

    def test_refusals_do_not_echo_unbounded_path_text(self):
        self.assert_unsafe(lambda: _canonical_repo_path("src/" + "a" * 10000 + "."))
        with self.assertRaisesRegex(ValidationError, r"^PLANNING_PATH_CASE_ALIAS:") as caught:
            planning.build_backlog_graph([
                ticket("AWF-1", "src/" + "a" * 10000 + ".py"),
                ticket("AWF-2", "src/" + "A" * 10000 + ".py")], config())
        self.assertLessEqual(len(str(caught.exception)), 160)

    def test_portable_control_set_keeps_canonical_spellings_and_intake(self):
        for path in CONTROLS:
            for spelling in (path, "././" + path, ".\\" + path.replace("/", "\\")):
                with self.subTest(path=spelling):
                    self.assertEqual(path, _canonical_repo_path(spelling))
                    self.assertEqual([path], classify_ticket(config(), ticket("AWF-1", spelling))["write_paths"])

    def test_portable_control_set_keeps_verified_graph_paths_and_overlaps(self):
        for path in CONTROLS:
            with self.subTest(path=path):
                value, kwargs = snapshot([path, path.replace("/", "\\")])
                graph = planning.build_backlog_graph(planning.tickets_from_provider_snapshot(
                    value, config(), **kwargs), config())
                self.assertEqual([path], graph["tickets"]["AWF-1"]["write_paths"])
                self.assertEqual([path], graph["overlaps"][0]["paths"])

    def test_rejection_collector_keeps_safe_ticket_and_marks_unsafe_pr_incomplete(self):
        for path in UNSAFE:
            with self.subTest(path=path):
                value, kwargs = snapshot(["src/file.py", path], "open_pr")
                rejected, observed = {}, {}
                tickets = planning.tickets_from_provider_snapshot(
                    value, config(), rejected=rejected, observed_pr_paths=observed, **kwargs)
                self.assertEqual(["AWF-1"], [item["key"] for item in tickets])
                self.assertRegex(rejected["AWF-2"], r"^TICKET_PATH_UNSAFE:")
                self.assertEqual({"paths": [], "complete": False}, observed["AWF-2"])


class PersistedPortablePathTests(unittest.TestCase):
    assert_unsafe = PortableRepositoryPathTests.assert_unsafe
    # Main built records from its classification using _record/_seal. Digests
    # authenticate bytes, not the safety of names accepted by that old writer.
    def legacy_assignment(self, path, field="write_paths"):
        from agentic.intake_assignment import _record, _seal
        classification = classify_ticket(config(), ticket("AWF-1", "src/file.py"))
        classification[field] = [path]
        record = _record("AWF-1", classification, source="intake", assigned_by="controller", now=NOW)
        record["jira"] = {"read_back_status": "DISABLED"}
        return _seal(record)

    def legacy_plan(self, path, slot="write_paths", version=1):
        graph = planning.build_backlog_graph([ticket("AWF-1", "src/file.py")], config())
        node = graph["tickets"]["AWF-1"]
        if slot in {"write_paths", "protected_paths", "generator_outputs"}:
            node[slot] = [path]
        elif slot == "path_sources":
            node[slot] = {path: ["brief"]}
        elif slot == "generator_owners":
            graph[slot] = {path: "AWF-1"}
        elif slot == "overlaps":
            graph[slot] = [{"left": "AWF-1", "right": "AWF-2", "paths": [path], "sources": {}}]
        elif slot == "overlap_sources":
            graph["overlaps"] = [{"left": "AWF-1", "right": "AWF-2", "paths": [], "sources": {path: {}}}]
        elif slot in {"allowance_path", "allowance_files"}:
            graph["overlap_allowances"] = [{"binding": {
                "path": path if slot == "allowance_path" else "src/file.py",
                "changed_files": [[path]] if slot == "allowance_files" else []}}]
        capacity = {}
        if version == 2:
            capacity = {"safe_lane_count": 0}
            capacity["capacity_binding_sha256"] = fingerprint("planning_capacity_binding", capacity)
        record = {"schema_version": version, "created_at": NOW,
                  "plan_id": "00000000-0000-4000-8000-000000000001",
                  "inputs": {**graph, "capacity": capacity}, "lane_count": 0,
                  "estimate": {"capacity": deepcopy(capacity), "safe_lane_count": 0}}
        record["plan_sha256"] = fingerprint("planning_audit_record", record)
        return record

    def test_complete_windows_device_name_rules_in_leaf_and_directory(self):
        devices = ("CONIN$", "CONOUT$", "CON", "PRN", "AUX", "NUL",
                   *(p + n for p in ("COM", "LPT") for n in "123456789\u00b9\u00b2\u00b3"))
        for name in devices:
            for stem in (name, name.lower(), name.swapcase()):
                for suffix in ("", ".txt", " .txt", "  .py"):
                    for path in ("src/" + stem + suffix, "src/" + stem + suffix + "/file.py"):
                        with self.subTest(path=path):
                            self.assert_unsafe(lambda: _canonical_repo_path(path))

    def test_non_device_words_and_fullwidth_lookalikes_are_accepted(self):
        from agentic.safeio import relative_parts
        names = ("console.py", "aux_data", "com10.py", "COM0", "LPT10", "CONIN_data",
                 "CONOUT$file", "COM\u2074.py", "\uff23\uff2f\uff2e", "\uff23\uff2f\uff2d\uff11.py")
        for name in names:
            for path in ("src/" + name, "src/" + name + "/file.py"):
                with self.subTest(path=path):
                    self.assertEqual(path.split("/"), relative_parts(path))
                    self.assertEqual(path, _canonical_repo_path(path))
                    self.assertEqual([path], classify_ticket(config(), ticket("AWF-1", path))["write_paths"])

    def test_absolute_traversal_and_invalid_refusals_are_coded_bounded_and_redacted(self):
        secret = "private-marker-" + "z" * 10000
        for path in ("/" + secret, "C:/" + secret, "../" + secret,
                     "src/../" + secret, "src//" + secret, secret + "\0", "", None, 4):
            with self.subTest(kind=type(path).__name__):
                self.assert_unsafe(lambda: _canonical_repo_path(path))
                try:
                    _canonical_repo_path(path)
                except ValidationError as exc:
                    self.assertNotIn("private-marker", str(exc))

    def test_main_style_digest_valid_assignment_records_fail_closed_on_every_consumer(self):
        from agentic.intake_assignment import (load_runtime_assignments, verify_assignment_record,
                                                inherit_pr_assignment, render_pr_assignment)
        for path in ("src/file.py.", "src /file.py", "src/file.py:ads", "src/CON", "src/COM\u00b9.py"):
            for field in ("write_paths", "protected_paths"):
                record = self.legacy_assignment(path, field)
                for read in (lambda: verify_assignment_record(record),
                             lambda: load_runtime_assignments(config(), {"tier_assignments": {"AWF-1": record}}),
                             lambda: render_pr_assignment(record),
                             lambda: inherit_pr_assignment({"tier_assignments": {"AWF-1": record}}, "AWF-1", 1, "")):
                    with self.subTest(path=path, field=field, read=read):
                        self.assert_unsafe(read)

    def test_legacy_and_current_sealed_plans_revalidate_all_path_carriers(self):
        slots = ("write_paths", "protected_paths", "generator_outputs", "path_sources",
                 "generator_owners", "overlaps", "overlap_sources", "allowance_path", "allowance_files")
        for version in (1, 2):
            for slot in slots:
                for path in ("src/file.py.", "src /file.py", "src/file.py:ads", "src/CON"):
                    record = self.legacy_plan(path, slot, version)
                    original = deepcopy(record)
                    with self.subTest(version=version, slot=slot, path=path):
                        self.assert_unsafe(lambda: planning.verify_plan_record(record))
                        self.assertEqual(original, record)
                        self.assert_unsafe(lambda: planning.append_plan_record({}, record))

    def test_safe_legacy_records_remain_readable(self):
        from agentic.intake_assignment import verify_assignment_record, load_runtime_assignments
        for path in CONTROLS + ("src/console.py", "src/aux_data/file.py", "src/\uff23\uff2f\uff2e.py"):
            with self.subTest(path=path):
                record = self.legacy_assignment(path)
                self.assertEqual(record, verify_assignment_record(record))
                self.assertEqual({"AWF-1": record}, load_runtime_assignments(
                    config(), {"tier_assignments": {"AWF-1": record}}))
                for version in (1, 2):
                    self.assertTrue(planning.verify_plan_record(self.legacy_plan(path, version=version)))

    def test_sqlite_history_and_current_plan_refuse_legacy_unsafe_paths(self):
        import tempfile
        from agentic.canonical import canonical
        from agentic.store import Store
        with tempfile.TemporaryDirectory(prefix="awf165-stored-") as directory:
            store = Store(Path(directory) / "state.sqlite3", "00000000-0000-4000-8000-000000000050")
            safe = self.legacy_plan("src/file.py")
            store.append_planning_record(safe)
            unsafe = self.legacy_plan("src/file.py.")
            with store.connection() as db:
                db.execute("DROP TRIGGER planning_history_no_update")
                db.execute("UPDATE planning_history SET plan_sha256=?,record_json=?",
                           (unsafe["plan_sha256"], canonical(unsafe).decode()))
            for read in (store.planning_history, store.current_plan,
                         lambda: store.append_planning_record(safe)):
                self.assert_unsafe(read)


if __name__ == "__main__":
    unittest.main()
