import hashlib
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
    build_komac_submit_command,
    build_komac_update_command,
    cleaned_manifest_problems,
    classify_komac_submit_output,
    compare_versions,
    expand_config_installers,
    extract_winget_pull_request_urls,
    find_duplicate_reason,
    github_asset_sha256,
    match_release_assets,
    matching_pull_requests,
    needs_manifest_rewrite,
    normalize_arch,
    parse_installer_manifest,
    previous_coverage_gaps,
    pull_request_state_label,
    pull_request_url,
    rebuild_installer_manifest,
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
        # Per-package release matching result used when Komac must not inherit rows.
        self._manifest_plans: Dict[str, Dict[str, Any]] = {}
        self._release_reported = False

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

    def _remember_plan(
        self,
        package: Dict,
        previous: List[Dict[str, Any]],
        selected: List[Dict[str, Any]],
        dropped: List[Dict[str, Any]],
    ) -> None:
        self._manifest_plans[package["id"]] = {
            "previous": previous,
            "selected": selected,
            "dropped": dropped,
            "rewrite": needs_manifest_rewrite(previous, selected, dropped),
        }

    def _config_failure_reason(
        self,
        package: Dict,
        previous: List[Dict[str, Any]],
        config_installers: List[Dict[str, Any]],
    ) -> Optional[str]:
        if not config_installers:
            return "no installer URLs configured"
        if not self._config_urls_ok(package, config_installers):
            return "installer URL check failed"
        if previous:
            gaps = previous_coverage_gaps(previous, config_installers)
            if gaps:
                return (
                    "config installers do not cover previous manifest architecture(s) "
                    + ", ".join(gaps)
                )
        return find_duplicate_reason(config_installers)

    def _use_installers(
        self,
        package: Dict,
        previous: List[Dict[str, Any]],
        selected: List[Dict[str, Any]],
        *,
        dropped: Optional[List[Dict[str, Any]]] = None,
        headline: str,
    ) -> Optional[List[Dict[str, Any]]]:
        reason = find_duplicate_reason(selected)
        if reason:
            print(f"Skipping update for {package['id']}: {reason}")
            return None
        print(f"  {headline}")
        for item in selected:
            print(f"    {item.get('architecture')}: {item.get('url')}")
        self._remember_plan(package, previous, selected, dropped or [])
        return selected

    def _release_tag_version(self, tag: str, package: Dict) -> Optional[str]:
        parser = package.get("version-parser") or {}
        if parser:
            return self._parse_version(tag, parser)
        stripped = re.sub(r"^[vV]", "", (tag or "").strip())
        return stripped or None

    def _fetch_release_for_version(self, package: Dict, version: str) -> Optional[Dict[str, Any]]:
        """Latest release, or the release tagged with ``version`` when latest is newer."""
        source = package.get("version-source") or {}
        if source.get("type") != "github":
            return None
        owner = source.get("owner")
        repo = source.get("repo")
        if not owner or not repo:
            return None
        latest_url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
        try:
            response = self._get(latest_url, timeout=30)
        except Exception as exc:
            print(f"  GitHub release lookup failed for {owner}/{repo}: {exc}")
            return None
        if response.status_code == 200:
            data = response.json()
            parsed = self._release_tag_version(str(data.get("tag_name") or ""), package)
            if parsed and compare_versions(parsed, version) == 0:
                return data
            print(
                f"  releases/latest tag {data.get('tag_name')} is not {version}; "
                "trying the tag for this version"
            )
        elif response.status_code != 404:
            print(
                f"  GitHub releases/latest for {owner}/{repo} returned {response.status_code}"
            )
        for tag in (version, f"v{version}"):
            tag_url = f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}"
            try:
                tagged = self._get(tag_url, timeout=30)
            except Exception as exc:
                print(f"  GitHub release {tag} lookup failed for {owner}/{repo}: {exc}")
                continue
            if tagged.status_code != 200:
                continue
            data = tagged.json()
            parsed = self._release_tag_version(str(data.get("tag_name") or ""), package)
            if parsed and compare_versions(parsed, version) == 0:
                return data
        print(f"  No GitHub release whose tag matches version {version} for {owner}/{repo}")
        return None

    def _log_release_asset_notes(self, matched: Dict[str, Any], version: str) -> None:
        for note in matched.get("ignored") or []:
            print(f"  Ignoring release asset: {note}")
        kept_arches = {
            normalize_arch(item.get("architecture"))
            for item in matched.get("installers") or []
        }
        for installer in matched.get("dropped") or []:
            architecture = normalize_arch(installer.get("architecture")) or "?"
            kind = installer.get("installer_type") or ""
            nested = installer.get("nested_installer_type") or ""
            detail = f"{kind}/{nested}" if kind and nested else kind
            if architecture not in kept_arches:
                print(
                    f"  Dropping architecture {architecture}: gone from release {version} "
                    "(no Windows installer asset). "
                    "It will be removed from the submitted manifest."
                )
            else:
                label = f"{architecture} {detail}".strip()
                print(
                    f"  Dropping {label}: gone from release {version} "
                    f"(no matching asset). Other {architecture} installers are still submitted."
                )

    def _installers_from_release(
        self,
        package: Dict,
        previous: List[Dict[str, Any]],
        config_installers: List[Dict[str, Any]],
        old_version: str,
        new_version: str,
    ) -> Optional[List[Dict[str, Any]]]:
        """Third URL source: GitHub release assets for the version being submitted."""
        pkg_id = package["id"]
        if not previous:
            print(f"  Not using GitHub release assets for {pkg_id}: previous installer manifest is unavailable")
            return None
        release = self._fetch_release_for_version(package, new_version)
        if not release:
            return None
        tag = str(release.get("tag_name") or new_version)
        raw_assets = []
        for asset in release.get("assets") or []:
            if not isinstance(asset, dict):
                continue
            url = str(asset.get("browser_download_url") or "")
            name = str(asset.get("name") or "")
            if not url:
                continue
            raw_assets.append(
                {
                    "name": name or url.rsplit("/", 1)[-1],
                    "url": url,
                    "digest": asset.get("digest") or "",
                    "sha256": github_asset_sha256(str(asset.get("digest") or "")),
                }
            )
        matched = match_release_assets(
            raw_assets,
            previous,
            config_installers,
            old_version=old_version,
            new_version=new_version,
        )
        self._log_release_asset_notes(matched, tag)
        if matched["ambiguous"]:
            print(
                f"Skipping update for {pkg_id}: ambiguous GitHub release assets; "
                + "; ".join(matched["ambiguous"])
            )
            self._release_reported = True
            return None
        selected = matched["installers"]
        if not selected:
            print(
                f"Skipping update for {pkg_id}: GitHub release {tag} has no usable Windows installer"
            )
            self._release_reported = True
            return None
        if not self._config_urls_ok(package, selected):
            print(
                f"Skipping update for {pkg_id}: release installer URL check failed; "
                "not dropping architectures based on an unverified asset"
            )
            self._release_reported = True
            return None
        self._release_reported = True
        return self._use_installers(
            package,
            previous,
            selected,
            dropped=matched["dropped"],
            headline=f"Using installer URLs from GitHub release {tag}",
        )

    def _resolve_update_installers(
        self, package: Dict, current_version: str, new_version: str
    ) -> Optional[List[Dict[str, Any]]]:
        """Installers to hand to Komac, or None when the package must be skipped.

        Order is the previous manifest, then ``packages.yaml``, then GitHub
        release assets when those two do not produce a complete verified set.
        An architecture is dropped only when the release assets confirm it is
        gone, not because a templated URL returned 404.
        """
        pkg_id = package["id"]
        self._manifest_plans.pop(pkg_id, None)
        manifest = self._fetch_previous_installers(package, current_version)
        previous = manifest["installers"] if manifest else []
        old_version = (manifest or {}).get("version") or current_version

        if manifest is None:
            print("  Previous installer manifest unavailable; using config installers")
        else:
            derived = self._derive_from_previous(previous, old_version, new_version)
            if derived is not None:
                return self._use_installers(
                    package,
                    previous,
                    derived,
                    headline=f"Installer URLs derived from winget manifest {old_version}",
                )
            print(
                "  Could not derive every installer URL from the previous manifest; "
                "falling back to config"
            )

        config_installers = expand_config_installers(package.get("installers") or [], new_version)
        config_failure = self._config_failure_reason(package, previous, config_installers)
        if config_failure is None:
            return self._use_installers(
                package,
                previous,
                config_installers,
                headline="Using installer URLs from config",
            )

        print(f"  Config installers are not a complete set: {config_failure}")
        self._release_reported = False
        from_release = self._installers_from_release(
            package, previous, config_installers, old_version, new_version
        )
        if from_release is not None:
            return from_release
        if self._release_reported:
            return None
        print(f"Skipping update for {pkg_id}: {config_failure}")
        return None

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
            print("Successfully executed komac")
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
        print(f"komac failed for {package_id} with return code {result.returncode}")
        print(f"STDOUT: {result.stdout}")
        print(f"STDERR: {result.stderr}")
        return "failed"

    def _sha256_of_url(self, url: str) -> str:
        """Hash an installer when the release asset digest and Komac output have none."""
        try:
            response = self.session.get(url, timeout=120, stream=True)
        except Exception as exc:
            print(f"  Could not download {url} to hash it: {exc}")
            return ""
        try:
            if response.status_code >= 400:
                print(f"  Could not download {url} to hash it: HTTP {response.status_code}")
                return ""
            digest = hashlib.sha256()
            for chunk in response.iter_content(1024 * 1024):
                if chunk:
                    digest.update(chunk)
            return digest.hexdigest().upper()
        finally:
            response.close()

    def _ensure_installer_sha256(self, installers: List[Dict[str, Any]], manifest_text: str) -> None:
        known = {
            item["url"]: item.get("sha256") or ""
            for item in parse_installer_manifest(manifest_text)["installers"]
            if item.get("url") and item.get("sha256")
        }
        for installer in installers:
            if github_asset_sha256(str(installer.get("sha256") or "")):
                installer["sha256"] = github_asset_sha256(str(installer.get("sha256") or ""))
                continue
            inherited = github_asset_sha256(known.get(installer.get("url") or "", ""))
            if inherited:
                installer["sha256"] = inherited
                continue
            print(f"  Hashing installer {installer.get('url')}")
            installer["sha256"] = self._sha256_of_url(str(installer.get("url") or ""))

    def _installer_manifest_path(self, output_dir: str) -> Optional[Path]:
        matches: List[Path] = []
        for path in Path(output_dir).rglob("*.yaml"):
            text = path.read_text(encoding="utf-8", errors="replace")
            if "Installers:" in text and "InstallerUrl:" in text:
                matches.append(path)
        if not matches:
            return None
        for path in matches:
            if path.name.endswith(".installer.yaml"):
                return path
        return matches[0]

    def _submit_rewritten_manifests(
        self,
        package: Dict,
        version: str,
        installers: List[Dict[str, Any]],
        dropped: List[Dict[str, Any]],
    ) -> bool:
        """Dry-run, delete inherited rows Komac kept, then submit that directory.

        Komac 2.14 ``update`` has no flag that removes an installer architecture.
        ``--urls`` only rematches new files onto the previous rows, so a missing
        architecture stays in the manifest (and a new one is not added). The
        dry-run YAML is rewritten and passed to ``komac submit --yes``.
        """
        pkg_id = package["id"]
        winget_id = package["winget-id"]
        if shutil.which("komac") is None:
            print(
                f"Skipping update for {pkg_id}: Komac is not installed, so inherited "
                "installer rows cannot be removed safely"
            )
            return True
        urls = unique_urls(installers)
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
                print(f"Skipping update for {pkg_id}: komac dry-run timed out")
                return True
            except Exception as exc:
                print(f"Skipping update for {pkg_id}: komac dry-run failed: {exc}")
                return True
            if result.returncode != 0:
                print(f"  komac dry-run failed with return code {result.returncode}")
                print(f"  STDOUT: {result.stdout}")
                print(f"  STDERR: {result.stderr}")
                print(f"Skipping update for {pkg_id}: komac dry-run exited {result.returncode}")
                return True
            manifest_path = self._installer_manifest_path(output_dir)
            if manifest_path is None:
                print(f"Skipping update for {pkg_id}: komac dry-run did not write an installer manifest")
                return True
            original = manifest_path.read_text(encoding="utf-8")
            self._ensure_installer_sha256(installers, original)
            rewritten, rewrite_error = rebuild_installer_manifest(original, installers)
            if rewritten is None:
                print(f"Skipping update for {pkg_id}: {rewrite_error}")
                return True
            problem = cleaned_manifest_problems(rewritten, installers, dropped)
            if problem:
                print(f"Skipping update for {pkg_id}: {problem}")
                return True
            manifest_path.write_text(rewritten, encoding="utf-8")
            duplicate = self._duplicate_reason_in_output(output_dir, result.stdout or "")
            if duplicate:
                print(f"Skipping update for {pkg_id}: {duplicate}")
                return True
            submit = build_komac_submit_command(output_dir)
            status = self._execute_komac_update(pkg_id, submit)
            if status == "failed":
                self.submission_failures.append(pkg_id)
                return False
            return True

    def _submit_update(self, package: Dict, version: str, installers: List[Dict[str, Any]]) -> bool:
        """Validate, dry-run, and submit. False only when a submission was attempted and failed."""
        pkg_id = package["id"]
        winget_id = package["winget-id"]
        reason = find_duplicate_reason(installers)
        if reason:
            print(f"Skipping update for {pkg_id}: {reason}")
            return True
        plan = self._manifest_plans.get(pkg_id) or {}
        urls = unique_urls(installers)
        if len(urls) != len([item for item in installers if item.get("url")]):
            print(f"  Passing {len(urls)} distinct URL(s) for {len(installers)} installer row(s)")
        if plan.get("rewrite"):
            return self._submit_rewritten_manifests(
                package,
                version,
                installers,
                plan.get("dropped") or [],
            )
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
