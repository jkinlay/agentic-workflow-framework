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


if __name__ == "__main__":
    unittest.main()
