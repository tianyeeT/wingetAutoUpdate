"""Release-asset URL resolution and Komac manifest cleanup.

Network calls and Komac are mocked. Nothing here talks to GitHub or winget-pkgs.
"""

import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import check_updates  # noqa: E402
from check_updates import VersionChecker  # noqa: E402
from winget_lib import (  # noqa: E402
    cleaned_manifest_problems,
    find_duplicate_reason,
    infer_architecture,
    match_release_assets,
    parse_installer_manifest,
    rebuild_installer_manifest,
    windows_installer_rejection,
)

ROOT = Path(__file__).resolve().parents[1]
X64_SHA = "A" * 64
ARM_SHA = "B" * 64
X86_SHA = "C" * 64


def _asset(name, url, digest=""):
    return {"name": name, "url": url, "digest": digest, "sha256": digest}


def _response(status, payload=None, text=""):
    class Response:
        def __init__(self):
            self.status_code = status
            self.text = text
            self._payload = payload if payload is not None else {}

        def json(self):
            return self._payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(self.status_code)

    return Response()


class ArchitectureInferenceTests(unittest.TestCase):
    def test_x86_64_and_amd64_are_x64_not_x86(self):
        self.assertEqual(infer_architecture("app-x86_64.exe"), "x64")
        self.assertEqual(infer_architecture("app-amd64.msi"), "x64")
        self.assertEqual(infer_architecture("app-win64.zip"), "x64")
        self.assertEqual(infer_architecture("qpm-windows-x64.zip"), "x64")
        self.assertEqual(infer_architecture("SLADE_3.3.2_win_x86_setup.exe"), "x86")
        self.assertEqual(infer_architecture("setup-win32.exe"), "x86")
        self.assertEqual(infer_architecture("setup-ia32.msi"), "x86")
        self.assertEqual(infer_architecture("qpm-windows-arm64.zip"), "arm64")
        self.assertEqual(infer_architecture("tool-aarch64.exe"), "arm64")
        self.assertIsNone(infer_architecture("Polygammon_install_0.60.0.exe"))

    def test_non_windows_and_checksums_are_rejected(self):
        self.assertIsNotNone(windows_installer_rejection("SLADE.AppImage"))
        self.assertIsNotNone(windows_installer_rejection("SLADE_3.3.2_macos_arm64.dmg"))
        self.assertIsNotNone(windows_installer_rejection("qpm-linux-x64.zip"))
        self.assertIsNotNone(windows_installer_rejection("qpm-macos-arm64.zip"))
        self.assertIsNotNone(windows_installer_rejection("ntag-1.2.17-win_setup_sha256.txt"))
        self.assertIsNone(windows_installer_rejection("Polygammon_install_0.60.0.exe"))
        self.assertIsNone(windows_installer_rejection("SLADE_3.3.2_win_x64.7z"))


class ReleaseMatchTests(unittest.TestCase):
    def test_slade_drops_missing_x86_and_prefers_exe_over_7z(self):
        previous = [
            {
                "architecture": "x86",
                "installer_type": "inno",
                "scope": "machine",
                "url": "https://github.com/sirjuddington/SLADE/releases/download/3.3.0/SLADE_3.3.0_win_x86_setup.exe",
            },
            {
                "architecture": "x64",
                "installer_type": "inno",
                "scope": "machine",
                "url": "https://github.com/sirjuddington/SLADE/releases/download/3.3.0/SLADE_3.3.0_win_x64_setup.exe",
            },
        ]
        assets = [
            _asset("SLADE.AppImage", "https://example/SLADE.AppImage"),
            _asset("SLADE_3.3.2_macos_x64.dmg", "https://example/mac.dmg"),
            _asset("SLADE_3.3.2_win_x64.7z", "https://example/SLADE_3.3.2_win_x64.7z"),
            _asset(
                "SLADE_3.3.2_win_x64_setup.exe",
                "https://example/SLADE_3.3.2_win_x64_setup.exe",
                X64_SHA,
            ),
        ]
        matched = match_release_assets(
            assets, previous, [], old_version="3.3.0", new_version="3.3.2"
        )
        self.assertEqual(matched["ambiguous"], [])
        self.assertEqual([item["architecture"] for item in matched["installers"]], ["x64"])
        self.assertTrue(matched["installers"][0]["url"].endswith("SLADE_3.3.2_win_x64_setup.exe"))
        self.assertEqual([item["architecture"] for item in matched["dropped"]], ["x86"])
        ignored = "\n".join(matched["ignored"])
        self.assertIn("SLADE_3.3.2_win_x64.7z", ignored)
        self.assertIn("AppImage", ignored)
        self.assertNotIn("win_x86", matched["installers"][0]["url"])

    def test_hyphen_versus_underscore_keeps_ntag_x86(self):
        previous = [
            {
                "architecture": "x86",
                "installer_type": "nullsoft",
                "scope": "machine",
                "locale": "en-US",
                "url": "https://github.com/nrittsti/ntag/releases/download/v1.2.15/ntag-1.2.15-win-setup.exe",
            }
        ]
        config = [
            {
                "architecture": "x64",
                "installer_type": "zip",
                "url": "https://github.com/nrittsti/ntag/releases/download/v1.2.17/ntag-1.2.17-win_bin.zip",
            }
        ]
        assets = [
            _asset(
                "ntag-1.2.17-win_setup.exe",
                "https://github.com/nrittsti/ntag/releases/download/v1.2.17/ntag-1.2.17-win_setup.exe",
                X86_SHA,
            ),
            _asset(
                "ntag-1.2.17-win_bin.zip",
                "https://github.com/nrittsti/ntag/releases/download/v1.2.17/ntag-1.2.17-win_bin.zip",
                X64_SHA,
            ),
            _asset("ntag-1.2.17-linux_bin.tar.gz", "https://example/linux.tar.gz"),
            _asset("ntag-1.2.17-win_setup_sha256.txt", "https://example/sha.txt"),
        ]
        matched = match_release_assets(
            assets, previous, config, old_version="1.2.15", new_version="1.2.17"
        )
        self.assertEqual(matched["dropped"], [])
        self.assertEqual(matched["ambiguous"], [])
        by_arch = {item["architecture"]: item["url"] for item in matched["installers"]}
        self.assertTrue(by_arch["x86"].endswith("ntag-1.2.17-win_setup.exe"))
        self.assertNotIn("win-setup", by_arch["x86"])
        self.assertTrue(by_arch["x64"].endswith("ntag-1.2.17-win_bin.zip"))

    def test_renamed_product_without_arch_token_keeps_previous_arch(self):
        previous = [
            {
                "architecture": "x86",
                "installer_type": "nullsoft",
                "scope": "machine",
                "url": "https://github.com/nikpapa/Palamedes/releases/download/0.55.0/Palamedes_install_0.55.0.exe",
            }
        ]
        assets = [
            _asset(
                "Polygammon_install_0.60.0.exe",
                "https://github.com/nikpapa/Palamedes/releases/download/0.60.0/Polygammon_install_0.60.0.exe",
                X64_SHA,
            )
        ]
        matched = match_release_assets(
            assets, previous, [], old_version="0.55.0", new_version="0.60.0"
        )
        self.assertEqual(matched["dropped"], [])
        self.assertEqual(matched["installers"][0]["architecture"], "x86")
        self.assertTrue(matched["installers"][0]["url"].endswith("Polygammon_install_0.60.0.exe"))

    def test_template_404_name_is_not_a_drop_when_renamed_asset_exists(self):
        previous = [
            {
                "architecture": "x64",
                "installer_type": "exe",
                "url": "https://example/download/1.0.0/Tool-1.0.0-win-x64.exe",
            }
        ]
        assets = [
            _asset(
                "Tool-1.1.0-win_x64.exe",
                "https://example/download/1.1.0/Tool-1.1.0-win_x64.exe",
                X64_SHA,
            )
        ]
        matched = match_release_assets(
            assets, previous, [], old_version="1.0.0", new_version="1.1.0"
        )
        self.assertEqual(matched["dropped"], [])
        self.assertEqual(matched["installers"][0]["architecture"], "x64")
        self.assertTrue(matched["installers"][0]["url"].endswith("Tool-1.1.0-win_x64.exe"))

    def test_qpm_keeps_x64_zip_adds_arm64_and_drops_missing_installer(self):
        previous = [
            {
                "architecture": "x64",
                "installer_type": "zip",
                "nested_installer_type": "portable",
                "url": "https://github.com/QuestPackageManager/QPM.CLI/releases/download/v1.5.11/qpm-windows-x64.zip",
            },
            {
                "architecture": "x64",
                "installer_type": "zip",
                "nested_installer_type": "inno",
                "url": "https://github.com/QuestPackageManager/QPM.CLI/releases/download/v1.5.11/installer-windows-x64.zip",
            },
        ]
        assets = [
            _asset("qpm-linux-x64.zip", "https://example/qpm-linux-x64.zip"),
            _asset("qpm-macos-arm64.zip", "https://example/qpm-macos-arm64.zip"),
            _asset(
                "qpm-windows-x64.zip",
                "https://github.com/QuestPackageManager/QPM.CLI/releases/download/v1.5.12/qpm-windows-x64.zip",
                X64_SHA,
            ),
            _asset(
                "qpm-windows-arm64.zip",
                "https://github.com/QuestPackageManager/QPM.CLI/releases/download/v1.5.12/qpm-windows-arm64.zip",
                ARM_SHA,
            ),
        ]
        matched = match_release_assets(
            assets, previous, [], old_version="1.5.11", new_version="1.5.12"
        )
        self.assertEqual(matched["ambiguous"], [])
        urls = {item["architecture"]: item["url"] for item in matched["installers"]}
        self.assertTrue(urls["x64"].endswith("qpm-windows-x64.zip"))
        self.assertTrue(urls["arm64"].endswith("qpm-windows-arm64.zip"))
        self.assertEqual(matched["installers"][1]["nested_installer_type"], "portable")
        self.assertEqual(len(matched["dropped"]), 1)
        self.assertEqual(matched["dropped"][0]["nested_installer_type"], "inno")
        self.assertNotIn("installer-windows", " ".join(urls.values()))

    def test_ambiguous_assets_are_ignored_and_do_not_drop(self):
        previous = [
            {
                "architecture": "x64",
                "installer_type": "exe",
                "url": "https://example/old/app-1.0.0.exe",
            }
        ]
        assets = [
            _asset("Alpha_setup.exe", "https://example/Alpha_setup.exe"),
            _asset("Beta_setup.exe", "https://example/Beta_setup.exe"),
        ]
        matched = match_release_assets(
            assets, previous, [], old_version="1.0.0", new_version="1.1.0"
        )
        self.assertEqual(matched["installers"], [])
        self.assertEqual(matched["dropped"], [])
        self.assertTrue(matched["ambiguous"])
        reason = " ".join(matched["ambiguous"])
        self.assertIn("Alpha_setup.exe", reason)
        self.assertIn("Beta_setup.exe", reason)

    def test_config_filename_picks_one_asset_when_the_architecture_is_ambiguous(self):
        previous = [
            {
                "architecture": "x64",
                "installer_type": "zip",
                "url": "https://github.com/Serg-Norseman/GEDKeeper/releases/download/v3.11.0/gedkeeper_3.11.0_win64.zip",
            }
        ]
        config = [
            {
                "architecture": "x64",
                "installer_type": "nullsoft",
                "url": "https://github.com/Serg-Norseman/GEDKeeper/releases/download/v3.15.0/gedkeeper_3.15.0_win64.exe",
            }
        ]
        assets = [
            _asset(
                "gedkeeper_3.15.0_win64.exe",
                "https://github.com/Serg-Norseman/GEDKeeper/releases/download/v3.15.0/gedkeeper_3.15.0_win64.exe",
                X64_SHA,
            ),
            _asset(
                "gedkeeper_3.15.0_win64_portable.zip",
                "https://github.com/Serg-Norseman/GEDKeeper/releases/download/v3.15.0/gedkeeper_3.15.0_win64_portable.zip",
            ),
            _asset(
                "gedkeeper_3.15.0_win64_cli.zip",
                "https://github.com/Serg-Norseman/GEDKeeper/releases/download/v3.15.0/gedkeeper_3.15.0_win64_cli.zip",
            ),
            _asset("gedkeeper_3.15.0.dmg", "https://example/gedkeeper_3.15.0.dmg"),
        ]
        matched = match_release_assets(
            assets, previous, config, old_version="3.11.0", new_version="3.15.0"
        )
        self.assertEqual(matched["ambiguous"], [])
        self.assertEqual(len(matched["installers"]), 1)
        self.assertTrue(matched["installers"][0]["url"].endswith("gedkeeper_3.15.0_win64.exe"))
        self.assertEqual(matched["installers"][0]["architecture"], "x64")


class ManifestRewriteTests(unittest.TestCase):
    def test_dropped_architecture_is_removed_from_komac_output(self):
        # Komac inherited the x86 row and pointed it at the x64 URL.
        text = f"""
PackageIdentifier: srjuddington.slade
PackageVersion: 1.10
InstallerType: inno
Scope: machine
Installers:
- Architecture: x86
  InstallerUrl: https://example/SLADE_3.3.2_win_x64_setup.exe
  InstallerSha256: {X86_SHA}
- Architecture: x64
  InstallerUrl: https://example/SLADE_3.3.2_win_x64_setup.exe
  InstallerSha256: {X64_SHA}
ManifestType: installer
ManifestVersion: 3.07
"""
        selected = [
            {
                "architecture": "x64",
                "installer_type": "inno",
                "scope": "machine",
                "url": "https://example/SLADE_3.3.2_win_x64_setup.exe",
                "sha256": X64_SHA,
            }
        ]
        dropped = [
            {
                "architecture": "x86",
                "installer_type": "inno",
                "url": "https://example/SLADE_3.3.0_win_x86_setup.exe",
            }
        ]
        rewritten, error = rebuild_installer_manifest(text, selected)
        self.assertIsNone(error)
        self.assertIn("PackageVersion: 1.10", rewritten)
        self.assertIn("ManifestVersion: 3.07", rewritten)
        self.assertIsNone(cleaned_manifest_problems(rewritten, selected, dropped))
        parsed = parse_installer_manifest(rewritten)
        self.assertEqual([item["architecture"] for item in parsed["installers"]], ["x64"])
        self.assertNotIn("win_x86", rewritten)
        self.assertIsNone(find_duplicate_reason(parsed["installers"]))

    def test_new_arch_is_added_and_duplicate_x64_row_is_not_kept(self):
        text = f"""
PackageIdentifier: QuestPackageManager.QuestPackageManager
PackageVersion: 1.5.12
InstallerType: zip
NestedInstallerType: portable
Installers:
- Architecture: x64
  NestedInstallerFiles:
  - RelativeFilePath: qpm.exe
  InstallerUrl: https://example/qpm-windows-x64.zip
  InstallerSha256: {X64_SHA}
- Architecture: x64
  NestedInstallerFiles:
  - RelativeFilePath: qpm.exe
    PortableCommandAlias: qpm
  InstallerUrl: https://example/qpm-windows-x64.zip
  InstallerSha256: {X64_SHA}
ManifestType: installer
ManifestVersion: 1.10.0
"""
        selected = [
            {
                "architecture": "x64",
                "installer_type": "zip",
                "nested_installer_type": "portable",
                "url": "https://example/qpm-windows-x64.zip",
                "sha256": X64_SHA,
                "file_type": "zip",
            },
            {
                "architecture": "arm64",
                "installer_type": "zip",
                "nested_installer_type": "portable",
                "url": "https://example/qpm-windows-arm64.zip",
                "sha256": ARM_SHA.lower(),
                "file_type": "zip",
                "new": True,
            },
        ]
        dropped = [
            {
                "architecture": "x64",
                "installer_type": "zip",
                "nested_installer_type": "inno",
                "url": "https://example/installer-windows-x64.zip",
            }
        ]
        rewritten, error = rebuild_installer_manifest(text, selected)
        self.assertIsNone(error)
        self.assertIsNone(cleaned_manifest_problems(rewritten, selected, dropped))
        parsed = parse_installer_manifest(rewritten)
        self.assertEqual(
            [item["architecture"] for item in parsed["installers"]],
            ["x64", "arm64"],
        )
        self.assertEqual(parsed["installers"][1]["sha256"], ARM_SHA)
        self.assertNotIn("installer-windows", rewritten)
        self.assertEqual(rewritten.lower().count("architecture: x64"), 1)
        self.assertIn("PortableCommandAlias: qpm", rewritten)
        self.assertGreaterEqual(rewritten.count("PortableCommandAlias: qpm"), 2)


class CheckerReleaseTests(unittest.TestCase):
    def setUp(self):
        self.checker = VersionChecker(str(ROOT / "config" / "packages.yaml"))

    def test_previous_manifest_urls_win_without_calling_releases(self):
        package = self._package(
            "slade",
            "srjuddington.slade",
            "sirjuddington",
            "SLADE",
            "https://example/{version}/Setup_SLADE_{version}.exe",
        )
        manifest = """
PackageVersion: 3.3.0
InstallerType: inno
Installers:
- Architecture: x64
  InstallerUrl: https://example/3.3.0/SLADE_3.3.0_win_x64_setup.exe
"""
        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            if "releases" in url:
                raise AssertionError(url)
            return _response(200, text=manifest)

        self.checker._get = fake_get
        self.checker._latest_dir_by_id[package["winget-id"]] = "3.3.0"
        with mock.patch.object(check_updates, "url_resolves", return_value=True):
            chosen = self.checker._resolve_update_installers(package, "3.3.0", "3.3.2")
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen[0]["url"], "https://example/3.3.2/SLADE_3.3.2_win_x64_setup.exe")
        self.assertFalse(self.checker._manifest_plans["slade"]["rewrite"])
        self.assertFalse(any("releases" in url for url in calls))

    def test_wslmanager_uses_config_when_manifest_version_is_not_in_the_url(self):
        package = next(
            item
            for item in self.checker.config["packages"]
            if item["id"] == "wsl2-distro-manager"
        )
        manifest = """
PackageVersion: 2.8.1.0
InstallerLocale: en-US
InstallerType: inno
Scope: machine
Installers:
- Architecture: x64
  InstallerUrl: https://github.com/bostrot/wslmanager/releases/download/v2.8.1/wsl2-distro-manager-v2.8.1-setup.exe
- Architecture: arm64
  InstallerUrl: https://github.com/bostrot/wslmanager/releases/download/v2.8.1/wsl2-distro-manager-v2.8.1-arm64-setup.exe
"""
        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            if "releases" in url:
                raise AssertionError(url)
            return _response(200, text=manifest)

        self.checker._get = fake_get
        self.checker._latest_dir_by_id[package["winget-id"]] = "2.8.1.0"
        with mock.patch.object(check_updates, "url_resolves", return_value=True):
            chosen = self.checker._resolve_update_installers(package, "2.8.1.0", "2.9.0")
        self.assertIsNotNone(chosen)
        by_arch = {item["architecture"]: item["url"] for item in chosen}
        self.assertEqual(
            by_arch["x64"],
            "https://github.com/bostrot/wslmanager/releases/download/v2.9.0/"
            "wsl2-distro-manager-v2.9.0-setup.exe",
        )
        self.assertEqual(
            by_arch["arm64"],
            "https://github.com/bostrot/wslmanager/releases/download/v2.9.0/"
            "wsl2-distro-manager-v2.9.0-arm64-setup.exe",
        )
        self.assertFalse(any("releases" in url for url in calls))

    def test_slade_x86_is_dropped_only_after_the_release_is_checked(self):
        package = self._package(
            "slade",
            "srjuddington.slade",
            "sirjuddington",
            "SLADE",
            "https://github.com/sirjuddington/SLADE/releases/download/{version}/Setup_SLADE_{version}.exe",
        )
        manifest = """
PackageVersion: 3.3.0
InstallerType: inno
Scope: machine
Installers:
- Architecture: x86
  InstallerUrl: https://github.com/sirjuddington/SLADE/releases/download/3.3.0/SLADE_3.3.0_win_x86_setup.exe
- Architecture: x64
  InstallerUrl: https://github.com/sirjuddington/SLADE/releases/download/3.3.0/SLADE_3.3.0_win_x64_setup.exe
"""
        release = {
            "tag_name": "3.3.2",
            "assets": [
                {"name": "SLADE.AppImage", "browser_download_url": "https://example/SLADE.AppImage"},
                {
                    "name": "SLADE_3.3.2_win_x64.7z",
                    "browser_download_url": "https://github.com/sirjuddington/SLADE/releases/download/3.3.2/SLADE_3.3.2_win_x64.7z",
                },
                {
                    "name": "SLADE_3.3.2_win_x64_setup.exe",
                    "browser_download_url": "https://github.com/sirjuddington/SLADE/releases/download/3.3.2/SLADE_3.3.2_win_x64_setup.exe",
                    "digest": "sha256:" + X64_SHA,
                },
            ],
        }
        self._install_http(package, manifest, release)
        with mock.patch.object(check_updates, "url_resolves", side_effect=self._resolves_except("win_x86", "Setup_SLADE")):
            chosen = self.checker._resolve_update_installers(package, "3.3.0", "3.3.2")
        self.assertEqual([item["architecture"] for item in chosen], ["x64"])
        self.assertTrue(chosen[0]["url"].endswith("win_x64_setup.exe"))
        plan = self.checker._manifest_plans["slade"]
        self.assertTrue(plan["rewrite"])
        self.assertEqual([item["architecture"] for item in plan["dropped"]], ["x86"])

    def test_missing_release_does_not_drop_on_template_404(self):
        package = self._package(
            "slade",
            "srjuddington.slade",
            "sirjuddington",
            "SLADE",
            "https://github.com/sirjuddington/SLADE/releases/download/{version}/Setup_SLADE_{version}.exe",
        )
        manifest = """
PackageVersion: 3.3.0
InstallerType: inno
Installers:
- Architecture: x86
  InstallerUrl: https://github.com/sirjuddington/SLADE/releases/download/3.3.0/SLADE_3.3.0_win_x86_setup.exe
- Architecture: x64
  InstallerUrl: https://github.com/sirjuddington/SLADE/releases/download/3.3.0/SLADE_3.3.0_win_x64_setup.exe
"""

        def fake_get(url, **kwargs):
            if "releases" in url:
                return _response(500, {})
            return _response(200, text=manifest)

        self.checker._get = fake_get
        self.checker._latest_dir_by_id[package["winget-id"]] = "3.3.0"
        with mock.patch.object(check_updates, "url_resolves", return_value=False):
            chosen = self.checker._resolve_update_installers(package, "3.3.0", "3.3.2")
        self.assertIsNone(chosen)
        self.assertNotIn("slade", self.checker._manifest_plans)

    def test_ntag_hyphen_404_uses_underscore_asset(self):
        package = self._package(
            "ntag",
            "nrittsti.NTag",
            "nrittsti",
            "ntag",
            "https://github.com/nrittsti/ntag/releases/download/v{version}/ntag-{version}-win_bin.zip",
            pattern=r"^v?(\d+\.\d+\.\d+)$",
            tag_filter=r"^v?\d+\.\d+\.\d+$",
        )
        manifest = """
PackageVersion: 1.2.15
InstallerLocale: en-US
InstallerType: nullsoft
Scope: machine
Installers:
- Architecture: x86
  InstallerUrl: https://github.com/nrittsti/ntag/releases/download/v1.2.15/ntag-1.2.15-win-setup.exe
"""
        release = {
            "tag_name": "v1.2.17",
            "assets": [
                {
                    "name": "ntag-1.2.17-win_setup.exe",
                    "browser_download_url": "https://github.com/nrittsti/ntag/releases/download/v1.2.17/ntag-1.2.17-win_setup.exe",
                    "digest": "sha256:" + X86_SHA,
                },
                {
                    "name": "ntag-1.2.17-win_bin.zip",
                    "browser_download_url": "https://github.com/nrittsti/ntag/releases/download/v1.2.17/ntag-1.2.17-win_bin.zip",
                    "digest": "sha256:" + X64_SHA,
                },
            ],
        }
        self._install_http(package, manifest, release)

        def resolves(url, **kwargs):
            return "win-setup" not in url

        with mock.patch.object(check_updates, "url_resolves", side_effect=resolves):
            chosen = self.checker._resolve_update_installers(package, "1.2.15", "1.2.17")
        by_arch = {item["architecture"]: item["url"] for item in chosen}
        self.assertTrue(by_arch["x86"].endswith("ntag-1.2.17-win_setup.exe"))
        self.assertEqual(self.checker._manifest_plans["ntag"]["dropped"], [])

    def test_ambiguous_release_skips_the_package(self):
        package = self._package(
            "demo",
            "Example.Demo",
            "example",
            "demo",
            "https://example/{version}/missing-{version}.exe",
        )
        manifest = """
PackageVersion: 1.0.0
InstallerType: exe
Installers:
- Architecture: x64
  InstallerUrl: https://example/1.0.0/app-1.0.0.exe
"""
        release = {
            "tag_name": "1.1.0",
            "assets": [
                {"name": "Alpha_setup.exe", "browser_download_url": "https://example/Alpha_setup.exe"},
                {"name": "Beta_setup.exe", "browser_download_url": "https://example/Beta_setup.exe"},
            ],
        }
        self._install_http(package, manifest, release)
        with mock.patch.object(check_updates, "url_resolves", return_value=False):
            chosen = self.checker._resolve_update_installers(package, "1.0.0", "1.1.0")
        self.assertIsNone(chosen)
        self.assertNotIn("demo", self.checker._manifest_plans)

    def _package(self, pkg_id, winget_id, owner, repo, url, pattern=r"^(\d+\.\d+\.\d+)$", tag_filter=r"^\d+\.\d+\.\d+$"):
        return {
            "id": pkg_id,
            "winget-id": winget_id,
            "version-source": {"type": "github", "owner": owner, "repo": repo},
            "version-parser": {"type": "regex", "pattern": pattern, "tag-filter": tag_filter},
            "installers": [{"architecture": "x64", "url": url, "installer-type": "exe"}],
            "skip-checks": [],
        }

    def _install_http(self, package, manifest, release):
        def fake_get(url, **kwargs):
            if "releases/latest" in url or "/releases/tags/" in url:
                return _response(200, release)
            if url.endswith(".yaml"):
                return _response(200, text=manifest)
            return _response(404, text="")

        self.checker._get = fake_get
        self.checker._latest_dir_by_id[package["winget-id"]] = manifest.split("PackageVersion:", 1)[1].split()[0]

    @staticmethod
    def _resolves_except(*needles):
        def resolves(url, **kwargs):
            return not any(needle in url for needle in needles)

        return resolves


class KomacSubmitPathTests(unittest.TestCase):
    def setUp(self):
        self.checker = VersionChecker(str(ROOT / "config" / "packages.yaml"))
        self.package = {
            "id": "slade",
            "winget-id": "srjuddington.slade",
            "version-source": {"type": "github", "owner": "sirjuddington", "repo": "SLADE"},
            "version-parser": {"type": "regex", "pattern": r"^(\d+\.\d+\.\d+)$"},
            "installers": [],
        }
        self.selected = [
            {
                "architecture": "x64",
                "installer_type": "inno",
                "scope": "machine",
                "url": "https://example/SLADE_3.3.2_win_x64_setup.exe",
                "sha256": X64_SHA,
            }
        ]
        self.dropped = [
            {
                "architecture": "x86",
                "installer_type": "inno",
                "scope": "machine",
                "url": "https://example/SLADE_3.3.0_win_x86_setup.exe",
            }
        ]
        self.checker._manifest_plans["slade"] = {
            "previous": self.dropped + self.selected,
            "selected": self.selected,
            "dropped": self.dropped,
            "rewrite": True,
        }

    def test_submit_input_does_not_keep_dropped_architecture(self):
        calls = []
        submitted = {}

        def fake_run(command, **kwargs):
            calls.append(list(command))
            if "--dry-run" in command:
                output = command[command.index("--output") + 1]
                path = Path(output) / "srjuddington.slade.installer.yaml"
                path.write_text(
                    f"""
PackageIdentifier: srjuddington.slade
PackageVersion: 3.3.2
InstallerType: inno
Scope: machine
Installers:
- Architecture: x86
  InstallerUrl: https://example/SLADE_3.3.2_win_x64_setup.exe
  InstallerSha256: {X86_SHA}
- Architecture: x64
  InstallerUrl: https://example/SLADE_3.3.2_win_x64_setup.exe
  InstallerSha256: {X64_SHA}
ManifestType: installer
ManifestVersion: 1.10.0
""",
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(command, 0, stdout="dry-run ok", stderr="")
            if len(command) > 1 and command[1] == "submit":
                manifest = next(Path(command[2]).rglob("*.yaml"))
                submitted["text"] = manifest.read_text(encoding="utf-8")
                submitted["command"] = list(command)
                return subprocess.CompletedProcess(
                    command,
                    0,
                    stdout="Successfully created a pull request https://example/pull/1\n",
                    stderr="",
                )
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="unexpected")

        with mock.patch.object(check_updates.shutil, "which", return_value="/usr/bin/komac"), mock.patch.object(
            check_updates.subprocess, "run", side_effect=fake_run
        ):
            ok = self.checker._submit_update(self.package, "3.3.2", self.selected)
        self.assertTrue(ok)
        self.assertEqual(self.checker.submission_failures, [])
        self.assertEqual(calls[0][1], "update")
        self.assertIn("--dry-run", calls[0])
        self.assertNotIn("--submit", calls[0])
        self.assertFalse(any("|" in arg for arg in calls[0]))
        self.assertEqual(submitted["command"][1], "submit")
        self.assertIn("--yes", submitted["command"])
        parsed = parse_installer_manifest(submitted["text"])
        self.assertEqual([item["architecture"] for item in parsed["installers"]], ["x64"])
        self.assertNotIn("Architecture: x86", submitted["text"])
        self.assertNotIn("win_x86", submitted["text"])
        self.assertNotIn("3.3.0", submitted["text"])

    def test_rewrite_is_skipped_when_komac_is_missing(self):
        with mock.patch.object(check_updates.shutil, "which", return_value=None), mock.patch.object(
            check_updates.subprocess, "run"
        ) as run:
            ok = self.checker._submit_update(self.package, "3.3.2", self.selected)
        self.assertTrue(ok)
        self.assertEqual(self.checker.submission_failures, [])
        run.assert_not_called()

    def test_komac_submit_failure_fails_the_job(self):
        def fake_run(command, **kwargs):
            if "--dry-run" in command:
                output = command[command.index("--output") + 1]
                Path(output, "pkg.installer.yaml").write_text(
                    f"""
PackageIdentifier: srjuddington.slade
PackageVersion: 3.3.2
InstallerType: inno
Installers:
- Architecture: x64
  InstallerUrl: https://example/SLADE_3.3.2_win_x64_setup.exe
  InstallerSha256: {X64_SHA}
ManifestType: installer
ManifestVersion: 1.10.0
""",
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="token rejected")

        with mock.patch.object(check_updates.shutil, "which", return_value="/usr/bin/komac"), mock.patch.object(
            check_updates.subprocess, "run", side_effect=fake_run
        ):
            ok = self.checker._submit_update(self.package, "3.3.2", self.selected)
        self.assertFalse(ok)
        self.assertEqual(self.checker.submission_failures, ["slade"])

    def test_update_submit_failure_fails_the_job(self):
        package = {
            "id": "just",
            "winget-id": "Casey.Just",
            "version-source": {"type": "github", "owner": "casey", "repo": "just"},
            "version-parser": {"type": "regex", "pattern": r"v?(\d+\.\d+\.\d+)"},
            "installers": [],
        }
        installers = [
            {"architecture": "x64", "installer_type": "zip", "url": "https://example/just.zip"}
        ]
        self.checker.config = {"packages": [package]}

        def resolve(pkg, current, new):
            self.checker._manifest_plans[pkg["id"]] = {
                "previous": installers,
                "selected": installers,
                "dropped": [],
                "rewrite": False,
            }
            return installers

        self.checker._get_latest_version = lambda pkg: "2.0.0"
        self.checker._get_current_winget_version = lambda pkg: "1.0.0"
        self.checker._version_already_published = lambda pkg, version: False
        self.checker._has_existing_pr = lambda winget_id, version: False
        self.checker._resolve_update_installers = resolve
        self.checker._dry_run_duplicate_reason = lambda *args, **kwargs: None
        self.checker._execute_komac_update = lambda package_id, command: "failed"
        self.checker._collect_validation_errors = lambda: None
        self.assertEqual(self.checker.run_checks(), 1)
        self.assertEqual(self.checker.submission_failures, ["just"])

    def test_duplicate_dry_run_still_skips_without_failing_the_job(self):
        package = {
            "id": "just",
            "winget-id": "Casey.Just",
            "version-source": {"type": "github", "owner": "casey", "repo": "just"},
            "version-parser": {"type": "regex", "pattern": r"v?(\d+\.\d+\.\d+)"},
            "installers": [],
        }
        installers = [
            {"architecture": "x64", "installer_type": "zip", "url": "https://example/just.zip"}
        ]
        self.checker.config = {"packages": [package]}

        def resolve(pkg, current, new):
            self.checker._manifest_plans[pkg["id"]] = {
                "previous": installers,
                "selected": installers,
                "dropped": [],
                "rewrite": False,
            }
            return installers

        self.checker._get_latest_version = lambda pkg: "2.0.0"
        self.checker._get_current_winget_version = lambda pkg: "1.0.0"
        self.checker._version_already_published = lambda pkg, version: False
        self.checker._has_existing_pr = lambda winget_id, version: False
        self.checker._resolve_update_installers = resolve
        self.checker._dry_run_duplicate_reason = (
            lambda *args, **kwargs: "duplicate installer entry for architecture x64"
        )
        self.checker._execute_komac_update = lambda package_id, command: (_ for _ in ()).throw(
            AssertionError("submit should not run")
        )
        self.checker._collect_validation_errors = lambda: None
        self.assertEqual(self.checker.run_checks(), 0)
        self.assertEqual(self.checker.submission_failures, [])


ML_PLAYER_URL = (
    "https://github.com/marcomolinaleija/ml-player-releases/releases/download/"
    "v6.8.0/ml-player-setup-6.8.0.exe"
)


def _komac_manifest(kind, body):
    return (
        f"# Created with komac v2.17.2\n"
        f"# yaml-language-server: $schema=https://aka.ms/winget-manifest.{kind}.1.10.0.schema.json\n"
        f"\n{body.strip()}\n"
    )


def _ml_player_stdout(architecture):
    installer = _komac_manifest(
        "installer",
        f"""
PackageIdentifier: MarcoML.ml-player
PackageVersion: 6.8.0
InstallerType: inno
ProductCode: '{{8F0A2E0A-6C31-4B3E-9C1A-1A2B3C4D5E6F}}'
Installers:
- Architecture: {architecture}
  InstallerUrl: {ML_PLAYER_URL}
  InstallerSha256: {X64_SHA}
ManifestType: installer
ManifestVersion: 1.10.0
""",
    )
    locale = _komac_manifest(
        "defaultLocale",
        """
PackageIdentifier: MarcoML.ml-player
PackageVersion: 6.8.0
PackageLocale: en-US
Publisher: Marco
PackageName: ML Player
License: MIT
ShortDescription: Player
ManifestType: defaultLocale
ManifestVersion: 1.10.0
""",
    )
    version = _komac_manifest(
        "version",
        """
PackageIdentifier: MarcoML.ml-player
PackageVersion: 6.8.0
DefaultLocale: en-US
ManifestType: version
ManifestVersion: 1.10.0
""",
    )
    return f"Latest version of MarcoML.ml-player: 6.7.2\n{installer}\n{locale}\n{version}\n"


class PreviousArchitectureSubmitTests(unittest.TestCase):
    def setUp(self):
        self.checker = VersionChecker(str(ROOT / "config" / "packages.yaml"))
        self.package = {
            "id": "ml-player",
            "winget-id": "MarcoML.ml-player",
        }
        self.selected = [
            {
                "architecture": "x64",
                "installer_type": "inno",
                "url": ML_PLAYER_URL,
            }
        ]
        previous = [
            {
                "architecture": "x64",
                "installer_type": "inno",
                "url": ML_PLAYER_URL.replace("6.8.0", "6.7.2"),
            }
        ]
        self.checker._manifest_plans["ml-player"] = {
            "previous": previous,
            "selected": self.selected,
            "dropped": [],
            "rewrite": False,
        }

    def _run(self, stdout, write_file=False):
        calls = []
        submitted = {}

        def fake_run(command, **kwargs):
            calls.append(list(command))
            if "--dry-run" in command:
                if write_file:
                    output = command[command.index("--output") + 1]
                    Path(output, "MarcoML.ml-player.installer.yaml").write_text(
                        stdout, encoding="utf-8"
                    )
                    printed = ""
                else:
                    printed = stdout
                return subprocess.CompletedProcess(command, 0, stdout=printed, stderr="")
            if len(command) > 1 and command[1] == "submit":
                directory = Path(command[2])
                installer = next(directory.rglob("*.installer.yaml"))
                submitted["text"] = installer.read_text(encoding="utf-8")
                submitted["names"] = sorted(path.name for path in directory.rglob("*.yaml"))
                submitted["command"] = list(command)
                return subprocess.CompletedProcess(
                    command,
                    0,
                    stdout="Successfully created microsoft/winget-pkgs#505079\n",
                    stderr="",
                )
            submitted["update_command"] = list(command)
            return subprocess.CompletedProcess(
                command,
                0,
                stdout="Successfully created microsoft/winget-pkgs#505079\n",
                stderr="",
            )

        with mock.patch.object(check_updates.shutil, "which", return_value="/usr/bin/komac"), mock.patch.object(
            check_updates.subprocess, "run", side_effect=fake_run
        ):
            ok = self.checker._submit_update(self.package, "6.8.0", self.selected)
        return ok, calls, submitted

    def test_komac_x86_printout_is_submitted_as_previous_x64(self):
        ok, calls, submitted = self._run(_ml_player_stdout("x86"))
        self.assertTrue(ok)
        self.assertEqual(self.checker.submission_failures, [])
        self.assertIn(f"{ML_PLAYER_URL}|x64", calls[0])
        self.assertIn("--dry-run", calls[0])
        self.assertEqual(submitted["command"][1], "submit")
        self.assertIn("--yes", submitted["command"])
        self.assertNotIn("update_command", submitted)
        parsed = parse_installer_manifest(submitted["text"])
        self.assertEqual([item["architecture"] for item in parsed["installers"]], ["x64"])
        self.assertEqual(parsed["installers"][0]["url"], ML_PLAYER_URL)
        self.assertEqual(parsed["installers"][0]["sha256"], X64_SHA)
        self.assertIn("ProductCode:", submitted["text"])
        self.assertIn("manifest.defaultLocale.yaml", submitted["names"])
        self.assertIn("manifest.version.yaml", submitted["names"])

    def test_matching_architecture_still_uses_update_submit(self):
        ok, calls, submitted = self._run(_ml_player_stdout("x64"))
        self.assertTrue(ok)
        self.assertNotIn("command", submitted)
        update = submitted["update_command"]
        self.assertEqual(update[1], "update")
        self.assertIn("--submit", update)
        self.assertIn(f"{ML_PLAYER_URL}|x64", update)
        self.assertNotIn("submit", [update[1]])

    def test_shared_url_is_not_relabeled(self):
        shared = "https://example/qaac.zip"
        self.selected = [
            {"architecture": "x64", "installer_type": "zip", "url": shared},
            {"architecture": "x86", "installer_type": "zip", "url": shared},
        ]
        self.checker._manifest_plans["ml-player"]["selected"] = self.selected
        self.checker._manifest_plans["ml-player"]["previous"] = self.selected
        self.checker._manifest_plans["ml-player"]["rewrite"] = False
        stdout = _ml_player_stdout("x86").replace(ML_PLAYER_URL, shared)
        ok, calls, submitted = self._run(stdout)
        self.assertTrue(ok)
        self.assertNotIn("command", submitted)
        update = submitted["update_command"]
        self.assertEqual(update[1], "update")
        self.assertIn(shared, update)
        self.assertNotIn(f"{shared}|x64", update)
        self.assertNotIn(f"{shared}|x86", update)

    def test_ambiguous_komac_architecture_is_not_guessed(self):
        shared = "https://example/qaac.zip"
        self.selected = [
            {"architecture": "x64", "installer_type": "zip", "url": shared},
            {"architecture": "x86", "installer_type": "zip", "url": shared},
        ]
        self.checker._manifest_plans["ml-player"]["selected"] = self.selected
        self.checker._manifest_plans["ml-player"]["rewrite"] = False
        stdout = _ml_player_stdout("arm64").replace(ML_PLAYER_URL, shared)
        ok, calls, submitted = self._run(stdout)
        self.assertTrue(ok)
        self.assertEqual(submitted, {})
        self.assertEqual(len(calls), 1)
        self.assertIn("ambiguous architecture", self.checker.outcomes[-1]["reason"])
        self.assertEqual(self.checker.submission_failures, [])


if __name__ == "__main__":
    unittest.main()
