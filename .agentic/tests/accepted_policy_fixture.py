"""Test-owned accepted policy, separate from an installed adopter and state.

Construction pins one explicit policy. Later proposal mutations do not update
the default ref; a test modelling a reviewed edit must call accept explicitly.
"""
from copy import deepcopy
from pathlib import Path
import os
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / ".agentic/lib"))

from agentic.canonical import canonical, load
from agentic.child_process import isolated_git_env
from agentic.configuration import inspect_config
from agentic.contracts import Contracts
from agentic.git_isolation import independent_policy_read
from agentic.installer import INSTALLED, PROVENANCE, install, verify_installed
from agentic.shared_owner_policy import observe_accepted_owner_policy


def _cli_assets(destination):
    """Supply real verified CLI assets without borrowing adopter policy."""
    digest = verify_installed(ROOT)
    if (ROOT / INSTALLED).is_file():
        # An installed distribution has its original manifest in the receipt.
        # Copy only that verified immutable inventory and its matching receipt;
        # configuration and routing below belong to this test project.
        receipt = load(ROOT / INSTALLED)
        for relative in (*receipt["immutable_files"], INSTALLED, PROVENANCE):
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((ROOT / relative).read_bytes())
    else:
        install(ROOT, destination, digest, mode="install", discover=False)


def _overlay(base, proposal):
    for key, value in proposal.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _overlay(base[key], value)
        else:
            base[key] = deepcopy(value)


class AcceptedPolicyProject:
    def __init__(self, base, config, *, cli_assets=False):
        self.root = Path(base) / "accepted-policy"
        if self.root.resolve().is_relative_to(ROOT.resolve()):
            raise AssertionError("Accepted policy fixtures must be outside the code/adopter checkout")
        self.root.mkdir()
        if cli_assets:
            _cli_assets(self.root)
        agentic = self.root / ".agentic"
        agentic.mkdir(exist_ok=True)
        shutil.copytree(ROOT / ".agentic/schemas", agentic / "schemas", dirs_exist_ok=True)
        for name in ("workflow.yaml", "routing.yaml"):
            source = ROOT / ".agentic" / name
            if name == "routing.yaml":
                source = ROOT / ".agentic/defaults/routing.yaml"
            (agentic / name).write_bytes(source.read_bytes())
        self.git("init", "-q", "-b", "main")
        self.accept(config, initial=True)
        if cli_assets:
            verify_installed(self.root)

    def git(self, *args):
        return subprocess.run(["git", "-c", "core.longpaths=true", "-C", str(self.root), *args],
            check=True, capture_output=True, timeout=180,
            env=isolated_git_env(os.environ)).stdout.strip()

    def accept(self, config, *, initial=False):
        # Some CLI unit fixtures deliberately supply a partial configuration.
        # Complete its accepted test policy with shipped, inert fixture values.
        accepted = load(ROOT / ".agentic/examples/PROJECT_CONFIG.yaml")
        _overlay(accepted, config)
        path = self.root / ".agentic/PROJECT_CONFIG.yaml"
        path.write_bytes(canonical(accepted))
        workflow = load(self.root / ".agentic/workflow.yaml")
        contracts = Contracts(self.root / ".agentic/schemas")
        report = inspect_config(accepted, workflow, contracts, project_root=self.root)
        if report["status"] != "ACCEPTED":
            raise AssertionError(report)
        self.git("-c", "core.autocrlf=false", "add", ".agentic")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-qm", "Accepted test policy")
        github = accepted["github"]
        if initial:
            self.git("remote", "add", "origin", github["host"] + "/" + github["repository"] + ".git")
        ref = "refs/remotes/origin/" + github["base_branch"]
        self.git("update-ref", ref, self.git("rev-parse", "HEAD").decode("ascii"))
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", ref)
        with independent_policy_read(self.root):
            self.observation = observe_accepted_owner_policy(
                self.root, accepted, workflow, contracts,
                policy_sha256=report["policy_sha256"])
        if self.observation["status"] != "OBSERVED" or self.observation["execution_authority"]:
            raise AssertionError(self.observation)


def policy_project(case):
    """Reuse the pin within a case, but never across a replacement fixture."""
    fixture = getattr(case, "_accepted_policy_project", None)
    if fixture is None or fixture.root.parent != case.root:
        fixture = case._accepted_policy_project = AcceptedPolicyProject(case.root, case.policy)
    return fixture
