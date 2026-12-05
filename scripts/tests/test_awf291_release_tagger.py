"""AWF-291: pin release taggers and scan the complete stored tag object."""
from contextlib import ExitStack, nullcontext, redirect_stderr, redirect_stdout
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("awf291_publisher", ROOT / "scripts/publish_release.py")
publisher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(publisher)

# Synthetic non-contact release identity; changes require publication review.
REVIEWED_IDENTITY = b"AWF Release <release@awf.invalid>"
PERSONAL_NAME = "Synthetic Personal Operator"
PERSONAL_EMAIL = "personal-operator" + "@" + "example.invalid"


class ReleaseTaggerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.gettempdir()) / ("awf291-" + uuid.uuid4().hex)
        self.root.mkdir()
        self.repository = self.root / "repository"
        self.repository.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", PERSONAL_NAME)
        self.git("config", "user.email", PERSONAL_EMAIL)
        tree = publisher.git_run(self.repository, "hash-object", "-w", "-t", "tree", "--stdin",
                                 text=False, input_data=b"").stdout.decode().strip()
        self.commit = publisher.git_run(self.repository, "-c", "commit.gpgSign=false",
                                        "commit-tree", tree, text=False,
                                        input_data=b"Synthetic fixture\n").stdout.decode().strip()
        self.tag = "v0.0.1"
        self.message = b"Synthetic release\n"

    def git(self, *arguments):
        return publisher.git(self.repository, *arguments).strip()

    def raw_tag(self, identity=REVIEWED_IDENTITY, message=None):
        return (b"object " + self.commit.encode() + b"\ntype commit\ntag " + self.tag.encode()
                + b"\ntagger " + identity + b" 1790000000 +0000\n\n"
                + (self.message if message is None else message))

    def check_raw(self, raw, message=None):
        with patch.object(publisher, "git_run", return_value=SimpleNamespace(stdout=raw)):
            return publisher.checked_tag_object(
                self.repository, self.tag, self.commit,
                self.message if message is None else message)

    def publish_fixture(self, *, corrupt_tagger=False):
        source = self.root / "source"
        source.mkdir()
        (source / "VERSION").write_text("0.0.1\n", encoding="utf-8")
        (source / "CHANGELOG.md").write_text("## 0.0.1\nSynthetic release.\n", encoding="utf-8")
        self.output = self.root / "output"

        def build(_source, output, _epoch, _modes):
            output.mkdir()
            asset = output / "synthetic.zip"
            asset.write_bytes(b"synthetic test asset")
            return [asset], {"manifest_sha256": "a" * 64}

        original_run = publisher.run
        original_git_run = publisher.git_run

        def run(command, **kwargs):
            if command[0] == "synthetic-gh":
                return SimpleNamespace(stdout=b"", stderr=b"", returncode=0)
            return original_run(command, **kwargs)

        def git_run(repository, *arguments, **kwargs):
            result = original_git_run(repository, *arguments, **kwargs)
            if corrupt_tagger and arguments[:2] == ("cat-file", "tag"):
                result.stdout = result.stdout.replace(REVIEWED_IDENTITY,
                                                      PERSONAL_NAME.encode() + b" <"
                                                      + PERSONAL_EMAIL.encode() + b">")
            return result

        with ExitStack() as stack:
            for name, value in (
                ("source_report", {"problems": [], "commit": self.commit}),
                ("materialize_commit", source), ("verify_windows_check", {}),
                ("validation_checkout", nullcontext(self.repository)),
                ("publication_scan_base", ("v0.0.0", self.commit)),
                ("run_publication_scan", {"status": "PASS"}),
                ("origin_repository", "github.com/example/release"),
                ("origin_push_url", "https://github.com/example/release.git"),
                ("_release_tag_push_plan", object()), ("verify_draft_assets", None),
            ):
                stack.enter_context(patch.object(publisher, name, return_value=value))
            stack.enter_context(patch.object(publisher, "build_assets", side_effect=build))
            stack.enter_context(patch.object(publisher, "run", side_effect=run))
            stack.enter_context(patch.object(publisher, "git_run", side_effect=git_run))
            self.push = stack.enter_context(patch.object(publisher, "push_release_tag"))
            return publisher.publish(self.repository, self.commit, self.output,
                                     self.root / "unused-check", "b" * 64,
                                     validation_runner=lambda *_args: {}, gh="synthetic-gh")

    def test_personal_repository_identity_previously_reached_unscanned_header(self):
        # Reproduce the original invocation, using repository-local identity.
        publisher.git_run(self.repository, "-c", "tag.gpgSign=false", "tag", "-a",
                          self.tag, self.commit, "--cleanup=verbatim", "-F", "-",
                          text=False, input_data=self.message)
        raw = publisher.git_run(self.repository, "cat-file", "tag", self.tag, text=False).stdout
        self.assertIn(PERSONAL_NAME.encode(), raw.partition(b"\n\n")[0])
        self.assertIn(PERSONAL_EMAIL.encode(), raw.partition(b"\n\n")[0])
        self.assertNotIn(PERSONAL_EMAIL.encode(), self.message)
        with self.assertRaisesRegex(publisher.ReleaseError, "TAGGER_IDENTITY_REJECTED"):
            publisher.checked_tag_object(self.repository, self.tag, self.commit, self.message)

    def test_publish_pins_repository_identity_and_pushes_checked_object(self):
        with patch.dict(os.environ, {"GIT_COMMITTER_NAME": "Synthetic Ambient Operator",
                                     "GIT_COMMITTER_EMAIL": "ambient" + "@" + "example.invalid"}):
            result = self.publish_fixture()
        raw = publisher.git_run(self.repository, "cat-file", "tag", self.tag, text=False).stdout
        self.assertIn(b"\ntagger " + REVIEWED_IDENTITY + b" ", raw)
        self.assertNotIn(PERSONAL_NAME.encode(), raw)
        self.assertNotIn(PERSONAL_EMAIL.encode(), raw)
        framed = b"tag " + str(len(raw)).encode() + b"\0" + raw
        self.assertEqual(hashlib.sha1(framed).hexdigest(), self.push.call_args.kwargs["object_id"])
        self.assertEqual("DRAFT_CREATED", result["status"])

    def test_changed_tagger_readback_prevents_push(self):
        with self.assertRaisesRegex(publisher.ReleaseError, "TAGGER_IDENTITY_REJECTED"):
            self.publish_fixture(corrupt_tagger=True)
        self.push.assert_not_called()

    def test_missing_duplicate_malformed_and_unreviewed_taggers_refuse(self):
        safe = self.raw_tag()
        line = b"tagger " + REVIEWED_IDENTITY + b" 1790000000 +0000\n"
        variants = [safe.replace(line, b""), safe.replace(line, line + line),
                    safe.replace(b"+0000", b"invalid-zone"),
                    safe.replace(REVIEWED_IDENTITY, b"Other Release <other@awf.invalid>"),
                    safe.replace(b"\ntagger ", b"\nextra-header ignored\ntagger ")]
        for raw in variants:
            with self.subTest(raw_digest=hashlib.sha256(raw).hexdigest()):
                with self.assertRaisesRegex(publisher.ReleaseError, "TAGGER_IDENTITY_REJECTED"):
                    self.check_raw(raw)

    def test_full_object_scan_refuses_secret_email_and_local_paths(self):
        samples = ["_".join(("ghp", "A" * 40)),
                   "/".join(("C:", "private", "release", "key.txt")),
                   "/".join(("", "home", "synthetic-operator", "key.txt")),
                   "@".join(("operator", "private-mail.test"))]
        for sample in samples:
            message = (sample + "\n").encode()
            with self.subTest(sample_digest=hashlib.sha256(message).hexdigest()):
                with self.assertRaisesRegex(publisher.ReleaseError, "TAG_OBJECT_SCAN_REJECTED") as caught:
                    self.check_raw(self.raw_tag(message=message), message)
                self.assertNotIn(sample, str(caught.exception))

    def test_unscannable_object_refuses(self):
        for message in (b"invalid-utf8-\xff\n", b"binary\0text\n"):
            with self.subTest(message=repr(message)):
                with self.assertRaisesRegex(publisher.ReleaseError, "TAG_OBJECT_SCAN_REJECTED"):
                    self.check_raw(self.raw_tag(message=message), message)

    def test_oversize_object_refuses_without_increasing_scanner_budget(self):
        from agentic import publication
        message = b"x" * publication.MAX_TEXT_BYTES
        with self.assertRaisesRegex(publisher.ReleaseError, "TAG_OBJECT_SCAN_REJECTED"):
            self.check_raw(self.raw_tag(message=message), message)

    def test_reviewed_object_keeps_exact_object_id(self):
        raw = self.raw_tag()
        framed = b"tag " + str(len(raw)).encode() + b"\0" + raw
        from agentic import publication
        with patch.object(publication, "_scan_text", wraps=publication._scan_text) as scanner:
            self.assertEqual(hashlib.sha1(framed).hexdigest(), self.check_raw(raw))
        self.assertEqual(raw.decode("utf-8"), scanner.call_args.args[0])
        self.assertIn("tagger " + REVIEWED_IDENTITY.decode("ascii"), scanner.call_args.args[0])

    def test_cli_rejects_personal_identity_with_code_and_no_private_bytes(self):
        raw = self.raw_tag(PERSONAL_NAME.encode() + b" <" + PERSONAL_EMAIL.encode() + b">")
        with patch.object(publisher, "publish", side_effect=lambda *_args, **_kwargs: self.check_raw(raw)), \
                redirect_stderr(io.StringIO()) as stderr, redirect_stdout(io.StringIO()) as stdout:
            code = publisher.main(["--commit", self.commit, "--output-dir", "unused-output",
                                   "--clean-windows-check", "unused-check",
                                   "--expected-clean-windows-check-sha256", "a" * 64])
        self.assertEqual(2, code)
        self.assertEqual("", stdout.getvalue())
        report = json.loads(stderr.getvalue())
        self.assertEqual("REJECTED", report["status"])
        self.assertIn("TAGGER_IDENTITY_REJECTED", report["reason"])
        self.assertNotIn(PERSONAL_NAME, report["reason"])
        self.assertNotIn(PERSONAL_EMAIL, report["reason"])


if __name__ == "__main__":
    unittest.main()
