"""Owner-approved token boundaries across credential consumers (AWF-321)."""
import unittest

import source_only  # noqa: F401
from agentic import ValidationError
from agentic import child_process as process


class CredentialBoundaryTests(unittest.TestCase):
    def assert_safe(self, value):
        self.assertFalse(process.contains_credentials(value))
        self.assertFalse(process.contains_machine_log_credentials(value))
        self.assertEqual(value, process.redact_retention_credentials(value))
        self.assertEqual(value, process.render_diagnostic(value))
        self.assertEqual(value, process.sanitize_validation_message(value))
        self.assertEqual(value, process.sanitize_validation_message(value, preserve_context=True))
        self.assertEqual(value, str(ValidationError(value)))

    def test_document_evidence_prose_is_safe_for_all_shared_consumers(self):
        # AWF-323's document-evidence port module is absent from this head.
        for value in ("task-record", "risk-tier", "ask-the-owner", "disk-usage",
                      "desk-lamp", "mask-off", "tusk-1"):
            with self.subTest(value=value):
                self.assert_safe(value)

    def test_sk_tokens_glued_to_letters_or_digits_remain_prose(self):
        token = "s" + "k-" + "x" * 32
        for prefix in ("a", "Z", "7", "prefix", "\u00e9", "\u6f22", "\u0667"):
            with self.subTest(prefix=prefix):
                self.assert_safe(prefix + token)

    def test_real_sk_tokens_at_each_approved_boundary_are_refused_and_redacted(self):
        token = "s" + "k-" + "x" * 32
        for boundary in ("", "_", "-", ".", "/", ":", " ", "\n", "(", "=", "!"):
            value = ("prefix" + boundary if boundary else "") + token
            with self.subTest(boundary=boundary):
                self.assertTrue(process.contains_credentials(value))
                self.assertTrue(process.contains_machine_log_credentials(value))
                for render in (process.redact_retention_credentials, process.render_diagnostic,
                               process.sanitize_validation_message, str_validation_error):
                    self.assertNotIn(token, render(value))
                self.assertNotIn(token, process.sanitize_validation_message(value, preserve_context=True))

    def test_github_and_slack_glued_minimum_lengths_are_preserved(self):
        formats = [("gh" + kind + "_", 36, True) for kind in "pousr"]
        formats += [("github_" + "pat_", 22, True)]
        formats += [("xox" + kind + "-", 20, False) for kind in "bpas"]
        for prefix, minimum, shared in formats:
            for glued in ("a", "Z", "7"):
                for length in (minimum - 1, minimum, minimum + 1):
                    token = prefix + "x" * length
                    value = glued + token
                    with self.subTest(prefix=prefix, glued=glued, length=length):
                        self.assertEqual(length >= minimum, process.contains_machine_log_credentials(value))
                        if length >= minimum:
                            self.assertNotIn(token, process.sanitize_validation_message(value))
                            self.assertNotIn(token, process.sanitize_validation_message(value, preserve_context=True))
                            self.assertNotIn(token, str(ValidationError(value)))
                            if shared:
                                self.assertTrue(process.contains_credentials(value))
                                self.assertNotIn(token, process.redact_retention_credentials(value))
                                self.assertNotIn(token, process.render_diagnostic(value))


    def test_all_renderers_cover_glued_github_and_slack_at_real_lengths(self):
        formats = [("gh" + kind + "_", 36) for kind in "pousr"]
        formats += [("github_" + "pat_", 22)]
        formats += [("xox" + kind + "-", 20) for kind in "bpas"]
        for prefix, minimum in formats:
            for glued in ("a", "Z", "7"):
                for length in (minimum, minimum + 1):
                    token = prefix + "x" * length
                    value = glued + token
                    with self.subTest(prefix=prefix, glued=glued, length=length):
                        self.assertTrue(process.contains_credentials(value))
                        self.assertTrue(process.contains_machine_log_credentials(value))
                        for render in (process.redact_retention_credentials,
                                       process.render_diagnostic,
                                       process.sanitize_validation_message,
                                       str_validation_error):
                            with self.subTest(renderer=render.__name__):
                                self.assertNotIn(token, render(value))
                        self.assertNotIn(token, process.sanitize_validation_message(
                            value, preserve_context=True))
                        self.assertNotIn(token, process.render_bounded_diagnostic(
                            value, code="TOKEN_REFUSED"))

    def test_short_glued_github_and_slack_stay_unchanged(self):
        formats = [("gh" + kind + "_", 36) for kind in "pousr"]
        formats += [("github_" + "pat_", 22)]
        formats += [("xox" + kind + "-", 20) for kind in "bpas"]
        for prefix, minimum in formats:
            for glued in ("a", "Z", "7"):
                for length in (1, minimum - 1):
                    value = glued + prefix + "x" * length
                    with self.subTest(prefix=prefix, glued=glued, length=length):
                        self.assert_safe(value)
                        self.assertEqual("TOKEN_REFUSED: " + value,
                                         process.render_bounded_diagnostic(
                                             value, code="TOKEN_REFUSED"))

    def test_delimited_short_tokens_keep_detection_and_redaction(self):
        prefixes = ["gh" + kind + "_" for kind in "pousr"]
        prefixes += ["github_" + "pat_"]
        prefixes += ["xox" + kind + "-" for kind in "bpas"]
        for prefix in prefixes:
            for boundary in ("", "_", "-", ".", "/", ":", " ", "\n", "(", "=", "!"):
                token = prefix + "x"
                value = ("prefix" + boundary if boundary else "") + token
                with self.subTest(prefix=prefix, boundary=boundary):
                    self.assertTrue(process.contains_credentials(value))
                    self.assertTrue(process.contains_machine_log_credentials(value))
                    for render in (process.redact_retention_credentials,
                                   process.render_diagnostic,
                                   process.sanitize_validation_message,
                                   str_validation_error):
                        with self.subTest(renderer=render.__name__):
                            self.assertNotIn(token, render(value))
                    self.assertNotIn(token, process.sanitize_validation_message(
                        value, preserve_context=True))
                    self.assertNotIn(token, process.render_bounded_diagnostic(
                        value, code="TOKEN_REFUSED"))


def str_validation_error(value):
    return str(ValidationError(value))


if __name__ == "__main__":
    unittest.main()
