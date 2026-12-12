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

    def test_komac_217_success_line_is_created(self):
        text = "Successfully created microsoft/winget-pkgs#414987\n"
        self.assertEqual(classify_komac_submit_output(0, text, ""), "created")

    def test_stale_resubmit_output_that_also_mentions_the_old_pr_is_created(self):
        text = (
            "There is already a closed pull request for nrittsti.NTag 1.2.17\n"
            "https://github.com/microsoft/winget-pkgs/pull/414986\n"
            "Successfully created microsoft/winget-pkgs#500001\n"
        )
        self.assertEqual(classify_komac_submit_output(0, text, ""), "created")


class ExistingPullRequestSearchTests(unittest.TestCase):
    def setUp(self):
        self.checker = VersionChecker(CONFIG)
        self.checker._pull_request_comment_bodies = lambda number: []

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

    def test_stale_close_comment_allows_resubmission(self):
        closed = _pr(
            414986,
            "New version: nrittsti.NTag version 1.2.17",
            "closed",
            "https://github.com/microsoft/winget-pkgs/pull/414986",
        )
        self._search({"is:open": [], "is:closed": [closed]})
        self.checker._pull_request_comment_bodies = lambda number: ["Close with reason: Stale;"]
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            found = self.checker._has_existing_pr("nrittsti.NTag", "1.2.17")
        self.assertFalse(found)
        self.assertIn(("nrittsti.NTag", "1.2.17"), self.checker._skip_pr_check_keys)
        self.assertIn("stale", buffer.getvalue().lower())
        self.assertIn("https://github.com/microsoft/winget-pkgs/pull/414986", buffer.getvalue())

    def test_stale_label_allows_resubmission_without_reading_comments(self):
        closed = _pr(
            12,
            "New version: nrittsti.NTag version 1.2.17",
            "closed",
            "https://github.com/microsoft/winget-pkgs/pull/12",
        )
        closed["labels"] = [{"name": "Stale"}]
        self._search({"is:open": [], "is:closed": [closed]})
        called = []
        self.checker._pull_request_comment_bodies = lambda number: called.append(number) or []
        found = self.checker._has_existing_pr("nrittsti.NTag", "1.2.17")
        self.assertFalse(found)
        self.assertEqual(called, [])
        self.assertIn(("nrittsti.NTag", "1.2.17"), self.checker._skip_pr_check_keys)

    def test_non_stale_close_still_skips(self):
        closed = _pr(
            13,
            "New version: nrittsti.NTag version 1.2.17",
            "closed",
            "https://github.com/microsoft/winget-pkgs/pull/13",
        )
        self._search({"is:open": [], "is:closed": [closed]})
        self.checker._pull_request_comment_bodies = lambda number: ["Close with reason: Duplicate;"]
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            found = self.checker._has_existing_pr("nrittsti.NTag", "1.2.17")
        self.assertTrue(found)
        self.assertNotIn(("nrittsti.NTag", "1.2.17"), self.checker._skip_pr_check_keys)
        self.assertIn("not closed as stale", self.checker._pr_block_reason)
        self.assertIn("https://github.com/microsoft/winget-pkgs/pull/13", buffer.getvalue())

    def test_unknown_close_reason_still_skips(self):
        closed = _pr(
            14,
            "New version: nrittsti.NTag version 1.2.17",
            "closed",
            "https://github.com/microsoft/winget-pkgs/pull/14",
        )
        self._search({"is:open": [], "is:closed": [closed]})
        self.checker._pull_request_comment_bodies = lambda number: None
        found = self.checker._has_existing_pr("nrittsti.NTag", "1.2.17")
        self.assertTrue(found)
        self.assertTrue(self.checker._pr_block_actionable)
        self.assertIn("could not be checked", self.checker._pr_block_reason)

    def test_rejected_close_blocks_even_when_another_pr_is_stale(self):
        stale = _pr(
            15,
            "New version: nrittsti.NTag version 1.2.17",
            "closed",
            "https://github.com/microsoft/winget-pkgs/pull/15",
        )
        rejected = _pr(
            16,
            "New version: nrittsti.NTag version 1.2.17",
            "closed",
            "https://github.com/microsoft/winget-pkgs/pull/16",
        )
        self._search({"is:open": [], "is:closed": [stale, rejected]})

        def comments(number):
            if number == 15:
                return ["Close with reason: Stale;"]
            return ["Close with reason: Manifest validation failed;"]

        self.checker._pull_request_comment_bodies = comments
        found = self.checker._has_existing_pr("nrittsti.NTag", "1.2.17")
        self.assertTrue(found)
        self.assertNotIn(("nrittsti.NTag", "1.2.17"), self.checker._skip_pr_check_keys)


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

    def test_stale_resubmit_passes_skip_pr_check(self):
        self.checker._skip_pr_check_keys.add(("Fluxzy.Fluxzy", "1.39.52.38106"))
        seen = []

        class Result:
            returncode = 0
            stdout = (
                "There is already a closed pull request for Fluxzy.Fluxzy 1.39.52.38106\n"
                "https://github.com/microsoft/winget-pkgs/pull/464373\n"
                "Successfully created microsoft/winget-pkgs#77\n"
            )
            stderr = ""

        def fake_run(command, **kwargs):
            seen.append(list(command))
            return Result()

        with patch.object(self.checker, "_dry_run_duplicate_reason", return_value=None):
            with patch("check_updates.subprocess.run", side_effect=fake_run):
                ok = self.checker._submit_update(PACKAGE, "1.39.52.38106", INSTALLERS)
        self.assertTrue(ok)
        self.assertIn("--skip-pr-check", seen[0])
        self.assertIn("--submit", seen[0])
        self.assertEqual(self.checker.outcomes[0]["status"], "submitted")
        self.assertEqual(
            self.checker.outcomes[0]["url"],
            "https://github.com/microsoft/winget-pkgs/pull/77",
        )
        self.assertEqual(self.checker.submission_failures, [])


if __name__ == "__main__":
    unittest.main()
