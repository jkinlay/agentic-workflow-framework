"""Git-writing test fixtures must preserve ambient adopter metadata."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest import mock

import test_installed_adopter_configuration as installed
from agentic.child_process import isolated_git_env

ROOT = Path(__file__).resolve().parents[2]


class GitFixtureIsolationTests(unittest.TestCase):
    def test_git_fixture_setup_preserves_adopter_metadata(self):
        original_path = list(sys.path)
        self.addCleanup(setattr, sys, "path", original_path)
        sys.path.insert(0, str(ROOT / ".agentic/tests"))
        from accepted_policy_fixture import AcceptedPolicyProject
        import test_heavy_validation as heavy_fixture

        for helper in ("accepted", "installed", "archive", "attestor"):
            with self.subTest(helper=helper):
                folder = Path(tempfile.gettempdir()) / ("git-" + uuid.uuid4().hex[:12])
                adopter = folder / "adopter"
                adopter.mkdir(parents=True)
                self.addCleanup(shutil.rmtree, folder, onerror=installed._remove_readonly)
                def git(*args, cwd=adopter):
                    return subprocess.run(["git", "-C", str(cwd), *args],
                        env=isolated_git_env(), check=True, capture_output=True, timeout=180)
                git("init", "-q", "-b", "main")
                tracked = adopter / "tracked.txt"
                tracked.write_bytes(b"committed\n")
                git("add", ".")
                git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "commit", "-qm", "Adopter metadata sentinel")
                git("update-ref", "refs/heads/sentinel", "HEAD")
                tracked.write_bytes(b"staged\n")
                git("add", ".")
                if helper == "archive":
                    source = folder / "source"
                    source.mkdir()
                    git("init", "-q", "-b", "main", cwd=source)
                    for name in ("heavy_validation_child.py", "child_process.py"):
                        relative = Path(".agentic/lib/agentic") / name
                        target = source / relative
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes((ROOT / relative).read_bytes())
                    git("-c", "core.autocrlf=false", "add", ".", cwd=source)
                    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                        "commit", "-qm", "Committed archive inputs", cwd=source)
                    source_head = git("rev-parse", "HEAD", cwd=source).stdout.decode().strip()
                metadata = adopter / ".git"
                def snapshot():
                    return {path.relative_to(metadata).as_posix(): path.read_bytes()
                            for path in metadata.rglob("*") if path.is_file()}
                before = snapshot()
                self.assertTrue({"config", "HEAD", "index", "refs/heads/main",
                                 "refs/heads/sentinel"}.issubset(before))
                with mock.patch.dict(os.environ, {"GIT_DIR": str(metadata),
                        "GIT_WORK_TREE": str(adopter), "GIT_INDEX_FILE": str(metadata / "index"),
                        "GIT_COMMON_DIR": str(metadata),
                        "GIT_OBJECT_DIRECTORY": str(metadata / "objects"),
                        "GIT_CONFIG": str(metadata / "config"),
                        "GIT_CONFIG_GLOBAL": str(metadata / "config"),
                        "GIT_CONFIG_SYSTEM": str(metadata / "config"),
                        "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "include.path",
                        "GIT_CONFIG_VALUE_0": str(metadata / "config")}):
                    try:
                        if helper == "accepted":
                            AcceptedPolicyProject(folder, {})
                        elif helper == "installed":
                            project = folder / "project"
                            for relative in ("examples/PROJECT_CONFIG.yaml", "workflow.yaml", "routing.yaml"):
                                target = project / ".agentic" / relative
                                target.parent.mkdir(parents=True, exist_ok=True)
                                target.write_bytes((ROOT / ".agentic" / relative).read_bytes())
                            installed.accept_installed_policy(project, False)
                        else:
                            method = ("test_reviewed_archive_and_snapshot_ignore_host_line_endings"
                                      if helper == "archive" else
                                      "test_production_checkout_attestor_reads_clean_head_and_tree")
                            case = heavy_fixture.HeavyValidationTests(method)
                            try:
                                if helper == "archive":
                                    with mock.patch.object(heavy_fixture, "SOURCE_ROOT", source), \
                                            mock.patch.object(heavy_fixture, "SOURCE_HEAD", source_head):
                                        getattr(case, method)()
                                else:
                                    getattr(case, method)()
                            finally:
                                self.assertTrue(case.doCleanups())
                    finally:
                        self.assertEqual(before, snapshot(), helper)
