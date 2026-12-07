"""Existing winget pull requests are skips, not submission failures."""

import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from check_updates import VersionChecker  # noqa: E402
from winget_lib import classify_komac_submit_output  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CONFIG = str(ROOT / "config" / "packages.yaml")

FLUXZY_STDOUT = """Latest version of Fluxzy.Fluxzy: 1.39.48.18975
There is already a closed pull request for Fluxzy.Fluxzy 1.39.52.38106 that was created on 2026-10-29 at 00:41:07
https://github.com/microsoft/winget-pkgs/pull/464373
"""

PACKAGE = {"id": "fluxzy-cli", "winget-id": "Fluxzy.Fluxzy"}
INSTALLERS = [
    {
        "architecture": "x64",
        "installer_type": "zip",
        "url": "https://example.com/fluxzy-cli-1.39.52.38106-win-x64.zip",
    }
]


def _pr(number, title, state, url, merged_at=None):
    return {
        "number": number,
        "title": title,
        "state": state,
        "html_url": url,
        "pull_request": {"merged_at": merged_at},
    }


class ClassifyKomacOutputTests(unittest.TestCase):
    def test_closed_pr_message_is_a_skip(self):
        self.assertEqual(classify_komac_submit_output(0, FLUXZY_STDOUT, ""), "skipped")

    def test_open_and_merged_messages_are_skips(self):
        open_text = (
            "There is already an open pull request for Casey.Just 1.2.3\n"
            "https://github.com/microsoft/winget-pkgs/pull/10\n"
        )
        merged_text = (
            "There is already a merged pull request for Casey.Just 1.2.3\n"
            "https://github.com/microsoft/winget-pkgs/pull/11\n"
        )
        self.assertEqual(classify_komac_submit_output(0, open_text, ""), "skipped")
        self.assertEqual(classify_komac_submit_output(0, merged_text, ""), "skipped")

    def test_created_pr_is_success(self):
        text = "Successfully created a pull request to microsoft/winget-pkgs\n"
        self.assertEqual(classify_komac_submit_output(0, text, ""), "created")

    def test_nonzero_exit_is_a_failure(self):
        self.assertEqual(
            classify_komac_submit_output(1, "error: manifest rejected\n", ""),
            "failed",
        )

    def test_unexpected_exit_zero_without_a_pr_is_a_failure(self):
        self.assertEqual(
            classify_komac_submit_output(0, "Latest version of Fluxzy.Fluxzy: 1.0.0\n", ""),
            "failed",
        )


class ExistingPullRequestSearchTests(unittest.TestCase):
    def setUp(self):
        self.checker = VersionChecker(CONFIG)

    def _search(self, responses):
        def search(query):
            for key, items in responses.items():
                if key in query:
                    return items
            return []

        self.checker._search_pull_requests = search

    def test_closed_pr_is_a_skip(self):
        closed = _pr(
            464373,
            "New version: Fluxzy.Fluxzy version 1.39.52.38106",
            "closed",
            "https://github.com/microsoft/winget-pkgs/pull/464373",
        )
        self._search({"is:open": [], "is:closed": [closed]})
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            found = self.checker._has_existing_pr("Fluxzy.Fluxzy", "1.39.52.38106")
        self.assertTrue(found)
        log = buffer.getvalue()
        self.assertIn("closed", log)
        self.assertIn("https://github.com/microsoft/winget-pkgs/pull/464373", log)

    def test_open_pr_is_a_skip(self):
        opened = _pr(
            20,
            "New version: Fluxzy.Fluxzy version 1.39.52.38106",
            "open",
            "https://github.com/microsoft/winget-pkgs/pull/20",
        )
        self._search({"is:open": [opened]})
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            found = self.checker._has_existing_pr("Fluxzy.Fluxzy", "1.39.52.38106")
        self.assertTrue(found)
        self.assertIn("https://github.com/microsoft/winget-pkgs/pull/20", buffer.getvalue())
        self.assertIn("open", buffer.getvalue())

    def test_merged_pr_is_a_skip(self):
        merged = _pr(
            30,
            "New version: Fluxzy.Fluxzy version 1.39.52.38106",
            "closed",
            "https://github.com/microsoft/winget-pkgs/pull/30",
            merged_at="2026-10-30T00:00:00Z",
        )
        self._search({"is:open": [], "is:closed": [merged]})
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            found = self.checker._has_existing_pr("Fluxzy.Fluxzy", "1.39.52.38106")
        self.assertTrue(found)
        log = buffer.getvalue()
        self.assertIn("merged", log)
        self.assertIn("https://github.com/microsoft/winget-pkgs/pull/30", log)

    def test_unrelated_closed_pr_does_not_skip(self):
        other = _pr(
            99,
            "New version: Other.Package version 1.39.52.38106",
            "closed",
            "https://github.com/microsoft/winget-pkgs/pull/99",
        )
        self._search({"is:open": [], "is:closed": [other]})
        self.assertFalse(self.checker._has_existing_pr("Fluxzy.Fluxzy", "1.39.52.38106"))


class SubmitResultTests(unittest.TestCase):
    def setUp(self):
        self.checker = VersionChecker(CONFIG)

    def _run_submit(self, returncode, stdout, stderr=""):
        class Result:
            pass

        result = Result()
        result.returncode = returncode
        result.stdout = stdout
        result.stderr = stderr
        with patch.object(self.checker, "_dry_run_duplicate_reason", return_value=None):
            with patch("check_updates.subprocess.run", return_value=result):
                return self.checker._submit_update(PACKAGE, "1.39.52.38106", INSTALLERS)

    def test_closed_pr_stdout_skips_and_job_would_exit_zero(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            ok = self._run_submit(0, FLUXZY_STDOUT)
        self.assertTrue(ok)
        self.assertEqual(self.checker.submission_failures, [])
        self.assertIn("https://github.com/microsoft/winget-pkgs/pull/464373", buffer.getvalue())
        exit_code = 1 if self.checker.submission_failures else 0
        self.assertEqual(exit_code, 0)

    def test_genuine_komac_failure_fails_the_job(self):
        ok = self._run_submit(1, "error: manifest rejected\n", "validation failed\n")
        self.assertFalse(ok)
        self.assertEqual(self.checker.submission_failures, ["fluxzy-cli"])
        exit_code = 1 if self.checker.submission_failures else 0
        self.assertEqual(exit_code, 1)

    def test_unexpected_silent_success_fails_the_job(self):
        ok = self._run_submit(0, "Latest version of Fluxzy.Fluxzy: 1.39.48.18975\n")
        self.assertFalse(ok)
        self.assertEqual(self.checker.submission_failures, ["fluxzy-cli"])


if __name__ == "__main__":
    unittest.main()
