"""Unit tests for the issue-driven package adder.

Network calls are mocked. Nothing here talks to winget-pkgs or opens a pull request.
"""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from add_package import (  # noqa: E402
    PackageRequest,
    activity_hits,
    append_package_yaml,
    author_may_add,
    build_version_parser,
    choose_package_id,
    default_manifest_fetcher,
    default_url_ok,
    find_automated_activity,
    find_duplicate,
    github_repo_from_url,
    main,
    matching_updater_marker,
    parse_github_repo_input,
    parse_issue_body,
    parser_extracts,
    plan_package,
    render_pr_body,
)
from sync_installers import _get  # noqa: E402
from winget_lib import github_read_token  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            return json.loads(self.text) if self.text else {}
        return self._payload


def _widget_manifest(version="1.2.3", installers=None):
    if installers is None:
        installers = [
            {
                "architecture": "x64",
                "installer_type": "zip",
                "scope": "",
                "locale": "",
                "url": (
                    "https://github.com/acme/widget/releases/download/"
                    f"v{version}/widget-{version}-x64.zip"
                ),
            },
            {
                "architecture": "arm64",
                "installer_type": "zip",
                "scope": "",
                "locale": "",
                "url": (
                    "https://github.com/acme/widget/releases/download/"
                    f"v{version}/widget-{version}-arm64.zip"
                ),
            },
        ]
    return {"version": version, "version_directory": version, "installers": installers}


def _router(routes):
    seen = []

    def http_get(url):
        seen.append(url)
        for needle, response in routes:
            if needle in url:
                if callable(response):
                    return response(url)
                return response
        raise AssertionError(f"unexpected URL {url}")

    http_get.seen = seen
    return http_get


class IssueBodyTests(unittest.TestCase):
    def test_chinese_form_with_winget_id(self):
        body = """### winget 包标识

`Casey.Just`

### GitHub 仓库

_No response_

### 安装类型（可选）

zip

### 安装范围（可选）

user

### 备注（可选）

第一行
第二行
"""
        fields = parse_issue_body(body.replace("\n", "\r\n"))
        self.assertEqual(fields["winget_id"], "Casey.Just")
        self.assertEqual(fields["github_repo"], "")
        self.assertEqual(fields["installer_type"], "zip")
        self.assertEqual(fields["scope"], "user")
        self.assertIn("第一行", fields["notes"])
        self.assertIn("第二行", fields["notes"])

    def test_github_url_only_and_blank_scope(self):
        body = """### winget 包标识

_No response_

### GitHub 仓库

https://github.com/casey/just

### 安装类型（可选）

不指定

### 安装范围（可选）

不指定

### 备注（可选）

_No response_
"""
        fields = parse_issue_body(body)
        self.assertEqual(fields["winget_id"], "")
        self.assertEqual(fields["github_repo"], "https://github.com/casey/just")
        self.assertEqual(fields["installer_type"], "")
        self.assertEqual(fields["scope"], "")
        self.assertEqual(fields["notes"], "")

    def test_empty_body(self):
        fields = parse_issue_body("")
        self.assertEqual(fields["winget_id"], "")
        self.assertEqual(fields["github_repo"], "")


class RepoFromUrlTests(unittest.TestCase):
    def test_installer_and_package_urls(self):
        cases = {
            "https://github.com/casey/just/releases/download/1.2.3/just-1.2.3.zip": ("casey", "just"),
            "https://github.com/casey/just": ("casey", "just"),
            "https://github.com/casey/just.git": ("casey", "just"),
            "https://github.com/casey/just/": ("casey", "just"),
            "http://github.com/Acme/Widget": ("Acme", "Widget"),
            "git@github.com:acme/widget.git": ("acme", "widget"),
            "https://raw.githubusercontent.com/acme/widget/master/README.md": ("acme", "widget"),
            "https://www.github.com/acme/widget/releases/tag/v1.2.3": ("acme", "widget"),
            "https://github.com/acme/widget.": ("acme", "widget"),
            "https://github.com/acme/.dotfiles": ("acme", ".dotfiles"),
        }
        for url, expected in cases.items():
            self.assertEqual(github_repo_from_url(url), expected, url)

    def test_non_github_and_winget_pkgs_are_ignored(self):
        self.assertIsNone(github_repo_from_url("https://example.com/acme/widget/widget-1.2.3.exe"))
        self.assertIsNone(github_repo_from_url("https://github.com/microsoft/winget-pkgs"))
        self.assertIsNone(github_repo_from_url(""))
        self.assertIsNone(github_repo_from_url("https://github.com/onlyowner"))

    def test_owner_repo_input(self):
        self.assertEqual(parse_github_repo_input("acme/widget"), ("acme", "widget"))
        self.assertEqual(
            parse_github_repo_input("https://github.com/acme/widget/releases"),
            ("acme", "widget"),
        )
        self.assertIsNone(parse_github_repo_input("not a repo"))


class EntryGenerationTests(unittest.TestCase):
    def test_all_architectures_templates_and_release_check(self):
        checked = []

        def url_ok(url):
            checked.append(url)
            return "1.2.4" in url

        http_get = _router(
            [
                ("/commits?", FakeResponse(payload=[])),
                ("/search/issues?", FakeResponse(payload={"items": []})),
                ("/releases/latest", FakeResponse(payload={"tag_name": "v1.2.4"})),
            ]
        )
        plan = plan_package(
            "packages: []\n",
            PackageRequest(winget_id="Acme.Widget", issue_number=12, notes="给自己用"),
            manifest_fetcher=lambda _winget_id: _widget_manifest(),
            http_get=http_get,
            url_ok=url_ok,
            now=datetime(2026, 12, 7, tzinfo=timezone.utc),
        )
        self.assertEqual(plan.status, "ok", plan.message_zh)
        self.assertEqual(plan.package_id, "widget")
        self.assertEqual(plan.owner, "acme")
        self.assertEqual(plan.repo, "widget")
        self.assertEqual(plan.release_version, "1.2.4")
        self.assertEqual(
            checked,
            [
                "https://github.com/acme/widget/releases/download/v1.2.4/widget-1.2.4-x64.zip",
                "https://github.com/acme/widget/releases/download/v1.2.4/widget-1.2.4-arm64.zip",
            ],
        )
        loaded = yaml.safe_load("packages:\n" + plan.yaml_text)
        entry = loaded["packages"][0]
        self.assertEqual(entry["id"], "widget")
        self.assertEqual(entry["winget-id"], "Acme.Widget")
        self.assertEqual(entry["version-source"]["type"], "github")
        self.assertEqual(entry["version-source"]["owner"], "acme")
        self.assertEqual(entry["version-source"]["repo"], "widget")
        self.assertEqual(entry["version-parser"]["type"], "regex")
        self.assertEqual(parser_extracts(entry["version-parser"], "v1.2.4"), "1.2.4")
        self.assertEqual(
            [item["architecture"] for item in entry["installers"]],
            ["x64", "arm64"],
        )
        self.assertEqual(
            entry["installers"][0]["url"],
            "https://github.com/acme/widget/releases/download/v{version}/widget-{version}-x64.zip",
        )
        self.assertEqual(entry["installers"][0]["installer-type"], "zip")
        self.assertNotIn("scope", entry["installers"][0])
        self.assertEqual(entry["skip-checks"], [])
        self.assertIn("issue #12", plan.yaml_text)
        self.assertIn("给自己用", plan.yaml_text)
        self.assertNotIn("1.2.3", plan.yaml_text)
        self.assertNotIn("1.2.4", plan.yaml_text)
        self.assertIn("Closes #12", render_pr_body(plan, 12, "给自己用"))

    def test_override_that_collapses_scope_is_rejected(self):
        installers = [
            {
                "architecture": "x64",
                "installer_type": "exe",
                "scope": "user",
                "locale": "",
                "url": (
                    "https://github.com/acme/widget/releases/download/"
                    "v1.2.3/widget_1_2_3_user.exe"
                ),
            },
            {
                "architecture": "x64",
                "installer_type": "exe",
                "scope": "machine",
                "locale": "",
                "url": (
                    "https://github.com/acme/widget/releases/download/"
                    "v1.2.3/widget_1_2_3_machine.exe"
                ),
            },
        ]
        http_get = _router(
            [
                ("/commits?", FakeResponse(payload=[])),
                ("/search/issues?", FakeResponse(payload={"items": []})),
                ("/releases/latest", FakeResponse(payload={"tag_name": "1.2.3"})),
            ]
        )
        plan = plan_package(
            "packages: []\n",
            PackageRequest(winget_id="Acme.Widget", installer_type="zip", scope="user"),
            manifest_fetcher=lambda _winget_id: _widget_manifest(installers=installers),
            http_get=http_get,
            url_ok=lambda _url: True,
        )
        self.assertEqual(plan.status, "skipped", plan.message_zh)
        self.assertIn("重复", plan.message_zh)

    def test_distinct_scopes_are_kept_when_override_does_not_collapse_them(self):
        installers = [
            {
                "architecture": "x64",
                "installer_type": "exe",
                "scope": "user",
                "locale": "",
                "url": "https://github.com/acme/widget/releases/download/v1.2.3/widget_1_2_3_user.exe",
            },
            {
                "architecture": "x64",
                "installer_type": "exe",
                "scope": "machine",
                "locale": "",
                "url": "https://github.com/acme/widget/releases/download/v1.2.3/widget_1_2_3_machine.exe",
            },
        ]
        http_get = _router(
            [
                ("/commits?", FakeResponse(payload=[])),
                ("/search/issues?", FakeResponse(payload={"items": []})),
                ("/releases/latest", FakeResponse(payload={"tag_name": "v1.2.3"})),
            ]
        )
        plan = plan_package(
            "packages: []\n",
            PackageRequest(winget_id="Acme.Widget"),
            manifest_fetcher=lambda _winget_id: _widget_manifest(installers=installers),
            http_get=http_get,
            url_ok=lambda _url: True,
        )
        self.assertEqual(plan.status, "ok", plan.message_zh)
        loaded = yaml.safe_load("packages:\n" + plan.yaml_text)
        scopes = [item["scope"] for item in loaded["packages"][0]["installers"]]
        self.assertEqual(scopes, ["user", "machine"])
        self.assertIn("{version_underscore}", plan.yaml_text)
        parser = build_version_parser("v1.2.3")
        self.assertEqual(parser_extracts(parser, "v1.2.3"), "1.2.3")
        self.assertIsNone(parser_extracts(build_version_parser("1.2.3"), "v1.2.3"))

    def test_single_scope_is_omitted(self):
        installers = [
            {
                "architecture": "x64",
                "installer_type": "exe",
                "scope": "user",
                "locale": "",
                "url": "https://github.com/acme/widget/releases/download/v1.2.3/widget-1.2.3.exe",
            }
        ]
        http_get = _router(
            [
                ("/commits?", FakeResponse(payload=[])),
                ("/search/issues?", FakeResponse(payload={"items": []})),
                ("/releases/latest", FakeResponse(payload={"tag_name": "v1.2.3"})),
            ]
        )
        plan = plan_package(
            "packages: []\n",
            PackageRequest(winget_id="Acme.Widget"),
            manifest_fetcher=lambda _winget_id: _widget_manifest(installers=installers),
            http_get=http_get,
            url_ok=lambda _url: True,
        )
        self.assertEqual(plan.status, "ok", plan.message_zh)
        self.assertNotIn("scope:", plan.yaml_text)

    def test_untaggable_url_skips_the_whole_package(self):
        installers = [
            {
                "architecture": "x64",
                "installer_type": "exe",
                "scope": "",
                "locale": "",
                "url": "https://github.com/acme/widget/releases/latest/download/setup.exe",
            }
        ]
        plan = plan_package(
            "packages: []\n",
            PackageRequest(winget_id="Acme.Widget"),
            manifest_fetcher=lambda _winget_id: _widget_manifest(installers=installers),
            http_get=_router(
                [
                    ("/commits?", FakeResponse(payload=[])),
                    ("/search/issues?", FakeResponse(payload={"items": []})),
                    ("/releases/latest", FakeResponse(payload={"tag_name": "v1.2.3"})),
                ]
            ),
            url_ok=lambda _url: True,
        )
        self.assertEqual(plan.status, "skipped")
        self.assertIn("模板", plan.message_zh)
        self.assertEqual(plan.yaml_text, "")

    def test_verification_failure(self):
        plan = plan_package(
            "packages: []\n",
            PackageRequest(winget_id="Acme.Widget"),
            manifest_fetcher=lambda _winget_id: _widget_manifest(),
            http_get=_router(
                [
                    ("/commits?", FakeResponse(payload=[])),
                    ("/search/issues?", FakeResponse(payload={"items": []})),
                    ("/releases/latest", FakeResponse(payload={"tag_name": "v1.2.4"})),
                ]
            ),
            url_ok=lambda _url: False,
        )
        self.assertEqual(plan.status, "skipped")
        self.assertIn("校验", plan.message_zh)
        self.assertIn("1.2.4", plan.message_zh)
        self.assertIn("保持打开", plan.message_zh)

    def test_package_url_used_when_installer_is_not_github(self):
        installers = [
            {
                "architecture": "x64",
                "installer_type": "exe",
                "scope": "",
                "locale": "",
                "url": "https://downloads.example.com/widget-1.2.3-x64.exe",
            }
        ]
        http_get = _router(
            [
                (
                    "/contents/",
                    FakeResponse(
                        payload=[{"name": "Acme.Widget.locale.en-US.yaml", "type": "file"}]
                    ),
                ),
                (
                    "locale.en-US.yaml",
                    FakeResponse(text="PackageUrl: https://github.com/acme/widget\n"),
                ),
                ("/commits?", FakeResponse(payload=[])),
                ("/search/issues?", FakeResponse(payload={"items": []})),
                ("/releases/latest", FakeResponse(payload={"tag_name": "v1.2.4"})),
            ]
        )
        checked = []
        plan = plan_package(
            "packages: []\n",
            PackageRequest(winget_id="Acme.Widget"),
            manifest_fetcher=lambda _winget_id: _widget_manifest(installers=installers),
            http_get=http_get,
            url_ok=lambda url: checked.append(url) or True,
        )
        self.assertEqual(plan.status, "ok", plan.message_zh)
        self.assertEqual((plan.owner, plan.repo), ("acme", "widget"))
        self.assertEqual(checked, ["https://downloads.example.com/widget-1.2.4-x64.exe"])
        self.assertIn("type: github", plan.yaml_text)

    def test_missing_github_release_is_out_of_scope(self):
        plan = plan_package(
            "packages: []\n",
            PackageRequest(winget_id="Acme.Widget"),
            manifest_fetcher=lambda _winget_id: _widget_manifest(),
            http_get=_router(
                [
                    ("/commits?", FakeResponse(payload=[])),
                    ("/search/issues?", FakeResponse(payload={"items": []})),
                    ("/releases/latest", FakeResponse(status_code=404, payload={"message": "Not Found"})),
                ]
            ),
            url_ok=lambda _url: True,
        )
        self.assertEqual(plan.status, "skipped")
        self.assertIn("GitHub Releases", plan.message_zh)

    def test_version_parser_shapes(self):
        self.assertEqual(parser_extracts(build_version_parser("v1.2"), "v1.2"), "1.2")
        self.assertEqual(parser_extracts(build_version_parser("1.2.3.4"), "1.2.3.4"), "1.2.3.4")
        self.assertIsNone(build_version_parser("release-1.2.3"))
        self.assertIsNone(build_version_parser("v1.2.3-beta"))


class DuplicateTests(unittest.TestCase):
    def test_active_and_commented_entries(self):
        text = """packages:
  - id: just
    winget-id: Casey.Just
  # - id: old
  #   winget-id: Example.Old
    #winget-id: LuisPater.CLIProxyAPI
"""
        self.assertIn("Casey.Just", find_duplicate(text, "casey.just"))
        self.assertIn("Example.Old", find_duplicate(text, "Example.Old"))
        self.assertIn("LuisPater.CLIProxyAPI", find_duplicate(text, "LuisPater.CLIProxyAPI"))
        self.assertIsNone(find_duplicate(text, "Acme.Widget"))
        self.assertEqual(choose_package_id("Other.Just", "widget", ["just"]), "widget")
        self.assertEqual(choose_package_id("Other.Just", "just", ["just", "other-just"]), "other-just-2")

    def test_real_config_refuses_existing_packages(self):
        text = (ROOT / "config" / "packages.yaml").read_text(encoding="utf-8")
        self.assertIsNotNone(find_duplicate(text, "Casey.Just"))
        self.assertIsNotNone(find_duplicate(text, "astral-sh.uv"))
        self.assertIsNotNone(find_duplicate(text, "LuisPater.CLIProxyAPI"))
        self.assertIsNone(find_duplicate(text, "jqlang.jq"))

    def test_plan_does_not_fetch_when_the_package_is_already_configured(self):
        def explode(*_args, **_kwargs):
            raise AssertionError("network should not be used")

        plan = plan_package(
            (ROOT / "config" / "packages.yaml").read_text(encoding="utf-8"),
            PackageRequest(winget_id="Casey.Just"),
            manifest_fetcher=explode,
            http_get=explode,
            url_ok=explode,
        )
        self.assertEqual(plan.status, "skipped")
        self.assertIn("已经有", plan.message_zh)

    def test_append_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "packages.yaml"
            path.write_text("packages:\n  - id: just\n    winget-id: Casey.Just\n", encoding="utf-8")
            snippet = """  # widget
  - id: widget
    winget-id: Acme.Widget
    version-source:
      type: github
      owner: acme
      repo: widget
    version-parser:
      type: regex
      pattern: ^v?(\\d+\\.\\d+\\.\\d+)$
      tag-filter: ^v?\\d+\\.\\d+\\.\\d+$
    installers:
      - architecture: x64
        url: https://github.com/acme/widget/releases/download/v{version}/widget-{version}.zip
        installer-type: zip
    skip-checks: []
"""
            append_package_yaml(str(path), snippet)
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
            self.assertEqual(
                [item["winget-id"] for item in loaded["packages"]],
                ["Casey.Just", "Acme.Widget"],
            )
            original = path.read_text(encoding="utf-8")
            with self.assertRaises(yaml.YAMLError):
                append_package_yaml(str(path), "  - [\n")
            self.assertEqual(path.read_text(encoding="utf-8"), original)


class BotFilterTests(unittest.TestCase):
    def test_markers_match_known_updaters_only(self):
        self.assertIsNotNone(matching_updater_marker("spectopo"))
        self.assertIsNotNone(matching_updater_marker("SpecterShell"))
        self.assertIsNotNone(matching_updater_marker("", "spectobot"))
        self.assertIsNotNone(matching_updater_marker("UnownBot"))
        self.assertIsNotNone(matching_updater_marker("vedantmgoyal2009"))
        self.assertIsNotNone(matching_updater_marker("wingetbot[bot]"))
        self.assertIsNone(matching_updater_marker("octocat", "A Human"))

    def test_title_token_and_committer_are_not_enough(self):
        commits = [
            {
                "author": {"login": "octocat"},
                "committer": {"login": "wingetbot"},
                "commit": {
                    "author": {"name": "A Human"},
                    "committer": {"name": "wingetbot"},
                },
            }
        ]
        pulls = [
            {"title": "New version: Foo.Bar.Baz version 1.2.3", "user": {"login": "vedantmgoyal9"}},
            {"title": "New version: Foo.Bar version 1.2.3", "user": {"login": "octocat"}},
        ]
        self.assertEqual(activity_hits(commits, pulls, "Foo.Bar"), [])
        pulls[1]["user"]["login"] = "vedantmgoyal9"
        self.assertIn("PR `vedantmgoyal9`", activity_hits(commits, pulls, "Foo.Bar")[0])

    def test_recent_bot_commit_skips_before_url_checks(self):
        def url_ok(_url):
            raise AssertionError("URL check should not run")

        def http_get(url):
            if "/releases/latest" in url:
                raise AssertionError("release lookup should not run")
            if "/commits?" in url:
                self.assertIn("since=", url)
                since = datetime(2026, 12, 7, tzinfo=timezone.utc) - timedelta(days=90)
                decoded = unquote(url)
                self.assertIn(since.strftime("%Y-%m-%d"), decoded)
                self.assertIn("manifests/a/Acme/Widget", decoded)
                return FakeResponse(
                    payload=[{"author": {"login": "spectopo"}, "commit": {"author": {"name": "spectobot"}}}]
                )
            if "/search/issues?" in url:
                self.assertIn("created%3A%3E%3D", url)
                return FakeResponse(payload={"items": []})
            raise AssertionError(url)

        plan = plan_package(
            "packages: []\n",
            PackageRequest(winget_id="Acme.Widget"),
            manifest_fetcher=lambda _winget_id: _widget_manifest(),
            http_get=http_get,
            url_ok=url_ok,
            now=datetime(2026, 12, 7, tzinfo=timezone.utc),
        )
        self.assertEqual(plan.status, "skipped")
        self.assertIn("spectopo", plan.message_zh)
        self.assertIn("AUTOMATED_UPDATER_MARKERS", plan.message_zh)
        self.assertIn("保持打开", plan.message_zh)

    def test_api_failure_skips_closed(self):
        plan = find_automated_activity(
            lambda _url: FakeResponse(status_code=503, payload={"message": "unavailable"}),
            "Acme.Widget",
            now=datetime(2026, 12, 7, tzinfo=timezone.utc),
        )
        self.assertIn("无法确认", plan)
        self.assertIn("503", plan)

    def test_human_activity_is_allowed(self):
        http_get = _router(
            [
                (
                    "/commits?",
                    FakeResponse(
                        payload=[
                            {
                                "author": {"login": "octocat"},
                                "commit": {"author": {"name": "A Human"}},
                            }
                        ]
                    ),
                ),
                (
                    "/search/issues?",
                    FakeResponse(
                        payload={
                            "items": [
                                {
                                    "title": "New version: Acme.Widget version 1.2.3",
                                    "user": {"login": "octocat"},
                                }
                            ]
                        }
                    ),
                ),
            ]
        )
        self.assertIsNone(
            find_automated_activity(
                http_get,
                "Acme.Widget",
                now=datetime(2026, 12, 7, tzinfo=timezone.utc),
            )
        )


class ResolveRepoSearchTests(unittest.TestCase):
    def test_github_repo_finds_the_manifest(self):
        def manifest_fetcher(winget_id):
            self.assertEqual(winget_id, "Acme.Widget")
            return _widget_manifest()

        http_get = _router(
            [
                (
                    "/search/code?",
                    FakeResponse(
                        payload={
                            "total_count": 1,
                            "items": [
                                {
                                    "path": "manifests/a/Acme/Widget/1.2.3/Acme.Widget.installer.yaml"
                                }
                            ],
                        }
                    ),
                ),
                ("/commits?", FakeResponse(payload=[])),
                ("/search/issues?", FakeResponse(payload={"items": []})),
                ("/releases/latest", FakeResponse(payload={"tag_name": "v1.2.4"})),
            ]
        )
        plan = plan_package(
            "packages: []\n",
            PackageRequest(github_repo="https://github.com/acme/widget"),
            manifest_fetcher=manifest_fetcher,
            http_get=http_get,
            url_ok=lambda _url: True,
        )
        self.assertEqual(plan.status, "ok", plan.message_zh)
        self.assertEqual(plan.winget_id, "Acme.Widget")

    def test_repo_not_in_winget(self):
        def manifest_fetcher(_winget_id):
            raise AssertionError("manifest should not be fetched when search is empty")

        http_get = _router(
            [
                ("/search/code?", FakeResponse(payload={"total_count": 0, "items": []})),
            ]
        )
        plan = plan_package(
            "packages: []\n",
            PackageRequest(github_repo="acme/widget"),
            manifest_fetcher=manifest_fetcher,
            http_get=http_get,
            url_ok=lambda _url: True,
        )
        self.assertEqual(plan.status, "skipped")
        self.assertIn("新软件包", plan.message_zh)
        self.assertIn("保持打开", plan.message_zh)

    def test_installer_url_must_point_at_the_repo(self):
        def manifest_fetcher(_winget_id):
            return _widget_manifest(
                installers=[
                    {
                        "architecture": "x64",
                        "installer_type": "exe",
                        "scope": "",
                        "locale": "",
                        "url": "https://github.com/other/tool/releases/download/v1.2.3/tool-1.2.3.exe",
                    }
                ]
            )

        http_get = _router(
            [
                (
                    "/search/code?",
                    FakeResponse(
                        payload={
                            "total_count": 1,
                            "items": [
                                {"path": "manifests/o/Other/Tool/1.2.3/Other.Tool.installer.yaml"}
                            ],
                        }
                    ),
                )
            ]
        )
        plan = plan_package(
            "packages: []\n",
            PackageRequest(github_repo="https://github.com/acme/widget"),
            manifest_fetcher=manifest_fetcher,
            http_get=http_get,
            url_ok=lambda _url: True,
        )
        self.assertEqual(plan.status, "skipped")
        self.assertIn("新软件包", plan.message_zh)

    def test_multiple_matches_ask_for_a_winget_id(self):
        def manifest_fetcher(winget_id):
            owner = "acme"
            repo = "widget"
            return _widget_manifest(
                installers=[
                    {
                        "architecture": "x64",
                        "installer_type": "zip",
                        "scope": "",
                        "locale": "",
                        "url": f"https://github.com/{owner}/{repo}/releases/download/v1.2.3/{winget_id}-1.2.3.zip",
                    }
                ]
            )

        http_get = _router(
            [
                (
                    "/search/code?",
                    FakeResponse(
                        payload={
                            "total_count": 2,
                            "items": [
                                {"path": "manifests/a/Acme/Widget/1.2.3/Acme.Widget.installer.yaml"},
                                {"path": "manifests/a/Acme/WidgetCli/1.2.3/Acme.WidgetCli.installer.yaml"},
                            ],
                        }
                    ),
                )
            ]
        )
        plan = plan_package(
            "packages: []\n",
            PackageRequest(github_repo="https://github.com/acme/widget"),
            manifest_fetcher=manifest_fetcher,
            http_get=http_get,
            url_ok=lambda _url: True,
        )
        self.assertEqual(plan.status, "skipped")
        self.assertIn("Acme.Widget", plan.message_zh)
        self.assertIn("Acme.WidgetCli", plan.message_zh)
        self.assertIn("包标识", plan.message_zh)


class PermissionAndTokenTests(unittest.TestCase):
    def test_author_may_add(self):
        self.assertTrue(author_may_add("TianYeeT", "tianyeeT", ""))
        self.assertTrue(author_may_add("helper", "tianyeeT", "write"))
        self.assertTrue(author_may_add("helper", "tianyeeT", "maintain"))
        self.assertTrue(author_may_add("helper", "tianyeeT", "admin"))
        self.assertFalse(author_may_add("stranger", "tianyeeT", "read"))
        self.assertFalse(author_may_add("stranger", "tianyeeT", "triage"))
        self.assertFalse(author_may_add("stranger", "tianyeeT", ""))
        self.assertFalse(author_may_add("", "tianyeeT", "admin"))

    def test_stranger_is_rejected_before_network(self):
        def explode(*_args, **_kwargs):
            raise AssertionError("network should not be used")

        plan = plan_package(
            "packages: []\n",
            PackageRequest(
                winget_id="Acme.Widget",
                author="stranger",
                repository_owner="tianyeeT",
                author_permission="read",
            ),
            manifest_fetcher=explode,
            http_get=explode,
            url_ok=explode,
        )
        self.assertEqual(plan.status, "skipped")
        self.assertIn("stranger", plan.message_zh)

    def test_read_token_preference_and_get_header(self):
        with patch.dict(os.environ, {"WINGET_PKGS_TOKEN": "pat", "GITHUB_TOKEN": "gha"}):
            self.assertEqual(github_read_token(), "pat")
        with patch.dict(os.environ, {"WINGET_PKGS_TOKEN": "", "GITHUB_TOKEN": "gha"}):
            self.assertEqual(github_read_token(), "gha")

        captured = {}

        class Session:
            def get(self, url, timeout=30, headers=None, **kwargs):
                captured["headers"] = headers
                return FakeResponse()

        with patch.dict(os.environ, {"WINGET_PKGS_TOKEN": "pat", "GITHUB_TOKEN": "gha"}):
            _get(Session(), "https://api.github.com/repos/microsoft/winget-pkgs/contents/x")
        self.assertEqual(captured["headers"]["Authorization"], "token pat")

    def test_defaults_reuse_sync_fetch_and_url_resolves(self):
        with patch("add_package._fetch_latest_manifest", return_value={"error": "nope"}) as fetch:
            self.assertEqual(default_manifest_fetcher()("Casey.Just"), {"error": "nope"})
            fetch.assert_called_once()
        with patch("add_package.url_resolves", return_value=True) as resolves:
            self.assertTrue(default_url_ok()("https://example.com/a"))
            resolves.assert_called_once()


class CliAndDocsTests(unittest.TestCase):
    def test_dry_run_does_not_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "packages.yaml"
            original = "packages:\n  - id: just\n    winget-id: Casey.Just\n"
            path.write_text(original, encoding="utf-8")
            manifest = _widget_manifest()
            http_get = _router(
                [
                    ("/commits?", FakeResponse(payload=[])),
                    ("/search/issues?", FakeResponse(payload={"items": []})),
                    ("/releases/latest", FakeResponse(payload={"tag_name": "v1.2.4"})),
                ]
            )
            with patch("add_package.default_http_get", return_value=http_get), patch(
                "add_package.default_manifest_fetcher", return_value=lambda _winget_id: manifest
            ), patch("add_package.default_url_ok", return_value=lambda _url: True):
                stdout = io.StringIO()
                with redirect_stdout(stdout):
                    code = main(
                        [
                            "--config",
                            str(path),
                            "--winget-id",
                            "Acme.Widget",
                            "--write",
                            "--dry-run",
                        ]
                    )
            self.assertEqual(code, 0, stdout.getvalue())
            self.assertIn("status: ok", stdout.getvalue())
            self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_write_appends_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "packages.yaml"
            path.write_text("packages:\n  - id: just\n    winget-id: Casey.Just\n", encoding="utf-8")
            manifest = _widget_manifest()
            http_get = _router(
                [
                    ("/commits?", FakeResponse(payload=[])),
                    ("/search/issues?", FakeResponse(payload={"items": []})),
                    ("/releases/latest", FakeResponse(payload={"tag_name": "v1.2.4"})),
                ]
            )
            with patch("add_package.default_http_get", return_value=http_get), patch(
                "add_package.default_manifest_fetcher", return_value=lambda _winget_id: manifest
            ), patch("add_package.default_url_ok", return_value=lambda _url: True):
                with redirect_stdout(io.StringIO()):
                    code = main(["--config", str(path), "--winget-id", "Acme.Widget", "--write"])
            self.assertEqual(code, 0)
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
            self.assertEqual(
                [item["winget-id"] for item in loaded["packages"]],
                ["Casey.Just", "Acme.Widget"],
            )

    def test_workflow_template_and_readme(self):
        workflow = (ROOT / ".github" / "workflows" / "add-package.yml").read_text(encoding="utf-8")
        self.assertIn("issues:", workflow)
        self.assertIn("opened", workflow)
        self.assertIn("edited", workflow)
        self.assertIn("labeled", workflow)
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("issue_number:", workflow)
        self.assertIn("contents: write", workflow)
        self.assertIn("pull-requests: write", workflow)
        self.assertIn("issues: write", workflow)
        self.assertIn("add-package", workflow)
        self.assertIn("WINGET_PKGS_TOKEN", workflow)
        self.assertIn("add-package/issue-", workflow)
        self.assertNotIn("git push origin main", workflow)
        self.assertIn("add-package-pr.md", workflow)

        form = yaml.safe_load((ROOT / ".github" / "ISSUE_TEMPLATE" / "add-package.yml").read_text(encoding="utf-8"))
        self.assertIn("add-package", form["labels"])
        labels = []
        for item in form["body"]:
            if item.get("type") == "markdown":
                continue
            labels.append(item["attributes"]["label"])
        self.assertIn("winget 包标识", labels)
        self.assertIn("GitHub 仓库", labels)
        self.assertTrue(any(label.startswith("安装类型") for label in labels))
        self.assertTrue(any(label.startswith("安装范围") for label in labels))
        self.assertTrue(any(label.startswith("备注") for label in labels))

        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("Allow GitHub Actions to create and approve pull requests", readme)
        self.assertIn("add-package", readme)
        self.assertIn("AUTOMATED_UPDATER_MARKERS", readme)


if __name__ == "__main__":
    unittest.main()
