"""Job summary, validation-error labels, and the stuck-package version parsers."""

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from check_updates import VersionChecker  # noqa: E402
from winget_lib import (  # noqa: E402
    closed_as_stale,
    is_validation_error_label,
    render_step_summary,
    select_validation_error_pull_requests,
    validation_search_queries,
)

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config" / "packages.yaml"


def _package(pkg_id, pattern, tag_filter):
    loaded = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    for package in loaded["packages"]:
        if package["id"] == pkg_id:
            parser = package["version-parser"]
            return parser["pattern"], parser["tag-filter"]
    raise AssertionError(pkg_id)


class VersionParserConfigTests(unittest.TestCase):
    def test_hledger_accepts_two_and_three_part_tags(self):
        import re

        pattern, tag_filter = _package("hledger", "", "")
        self.assertEqual(pattern, r"^(\d+\.\d+(?:\.\d+)?)$")
        self.assertEqual(tag_filter, r"^\d+\.\d+(?:\.\d+)?$")
        for tag, expected in (("2.0", "2.0"), ("1.52", "1.52"), ("1.52.4", "1.52.4")):
            self.assertRegex(tag, tag_filter)
            self.assertEqual(re.search(pattern, tag).group(1), expected)
        self.assertIsNone(re.match(tag_filter, "test-arm64-cifs"))
        self.assertIsNone(re.match(tag_filter, "1.99.6-rc1"))

    def test_qaac_keeps_the_leading_zero_in_v3_07(self):
        import re

        pattern, tag_filter = _package("qaac", "", "")
        self.assertEqual(pattern, r"^v?(\d+\.\d+(?:\.\d+)?)$")
        self.assertEqual(tag_filter, r"^v?\d+\.\d+(?:\.\d+)?$")
        self.assertRegex("v3.07", tag_filter)
        self.assertEqual(re.search(pattern, "v3.07").group(1), "3.07")
        self.assertEqual(re.search(pattern, "v3.07.1").group(1), "3.07.1")
        self.assertIsNone(re.match(tag_filter, "v3.07beta"))

    def test_gedkeeper_id_matches_the_published_manifest(self):
        loaded = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
        gedkeeper = next(package for package in loaded["packages"] if package["id"] == "gedkeeper")
        self.assertEqual(gedkeeper["winget-id"], "SVZsoft.GEDKeeper")
        installer = gedkeeper["installers"][0]
        self.assertIn("gedkeeper_{version}_win64.exe", installer["url"])
        self.assertEqual(installer["installer-type"], "nullsoft")


class StaleCloseTextTests(unittest.TestCase):
    def test_close_with_reason_stale(self):
        pull_request = {"body": "Created with komac", "labels": []}
        self.assertTrue(closed_as_stale(pull_request, ["Close with reason: Stale;"]))
        self.assertFalse(closed_as_stale(pull_request, ["Close with reason: Duplicate;"]))
        self.assertFalse(closed_as_stale(pull_request, []))

    def test_stale_bot_wording(self):
        pull_request = {"body": "", "labels": []}
        comment = "This pull request was automatically closed because it was marked as stale."
        self.assertTrue(closed_as_stale(pull_request, [comment]))


class ValidationLabelTests(unittest.TestCase):
    def test_validation_error_labels(self):
        self.assertTrue(is_validation_error_label("URL-Validation-Error"))
        self.assertTrue(is_validation_error_label("Validation-Executable-Error"))
        self.assertTrue(is_validation_error_label("Manifest-Validation-Error"))
        self.assertFalse(is_validation_error_label("Validation-Guide"))
        self.assertFalse(is_validation_error_label("New-Manifest"))

    def test_owner_or_tracked_package_is_flagged(self):
        items = [
            {
                "number": 498999,
                "title": "New version: nikpapa.palamedes version 0.60.0",
                "html_url": "https://github.com/microsoft/winget-pkgs/pull/498999",
                "user": {"login": "tianyeeT"},
                "labels": [
                    {"name": "URL-Validation-Error"},
                    {"name": "Validation-Guide"},
                    {"name": "New-Manifest"},
                ],
            },
            {
                "number": 7,
                "title": "New version: Other.Package version 1.0.0",
                "html_url": "https://github.com/microsoft/winget-pkgs/pull/7",
                "user": {"login": "someone"},
                "labels": [{"name": "URL-Validation-Error"}],
            },
            {
                "number": 8,
                "title": "New version: nu774.qaac version 3.07",
                "html_url": "https://github.com/microsoft/winget-pkgs/pull/8",
                "user": {"login": "someone"},
                "labels": [{"name": "Validation-Executable-Error"}],
            },
            {
                "number": 9,
                "title": "New version: Casey.Just version 1.2.3",
                "html_url": "https://github.com/microsoft/winget-pkgs/pull/9",
                "user": {"login": "tianyeeT"},
                "labels": [{"name": "Validation-Guide"}],
            },
        ]
        selected = select_validation_error_pull_requests(
            items, owner="tianyeeT", winget_ids=["nu774.qaac", "Casey.Just"]
        )
        numbers = [item["number"] for item in selected]
        self.assertEqual(numbers, [498999, 8])
        self.assertEqual(selected[0]["labels"], ["URL-Validation-Error"])
        self.assertEqual(selected[1]["labels"], ["Validation-Executable-Error"])

    def test_search_queries_stay_within_the_github_limit(self):
        ids = [f"Publisher.Package{index:02d}" for index in range(40)]
        queries = validation_search_queries("tianyeeT", ids)
        self.assertTrue(queries[0].startswith("repo:microsoft/winget-pkgs is:pr is:open author:tianyeeT"))
        self.assertLessEqual(len(queries), 8)
        for query in queries:
            self.assertLessEqual(len(query), 256)
            self.assertIn("repo:microsoft/winget-pkgs", query)
        joined = "\n".join(queries)
        for identifier in ids:
            self.assertIn(identifier, joined)


class StepSummaryTests(unittest.TestCase):
    def test_summary_highlights_actionable_skips_and_validation_errors(self):
        markdown = render_step_summary(
            [
                {
                    "id": "just",
                    "winget_id": "Casey.Just",
                    "status": "submitted",
                    "reason": "submitted 1.2.3",
                    "version": "1.2.3",
                    "url": "https://github.com/microsoft/winget-pkgs/pull/10",
                    "actionable": False,
                },
                {
                    "id": "gedkeeper",
                    "winget_id": "SVZsoft.GEDKeeper",
                    "status": "skipped",
                    "reason": "package SVZsoft.GEDKeeper not found in winget-pkgs",
                    "version": "3.15.0",
                    "url": "",
                    "actionable": True,
                },
                {
                    "id": "hledger",
                    "winget_id": "simonmichael.hledger",
                    "status": "skipped",
                    "reason": "tag 2.0 does not match filter ^\\d+\\.\\d+\\.\\d+$",
                    "version": "",
                    "url": "",
                    "actionable": True,
                },
                {
                    "id": "meson",
                    "winget_id": "mesonbuild.meson",
                    "status": "skipped",
                    "reason": "no update needed (1.4.0)",
                    "version": "1.4.0",
                    "url": "",
                    "actionable": False,
                },
                {
                    "id": "slade",
                    "winget_id": "srjuddington.slade",
                    "status": "failed",
                    "reason": "komac submission failed",
                    "version": "3.3.2",
                    "url": "",
                    "actionable": True,
                },
            ],
            [
                {
                    "number": 498999,
                    "title": "New version: nikpapa.palamedes version 0.60.0",
                    "url": "https://github.com/microsoft/winget-pkgs/pull/498999",
                    "labels": ["URL-Validation-Error"],
                }
            ],
        )
        self.assertIn("### Submitted updates", markdown)
        self.assertIn("**just**", markdown)
        self.assertIn("https://github.com/microsoft/winget-pkgs/pull/10", markdown)
        attention = markdown.split("### Needs attention", 1)[1].split("### Skipped", 1)[0]
        self.assertIn("package SVZsoft.GEDKeeper not found", attention)
        self.assertIn("does not match filter", attention)
        self.assertNotIn("no update needed", attention)
        skipped = markdown.split("### Skipped", 1)[1].split("### Failed", 1)[0]
        self.assertIn("no update needed (1.4.0)", skipped)
        self.assertIn("**slade**", markdown.split("### Failed", 1)[1])
        self.assertIn("URL-Validation-Error", markdown)
        self.assertIn("https://github.com/microsoft/winget-pkgs/pull/498999", markdown)

    def test_api_error_is_visible_and_does_not_drop_known_pull_requests(self):
        markdown = render_step_summary(
            [],
            [
                {
                    "number": 1,
                    "title": "New version: Casey.Just version 1.0.0",
                    "url": "https://github.com/microsoft/winget-pkgs/pull/1",
                    "labels": ["Manifest-Validation-Error"],
                }
            ],
            validation_error="GitHub search failed for 1 validation-error query",
        )
        self.assertIn("could not be completed", markdown)
        self.assertIn("Manifest-Validation-Error", markdown)

    def test_run_checks_writes_the_step_summary_and_keeps_a_search_failure_nonfatal(self):
        checker = VersionChecker(str(CONFIG))
        checker.config = {
            "packages": [
                {
                    "id": "hledger",
                    "winget-id": "simonmichael.hledger",
                    "version-source": {"type": "github", "owner": "simonmichael", "repo": "hledger"},
                    "version-parser": {
                        "type": "regex",
                        "pattern": r"^(\d+\.\d+\.\d+)$",
                        "tag-filter": r"^\d+\.\d+\.\d+$",
                    },
                    "installers": [],
                }
            ]
        }
        checker._get_latest_version = lambda package: None
        checker._version_note = "tag 2.0 does not match filter ^\\d+\\.\\d+\\.\\d+$"

        def fail_latest(package):
            checker._version_note = "tag 2.0 does not match filter ^\\d+\\.\\d+\\.\\d+$"
            return None

        checker._get_latest_version = fail_latest
        checker._search_open_pull_requests = lambda query: None
        with tempfile.TemporaryDirectory() as directory:
            summary_path = str(Path(directory) / "summary.md")
            os.environ["GITHUB_STEP_SUMMARY"] = summary_path
            os.environ["GITHUB_REPOSITORY_OWNER"] = "tianyeeT"
            try:
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    failures = checker.run_checks()
                self.assertEqual(failures, 0)
                text = Path(summary_path).read_text(encoding="utf-8")
            finally:
                os.environ.pop("GITHUB_STEP_SUMMARY", None)
                os.environ.pop("GITHUB_REPOSITORY_OWNER", None)
        self.assertIn("tag 2.0 does not match filter", text)
        self.assertIn("could not be completed", text)
        log = buffer.getvalue()
        self.assertIn("could not be completed", log)
        self.assertIn("tag 2.0 does not match filter", log)
        self.assertIn("GitHub search failed", log)


if __name__ == "__main__":
    unittest.main()
