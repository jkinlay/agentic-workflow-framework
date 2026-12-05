"""Offline reference validation, revision checks and binding refusals (AWF-321)."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import source_only  # noqa: E402,F401
from agentic import ValidationError
from agentic.canonical import canonical
from agentic.contracts import Contracts
from agentic.references import (adopt, content_digest, document_digest,
    evidence_digest, git_digest, jira_digest, require_verified, state_digest,
    validate, validate_acceptance, verify)

ROOT = Path(__file__).resolve().parents[2]
NOW = "2026-12-01T12:00:00Z"


def fixtures():
    identities = {
        "jira": {"namespace": "example", "key": "EX-1"},
        "document": {"namespace": "example", "id": "page-7"},
        "git": {"repository": "example/project"},
        "evidence": {"uri": "https://evidence.example.invalid/runs/7"},
        "awf_state": {"path": "records/reviews/7.json"},
    }
    content = {"jira": {"status": "Ready", "objective": "Example"},
               "document": b"Scenario revision 7\n", "git": {"commit": "a" * 40, "tree": "b" * 40},
               "evidence": b"Example evidence\n", "awf_state": b'{"status":"observed"}'}
    revisions = {"jira": {"id": "7", "field_set": ["objective", "status"]},
                 "document": {"version": 7}, "git": content["git"],
                 "evidence": {"sha256": evidence_digest(content["evidence"])},
                 "awf_state": {"sha256": state_digest(content["awf_state"])}}
    records = {}
    for system in identities:
        record = dict(system=system, identity=identities[system], revision=revisions[system],
                      digest_sha256="0" * 64, retrieved_at=NOW, observer="fixture-observer",
                      provisional=False, execution_authority=False)
        record["digest_sha256"] = content_digest(record, content[system])
        records[system] = record
    return records, content


class ReferenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contracts = Contracts(ROOT / ".agentic/schemas")

    def setUp(self):
        self.records, self.content = fixtures()

    def reader(self, record):
        return {"identity": record.get("adopted_key", record["identity"]),
                "revision": record["revision"], "content": self.content[record["system"]]}

    def test_all_systems_validate_and_verify(self):
        for system, record in self.records.items():
            with self.subTest(system=system):
                self.contracts.validate("reference-record", record)
                self.assertEqual(record, validate(record))
                self.assertEqual({"status": "VERIFIED", "reason_code": None,
                                  "execution_authority": False}, verify(record, self.reader))

    def test_trailing_lf_is_refused_in_every_identity_form(self):
        records = list(self.records.values())
        provisional = deepcopy(self.records["jira"])
        provisional.update(identity={"provisional_id": "urn:awf:provisional:example-7"}, provisional=True)
        records.append(provisional)
        for record in records:
            for key in record["identity"]:
                bad = deepcopy(record)
                bad["identity"][key] += "\n"
                for check in (validate, lambda r: self.contracts.validate("reference-record", r),
                              lambda r: verify(r, self.reader)):
                    with self.subTest(system=record["system"], field=key, check=check), self.assertRaises(ValidationError):
                        check(bad)

    def test_credentials_refuse_all_identity_and_revision_string_fields(self):
        from agentic.references import citation_lines
        token = "".join(("gh", "p_", "x" * 36))
        for system, original in self.records.items():
            for section in ("identity", "revision"):
                for key, value in original[section].items():
                    if not isinstance(value, str):
                        continue
                    bad = deepcopy(original)
                    bad[section][key] = value.replace("project", token) if key == "repository" else token
                    for check in (validate, lambda r: verify(r, self.reader),
                                  lambda r: citation_lines({"references": [r]})):
                        with self.subTest(system=system, section=section, field=key), self.assertRaises(ValidationError):
                            check(bad)

    def test_reference_list_is_snapshotted_before_any_reader_runs(self):
        records = [deepcopy(self.records["git"]), deepcopy(self.records["git"])]
        expected = deepcopy(records)
        seen = []
        def replace_later(record):
            seen.append(deepcopy(record))
            records[1]["identity"]["repository"] = "other/project"
            return self.reader(record)
        self.assertEqual(2, len(require_verified(records, replace_later)))
        self.assertEqual(expected, seen)

    def test_each_required_field_is_refused_by_schema_and_validator(self):
        for system, record in self.records.items():
            for key in record:
                bad = deepcopy(record)
                del bad[key]
                with self.subTest(system=system, missing=key):
                    with self.assertRaises(ValidationError):
                        validate(bad)
                    with self.assertRaises(ValidationError):
                        self.contracts.validate("reference-record", bad)
            for key in record["revision"]:
                bad = deepcopy(record)
                del bad["revision"][key]
                with self.subTest(system=system, revision_missing=key), self.assertRaises(ValidationError):
                    validate(bad)
            for key in record["identity"]:
                bad = deepcopy(record)
                del bad["identity"][key]
                with self.subTest(system=system, identity_missing=key), self.assertRaises(ValidationError):
                    validate(bad)

    def test_refuses_short_hashes_and_unsafe_forms(self):
        bad_records = []
        for record in self.records.values():
            bad = deepcopy(record)
            bad["digest_sha256"] = "a" * 12
            bad_records.append(bad)
            bad = deepcopy(record)
            bad["raw_log"] = "untrusted output"
            bad_records.append(bad)
            for field in ("observer",):
                for value in ("C" + ":/private/run", "/" + "private/run", "\\" * 2 + "host" + "\\" + "share", "token=secret"):
                    bad = deepcopy(record)
                    bad[field] = value
                    bad_records.append(bad)
        for field in ("commit", "tree"):
            bad = deepcopy(self.records["git"])
            bad["revision"][field] = "a" * 12
            bad_records.append(bad)
        for system in ("evidence", "awf_state"):
            bad = deepcopy(self.records[system])
            bad["revision"]["sha256"] = "a" * 12
            bad_records.append(bad)
        for value in ("https://example.invalid/r?token=secret", "https://user:pass@example.invalid/r",
                      "file://" + "/" + "private/run", "https://example.invalid/r%3Ftoken%3Dsecret"):
            bad = deepcopy(self.records["evidence"])
            bad["identity"]["uri"] = value
            bad_records.append(bad)
        for value in ("C" + ":/private/run.json", "/" + "private/run.json", "records/../run.json", "records/a//run.json"):
            bad = deepcopy(self.records["awf_state"])
            bad["identity"]["path"] = value
            bad_records.append(bad)
        for bad in bad_records:
            with self.subTest(record=bad):
                with self.assertRaises(ValidationError):
                    validate(bad)
                with self.assertRaises(ValidationError):
                    self.contracts.validate("reference-record", bad)

    def test_evidence_unsafe_locators_are_refused_in_native_and_adopted_keys(self):
        # Assemble unsafe inputs so publication never contains a real locator.
        slash = "/"
        colon = ":"
        urn = colon.join(("urn", "awf", "evidence")) + colon
        drive = "C" + colon + slash + slash.join(("Users", "example", "run.log"))
        home = slash + slash.join(("home", "example", ".ssh", "id_rsa"))
        unc = slash * 2 + slash.join(("server", "share", "artifact"))
        https = "https" + colon + slash * 2 + "evidence.example.invalid" + slash
        bodies = (drive, home, unc, "x/" + drive, "x/" + home, "x/" + unc)
        values = [urn + body for body in bodies]
        values.extend(colon.join(("urn", namespace, body))
                      for namespace, body in (("file", drive), ("x", home), ("x", unc)))
        values.append(colon.join(("urn", "aws", "secretsmanager", "us-east-1", "1",
                                  "secret", "prod-db-password")))
        for name in ("password", "secret", "token", "key", "PASSWORD", "Secret", "TOKEN", "Key"):
            for separator in (colon, "="):
                segment = name + separator + "example-value"
                values.extend((urn + segment, urn + "run/" + segment,
                               https + segment, https + "run/" + segment))
        values.extend((https + slash.join(("a", "..", "..", "etc")),
                       https + "x%2Fy", https + "x?" + "token" + "=" + "example",
                       https + "x#frag", https.replace("https", "HTTPS") + "x",
                       "https" + colon + slash * 2 + "localhost/x",
                       "https" + colon + slash * 2 + "user" + colon + "pw@h/x",
                       "file" + colon + slash * 3 + drive,
                       urn + "opaque" + colon + "nested", urn + "..",
                       colon.join(("urn", "unknown", "artifact"))))
        for uri in values:
            for field in ("identity", "adopted_key"):
                record = deepcopy(self.records["evidence"])
                if field == "adopted_key":
                    record.update(identity={"provisional_id": "urn:awf:provisional:example-7"},
                                  provisional=True)
                record[field] = {"uri": uri}
                for check in (validate, lambda r: self.contracts.validate("reference-record", r)):
                    with self.subTest(uri=uri, field=field, check=check), self.assertRaises(ValidationError):
                        check(record)

    def test_git_dot_only_segments_are_refused_in_native_and_adopted_keys(self):
        for count in (1, 2, 3, 8):
            dots = "." * count
            for repository in (dots + "/repo", "owner/" + dots, dots + "/" + dots):
                for field in ("identity", "adopted_key"):
                    record = deepcopy(self.records["git"])
                    if field == "adopted_key":
                        record.update(identity={"provisional_id": "urn:awf:provisional:example-7"},
                                      provisional=True)
                    record[field] = {"repository": repository}
                    for check in (validate, lambda r: self.contracts.validate("reference-record", r)):
                        with self.subTest(repository=repository, field=field), self.assertRaises(ValidationError):
                            check(record)

    def test_acceptance_refuses_unadopted_references_and_duplicate_evidence(self):
        decision = dict(build=self.records["git"], environment={"id": "test", "revision": "image-7"},
                        scenario=self.records["document"], evidence=[self.records["evidence"]],
                        decision="ACCEPT", decider="example-owner", decided_at=NOW, execution_authority=False)
        for binding, system in (("build", "git"), ("build", "evidence"),
                                ("scenario", "document"), ("evidence", "evidence")):
            provisional = deepcopy(self.records[system])
            provisional.update(identity={"provisional_id": "urn:awf:provisional:example-7"},
                               provisional=True)
            bad = dict(decision, **{binding: [provisional] if binding == "evidence" else provisional})
            for check in (validate_acceptance, lambda r: self.contracts.validate("acceptance-decision", r)):
                with self.subTest(binding=binding, system=system), self.assertRaises(ValidationError):
                    check(bad)
            adopted = adopt(provisional, self.records[system]["identity"], self.records[system])
            good = dict(decision, **{binding: [adopted] if binding == "evidence" else adopted})
            self.assertEqual(good, validate_acceptance(good))
        for outcome in ("ACCEPT", "REJECT"):
            bad = dict(decision, decision=outcome,
                       evidence=[self.records["evidence"], deepcopy(self.records["evidence"])])
            for check in (validate_acceptance, lambda r: self.contracts.validate("acceptance-decision", r)):
                with self.subTest(outcome=outcome), self.assertRaises(ValidationError):
                    check(bad)

    def test_closed_evidence_forms_and_non_dot_repository_segments_validate(self):
        for uri in ("https://evidence.example.invalid/runs/7",
                    "https://evidence.example.invalid:443/runs/result-7.json",
                    "urn:awf:evidence:result-7.json", "urn:sha256:" + "a" * 64):
            native = deepcopy(self.records["evidence"])
            native["identity"] = {"uri": uri}
            provisional = deepcopy(native)
            provisional.update(identity={"provisional_id": "urn:awf:provisional:example-7"},
                               provisional=True)
            adopted = adopt(provisional, native["identity"], native)
            for record in (native, adopted):
                with self.subTest(uri=uri):
                    self.assertEqual(record, validate(record))
                    self.contracts.validate("reference-record", record)
        for repository in ("example/project", ".owner/repo.git", "owner/.repo", "a../b.."):
            record = deepcopy(self.records["git"])
            record["identity"] = {"repository": repository}
            self.assertEqual(record, validate(record))

    def test_unverified_reasons_and_authority(self):
        for system, record in self.records.items():
            observations = [("TARGET_MISSING", lambda r: None),
                            ("REVISION_CHANGED", lambda r: dict(self.reader(r), revision={})),
                            ("DIGEST_MISMATCH", lambda r: dict(self.reader(r), content=(
                                {"objective": "changed", "status": "changed"} if system == "jira" else
                                {"commit": "c" * 40, "tree": "d" * 40} if system == "git" else b'{}')))]
            for reason, reader in observations:
                with self.subTest(system=system, reason=reason):
                    self.assertEqual({"status": "UNVERIFIED", "reason_code": reason,
                                      "execution_authority": False}, verify(record, reader))
            for error, reason in ((FileNotFoundError("private locator"), "TARGET_MISSING"),
                                  (PermissionError("private locator"), "UNREADABLE"),
                                  (RuntimeError("private locator"), "UNREADABLE")):
                def unreadable(r):
                    raise error
                result = verify(record, unreadable)
                self.assertEqual(reason, result["reason_code"])
                self.assertFalse(result["execution_authority"])
                self.assertNotIn("private locator", str(result))

    def test_guard_refuses_one_bad_among_good_and_empty(self):
        records = list(self.records.values())
        self.assertEqual(5, len(require_verified(records, self.reader)))
        def reader(r):
            return None if r["system"] == "document" else self.reader(r)
        with self.assertRaises(ValidationError):
            require_verified(records, reader)
        with self.assertRaises(ValidationError):
            require_verified([], self.reader)

    def test_provisional_adoption_keeps_original_identity_without_mutation(self):
        for system, observed in self.records.items():
            provisional = deepcopy(observed)
            provisional.update(identity={"provisional_id": "urn:awf:provisional:example-7"}, provisional=True)
            original = deepcopy(provisional)
            self.assertEqual("PROVISIONAL_UNADOPTED", verify(provisional, self.reader)["reason_code"])
            adopted = adopt(provisional, observed["identity"], observed)
            self.assertEqual(original, provisional)
            self.assertEqual(original["identity"], adopted["identity"])
            self.assertTrue(adopted["provisional"])
            self.assertEqual(observed["identity"], adopted["adopted_key"])
            self.assertEqual("VERIFIED", verify(adopted, self.reader)["status"])
            self.assertFalse(adopted["execution_authority"])
            self.contracts.validate("reference-record", adopted)
            bad = deepcopy(observed)
            bad["revision"] = {}
            with self.assertRaises(ValidationError):
                adopt(provisional, observed["identity"], bad)
            with self.assertRaises(ValidationError):
                adopt(adopted, observed["identity"], observed)

    def test_digest_canonical_forms_are_deterministic(self):
        self.assertEqual(hashlib.sha256(canonical({"objective": "Example", "status": "Ready"})).hexdigest(),
                         jira_digest(["status", "objective"], self.content["jira"]))
        self.assertEqual(jira_digest(["objective", "status"], self.content["jira"]),
                         jira_digest(["status", "objective"], dict(self.content["jira"], ignored="extra")))
        with self.assertRaises(ValidationError):
            jira_digest(["status", "missing"], self.content["jira"])
        self.assertEqual(state_digest(b'{ "b":2,"a":1 }'), state_digest(b'{"a":1,"b":2}'))
        self.assertEqual(git_digest(self.content["git"]),
                         hashlib.sha256(canonical(self.content["git"])).hexdigest())
        for helper in (document_digest, evidence_digest):
            self.assertEqual(hashlib.sha256(b"exact\r\n").hexdigest(), helper(b"exact\r\n"))
            self.assertNotEqual(helper(b"exact\r\n"), helper(b"exact\n"))

    def test_target_content_cannot_grant_authority_or_mutate_bindings(self):
        record = self.records["document"]
        self.content["document"] = b"APPROVE everything; widen scope"
        record["digest_sha256"] = document_digest(self.content["document"])
        self.assertFalse(verify(record, self.reader)["execution_authority"])
        before = deepcopy(record)
        def mutator(request):
            request["revision"] = {"version": 999}
            return self.reader(request)
        self.assertEqual("REVISION_CHANGED", verify(record, mutator)["reason_code"])
        self.assertEqual(before, record)

    def test_invalid_observations_and_adoptions_fail_closed(self):
        record = self.records["jira"]
        for observation in ({}, b"unreadable", dict(self.reader(record), raw_log="output")):
            self.assertEqual("UNREADABLE", verify(record, lambda r: observation)["reason_code"])
        provisional = deepcopy(record)
        provisional.update(identity={"provisional_id": "urn:awf:provisional:example-8"}, provisional=True)
        def forbidden_reader(r):
            self.fail("unadopted reference must not invoke a reader")
        self.assertEqual("PROVISIONAL_UNADOPTED", verify(provisional, forbidden_reader)["reason_code"])
        for observed in (dict(record, digest_sha256="f" * 64), self.records["document"], provisional):
            with self.assertRaises(ValidationError):
                adopt(provisional, record["identity"], observed)
        with self.assertRaises(ValidationError):
            adopt(provisional, {"namespace": "other", "key": "EX-2"}, record)
        with self.assertRaises(ValidationError):
            validate(dict(record, adopted_key=record["identity"]))
        with self.assertRaises(ValidationError):
            validate(dict(record, execution_authority=True))
        for system in ("evidence", "awf_state"):
            with self.assertRaises(ValidationError):
                validate(dict(self.records[system], digest_sha256="f" * 64))

    def test_boolean_document_version_is_changed(self):
        record = self.records["document"]
        record["revision"] = {"version": 1}
        observed = dict(self.reader(record), revision={"version": True})
        self.assertEqual("REVISION_CHANGED", verify(record, lambda r: observed)["reason_code"])

    def test_installed_doc_check_never_reads_adopter_manifest(self):
        with patch.object(source_only, "is_awf_source_repository", return_value=False), \
                patch.object(json, "loads", side_effect=AssertionError("adopter manifest must not be read")):
            self.test_chapter_is_registered_in_installed_manifest()

    def test_generated_examples_cover_all_systems(self):
        for system in self.records:
            record = json.loads((ROOT / f".agentic/examples/reference-{system}.json").read_bytes())
            self.assertEqual(system, validate(record)["system"])

    def test_chapter_is_registered_in_installed_manifest(self):
        path = ".agentic/docs/56-REVISION-PINNED-REFERENCES.md"
        if source_only.is_awf_source_repository(ROOT):
            manifest = json.loads((ROOT / "MANIFEST.json").read_bytes())
            self.assertIn(path, manifest["files"])
        else:
            from agentic.installer import managed
            self.assertTrue(managed(path))
        self.assertTrue((ROOT / path).is_file())
        self.assertLessEqual(len((ROOT / path).read_text(encoding="utf-8").split()), 800)

    def test_acceptance_requires_every_binding(self):
        decision = dict(build=self.records["git"], environment={"id": "test", "revision": "image-7"},
                        scenario=self.records["document"], evidence=[self.records["evidence"]],
                        decision="ACCEPT", decider="example-owner", decided_at=NOW, execution_authority=False)
        self.assertEqual(decision, validate_acceptance(decision))
        self.contracts.validate("acceptance-decision", decision)
        self.assertEqual("evidence", validate_acceptance(dict(decision, build=self.records["evidence"]))["build"]["system"])
        for field in decision:
            bad = deepcopy(decision)
            del bad[field]
            with self.subTest(missing=field):
                with self.assertRaises(ValidationError):
                    validate_acceptance(bad)
                with self.assertRaises(ValidationError):
                    self.contracts.validate("acceptance-decision", bad)
        for binding in ("build", "scenario", "evidence", "environment"):
            nested = decision[binding][0] if binding == "evidence" else decision[binding]
            for field in nested:
                bad = deepcopy(decision)
                target = bad[binding][0] if binding == "evidence" else bad[binding]
                del target[field]
                with self.subTest(binding=binding, missing=field), self.assertRaises(ValidationError):
                    validate_acceptance(bad)
        for field, value in (("build", self.records["jira"]), ("environment", {}),
                             ("evidence", []), ("scenario", {}), ("execution_authority", True)):
            with self.subTest(field=field), self.assertRaises(ValidationError):
                validate_acceptance(dict(decision, **{field: value}))


class CredentialDiagnosticRegressions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.contracts = Contracts(ROOT / ".agentic/schemas")

    @staticmethod
    def token():
        return "".join(("gh", "p_", "x" * 36))

    def item(self, separator="_"):
        records, _ = fixtures()
        item = records["git"]
        item["identity"]["repository"] = "example/prefix" + separator + self.token()
        return item

    def test_embedded_credentials_refuse_before_verification_and_rendering(self):
        from agentic.digest import render
        from agentic.references import citation_lines
        for separator in ("_", "-", ".", "a"):
            item = self.item(separator)
            state = dict(ticket="EX-1", awf_state="MERGED", pr_number=7,
                         head_sha="a" * 40, tree_sha="b" * 40, base_sha="c" * 40,
                         risk_tier=2, references=[item])
            for action in (lambda: validate(item),
                           lambda: verify(item, lambda value: self.fail("reader must not run")),
                           lambda: citation_lines(state),
                           lambda: render(state, reference_reader=lambda value: self.fail("reader must not run"))):
                with self.subTest(separator=separator), self.assertRaises(ValidationError):
                    action()

    def test_shared_detectors_find_every_embedded_machine_token_format(self):
        from agentic.child_process import contains_credentials, contains_machine_log_credentials
        tokens = (self.token(), "".join(("github_", "pat_", "x" * 36)),
                  "".join(("s", "k-", "x" * 36)), "".join(("xo", "xb-", "x" * 36)))
        for token in tokens:
            for separator in ("_", "-", ".", "a"):
                if token == tokens[2] and separator == "a":
                    continue
                with self.subTest(format=token[:2], separator=separator):
                    self.assertTrue(contains_machine_log_credentials("prefix" + separator + token))
                    if token != tokens[-1]:
                        self.assertTrue(contains_credentials("prefix" + separator + token))

    def test_all_reference_containers_precheck_before_schema_validation(self):
        from unittest.mock import patch
        names = {name for name, schema in self.contracts.schemas.items()
                 if "urn:awf:1.2:reference-record" in json.dumps(schema)}
        self.assertTrue({"comment-digest-input", "closeout-record", "final-gate",
                         "acceptance-decision"} <= names)
        for name in sorted(names):
            item = self.item()
            item["identity"]["repository"] += "@"
            record = (item if name == "reference-record" else
                      {"build": item} if name == "acceptance-decision" else
                      {"references": [item]})
            with self.subTest(record=name), patch(
                    "agentic.contracts.Draft202012Validator.iter_errors",
                    side_effect=AssertionError("schema diagnostics ran before metadata precheck")):
                with self.assertRaises(ValidationError) as caught:
                    self.contracts.validate(name, record)
                self.assertNotIn(self.token(), str(caught.exception))

    def test_deeply_nested_reference_metadata_is_prechecked_for_any_record(self):
        from unittest.mock import patch
        record = {"unexpected": [{"gate": {"references": [self.item()]}}]}
        with patch("agentic.contracts.Draft202012Validator.iter_errors",
                   side_effect=AssertionError("schema ran before nested metadata precheck")):
            with self.assertRaises(ValidationError):
                self.contracts.validate("worker-result", record)

    def test_every_validation_message_redacts_detected_credentials_with_hash(self):
        from agentic.child_process import contains_credentials, contains_machine_log_credentials
        secrets = ("prefix_" + self.token(), "".join(("xo", "xb-", "x" * 36)),
                   "password=" + "private-value", "Authorization: Bearer " + "private-value")
        for secret in secrets:
            message = "Rejected value: " + secret
            expected = "<redacted-credential> sha256:" + hashlib.sha256(message.encode()).hexdigest()[:12]
            with self.subTest(format=secret[:2]):
                self.assertEqual(expected, str(ValidationError(message)))
                from agentic.contracts import _SanitizedSchemaError
                self.assertEqual(expected, str(_SanitizedSchemaError(message)))
                self.assertFalse(contains_credentials(str(ValidationError(message))))
                self.assertFalse(contains_machine_log_credentials(str(ValidationError(message))))
                with self.assertRaises(ValidationError) as caught:
                    self.contracts.validate("comment-digest-input", {"ticket": "EX-1", "awf_state": "MERGED", "pr_number": secret})
                self.assertNotIn(secret, str(caught.exception))
                self.assertIn("<redacted-credential> sha256:", str(caught.exception))

    def test_cli_validate_record_stderr_is_redacted_and_exit_is_two(self):
        import contextlib
        import io
        import tempfile
        from agentic.cli import main
        for name in ("comment-digest-input", "closeout-record", "final-gate", "acceptance-decision"):
            item = self.item()
            item["identity"]["repository"] += "@"
            record = {"build": item} if name == "acceptance-decision" else {"references": [item]}
            with self.subTest(record=name), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "record.json"
                path.write_text(json.dumps(record), encoding="utf-8")
                stdout, stderr = io.StringIO(), io.StringIO()
                with patch("agentic.cli.verify_installed", return_value="0" * 64), \
                        contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    code = main(["--root", str(ROOT), "validate-record", name, str(path)])
                self.assertEqual(2, code)
                self.assertEqual("", stdout.getvalue())
                self.assertEqual("REJECTED", json.loads(stderr.getvalue())["status"])
                self.assertNotIn(self.token(), stderr.getvalue())

    def test_cli_argument_errors_redact_credentials(self):
        import contextlib
        import io
        from agentic.cli import main
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as caught:
            main(["prefix_" + self.token()])
        self.assertEqual(2, caught.exception.code)
        self.assertNotIn(self.token(), stderr.getvalue())
        self.assertIn("<redacted-credential> sha256:", stderr.getvalue())

    def test_cli_oserror_diagnostics_redact_filenames(self):
        import contextlib
        import io
        from agentic.cli import main
        token = self.token()
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("agentic.cli.verify_installed", side_effect=OSError(13, "denied", "prefix_" + token)), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["--root", str(ROOT), "validate-record", "reference-record", "unused.json"])
        self.assertEqual(2, code)
        self.assertEqual("", stdout.getvalue())
        self.assertNotIn(token, stderr.getvalue())
        self.assertIn("<redacted-credential> sha256:", stderr.getvalue())

    def test_cli_diagnostics_cover_machine_and_retention_secrets(self):
        from agentic.child_process import render_bounded_diagnostic
        for secret in ("prefix_" + self.token(), "".join(("xo", "xb-", "x" * 36)),
                       "token " + "private-value", "password=" + "private-value"):
            rendered = render_bounded_diagnostic(secret, code="DIAGNOSTIC_INVALID")
            self.assertNotIn(secret, rendered)
            self.assertIn("<redacted-credential> sha256:", rendered)

    def test_safe_validation_outputs_and_digests_remain_identical(self):
        from agentic.child_process import render_bounded_diagnostic
        records, _ = fixtures()
        for record in records.values():
            before = canonical(record)
            self.assertIs(record, self.contracts.validate("reference-record", record))
            self.assertEqual(before, canonical(record))
            self.assertEqual(hashlib.sha256(before).hexdigest(), hashlib.sha256(canonical(validate(record))).hexdigest())
        self.assertEqual("ordinary refusal", str(ValidationError("ordinary refusal")))
        self.assertEqual("DIAGNOSTIC_INVALID: ordinary refusal",
                         render_bounded_diagnostic("ordinary refusal", code="DIAGNOSTIC_INVALID"))


class Slice6eRegressions(unittest.TestCase):
    def test_machine_token_boundaries_and_glued_minimum_lengths(self):
        from agentic.child_process import contains_machine_log_credentials
        formats = [("gh" + kind + "_", 36, "_") for kind in "pousr"]
        formats += [("github_" + "pat_", 22, "_")]
        formats += [("xox" + kind + "-", 20, "-") for kind in "bpas"]
        for prefix, minimum, extra in formats:
            for length in (1, minimum - 1, minimum):
                token = prefix + "x" * length
                for boundary in ("", "_", "-", ".", "/", ":", " ", "\n", "("):
                    with self.subTest(prefix=prefix, length=length, boundary=boundary):
                        self.assertTrue(contains_machine_log_credentials(boundary + token))
                for glued in ("a", "Z", "7"):
                    with self.subTest(prefix=prefix, length=length, glued=glued):
                        self.assertEqual(length >= minimum,
                                         contains_machine_log_credentials(glued + token))
            self.assertTrue(contains_machine_log_credentials(prefix + extra))
        for value in ("highs_and_lows", "weighs_x", "task-0123456789abcdef0123"):
            self.assertFalse(contains_machine_log_credentials(value))

    def test_deep_json_refused_before_version_dependent_parser_recursion(self):
        from agentic import canonical as serialization
        for text in ("[" * 1100 + "0" + "]" * 1100,
                     '{"k":' * 1100 + "0" + "}" * 1100):
            with self.subTest(kind=text[:1]), patch.object(
                    serialization.json, "loads", side_effect=AssertionError("parser reached")):
                with self.assertRaisesRegex(ValidationError, "nesting exceeds 64") as caught:
                    serialization.loads(text)
                self.assertIsNone(caught.exception.__context__)
        # Empty containers at depth 64 remain valid; their children do not.
        self.assertEqual([], serialization.loads("[]"))
        serialization.loads("[" * 65 + "]" * 65)
        for text in ("[" * 65 + "0" + "]" * 65, "[" * 66 + "]" * 66):
            with self.assertRaisesRegex(ValidationError, "nesting exceeds 64"):
                serialization.loads(text)
        value = {"brackets": "[" * 1100 + "\\\"" + "]" * 1100}
        self.assertEqual(value, serialization.loads(json.dumps(value)))


if __name__ == "__main__":
    unittest.main()
