"""AWF-321: rejected records never retain raw parser or decoder exceptions."""
import io
import json
import logging
from pathlib import Path
import subprocess
import sys
import tempfile
import traceback
import unittest
from unittest.mock import patch
import uuid

import source_only  # noqa: F401
from agentic import ValidationError
from agentic import canonical
from agentic.contracts import Contracts
from agentic import references

ROOT = Path(__file__).resolve().parents[2]


class LoaderDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.token = "gh" + "p_" + "x" * 36
        self.folder = Path(tempfile.gettempdir()) / ("awf321-loaders-" + uuid.uuid4().hex)
        self.folder.mkdir()

    def assert_safe(self, operation, kind):
        stream = io.StringIO()
        logger = logging.Logger("awf321-loader-diagnostics")
        handler = logging.StreamHandler(stream)
        records = []
        handler.addFilter(lambda record: records.append(record) or True)
        logger.addHandler(handler)
        try:
            operation()
        except ValidationError as error:
            logger.exception("Record rejected")
            caught = error
        else:
            self.fail("Expected ValidationError")
        surfaces = {"str": str(caught), "repr": repr(caught),
                    "traceback": "".join(traceback.format_exception(caught)),
                    "logger": stream.getvalue(),
                    "record": logging.Formatter().format(records[0])}
        for surface, rendered in surfaces.items():
            with self.subTest(surface=surface):
                self.assertNotIn(self.token, rendered)
        self.assertIn(kind, str(caught))
        with self.subTest(link="cause"):
            self.assertIsNone(caught.__cause__)
        with self.subTest(link="context"):
            self.assertIsNone(caught.__context__)

    def test_yaml_parser_and_decoder_errors(self):
        for raw in (("observer: !" + self.token + " harmless\n").encode(),
                    ("observer: " + self.token + "\nbroken: [\n").encode(),
                    ("observer: " + self.token).encode() + b"\xff"):
            with self.subTest(raw_kind=raw[-1:]):
                self.assert_safe(lambda: canonical.load_yaml(raw), "YAML")

    def test_json_parser_and_value_errors(self):
        for text, kind in ((json.dumps({"observer": self.token})[:-1], "JSON"),
                           (json.dumps(self.token + "\ud800"), "Unicode"),
                           (self.token + "\ud800", "Unicode"),
                           ("[" * 1100 + json.dumps(self.token) + "]" * 1100, "nesting")):
            with self.subTest(kind=kind, length=len(text)):
                self.assert_safe(lambda: canonical.loads(text), kind)
        with patch("agentic.canonical.json.loads", side_effect=RecursionError(self.token)):
            self.assert_safe(lambda: canonical.loads("{}"), "JSON")

    def test_duplicate_keys_do_not_disclose_credentials(self):
        text = json.dumps(self.token)
        self.assert_safe(lambda: canonical.loads("{" + text + ":1," + text + ":2}"), "Duplicate")
        self.assert_safe(lambda: canonical.load_yaml(
            (self.token + ": 1\n" + self.token + ": 2\n").encode()), "Duplicate")

    def test_unicode_value_does_not_retain_encoding_exception(self):
        self.assert_safe(lambda: canonical.validate_value(self.token + "\ud800"), "Unicode")

    def test_file_load_decode_errors(self):
        for suffix in (".json", ".yaml"):
            path = self.folder / ("invalid" + suffix)
            path.write_bytes(("observer: " + self.token).encode() + b"\xff")
            with self.subTest(suffix=suffix):
                self.assert_safe(lambda: canonical.load(path), "UTF-8" if suffix == ".json" else "YAML")

    def test_yaml_recursion_exception_is_discarded(self):
        with patch("yaml.load", side_effect=RecursionError(self.token)):
            self.assert_safe(lambda: canonical.load_yaml(b"{}"), "YAML")

    def test_timestamp_errors(self):
        self.assert_safe(lambda: canonical.timestamp(self.token), "Timestamp")
        self.assert_safe(lambda: canonical.timestamp("2026-13-01T12:00:00Z"), "timestamp")
        # A format-valid timestamp cannot contain a token; inject a decoder
        # error carrying one to prove its cause and context are discarded too.
        with patch("agentic.canonical.datetime") as decoder:
            decoder.fromisoformat.side_effect = ValueError(self.token)
            self.assert_safe(lambda: canonical.timestamp("2026-12-01T12:00:00Z"), "timestamp")

    def test_schema_loading_discards_parser_and_validator_context(self):
        for raw in (("{\"observer\": " + json.dumps(self.token) + ",").encode(),
                    json.dumps({"type": self.token}).encode()):
            path = self.folder / "invalid.schema.json"
            path.write_bytes(raw)
            with self.subTest(raw_kind=raw[-1:]):
                self.assert_safe(lambda: Contracts(self.folder), "Invalid schema")

    def test_reference_snapshot_discards_raw_context(self):
        with patch("agentic.references.canonical", side_effect=TypeError(self.token)):
            self.assert_safe(lambda: references.snapshot({}), "canonical JSON")

    def test_reference_shape_discards_raw_context(self):
        with patch("agentic.references._contracts") as contracts:
            contracts.return_value.validate.side_effect = ValueError(self.token)
            self.assert_safe(lambda: references.validate({}), "reference-record")

    def test_state_record_decoder_errors(self):
        self.assert_safe(lambda: references.state_digest(
            ("{\"observer\": " + json.dumps(self.token)).encode() + b"\xff"), "UTF-8")
        self.assert_safe(lambda: references.state_digest(
            ("{\"observer\": " + json.dumps(self.token)).encode()), "JSON")

    def test_validate_record_subprocess_stderr(self):
        inputs = [(("observer: !" + self.token + " harmless\n").encode(), ".yaml"),
                  (("observer: " + self.token + "\nbroken: [\n").encode(), ".yaml"),
                  (json.dumps({"observer": self.token})[:-1].encode(), ".json"),
                  (json.dumps(self.token + "\ud800").encode(), ".json"),
                  (("{\"observer\": " + json.dumps(self.token)).encode() + b"\xff", ".json"),
                  (("observer: " + self.token).encode() + b"\xff", ".yaml"),
                  (("[" * 1100 + json.dumps(self.token) + "]" * 1100).encode(), ".json"),
                  (json.dumps({"retrieved_at": self.token}).encode(), ".json"),
                  (json.dumps({"retrieved_at": "2026-13-01T12:00:00Z", "observer": self.token}).encode(), ".json")]
        for number, (raw, suffix) in enumerate(inputs):
            path = self.folder / ("record-" + str(number) + suffix)
            path.write_bytes(raw)
            with self.subTest(number=number, suffix=suffix):
                result = subprocess.run([sys.executable, "-B", str(ROOT / ".agentic/scripts/workflow.py"),
                    "--root", str(ROOT), "validate-record", "reference-record", str(path)],
                    capture_output=True, text=True, timeout=60)
                self.assertEqual(2, result.returncode, result.stderr)
                self.assertEqual("", result.stdout)
                self.assertNotIn(self.token, result.stderr)
                self.assertEqual("REJECTED", json.loads(result.stderr)["status"])

    def test_valid_outputs_are_byte_identical(self):
        expected = b'{"integer":42,"observer":"safe","text":"caf\xc3\xa9","values":[true,null]}'
        yaml = "integer: 42\nobserver: safe\ntext: caf\u00e9\nvalues: [true, null]\n".encode()
        for raw, suffix in ((expected, ".json"), (yaml, ".yaml")):
            path = self.folder / ("valid" + suffix)
            path.write_bytes(raw)
            self.assertEqual(expected, canonical.canonical(canonical.load(path)))
        self.assertEqual(expected, canonical.canonical(canonical.loads(expected.decode())))
        self.assertEqual(expected, canonical.canonical(canonical.load_yaml(yaml)))
        self.assertEqual("2026-12-01T12:00:00+00:00",
                         canonical.timestamp("2026-12-01T12:00:00Z").isoformat())


class ValidationMessageRedactionTests(unittest.TestCase):
    @staticmethod
    def placeholders():
        return ("[REDACTED]", "<redacted>",
                "<redacted-credential> sha256:" + "0123456789ab", "***")

    def test_placeholder_only_authorization_keeps_validation_message_bytes(self):
        from agentic.child_process import sanitize_validation_message
        for placeholder in self.placeholders():
            for scheme in ("", "Bearer ", "Basic ", "token "):
                for suffix in ("", "  ", "\r\nnext safe line"):
                    message = ("HOST_COMMAND_FAILED: gh failed with exit 1; reconcile before retry"
                               " | stderr tail: Authorization: " + scheme + placeholder + suffix)
                    with self.subTest(placeholder=placeholder, scheme=scheme, suffix=suffix):
                        self.assertEqual(message, sanitize_validation_message(message))
                        self.assertEqual(message, str(ValidationError(message)))

    def test_real_authorization_values_still_redact_with_hash(self):
        import hashlib
        from agentic.child_process import sanitize_validation_message
        for placeholder in self.placeholders():
            for value in ("private-value", placeholder + " extra", "extra " + placeholder,
                          placeholder + "x", "x" + placeholder):
                for scheme in ("", "Bearer ", "Basic ", "token "):
                    message = "Rejected header: Authorization: " + scheme + value
                    expected = "<redacted-credential> sha256:" + hashlib.sha256(
                        message.encode()).hexdigest()[:12]
                    with self.subTest(placeholder=placeholder, value=value, scheme=scheme):
                        self.assertEqual(expected, sanitize_validation_message(message))
                        self.assertEqual(expected, str(ValidationError(message)))
        token = "gh" + "p_" + "x" * 36
        message = "Authorization: [REDACTED]\nRejected value: prefix_" + token
        self.assertNotIn(token, sanitize_validation_message(message))
        self.assertIn("<redacted-credential> sha256:", sanitize_validation_message(message))

    def test_bare_token_prose_is_unchanged_outside_cli_span_redaction(self):
        from agentic.child_process import sanitize_validation_message
        for message in ("ticket token budget exhausted",
                        "BUDGET_NOT_READY: UNSUPPORTED_PROVIDER: Claude token enforcement unavailable",
                        "ordinary refusal"):
            self.assertEqual(message, sanitize_validation_message(message))
            self.assertEqual(message, str(ValidationError(message)))

    def test_cli_span_redaction_preserves_surrounding_prose(self):
        import contextlib
        import hashlib
        from agentic.child_process import sanitize_validation_message
        from agentic.cli import main
        for scheme in ("token", "bearer"):
            secret_span = scheme + " " + "private-value"
            message = "safe prefix " + secret_span + "; safe suffix"
            marker = "<redacted-credential> sha256:" + hashlib.sha256(
                secret_span.encode()).hexdigest()[:12]
            expected = "safe prefix " + marker + "; safe suffix"
            with self.subTest(scheme=scheme):
                self.assertEqual(expected, sanitize_validation_message(message, preserve_context=True))
                stdout, stderr = io.StringIO(), io.StringIO()
                with patch("agentic.cli.verify_installed", side_effect=ValidationError(message)), \
                        contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    code = main(["--root", str(ROOT), "validate-record", "reference-record", "unused.json"])
                self.assertEqual(2, code)
                self.assertEqual("", stdout.getvalue())
                result = json.loads(stderr.getvalue())
                self.assertEqual("REJECTED", result["status"])
                self.assertEqual("DIAGNOSTIC_INVALID: " + expected, result["reason"])


class PlaceholderMaskingRegressions(unittest.TestCase):
    @staticmethod
    def placeholders():
        return ("<redacted-credential> sha256:" + "0123456789ab",
                "<redacted-credential>", "<redacted-path>", "<redacted>",
                "[REDACTED]", "***")

    def test_placeholder_only_values_are_byte_identical_at_both_boundaries(self):
        from agentic.child_process import sanitize_validation_message
        for placeholder in self.placeholders():
            for prefix in ("password=", "token=", "Authorization: ",
                           "Authorization: Bearer ", "Authorization: Basic ",
                           "Authorization: token ", "token ", "bearer ", ""):
                message = "GIT_COMMAND_FAILED: safe diagnostic: " + prefix + placeholder
                for span in (False, True):
                    with self.subTest(placeholder=placeholder, prefix=prefix, span=span):
                        self.assertEqual(message, sanitize_validation_message(
                            message, preserve_context=span))
                self.assertEqual(message, str(ValidationError(message)))
        message = ("GIT_COMMAND_FAILED: git status failed with exit 7: "
                   "token=<redacted-credential> <redacted-path>")
        self.assertEqual(message, sanitize_validation_message(message))
        self.assertEqual(message, sanitize_validation_message(message, preserve_context=True))

    def test_real_values_and_mixed_placeholders_still_redact(self):
        import hashlib
        from agentic.child_process import sanitize_validation_message
        for placeholder in self.placeholders():
            for value in ("private-value", "x" + placeholder, placeholder + "x",
                          "extra " + placeholder, placeholder + " extra"):
                for prefix in ("password=", "token=", "Authorization: Bearer "):
                    message = "safe prefix: " + prefix + value
                    expected = "<redacted-credential> sha256:" + hashlib.sha256(
                        message.encode()).hexdigest()[:12]
                    with self.subTest(placeholder=placeholder, value=value, prefix=prefix):
                        self.assertEqual(expected, sanitize_validation_message(message))
                        redacted = sanitize_validation_message(message, preserve_context=True)
                        self.assertTrue(redacted.startswith("safe prefix: "))
                        self.assertNotIn("private-value", redacted)
                        self.assertIn("<redacted-credential> sha256:", redacted)
                        self.assertNotEqual(message, redacted)

    def test_real_multiline_credentials_are_not_hidden_by_placeholder_masking(self):
        from agentic.child_process import sanitize_validation_message
        for prefix in ("password=\n", "token=\n", "Authorization: Bearer\n"):
            for message in (prefix + "private-value",
                            "<redacted-path> " + prefix + "private-value",
                            "token=<redacted>\n" + prefix + "private-value"):
                for span in (False, True):
                    with self.subTest(prefix=prefix, message=message, span=span):
                        self.assertNotIn("private-value", sanitize_validation_message(
                            message, preserve_context=span))

    def test_unmasked_grammar_matches_are_preserved(self):
        from agentic.child_process import sanitize_validation_message
        for value in ('password=""', "Authorization: ", "Authorization: Bearer"):
            for prefix in ("", "<redacted-path> safe context; "):
                for span in (False, True):
                    message = prefix + value
                    with self.subTest(message=message, span=span):
                        self.assertNotEqual(message, sanitize_validation_message(
                            message, preserve_context=span))

    def test_scheme_words_after_or_attached_to_placeholders_are_real_values(self):
        import hashlib
        from agentic.child_process import sanitize_validation_message
        for placeholder in self.placeholders():
            for word in ("Bearer", "Basic", "token"):
                for value in (placeholder + " " + word, placeholder + word, word + placeholder):
                    message = "safe prefix: Authorization: " + value
                    expected = "<redacted-credential> sha256:" + hashlib.sha256(
                        message.encode()).hexdigest()[:12]
                    with self.subTest(placeholder=placeholder, value=value):
                        self.assertEqual(expected, sanitize_validation_message(message))
                        self.assertEqual(expected, str(ValidationError(message)))
                        redacted = sanitize_validation_message(message, preserve_context=True)
                        self.assertNotEqual(message, redacted)
                        self.assertTrue(redacted.startswith("safe prefix: "))

    def test_quoted_placeholder_assignments_preserve_only_placeholder_values(self):
        import hashlib
        from agentic.child_process import sanitize_validation_message
        for placeholder in self.placeholders():
            for quote in ("'", '"'):
                safe = "safe prefix: password=" + quote + placeholder + quote
                for span in (False, True):
                    self.assertEqual(safe, sanitize_validation_message(safe, preserve_context=span))
                other = '"' if quote == "'" else "'"
                for value in (quote + other + placeholder + other + quote,
                              placeholder + " " + quote + quote):
                    message = "safe prefix: password=" + value
                    expected = "<redacted-credential> sha256:" + hashlib.sha256(
                        message.encode()).hexdigest()[:12]
                    with self.subTest(placeholder=placeholder, value=value):
                        self.assertEqual(expected, sanitize_validation_message(message))
                        self.assertEqual(expected, str(ValidationError(message)))
                        redacted = sanitize_validation_message(message, preserve_context=True)
                        self.assertNotEqual(message, redacted)
                        self.assertTrue(redacted.startswith("safe prefix: "))


    def test_uri_userinfo_masks_only_placeholder_values(self):
        import hashlib
        from agentic.child_process import sanitize_validation_message

        def marker(value):
            return "<redacted-credential> sha256:" + hashlib.sha256(value.encode()).hexdigest()[:12]

        for placeholder in self.placeholders():
            for userinfo in (placeholder, placeholder + ":" + placeholder):
                message = "safe prefix: " + "https://" + userinfo + "@" + "example.invalid; safe suffix"
                for span in (False, True):
                    with self.subTest(kind="placeholder-only", placeholder=placeholder, span=span):
                        self.assertEqual(message, sanitize_validation_message(message, preserve_context=span))
                self.assertEqual(message, str(ValidationError(message)))
        # The original URI grammar excludes whitespace in userinfo. The hash
        # placeholder (which contains a space) is covered by quoted assignments.
        for placeholder in self.placeholders()[1:]:
            for userinfo in ("private-left" + placeholder + "private-right",
                             "uri-user:" + placeholder + "private-right",
                             placeholder + ":private-left" + placeholder + "private-right"):
                credential = "https://" + userinfo + "@"
                message = "safe prefix: " + credential + "example.invalid; safe suffix"
                for span in (False, True):
                    expected = ("safe prefix: " + marker(credential) + "example.invalid; safe suffix"
                                if span else marker(message))
                    with self.subTest(kind="real", placeholder=placeholder, span=span, userinfo=userinfo):
                        self.assertEqual(expected, sanitize_validation_message(message, preserve_context=span))
                self.assertEqual(marker(message), str(ValidationError(message)))

    def test_cli_spans_cover_original_mixed_credential_values(self):
        import hashlib
        from agentic.child_process import sanitize_validation_message

        def marker(value):
            return "<redacted-credential> sha256:" + hashlib.sha256(value.encode()).hexdigest()[:12]

        values = ["private-left" + placeholder + "private-right"
                  for placeholder in self.placeholders()[1:]]
        values += [quote + "private-left" + placeholder + "private-right" + quote
                   for placeholder in self.placeholders() for quote in ("'", '"')]
        for value in values:
            credential = "password=" + value
            message = "safe prefix: " + credential + "; safe suffix"
            for span in (False, True):
                expected = "safe prefix: " + marker(credential) + "; safe suffix" if span else marker(message)
                with self.subTest(value=value, span=span):
                    self.assertEqual(expected, sanitize_validation_message(message, preserve_context=span))


class MachineLogCredentialRegressions(unittest.TestCase):
    @staticmethod
    def tokens():
        return tuple("gh" + kind + "_" + "x" * 36 for kind in "pousr") + (
            "github_" + "pat_" + "x" * 22, "s" + "k-" + "x" * 20,
        ) + tuple("xox" + kind + "-" + "x" * 20 for kind in "bpas")

    def retain(self, value):
        from agentic.safeio import Tree, retain_codex_log
        folder = Path(tempfile.gettempdir()) / ("awf321-machine-" + uuid.uuid4().hex)
        folder.mkdir()
        raw = (json.dumps({"value": value}) + "\n").encode()
        with Tree(folder) as tree:
            retain_codex_log(tree, "evidence.jsonl", raw, b"", maximum=4096)
        self.assertEqual(raw, (folder / "evidence.jsonl").read_bytes())

    def test_benign_words_pass_detector_and_codex_retention(self):
        from agentic.child_process import contains_machine_log_credentials
        for value in ("highs_and_lows", "weighs_x", "risk-tiers-and-closeout-review",
                      "task-0123456789abcdef0123"):
            with self.subTest(value=value):
                self.assertFalse(contains_machine_log_credentials(value))
                self.retain(value)

    def test_real_tokens_after_separators_are_refused(self):
        from agentic.child_process import contains_machine_log_credentials
        for token in self.tokens():
            for separator in ("", "_", "-", ".", "/", ":", " ", "\t", "\n", "a", "7"):
                if token.startswith("s" + "k-") and separator in ("a", "7"):
                    continue
                value = ("prefix" + separator if separator else "") + token
                with self.subTest(format=token[:4], separator=separator):
                    self.assertTrue(contains_machine_log_credentials(value))
                    with self.assertRaisesRegex(ValidationError, "^CODEX_LOG_CREDENTIAL$"):
                        self.retain(value)

    def test_minimum_body_lengths_and_sk_alphanumeric_boundary(self):
        from agentic.child_process import contains_machine_log_credentials
        for token in self.tokens():
            with self.subTest(format=token[:4]):
                self.assertFalse(contains_machine_log_credentials("a" + token[:-1]))
                self.retain("a" + token[:-1])
                if token.startswith("s" + "k-"):
                    self.assertFalse(contains_machine_log_credentials(token[:-1]))
                    self.retain(token[:-1])
                else:
                    self.assertTrue(contains_machine_log_credentials(token[:-1]))
                    with self.assertRaisesRegex(ValidationError, "^CODEX_LOG_CREDENTIAL$"):
                        self.retain(token[:-1])
        for prefix in ("a", "Z", "0", "7"):
            value = prefix + "s" + "k-" + "x" * 36
            self.assertFalse(contains_machine_log_credentials(value))
            self.retain(value)


if __name__ == "__main__":
    unittest.main()
