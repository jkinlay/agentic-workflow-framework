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


if __name__ == "__main__":
    unittest.main()
