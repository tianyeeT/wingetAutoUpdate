"""Unit tests for URL templates, version ordering, and duplicate installers.

Network calls are mocked. Nothing here talks to winget-pkgs or runs komac.
"""

import sys
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from check_updates import VersionChecker  # noqa: E402
from winget_lib import (  # noqa: E402
    align_installer_architectures,
    build_komac_update_command,
    compare_versions,
    duplicates_in_manifest_text,
    expand_config_installers,
    expand_url,
    find_duplicate_reason,
    komac_update_urls,
    needs_manifest_rewrite,
    parse_installer_manifest,
    plan_installer_updates,
    previous_coverage_gaps,
    select_latest_version,
    split_komac_printed_manifests,
    substitute_version,
    title_matches_package,
    unique_urls,
    url_resolves,
    url_to_template,
)


ROOT = Path(__file__).resolve().parents[1]


class VersionSortTests(unittest.TestCase):
    def test_numeric_order_beats_lexicographic(self):
        # The bug: a string sort treats 1.9.0 as newer than 1.10.0.
        self.assertGreater("1.9.0", "1.10.0")
        self.assertEqual(select_latest_version(["1.9.0", "1.10.0", "1.8.0"]), "1.10.0")
        self.assertEqual(compare_versions("1.10.0", "1.9.0"), 1)
        self.assertEqual(compare_versions("1.9.0", "1.10.0"), -1)

    def test_longer_patch_component(self):
        self.assertEqual(select_latest_version(["1.3.9", "1.3.49", "1.3.10"]), "1.3.49")

    def test_non_numeric_directory_is_not_latest(self):
        self.assertEqual(select_latest_version(["RC", "1.9.0", "1.13.11"]), "1.13.11")

    def test_release_sorts_after_prerelease(self):
        self.assertEqual(select_latest_version(["1.2.3-beta", "1.2.3", "1.2.2"]), "1.2.3")
        self.assertEqual(compare_versions("1.2.3", "1.2.3-beta"), 1)

    def test_padding_treats_short_versions_as_equal(self):
        self.assertEqual(compare_versions("1.2", "1.2.0"), 0)
        self.assertEqual(compare_versions("v1.2.3", "1.2.3"), 0)

    def test_checker_uses_numeric_compare(self):
        checker = VersionChecker(str(ROOT / "config" / "packages.yaml"))
        self.assertEqual(checker._compare_versions("1.10.0", "1.9.0"), 1)
        checker._version_dirs_by_id["Casey.Just"] = ["1.9.0", "1.10.0", "1.8.2"]
        package = {"id": "just", "winget-id": "Casey.Just"}
        self.assertTrue(checker._version_already_published(package, "1.10.0"))
        self.assertFalse(checker._version_already_published(package, "1.11.0"))


class UrlTemplateTests(unittest.TestCase):
    def test_version_after_dot_separator(self):
        url = "https://example/v3.0.5/GreenTunnel.Setup.3.0.5.exe"
        self.assertEqual(
            url_to_template(url, "3.0.5"),
            "https://example/v{version}/GreenTunnel.Setup.{version}.exe",
        )

    def test_dotted_version_in_path_and_filename(self):
        url = "https://github.com/casey/just/releases/download/1.59.0/just-1.59.0-x86_64-pc-windows-msvc.zip"
        template = url_to_template(url, "1.59.0")
        self.assertEqual(
            template,
            "https://github.com/casey/just/releases/download/{version}/just-{version}-x86_64-pc-windows-msvc.zip",
        )
        self.assertEqual(expand_url(template, "1.60.0"), url.replace("1.59.0", "1.60.0"))

    def test_underscore_version(self):
        url = (
            "https://github.com/karakun/OpenWebStart/releases/download/"
            "v1.14.1/OpenWebStart_windows-x64_1_14_1.exe"
        )
        template = url_to_template(url, "1.14.1")
        self.assertEqual(
            template,
            "https://github.com/karakun/OpenWebStart/releases/download/"
            "v{version}/OpenWebStart_windows-x64_{version_underscore}.exe",
        )
        self.assertEqual(
            expand_url(template, "1.15.0"),
            "https://github.com/karakun/OpenWebStart/releases/download/"
            "v1.15.0/OpenWebStart_windows-x64_1_15_0.exe",
        )

    def test_legacy_bash_placeholder_still_expands(self):
        template = (
            "https://github.com/karakun/OpenWebStart/releases/download/"
            "v{version}/OpenWebStart_windows-x64_{version//./_}.exe"
        )
        self.assertEqual(
            expand_url(template, "1.14.1"),
            "https://github.com/karakun/OpenWebStart/releases/download/"
            "v1.14.1/OpenWebStart_windows-x64_1_14_1.exe",
        )

    def test_placeholder_order_does_not_eat_underscore_token(self):
        self.assertEqual(
            expand_url("https://example/{version_underscore}/app-{version}.exe", "1.2.3"),
            "https://example/1_2_3/app-1.2.3.exe",
        )

    def test_version_missing_from_url_cannot_be_templated(self):
        url = "https://github.com/bostrot/wslmanager/releases/download/v2.8.0/setup.exe"
        self.assertIsNone(url_to_template(url, "2.8.0.0"))
        self.assertIsNone(substitute_version(url, "2.8.0.0", "2.9.0.0"))

    def test_shorter_version_does_not_match_inside_longer_one(self):
        url = "https://example/download/1.2.3/app-1.2.3.exe"
        self.assertIsNone(url_to_template(url, "1.2"))
        self.assertIsNone(url_to_template("https://example/app-1_20.zip", "1.2"))

    def test_hyphenated_version_is_not_rewritten(self):
        url = "https://example/app-1-2-3.exe"
        self.assertIsNone(url_to_template(url, "1.2.3"))

    def test_substitute_version(self):
        old = "https://example/v1.2.3/app-1.2.3-x64.zip"
        self.assertEqual(
            substitute_version(old, "1.2.3", "1.3.0"),
            "https://example/v1.3.0/app-1.3.0-x64.zip",
        )

    def test_config_uses_underscore_placeholder(self):
        text = (ROOT / "config" / "packages.yaml").read_text(encoding="utf-8")
        self.assertIn("{version_underscore}", text)
        self.assertNotIn("{version//./_}", text)


class DuplicateDetectionTests(unittest.TestCase):
    def test_distinct_architectures_are_not_duplicates(self):
        installers = [
            {"architecture": "x64", "installer_type": "zip", "url": "https://example/x64.zip"},
            {"architecture": "arm64", "installer_type": "zip", "url": "https://example/arm64.zip"},
        ]
        self.assertIsNone(find_duplicate_reason(installers))

    def test_same_architecture_and_url_is_a_duplicate(self):
        row = {"architecture": "x64", "installer_type": "zip", "url": "https://example/x64.zip"}
        reason = find_duplicate_reason([row, dict(row)])
        self.assertIsNotNone(reason)
        self.assertIn("x64", reason)
        self.assertIn("https://example/x64.zip", reason)

    def test_same_url_on_different_architectures_is_allowed(self):
        url = "https://example/qaac.zip"
        installers = [
            {"architecture": "x64", "installer_type": "zip", "url": url},
            {"architecture": "x86", "installer_type": "zip", "url": url},
        ]
        self.assertIsNone(find_duplicate_reason(installers))
        self.assertEqual(unique_urls(installers), [url])

    def test_user_and_machine_scope_share_one_url(self):
        url = "https://example/Spyder.exe"
        installers = [
            {"architecture": "x64", "installer_type": "nullsoft", "scope": "user", "url": url},
            {"architecture": "x64", "installer_type": "nullsoft", "scope": "machine", "url": url},
        ]
        self.assertIsNone(find_duplicate_reason(installers))
        self.assertEqual(unique_urls(installers), [url])

    def test_unspecified_scope_collides_with_explicit_scope(self):
        url = "https://example/app.exe"
        installers = [
            {"architecture": "x64", "installer_type": "exe", "url": url},
            {"architecture": "x64", "installer_type": "exe", "scope": "machine", "url": url},
        ]
        self.assertIsNotNone(find_duplicate_reason(installers))

    def test_manifest_text_with_duplicate_x64_rows(self):
        text = """
PackageVersion: 1.29.0
InstallerType: zip
Installers:
- Architecture: x64
  InstallerUrl: https://example/app_windows_amd64.zip
- Architecture: x64
  InstallerUrl: https://example/app_windows_amd64.zip
"""
        reason = duplicates_in_manifest_text(text)
        self.assertIsNotNone(reason)
        self.assertIn("x64", reason)

    def test_manifest_text_keeps_arm64_row(self):
        text = """
PackageVersion: 1.30.0
InstallerType: zip
Installers:
- Architecture: x64
  InstallerUrl: https://example/app_1.30.0_windows_amd64.zip
- Architecture: arm64
  InstallerUrl: https://example/app_1.30.0_windows_arm64.zip
"""
        self.assertIsNone(duplicates_in_manifest_text(text))
        parsed = parse_installer_manifest(text)
        self.assertEqual(parsed["version"], "1.30.0")
        self.assertEqual(
            [item["architecture"] for item in parsed["installers"]],
            ["x64", "arm64"],
        )

    def test_quoted_version_is_not_parsed_as_a_float(self):
        text = """
PackageVersion: "3.07"
InstallerType: zip
Installers:
- Architecture: x64
  InstallerUrl: https://example/qaac_3.07.zip
"""
        self.assertEqual(parse_installer_manifest(text)["version"], "3.07")

    def test_missing_architecture_would_be_reused(self):
        previous = [
            {"architecture": "x64", "installer_type": "zip", "url": "https://example/x64.zip"},
            {"architecture": "arm64", "installer_type": "zip", "url": "https://example/arm.zip"},
        ]
        chosen = [
            {"architecture": "x64", "installer_type": "zip", "url": "https://example/x64.zip"},
        ]
        self.assertEqual(previous_coverage_gaps(previous, chosen), ["arm64"])
        self.assertEqual(previous_coverage_gaps(previous, previous), [])


class PlanSyncTests(unittest.TestCase):
    def test_fluxzy_relabel_and_add(self):
        config = [
            {
                "architecture": "x64",
                "url": "https://github.com/haga-rak/fluxzy.core/releases/download/v{version}/fluxzy-cli-{version}-win-x86.zip",
                "installer-type": "zip",
            }
        ]
        manifest = [
            {
                "architecture": "x64",
                "installer_type": "zip",
                "url": "https://github.com/haga-rak/fluxzy.core/releases/download/v1.2.3.4/fluxzy-cli-1.2.3.4-win-x64.zip",
            },
            {
                "architecture": "x86",
                "installer_type": "zip",
                "url": "https://github.com/haga-rak/fluxzy.core/releases/download/v1.2.3.4/fluxzy-cli-1.2.3.4-win-x86.zip",
            },
            {
                "architecture": "arm64",
                "installer_type": "zip",
                "url": "https://github.com/haga-rak/fluxzy.core/releases/download/v1.2.3.4/fluxzy-cli-1.2.3.4-win-arm64.zip",
            },
        ]
        plan = plan_installer_updates(config, manifest, "1.2.3.4")
        self.assertEqual(plan["relabels"][0]["from"], "x64")
        self.assertEqual(plan["relabels"][0]["to"], "x86")
        self.assertEqual(sorted(item["architecture"] for item in plan["adds"]), ["arm64", "x64"])
        self.assertEqual(plan["skipped"], [])

    def test_uwscr_gains_x86(self):
        config = [
            {
                "architecture": "x64",
                "url": "https://github.com/stuncloud/UWSCR/releases/download/{version}/UWSCRx64.zip",
                "installer-type": "zip",
            }
        ]
        manifest = [
            {
                "architecture": "x86",
                "installer_type": "zip",
                "url": "https://github.com/stuncloud/UWSCR/releases/download/1.1.11/UWSCRx86.zip",
            },
            {
                "architecture": "x64",
                "installer_type": "zip",
                "url": "https://github.com/stuncloud/UWSCR/releases/download/1.1.11/UWSCRx64.zip",
            },
        ]
        plan = plan_installer_updates(config, manifest, "1.1.11")
        self.assertEqual(plan["relabels"], [])
        self.assertEqual([item["architecture"] for item in plan["adds"]], ["x86"])

    def test_already_complete_packages_do_not_change(self):
        config = [
            {
                "architecture": "x64",
                "url": "https://github.com/carvel-dev/ytt/releases/download/v{version}/ytt-windows-amd64.exe",
                "installer-type": "exe",
            },
            {
                "architecture": "arm64",
                "url": "https://github.com/carvel-dev/ytt/releases/download/v{version}/ytt-windows-arm64.exe",
                "installer-type": "exe",
            },
        ]
        manifest = [
            {
                "architecture": "x64",
                "installer_type": "portable",
                "url": "https://github.com/carvel-dev/ytt/releases/download/v0.56.0/ytt-windows-amd64.exe",
            },
            {
                "architecture": "arm64",
                "installer_type": "portable",
                "url": "https://github.com/carvel-dev/ytt/releases/download/v0.56.0/ytt-windows-arm64.exe",
            },
        ]
        plan = plan_installer_updates(config, manifest, "0.56.0")
        self.assertEqual(plan["relabels"], [])
        self.assertEqual(plan["adds"], [])
        self.assertEqual(plan["notes"], [])

    def test_wsl_version_not_in_url_is_skipped(self):
        config = [
            {
                "architecture": "x64",
                "url": "https://github.com/bostrot/wsl2-distro-manager/releases/download/v{version}/wsl2-distro-manager-v{version}.zip",
                "installer-type": "zip",
            }
        ]
        manifest = [
            {
                "architecture": "x64",
                "installer_type": "inno",
                "url": "https://github.com/bostrot/wslmanager/releases/download/v2.8.0/wsl2-distro-manager-v2.8.0-setup.exe",
            },
            {
                "architecture": "arm64",
                "installer_type": "inno",
                "url": "https://github.com/bostrot/wslmanager/releases/download/v2.8.0/wsl2-distro-manager-v2.8.0-arm64-setup.exe",
            },
        ]
        plan = plan_installer_updates(config, manifest, "2.8.0.0")
        self.assertEqual(plan["adds"], [])
        self.assertEqual(plan["relabels"], [])
        self.assertTrue(any("not a literal token" in item for item in plan["skipped"]))

    def test_wslmanager_config_matches_current_release(self):
        text = (ROOT / "config" / "packages.yaml").read_text(encoding="utf-8")
        package = next(
            item
            for item in yaml.safe_load(text)["packages"]
            if item["id"] == "wsl2-distro-manager"
        )
        source = package["version-source"]
        self.assertEqual(source["owner"], "bostrot")
        self.assertEqual(source["repo"], "wslmanager")
        self.assertEqual(compare_versions("2.8.1", "2.8.1.0"), 0)
        expanded = expand_config_installers(package["installers"], "2.8.1")
        by_arch = {item["architecture"]: item for item in expanded}
        self.assertEqual(
            by_arch["x64"]["url"],
            "https://github.com/bostrot/wslmanager/releases/download/v2.8.1/"
            "wsl2-distro-manager-v2.8.1-setup.exe",
        )
        self.assertEqual(
            by_arch["arm64"]["url"],
            "https://github.com/bostrot/wslmanager/releases/download/v2.8.1/"
            "wsl2-distro-manager-v2.8.1-arm64-setup.exe",
        )
        self.assertEqual(by_arch["x64"]["installer_type"], "inno")
        self.assertEqual(by_arch["arm64"]["installer_type"], "inno")
        manifest = [
            {
                "architecture": "x64",
                "installer_type": "inno",
                "url": by_arch["x64"]["url"],
            },
            {
                "architecture": "arm64",
                "installer_type": "inno",
                "url": by_arch["arm64"]["url"],
            },
        ]
        # PackageVersion 2.8.1.0 is not the 2.8.1 token in the URL, so sync
        # still cannot template these rows. A correct config is left as-is.
        plan = plan_installer_updates(package["installers"], manifest, "2.8.1.0")
        self.assertEqual(plan["adds"], [])
        self.assertEqual(plan["relabels"], [])
        self.assertEqual(plan["notes"], [])
        self.assertTrue(any("not a literal token" in item for item in plan["skipped"]))
        self.assertIsNone(substitute_version(by_arch["x64"]["url"], "2.8.1.0", "2.9.0"))
        next_version = expand_config_installers(package["installers"], "2.9.0")
        self.assertEqual(previous_coverage_gaps(manifest, next_version), [])
        self.assertTrue(
            next_version[0]["url"].endswith("wsl2-distro-manager-v2.9.0-setup.exe")
        )
        self.assertTrue(
            next_version[1]["url"].endswith("wsl2-distro-manager-v2.9.0-arm64-setup.exe")
        )

    def test_same_url_gains_the_other_architecture(self):
        config = [
            {
                "architecture": "x64",
                "url": "https://github.com/nu774/qaac/releases/download/v{version}/qaac_{version}.zip",
                "installer-type": "zip",
            }
        ]
        manifest = [
            {
                "architecture": "x64",
                "installer_type": "zip",
                "url": "https://github.com/nu774/qaac/releases/download/v3.07/qaac_3.07.zip",
            },
            {
                "architecture": "x86",
                "installer_type": "zip",
                "url": "https://github.com/nu774/qaac/releases/download/v3.07/qaac_3.07.zip",
            },
        ]
        plan = plan_installer_updates(config, manifest, "3.07")
        self.assertEqual(plan["relabels"], [])
        self.assertEqual([item["architecture"] for item in plan["adds"]], ["x86"])

    def test_mislabeled_single_architecture(self):
        config = [
            {
                "architecture": "x64",
                "url": "https://github.com/SadeghHayeri/GreenTunnel/releases/download/v{version}/GreenTunnel.Setup.{version}.exe",
                "installer-type": "nullsoft",
            }
        ]
        manifest = [
            {
                "architecture": "x86",
                "installer_type": "nullsoft",
                "url": "https://github.com/SadeghHayeri/GreenTunnel/releases/download/v3.0.5/GreenTunnel.Setup.3.0.5.exe",
            }
        ]
        plan = plan_installer_updates(config, manifest, "3.0.5")
        self.assertEqual(plan["relabels"][0]["to"], "x86")
        self.assertEqual(plan["adds"], [])


class PreviousArchitectureTests(unittest.TestCase):
    def test_same_shape_update_does_not_use_the_structural_rewrite(self):
        previous = [
            {
                "architecture": "x64",
                "installer_type": "inno",
                "url": "https://example/ml-player-setup-6.7.2.exe",
            }
        ]
        selected = [
            {
                "architecture": "x64",
                "installer_type": "inno",
                "url": "https://example/ml-player-setup-6.8.0.exe",
            }
        ]
        self.assertFalse(needs_manifest_rewrite(previous, selected, []))

    def test_komac_urls_lock_one_architecture_and_leave_a_shared_url_alone(self):
        locked = komac_update_urls(
            [
                {
                    "architecture": "x64",
                    "url": "https://example/ml-player-setup-6.8.0.exe",
                }
            ]
        )
        self.assertEqual(locked, ["https://example/ml-player-setup-6.8.0.exe|x64"])

        paired = komac_update_urls(
            [
                {"architecture": "x64", "url": "https://example/app-x64.zip"},
                {"architecture": "arm64", "url": "https://example/app-arm64.zip"},
            ]
        )
        self.assertEqual(
            paired,
            ["https://example/app-x64.zip|x64", "https://example/app-arm64.zip|arm64"],
        )

        shared = komac_update_urls(
            [
                {"architecture": "x64", "scope": "user", "url": "https://example/qaac.zip"},
                {"architecture": "x86", "scope": "user", "url": "https://example/qaac.zip"},
            ]
        )
        self.assertEqual(shared, ["https://example/qaac.zip"])

        scopes = komac_update_urls(
            [
                {"architecture": "x64", "scope": "user", "url": "https://example/same.exe"},
                {"architecture": "x64", "scope": "machine", "url": "https://example/same.exe"},
            ]
        )
        self.assertEqual(scopes, ["https://example/same.exe|x64"])

        self.assertEqual(
            komac_update_urls([{"architecture": "neutral", "url": "https://example/tool.zip"}]),
            ["https://example/tool.zip|neutral"],
        )
        self.assertEqual(
            komac_update_urls([{"architecture": "", "url": "https://example/tool.zip"}]),
            ["https://example/tool.zip"],
        )
        self.assertEqual(
            komac_update_urls(
                [{"architecture": "x64", "url": "https://example/already|x86.exe"}]
            ),
            ["https://example/already|x86.exe"],
        )

    def test_align_restores_x64_when_komac_wrote_x86(self):
        url = "https://example/ml-player-setup-6.8.0.exe"
        sha = "A" * 64
        text = f"""
PackageIdentifier: MarcoML.ml-player
PackageVersion: 6.8.0
InstallerType: inno
ProductCode: '{{guid}}'
Installers:
- Architecture: x86
  InstallerUrl: {url}
  InstallerSha256: {sha}
ManifestType: installer
ManifestVersion: 1.10.0
"""
        corrected, error = align_installer_architectures(
            text, [{"architecture": "x64", "url": url}]
        )
        self.assertIsNone(error)
        parsed = parse_installer_manifest(corrected)
        self.assertEqual([item["architecture"] for item in parsed["installers"]], ["x64"])
        self.assertEqual(parsed["installers"][0]["url"], url)
        self.assertEqual(parsed["installers"][0]["sha256"], sha)
        self.assertIn("ProductCode:", corrected)
        self.assertNotIn("Architecture: x86", corrected)

    def test_align_leaves_a_matching_manifest_unchanged(self):
        text = """
Installers:
- Architecture: x64
  InstallerUrl: https://example/app.exe
  InstallerSha256: AAAA
"""
        corrected, error = align_installer_architectures(
            text, [{"architecture": "x64", "url": "https://example/app.exe"}]
        )
        self.assertIsNone(error)
        self.assertIs(corrected, text)

    def test_align_does_not_guess_when_one_url_has_two_architectures(self):
        url = "https://example/qaac.zip"
        text = f"""
Installers:
- Architecture: arm64
  InstallerUrl: {url}
  InstallerSha256: AAAA
"""
        corrected, error = align_installer_architectures(
            text,
            [
                {"architecture": "x64", "url": url},
                {"architecture": "x86", "url": url},
            ],
        )
        self.assertIsNone(corrected)
        self.assertIn("ambiguous architecture", error)

        allowed, allowed_error = align_installer_architectures(
            text.replace("arm64", "x86"),
            [
                {"architecture": "x64", "url": url},
                {"architecture": "x86", "url": url},
            ],
        )
        self.assertIsNone(allowed_error)
        self.assertIn("Architecture: x86", allowed)

    def test_split_komac_printout_keeps_each_manifest(self):
        stdout = (
            "Latest version of MarcoML.ml-player: 6.7.2\n"
            "# Created with komac v2.17.2\r\n"
            "PackageIdentifier: MarcoML.ml-player\r\n"
            "ManifestType: installer\r\n"
            "Installers:\r\n"
            "- Architecture: x86\r\n"
            "  InstallerUrl: https://example/setup.exe\r\n"
            "\r\n"
            "# Created with komac v2.17.2\r\n"
            "PackageIdentifier: MarcoML.ml-player\r\n"
            "ManifestType: defaultLocale\r\n"
            "\r\n"
            "# Created with komac v2.17.2\r\n"
            "PackageIdentifier: MarcoML.ml-player\r\n"
            "ManifestType: version\r\n"
        )
        chunks = split_komac_printed_manifests(stdout)
        self.assertEqual(
            [yaml.safe_load(chunk)["ManifestType"] for chunk in chunks],
            ["installer", "defaultLocale", "version"],
        )
        self.assertIn("Architecture: x86", chunks[0])


class KomacCommandTests(unittest.TestCase):
    def test_dry_run_does_not_submit_and_urls_are_unique(self):
        command = build_komac_update_command(
            "Carvel.ytt",
            "0.57.0",
            [
                "https://example/amd64.exe",
                "https://example/amd64.exe",
                "https://example/arm64.exe",
            ],
            dry_run=True,
            output="/tmp/komac-out",
        )
        self.assertIn("--dry-run", command)
        self.assertNotIn("--submit", command)
        self.assertEqual(command.count("https://example/amd64.exe"), 1)
        self.assertEqual(command[command.index("--output") + 1], "/tmp/komac-out")

    def test_submit_command(self):
        command = build_komac_update_command(
            "Casey.Just",
            "1.60.0",
            ["https://example/just.zip"],
            submit=True,
        )
        self.assertIn("--submit", command)
        self.assertNotIn("--dry-run", command)
        self.assertNotIn("--skip-pr-check", command)
        self.assertEqual(command[0:4], ["komac", "update", "Casey.Just", "--version"])

    def test_skip_pr_check_is_opt_in(self):
        command = build_komac_update_command(
            "nrittsti.NTag",
            "1.2.17",
            ["https://example/ntag.zip"],
            submit=True,
            skip_pr_check=True,
        )
        self.assertEqual(command[-1], "--skip-pr-check")
        self.assertIn("--submit", command)


class PullRequestMatchTests(unittest.TestCase):
    def test_exact_version_in_title(self):
        title = "New version: Casey.Just version 1.10.0"
        self.assertTrue(title_matches_package(title, "Casey.Just", "1.10.0"))
        self.assertFalse(title_matches_package(title, "Casey.Just", "1.10"))
        self.assertFalse(title_matches_package(title, "Casey.Just", "1.1"))
        self.assertFalse(title_matches_package("New version: Other.Pkg version 1.10.0", "Casey.Just", "1.10.0"))


class UrlResolveTests(unittest.TestCase):
    def test_head_failure_falls_back_to_get(self):
        calls = []

        class Response:
            def __init__(self, status):
                self.status_code = status

            def close(self):
                calls.append("close")

        def http_get(method, url, **kwargs):
            calls.append(method)
            if method == "HEAD":
                return Response(403)
            return Response(200)

        self.assertTrue(url_resolves("https://example/a.zip", http_get=http_get))
        self.assertEqual(calls[:2], ["HEAD", "GET"])

    def test_both_fail(self):
        class Response:
            def __init__(self, status):
                self.status_code = status

            def close(self):
                pass

        def http_get(method, url, **kwargs):
            return Response(404)

        self.assertFalse(url_resolves("https://example/missing", http_get=http_get))


class WorkflowFileTests(unittest.TestCase):
    def test_actions_run_on_node24_majors(self):
        for path in (ROOT / ".github" / "workflows").glob("*.yml"):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("actions/checkout@v4", text, path.name)
            self.assertNotIn("actions/setup-python@v5", text, path.name)
            if "actions/checkout@" in text:
                self.assertIn("actions/checkout@v7", text, path.name)
            if "actions/setup-python@" in text:
                self.assertIn("actions/setup-python@v7", text, path.name)

    def test_update_workflow_only_reads(self):
        text = (ROOT / ".github" / "workflows" / "winget-update.yml").read_text(encoding="utf-8")
        self.assertIn("contents: read", text)
        self.assertNotIn("pull-requests:", text)
        self.assertNotIn("issues:", text)
        self.assertNotIn("KOMAC_VERSION", text)
        self.assertIn("komac_2.17.2-1_amd64.deb", text)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("GitHub 的调度", readme)
        self.assertIn("Approve workflows to run", readme)


if __name__ == "__main__":
    unittest.main()
