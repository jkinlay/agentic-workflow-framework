"""Legacy digest limits apply to loaded documents, not detached snapshots."""
import contextlib
from copy import deepcopy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import source_only
from agentic.canonical import MAX_DOCUMENT_BYTES, canonical
from agentic.cli import main
from agentic.digest import render
import test_review_policy as fixture

ROOT = Path(__file__).resolve().parents[2]


class DigestSizeCompatibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        case = fixture.Fixture(methodName="runTest")
        case.setUpClass()
        case.setUp()
        cls.gate = case.gate()
        cls.state = fixture.DigestTests.state(case)
        cls.contracts = case.contracts
        case.doCleanups()

    def inputs(self):
        for conclusion in ("NOT_READY", "READY_FOR_OWNER_AUTHORIZATION"):
            for insert_ticket in (False, True):
                for extra in (0, 1):
                    state, gate = deepcopy(self.state), deepcopy(self.gate)
                    gate.update(conclusion=conclusion, residual_risks=[""])
                    if insert_ticket:
                        state.pop("ticket")
                    value = dict(state=state, gate=gate)
                    size = MAX_DOCUMENT_BYTES + extra
                    gate["residual_risks"][0] = "x" * (size - len(canonical(value)))
                    data = canonical(value)
                    self.assertEqual(size, len(data))
                    self.contracts.validate("final-gate", gate)
                    yield conclusion, insert_ticket, extra, value, data

    def expected(self, conclusion, *, audience="owner", serialized=False):
        # Residual risks are not rendered. The unpadded form is the legacy body.
        gate = dict(self.gate, conclusion=conclusion)
        if serialized:
            gate = json.loads(canonical(gate))
        return render(self.state, gate=gate, audience=audience)

    def test_api_keeps_legacy_outputs_at_document_boundary_and_plus_one(self):
        for conclusion, insert_ticket, extra, value, data in self.inputs():
            with self.subTest(conclusion=conclusion, insert_ticket=insert_ticket, extra=extra):
                state = dict(value["state"])
                state.setdefault("ticket", "EX-1")
                for audience in ("owner", "jira", "pr"):
                    self.assertEqual(self.expected(conclusion, audience=audience),
                                     render(state, gate=value["gate"], audience=audience))
                # Canonical detachment must not rewrite the caller's input.
                self.assertEqual(data, canonical(value))

    def test_api_does_not_apply_a_new_size_limit_to_an_individual_gate(self):
        for conclusion in ("NOT_READY", "READY_FOR_OWNER_AUTHORIZATION"):
            for extra in (0, 1):
                gate = dict(deepcopy(self.gate), conclusion=conclusion, residual_risks=[""])
                gate["residual_risks"][0] = "x" * (MAX_DOCUMENT_BYTES + extra - len(canonical(gate)))
                self.assertEqual(MAX_DOCUMENT_BYTES + extra, len(canonical(gate)))
                self.contracts.validate("final-gate", gate)
                with self.subTest(conclusion=conclusion, extra=extra):
                    self.assertEqual(self.expected(conclusion), render(self.state, gate=gate))

    def test_cli_keeps_legacy_file_limit_with_and_without_ticket_insertion(self):
        with tempfile.TemporaryDirectory(prefix="awf-digest-boundary-") as folder:
            path = Path(folder) / "digest.json"
            for conclusion, insert_ticket, extra, value, data in self.inputs():
                path.write_bytes(data)
                stdout, stderr = io.StringIO(), io.StringIO()
                with self.subTest(conclusion=conclusion, insert_ticket=insert_ticket, extra=extra):
                    with patch("agentic.cli.verify_installed", return_value="0" * 64), \
                            contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                        code = main(["--root", str(ROOT), "digest", "--input", str(path),
                                     "--ticket", "EX-1", "--for", "owner"])
                    self.assertEqual(2 if extra else 0, code)
                    if extra:
                        self.assertEqual("", stdout.getvalue())
                        self.assertEqual("REJECTED", json.loads(stderr.getvalue())["status"])
                    else:
                        body = self.expected(conclusion, serialized=True)
                        self.assertEqual(body, stdout.getvalue())
                        from agentic.digest import digest_sha256
                        self.assertEqual(digest_sha256(body), json.loads(stderr.getvalue())["digest_sha256"])


if __name__ == "__main__":
    unittest.main()
