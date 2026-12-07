import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import requests
import yaml

from winget_lib import (
    build_komac_update_command,
    classify_komac_submit_output,
    compare_versions,
    expand_config_installers,
    extract_winget_pull_request_urls,
    find_duplicate_reason,
    matching_pull_requests,
    parse_installer_manifest,
    previous_coverage_gaps,
    pull_request_state_label,
    pull_request_url,
    select_latest_version,
    substitute_version,
    unique_urls,
    url_resolves,
    winget_package_dir,
)


class VersionChecker:
    def __init__(self, config_path: str):
        self.config = self._load_config(config_path)
        self.github_token = os.environ.get("GITHUB_TOKEN", "")
        self.winget_pkgs_token = os.environ.get("WINGET_PKGS_TOKEN", "")
        # No Authorization header on the session: installer URLs are not all on GitHub,
        # and redirects must not carry the token. _get adds it for GitHub API hosts.
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "wingetAutoUpdate"})
        # Version directory names discovered while resolving the current manifest.
        self._version_dirs_by_id: Dict[str, List[str]] = {}
        self._latest_dir_by_id: Dict[str, str] = {}
        self.submission_failures: List[str] = []

    def _load_config(self, config_path: str) -> Dict:
        """加载配置文件"""
        with open(config_path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f)

    def _get(self, url: str, **kwargs: Any) -> requests.Response:
        timeout = kwargs.pop("timeout", 30)
        headers = dict(kwargs.pop("headers", {}) or {})
        host = urlparse(url).netloc.lower()
        if host == "api.github.com":
            headers.setdefault("Accept", "application/vnd.github+json")
        if self.github_token and host in ("api.github.com", "raw.githubusercontent.com"):
            headers["Authorization"] = f"token {self.github_token}"
        response = None
        for attempt in range(3):
            response = self.session.get(url, timeout=timeout, headers=headers, **kwargs)
            if response.status_code not in (429, 500, 502, 503, 504):
                return response
            time.sleep(1 + attempt)
        return response

    def _get_latest_version(self, package: Dict) -> Optional[str]:
        """获取上游最新版本"""
        version_source = package["version-source"]
        source_type = version_source.get("type")

        if source_type == "github":
            return self._get_github_version(version_source, package["version-parser"])
        elif source_type == "api":
            return self._get_api_version(version_source, package["version-parser"])
        elif source_type == "webpage":
            return self._get_webpage_version(version_source, package["version-parser"])
        else:
            print(f"Unknown version source type: {source_type}")
            return None

    def _get_github_version(self, source: Dict, parser: Dict) -> Optional[str]:
        """从 GitHub 获取版本"""
        owner = source["owner"]
        repo = source["repo"]

        try:
            url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
            response = self._get(url, timeout=30)
            response.raise_for_status()
            data = response.json()
            tag_name = data.get("tag_name", "")
            return self._parse_version(tag_name, parser)
        except Exception as e:
            print(f"Error fetching GitHub version for {owner}/{repo}: {e}")
            return None

    def _get_api_version(self, source: Dict, parser: Dict) -> Optional[str]:
        """从 API 获取版本"""
        url = source["url"]
        method = source.get("method", "GET")

        try:
            if method == "GET":
                response = self._get(url, timeout=30)
            else:
                response = self.session.request(method, url, timeout=30)
            response.raise_for_status()
            data = response.json()

            path = parser["path"]
            version = self._get_jsonpath_value(data, path)
            return version
        except Exception as e:
            print(f"Error fetching API version from {url}: {e}")
            return None

    def _get_webpage_version(self, source: Dict, parser: Dict) -> Optional[str]:
        """从网页获取版本"""
        url = source["url"]

        try:
            response = self._get(url, timeout=30)
            response.raise_for_status()
            content = response.text

            pattern = parser["pattern"]
            match = re.search(pattern, content)
            if match:
                return match.group(1)
            return None
        except Exception as e:
            print(f"Error fetching webpage version from {url}: {e}")
            return None

    def _parse_version(self, raw_version: str, parser: Dict) -> Optional[str]:
        """解析版本字符串"""
        parser_type = parser.get("type")

        if parser_type == "regex":
            pattern = parser["pattern"]
            tag_filter = parser.get("tag-filter")

            if tag_filter and not re.match(tag_filter, raw_version):
                print(f"Tag {raw_version} does not match filter {tag_filter}")
                return None

            match = re.search(pattern, raw_version)
            if match:
                return match.group(1)
            return None
        elif parser_type == "jsonpath":
            return raw_version

        return raw_version

    def _get_jsonpath_value(self, data: Any, path: str) -> Any:
        """简单的 JSONPath 实现"""
        path = path.lstrip("$")
        parts = path.split(".")

        value = data
        for part in parts:
            if "[" in part and part.endswith("]"):
                key = part.split("[")[0]
                index = int(part.split("[")[1].rstrip("]"))
                value = value[key][index]
            else:
                value = value[part]

        return value

    def _get_current_winget_version(self, package: Dict) -> Optional[str]:
        """获取当前 winget 版本"""
        winget_id = package["winget-id"]

        try:
            package_dir = winget_package_dir(winget_id)
            if not package_dir:
                print(f"Invalid winget-id format: {winget_id}")
                return None

            url = f"https://api.github.com/repos/microsoft/winget-pkgs/contents/{package_dir}"
            response = self._get(url, timeout=30)

            if response.status_code == 404:
                print(f"Package {winget_id} not found in winget-pkgs")
                return None

            response.raise_for_status()
            data = response.json()
            if not isinstance(data, list):
                print(f"Unexpected contents response for {winget_id}")
                return None

            version_dirs = [item["name"] for item in data if item.get("type") == "dir"]
            self._version_dirs_by_id[winget_id] = version_dirs

            if not version_dirs:
                print(f"No version directories found for {winget_id}")
                return None

            # Numeric order: lexicographic sort treats 1.9.0 as newer than 1.10.0.
            latest_version_dir = select_latest_version(version_dirs)
            if not latest_version_dir:
                print(f"No numeric version directories found for {winget_id}")
                return None
            self._latest_dir_by_id[winget_id] = latest_version_dir

            manifest_file = f"{winget_id}.yaml"
            manifest_url = (
                "https://raw.githubusercontent.com/microsoft/winget-pkgs/master/"
                f"{package_dir}/{latest_version_dir}/{manifest_file}"
            )
            manifest_response = self._get(manifest_url, timeout=30)

            if manifest_response.status_code == 404:
                print("Main manifest not found, trying alternatives...")
                return latest_version_dir

            manifest_response.raise_for_status()
            content = manifest_response.text

            match = re.search(r"(?m)^PackageVersion:\s*['\"]?([^'\"#\s]+)", content)
            if match:
                return match.group(1)
            return latest_version_dir
        except Exception as e:
            print(f"Error getting current winget version for {winget_id}: {e}")
            return None

    def _compare_versions(self, v1: str, v2: str) -> int:
        """比较两个版本号，返回 1 (v1 > v2), -1 (v1 < v2), 0 (v1 == v2)"""
        return compare_versions(v1, v2)

    def _version_already_published(self, package: Dict, version: str) -> bool:
        """Skip when this version already has a directory in winget-pkgs."""
        winget_id = package["winget-id"]
        for directory in self._version_dirs_by_id.get(winget_id, []):
            if compare_versions(directory, version) == 0:
                print(f"  Version directory already exists in winget-pkgs: {directory}")
                return True
        return False

    def _search_pull_requests(self, query: str) -> Optional[List[Dict[str, Any]]]:
        try:
            response = self._get(
                "https://api.github.com/search/issues",
                params={"q": query, "per_page": 10},
                timeout=30,
            )
            response.raise_for_status()
            return response.json().get("items", [])
        except Exception as e:
            print(f"  Warning: failed to search pull requests ({query}): {e}")
            return None

    def _log_existing_pr(self, pull_request: Dict[str, Any]) -> None:
        state = pull_request_state_label(pull_request)
        number = pull_request.get("number")
        title = pull_request.get("title", "")
        url = pull_request_url(pull_request)
        print(f"  Found existing {state} PR #{number}: {title}")
        if url:
            print(f"  {url}")

    def _has_existing_pr(self, winget_id: str, version: str) -> bool:
        """Skip when an open, merged, or closed PR already targets this version.

        Komac refuses to open another pull request for the same package version
        and exits 0, including when the earlier request was closed without merge.
        Search failures do not block the run.
        """
        open_query = (
            f'repo:microsoft/winget-pkgs is:pr is:open "{winget_id}" "{version}"'
        )
        open_items = self._search_pull_requests(open_query)
        if open_items:
            titled = matching_pull_requests(open_items, winget_id, version)
            for pr in titled or open_items:
                self._log_existing_pr(pr)
            return True

        # is:closed includes merged pull requests and ones closed without merge.
        closed_query = (
            f'repo:microsoft/winget-pkgs is:pr is:closed "{winget_id}" "{version}"'
        )
        closed_items = self._search_pull_requests(closed_query)
        matched = matching_pull_requests(closed_items, winget_id, version)
        if not matched:
            return False
        for pr in matched:
            self._log_existing_pr(pr)
        return True

    def _fetch_previous_installers(self, package: Dict, current_version: str) -> Optional[Dict[str, Any]]:
        """Load the latest merged installer manifest. None when it cannot be read."""
        winget_id = package["winget-id"]
        package_dir = winget_package_dir(winget_id)
        version_dir = self._latest_dir_by_id.get(winget_id) or current_version
        if not package_dir or not version_dir:
            return None
        base = (
            "https://raw.githubusercontent.com/microsoft/winget-pkgs/master/"
            f"{package_dir}/{version_dir}"
        )
        for name in (f"{winget_id}.installer.yaml", f"{winget_id}.yaml"):
            try:
                response = self._get(f"{base}/{name}", timeout=30)
            except Exception as e:
                print(f"  Warning: failed to read {name} for {winget_id}: {e}")
                return None
            if response.status_code == 404:
                continue
            if response.status_code >= 400:
                print(f"  Warning: {name} for {winget_id} returned {response.status_code}")
                return None
            parsed = parse_installer_manifest(response.text)
            if parsed["installers"]:
                if not parsed["version"]:
                    parsed["version"] = current_version
                return parsed
        print(f"  No installer entries found in the current manifest for {winget_id}")
        return None

    def _derive_from_previous(
        self,
        previous: List[Dict[str, Any]],
        old_version: str,
        new_version: str,
    ) -> Optional[List[Dict[str, Any]]]:
        """Substitute ``new_version`` into every previous installer URL."""
        if not previous:
            return None
        derived: List[Dict[str, Any]] = []
        for installer in previous:
            architecture = installer.get("architecture") or "?"
            new_url = substitute_version(installer.get("url") or "", old_version, new_version)
            if not new_url:
                print(
                    f"  Cannot template {architecture} URL from manifest version {old_version}: "
                    f"{installer.get('url')}"
                )
                return None
            if not url_resolves(new_url, session=self.session):
                print(f"  Manifest-derived URL did not resolve ({architecture}): {new_url}")
                return None
            derived.append({**installer, "url": new_url})
        return derived

    def _config_urls_ok(self, package: Dict, installers: List[Dict[str, Any]]) -> bool:
        skip_checks = package.get("skip-checks") or []
        if "url-check" in skip_checks:
            return True
        for installer in installers:
            final_url = installer.get("url")
            if not url_resolves(final_url, session=self.session):
                print(f"Installer URL check failed: {final_url}")
                return False
        return True

    def _resolve_update_installers(
        self, package: Dict, current_version: str, new_version: str
    ) -> Optional[List[Dict[str, Any]]]:
        """Installers to hand to Komac, or None when the package must be skipped.

        Prefer URLs built from the previous manifest so every architecture keeps
        its own file. Fall back to config installers when that is not possible,
        and refuse the update when those URLs would not cover the previous rows.
        """
        pkg_id = package["id"]
        manifest = self._fetch_previous_installers(package, current_version)
        previous = manifest["installers"] if manifest else []
        old_version = (manifest or {}).get("version") or current_version

        if manifest is None:
            print("  Previous installer manifest unavailable; using config installers")
        else:
            derived = self._derive_from_previous(previous, old_version, new_version)
            if derived is not None:
                print(f"  Installer URLs derived from winget manifest {old_version}")
                for item in derived:
                    print(f"    {item.get('architecture')}: {item.get('url')}")
                reason = find_duplicate_reason(derived)
                if reason:
                    print(f"Skipping update for {pkg_id}: {reason}")
                    return None
                return derived
            print(
                "  Could not derive every installer URL from the previous manifest; "
                "falling back to config"
            )

        config_installers = expand_config_installers(package.get("installers") or [], new_version)
        if not config_installers:
            print(f"Skipping update for {pkg_id}: no installer URLs configured")
            return None
        if not self._config_urls_ok(package, config_installers):
            print(f"Skipping update for {pkg_id}: installer URL check failed")
            return None
        if previous:
            gaps = previous_coverage_gaps(previous, config_installers)
            if gaps:
                print(
                    f"Skipping update for {pkg_id}: config installers do not cover "
                    f"previous manifest architecture(s) {', '.join(gaps)}; "
                    "submitting would duplicate installer entries"
                )
                return None
        reason = find_duplicate_reason(config_installers)
        if reason:
            print(f"Skipping update for {pkg_id}: {reason}")
            return None
        print("  Using installer URLs from config")
        for item in config_installers:
            print(f"    {item.get('architecture')}: {item.get('url')}")
        return config_installers

    def _duplicate_reason_in_output(self, output_dir: str, stdout: str) -> Optional[str]:
        texts: List[str] = []
        for path in Path(output_dir).rglob("*.yaml"):
            texts.append(path.read_text(encoding="utf-8", errors="replace"))
        installer_texts = [
            text for text in texts if "InstallerUrl:" in text or "Installers:" in text
        ]
        if not installer_texts and stdout and "InstallerUrl:" in stdout:
            installer_texts = [stdout]
        if not installer_texts:
            return "komac dry-run did not produce an installer manifest to check"
        for text in installer_texts:
            parsed = parse_installer_manifest(text)
            if not parsed["installers"]:
                return "komac dry-run installer manifest could not be parsed"
            reason = find_duplicate_reason(parsed["installers"])
            if reason:
                return reason
        return None

    def _dry_run_duplicate_reason(self, winget_id: str, version: str, urls: List[str]) -> Optional[str]:
        """Run ``komac update --dry-run`` and look for duplicate installer rows.

        Komac 2.14 supports ``--dry-run`` (do not submit) and ``--output``
        (write the manifests). Returns None when the check passes or Komac is
        not installed. Returns a reason when the package must be skipped.
        """
        if shutil.which("komac") is None:
            print("  komac is not installed; skipping manifest duplicate precheck")
            return None
        with tempfile.TemporaryDirectory(prefix="komac-dry-run-") as output_dir:
            command = build_komac_update_command(
                winget_id, version, urls, dry_run=True, output=output_dir
            )
            print(f"  Dry-run: {' '.join(command)}")
            try:
                result = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=600,
                    env=self._komac_env(),
                )
            except subprocess.TimeoutExpired:
                return "komac dry-run timed out"
            except Exception as e:
                return f"komac dry-run failed: {e}"
            if result.returncode != 0:
                print(f"  komac dry-run failed with return code {result.returncode}")
                print(f"  STDOUT: {result.stdout}")
                print(f"  STDERR: {result.stderr}")
                return f"komac dry-run exited {result.returncode}"
            return self._duplicate_reason_in_output(output_dir, result.stdout or "")

    def _komac_env(self) -> Dict[str, str]:
        env = os.environ.copy()
        if self.winget_pkgs_token:
            env["GITHUB_TOKEN"] = self.winget_pkgs_token
        return env

    def _execute_komac_update(self, package_id: str, command: List[str]) -> str:
        """Run komac update --submit.

        Returns ``created``, ``skipped``, or ``failed``. A skip means Komac
        declined because a pull request for this version already exists.
        """
        print(f"Executing: {' '.join(command)}")
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=600,
                env=self._komac_env(),
            )
        except subprocess.TimeoutExpired:
            print(f"komac update command timed out for {package_id}")
            return "failed"
        except Exception as e:
            print(f"Error executing komac update for {package_id}: {e}")
            return "failed"

        status = classify_komac_submit_output(
            result.returncode, result.stdout or "", result.stderr or ""
        )
        if status == "created":
            print("Successfully executed komac update")
            print(result.stdout)
            return "created"
        if status == "skipped":
            urls = extract_winget_pull_request_urls(
                f"{result.stdout or ''}\n{result.stderr or ''}"
            )
            url_text = f": {urls[0]}" if urls else ""
            print(
                f"Skipping update for {package_id}: komac left an existing "
                f"pull request in place{url_text}"
            )
            print(result.stdout)
            return "skipped"
        print(f"komac update failed for {package_id} with return code {result.returncode}")
        print(f"STDOUT: {result.stdout}")
        print(f"STDERR: {result.stderr}")
        return "failed"

    def _submit_update(self, package: Dict, version: str, installers: List[Dict[str, Any]]) -> bool:
        """Validate, dry-run, and submit. False only when a submission was attempted and failed."""
        pkg_id = package["id"]
        winget_id = package["winget-id"]
        reason = find_duplicate_reason(installers)
        if reason:
            print(f"Skipping update for {pkg_id}: {reason}")
            return True
        urls = unique_urls(installers)
        if len(urls) != len([item for item in installers if item.get("url")]):
            print(f"  Passing {len(urls)} distinct URL(s) for {len(installers)} installer row(s)")
        dry_reason = self._dry_run_duplicate_reason(winget_id, version, urls)
        if dry_reason:
            print(f"Skipping update for {pkg_id}: {dry_reason}")
            return True
        command = build_komac_update_command(winget_id, version, urls, submit=True)
        status = self._execute_komac_update(pkg_id, command)
        if status == "failed":
            self.submission_failures.append(pkg_id)
            return False
        return True

    def run_checks(self) -> int:
        """Run version detection. Returns the number of failed submissions."""
        packages = self.config.get("packages", [])

        for package in packages:
            pkg_id = package["id"]
            print(f"\nChecking package: {pkg_id}")

            latest_version = self._get_latest_version(package)
            if not latest_version:
                print(f"Failed to get latest version for {pkg_id}")
                continue

            print(f"Latest version: {latest_version}")

            current_version = self._get_current_winget_version(package)
            if not current_version:
                print(f"Failed to get current winget version for {pkg_id}")
                continue

            print(f"Current version: {current_version}")

            comparison = self._compare_versions(latest_version, current_version)
            if comparison <= 0:
                print(f"No update needed for {pkg_id}")
                continue

            print(f"Update available: {current_version} -> {latest_version}")
            winget_id = package["winget-id"]
            if self._version_already_published(package, latest_version):
                print(f"Skipping update for {pkg_id}: version {latest_version} is already published")
                continue
            if self._has_existing_pr(winget_id, latest_version):
                print(f"Skipping update for {pkg_id}: PR already exists for {latest_version}")
                continue

            installers = self._resolve_update_installers(package, current_version, latest_version)
            if installers is None:
                continue
            self._submit_update(package, latest_version, installers)

        return len(self.submission_failures)


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Check for winget package updates")
    parser.add_argument(
        "--config",
        type=str,
        default="config/packages.yaml",
        help="Path to packages configuration file",
    )

    args = parser.parse_args()

    checker = VersionChecker(args.config)
    failures = checker.run_checks()

    if failures:
        print(f"\n{failures} submission(s) failed: {', '.join(checker.submission_failures)}")
        sys.exit(1)
    print("\nFinished checking packages")
    sys.exit(0)


if __name__ == "__main__":
    main()
