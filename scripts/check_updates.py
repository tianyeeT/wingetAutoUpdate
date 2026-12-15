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
    align_installer_architectures,
    architecture_overrides,
    build_komac_submit_command,
    build_komac_update_command,
    cleaned_manifest_problems,
    classify_komac_submit_output,
    closed_as_stale,
    compare_versions,
    expand_config_installers,
    extract_winget_pull_request_urls,
    find_duplicate_reason,
    github_asset_sha256,
    komac_update_urls,
    match_release_assets,
    matching_pull_requests,
    needs_manifest_rewrite,
    normalize_arch,
    parse_installer_manifest,
    previous_coverage_gaps,
    pull_request_state_label,
    pull_request_url,
    rebuild_installer_manifest,
    render_step_summary,
    select_latest_version,
    select_validation_error_pull_requests,
    split_komac_printed_manifests,
    substitute_version,
    unique_urls,
    url_resolves,
    validation_search_queries,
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
        self.outcomes: List[Dict[str, Any]] = []
        self.validation_pull_requests: List[Dict[str, Any]] = []
        self.validation_error = ""
        # Per-package release matching result used when Komac must not inherit rows.
        self._manifest_plans: Dict[str, Dict[str, Any]] = {}
        self._release_reported = False
        self._version_note = ""
        self._winget_note = ""
        self._skip_reason = ""
        self._pr_block_reason = ""
        self._pr_block_actionable = False
        self._skip_pr_check_keys: set = set()
        self._last_submission_url = ""
        # Dry-run directory whose Architecture labels were restored. The caller
        # submits it with ``komac submit`` and then deletes it.
        self._corrected_manifest_dir = ""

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
            parsed = self._parse_version(tag_name, parser)
            if parsed is None and not self._version_note:
                self._version_note = f"could not parse version from tag {tag_name}"
            return parsed
        except Exception as e:
            print(f"Error fetching GitHub version for {owner}/{repo}: {e}")
            self._version_note = f"error fetching GitHub version for {owner}/{repo}: {e}"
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
            self._version_note = f"error fetching API version from {url}: {e}"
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
            self._version_note = f"webpage {url} did not match pattern {pattern}"
            return None
        except Exception as e:
            print(f"Error fetching webpage version from {url}: {e}")
            self._version_note = f"error fetching webpage version from {url}: {e}"
            return None

    def _parse_version(self, raw_version: str, parser: Dict) -> Optional[str]:
        """解析版本字符串"""
        parser_type = parser.get("type")

        if parser_type == "regex":
            pattern = parser["pattern"]
            tag_filter = parser.get("tag-filter")

            if tag_filter and not re.match(tag_filter, raw_version):
                print(f"Tag {raw_version} does not match filter {tag_filter}")
                self._version_note = f"tag {raw_version} does not match filter {tag_filter}"
                return None

            match = re.search(pattern, raw_version)
            if match:
                self._version_note = ""
                return match.group(1)
            self._version_note = f"tag {raw_version} does not match pattern {pattern}"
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
                self._winget_note = f"invalid winget-id format: {winget_id}"
                return None

            url = f"https://api.github.com/repos/microsoft/winget-pkgs/contents/{package_dir}"
            response = self._get(url, timeout=30)

            if response.status_code == 404:
                print(f"Package {winget_id} not found in winget-pkgs")
                self._winget_note = f"package {winget_id} not found in winget-pkgs"
                return None

            response.raise_for_status()
            data = response.json()
            if not isinstance(data, list):
                print(f"Unexpected contents response for {winget_id}")
                self._winget_note = f"unexpected contents response for {winget_id}"
                return None

            version_dirs = [item["name"] for item in data if item.get("type") == "dir"]
            self._version_dirs_by_id[winget_id] = version_dirs

            if not version_dirs:
                print(f"No version directories found for {winget_id}")
                self._winget_note = f"no version directories found for {winget_id}"
                return None

            # Numeric order: lexicographic sort treats 1.9.0 as newer than 1.10.0.
            latest_version_dir = select_latest_version(version_dirs)
            if not latest_version_dir:
                print(f"No numeric version directories found for {winget_id}")
                self._winget_note = f"no numeric version directories found for {winget_id}"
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
            self._winget_note = f"error getting current winget version for {winget_id}: {e}"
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

    def _pull_request_comment_bodies(self, number: int) -> Optional[List[str]]:
        """Comment bodies for a winget-pkgs pull request.

        Returns None when the comments could not be read. Two pages are enough
        to see a stale-close comment without walking a long thread.
        """
        if not number:
            return None
        bodies: List[str] = []
        url = f"https://api.github.com/repos/microsoft/winget-pkgs/issues/{number}/comments"
        for page in (1, 2):
            try:
                response = self._get(url, params={"per_page": 100, "page": page}, timeout=30)
                if response.status_code == 404:
                    return bodies
                response.raise_for_status()
                data = response.json()
            except Exception as exc:
                print(f"  Warning: failed to read comments on PR #{number}: {exc}")
                return None
            if not isinstance(data, list):
                print(f"  Warning: unexpected comment response for PR #{number}")
                return None
            bodies.extend(
                str(item.get("body") or "") for item in data if isinstance(item, dict)
            )
            if len(data) < 100:
                break
        return bodies

    def _describe_pull_requests(self, pull_requests: List[Dict[str, Any]]) -> str:
        parts: List[str] = []
        for pull_request in pull_requests:
            state = pull_request_state_label(pull_request)
            number = pull_request.get("number")
            url = pull_request_url(pull_request)
            label = f"{state} #{number}"
            if url:
                label = f"{label} {url}"
            parts.append(label)
        return "; ".join(parts)

    def _has_existing_pr(self, winget_id: str, version: str) -> bool:
        """Skip when an open, merged, or intentionally closed PR targets this version.

        A closed pull request that was not merged is still a skip, unless every
        such pull request was closed as stale. Stale closures may be submitted
        again. Komac 2.17.2 in CI exits 0 without opening a pull request when
        any pull request already exists, so a stale resubmission is recorded in
        ``_skip_pr_check_keys`` and later passed as ``--skip-pr-check``.

        Search failures do not block the run. A comment lookup failure does
        block resubmission, because an intentional close must not be retried
        just because the stale check could not be read.
        """
        self._pr_block_reason = ""
        self._pr_block_actionable = False
        open_query = (
            f'repo:microsoft/winget-pkgs is:pr is:open "{winget_id}" "{version}"'
        )
        open_items = self._search_pull_requests(open_query)
        if open_items:
            titled = matching_pull_requests(open_items, winget_id, version)
            chosen = titled or open_items
            for pr in chosen:
                self._log_existing_pr(pr)
            self._pr_block_reason = (
                f"open pull request already exists for {version}: "
                + self._describe_pull_requests(list(chosen))
            )
            return True

        # is:closed includes merged pull requests and ones closed without merge.
        closed_query = (
            f'repo:microsoft/winget-pkgs is:pr is:closed "{winget_id}" "{version}"'
        )
        closed_items = self._search_pull_requests(closed_query)
        matched = matching_pull_requests(closed_items, winget_id, version)
        if not matched:
            return False
        merged = [pr for pr in matched if pull_request_state_label(pr) == "merged"]
        closed_unmerged = [pr for pr in matched if pull_request_state_label(pr) == "closed"]
        for pr in matched:
            self._log_existing_pr(pr)
        if merged:
            self._pr_block_reason = (
                f"merged pull request already exists for {version}: "
                + self._describe_pull_requests(merged)
            )
            return True

        stale: List[Dict[str, Any]] = []
        blocking: List[Dict[str, Any]] = []
        unknown: List[Dict[str, Any]] = []
        for pr in closed_unmerged:
            if closed_as_stale(pr, comments=[]):
                stale.append(pr)
                continue
            number = int(pr.get("number") or 0)
            comments = self._pull_request_comment_bodies(number)
            if comments is None:
                unknown.append(pr)
                continue
            if closed_as_stale(pr, comments):
                stale.append(pr)
            else:
                blocking.append(pr)

        if unknown:
            self._pr_block_actionable = True
            self._pr_block_reason = (
                f"closed pull request for {version} could not be checked for a stale closure: "
                + self._describe_pull_requests(unknown)
            )
            return True
        if blocking:
            self._pr_block_reason = (
                f"closed pull request for {version} was not closed as stale: "
                + self._describe_pull_requests(blocking)
            )
            return True
        if not stale:
            self._pr_block_reason = f"pull request already exists for {version}"
            return True

        described = self._describe_pull_requests(stale)
        print(
            f"  Closed pull request for {winget_id} {version} was closed as stale; "
            f"resubmitting ({described})"
        )
        self._skip_pr_check_keys.add((winget_id, version))
        return False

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
            self._skip_reason = reason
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
            reason = "ambiguous GitHub release assets; " + "; ".join(matched["ambiguous"])
            print(f"Skipping update for {pkg_id}: {reason}")
            self._skip_reason = reason
            self._release_reported = True
            return None
        selected = matched["installers"]
        if not selected:
            reason = f"GitHub release {tag} has no usable Windows installer"
            print(f"Skipping update for {pkg_id}: {reason}")
            self._skip_reason = reason
            self._release_reported = True
            return None
        if not self._config_urls_ok(package, selected):
            reason = (
                "release installer URL check failed; "
                "not dropping architectures based on an unverified asset"
            )
            print(f"Skipping update for {pkg_id}: {reason}")
            self._skip_reason = reason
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
        self._skip_reason = config_failure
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

    def _log_architecture_overrides(self, installers: List[Dict[str, Any]]) -> None:
        counts: Dict[str, set] = {}
        for installer in installers:
            url = str(installer.get("url") or "")
            if not url:
                continue
            counts.setdefault(url, set()).add(normalize_arch(installer.get("architecture")))
        for url, arch in architecture_overrides(installers).items():
            if arch:
                print(f"  Keeping architecture {arch} for {url}")
                continue
            established = {item for item in counts.get(url, set()) if item}
            if len(established) > 1:
                print(
                    f"  Not overriding architecture for {url}: "
                    "more than one architecture uses this URL"
                )

    def _write_printed_manifests(self, output_dir: str, stdout: str) -> bool:
        """Save a complete Komac printout so a corrected installer can be submitted.

        ``komac submit`` needs the installer, default locale, and version
        manifests together. A partial printout is left unused.
        """
        chunks = split_komac_printed_manifests(stdout)
        parsed: List[tuple] = []
        for chunk in chunks:
            try:
                loaded = yaml.safe_load(chunk)
            except yaml.YAMLError:
                return False
            if not isinstance(loaded, dict):
                return False
            parsed.append((str(loaded.get("ManifestType") or ""), chunk))
        kinds = {kind for kind, _chunk in parsed}
        if not {"installer", "defaultLocale", "version"} <= kinds:
            return False
        seen: Dict[str, int] = {}
        for kind, chunk in parsed:
            seen[kind] = seen.get(kind, 0) + 1
            if kind == "installer" and seen[kind] == 1:
                name = "manifest.installer.yaml"
            elif seen[kind] == 1:
                name = f"manifest.{kind}.yaml"
            else:
                name = f"manifest.{kind}.{seen[kind]}.yaml"
            Path(output_dir, name).write_text(chunk, encoding="utf-8")
        return True

    def _restore_dry_run_architectures(
        self,
        output_dir: str,
        installers: List[Dict[str, Any]],
    ) -> Optional[str]:
        """Point a dry-run manifest back at the architecture already selected.

        Returns a skip reason when the label cannot be restored without
        guessing. Sets ``_corrected_manifest_dir`` when the file was changed
        and must be submitted as written, instead of running ``komac update``
        again.
        """
        manifest_path = self._installer_manifest_path(output_dir)
        if manifest_path is None:
            # No installer file to correct. ``url|arch`` on the following
            # ``komac update --submit`` still asks Komac to keep the architecture.
            return None
        original = manifest_path.read_text(encoding="utf-8")
        corrected, error = align_installer_architectures(original, installers)
        if error:
            return error
        if corrected == original:
            return None
        before = {
            item["url"]: item["architecture"]
            for item in parse_installer_manifest(original)["installers"]
        }
        after = parse_installer_manifest(corrected or "")
        for item in after["installers"]:
            old = before.get(item["url"])
            new = item["architecture"]
            if old and old != new:
                print(
                    f"  Restoring architecture {new} for {item['url']} "
                    f"(Komac wrote {old})"
                )
        problem = find_duplicate_reason(after["installers"])
        if problem:
            return problem
        manifest_path.write_text(corrected or "", encoding="utf-8")
        self._corrected_manifest_dir = output_dir
        print("  Submitting the dry-run manifest with the previous architecture restored")
        return None

    def _dry_run_duplicate_reason(
        self,
        winget_id: str,
        version: str,
        urls: List[str],
        installers: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[str]:
        """Run ``komac update --dry-run`` and look for duplicate installer rows.

        Returns None when the check passes or Komac is not installed. Returns
        a reason when the package must be skipped.

        Komac 2.17.2 prints the manifests and does not write ``--output`` when
        ``--dry-run`` is set. When ``installers`` is set and that printout, or
        a written installer file, labels a URL with a different architecture
        than the one already selected, the manifests are corrected and kept in
        ``_corrected_manifest_dir``.
        """
        self._corrected_manifest_dir = ""
        if shutil.which("komac") is None:
            print("  komac is not installed; skipping manifest duplicate precheck")
            return None
        output_dir = tempfile.mkdtemp(prefix="komac-dry-run-")
        try:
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
            reason = self._duplicate_reason_in_output(output_dir, result.stdout or "")
            if reason or installers is None:
                return reason
            if self._installer_manifest_path(output_dir) is None:
                self._write_printed_manifests(output_dir, result.stdout or "")
            return self._restore_dry_run_architectures(output_dir, installers)
        finally:
            if self._corrected_manifest_dir != output_dir:
                shutil.rmtree(output_dir, ignore_errors=True)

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
        self._last_submission_url = ""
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
        combined = f"{result.stdout or ''}\n{result.stderr or ''}"
        urls = extract_winget_pull_request_urls(combined)
        # A stale resubmission mentions the old pull request before the new one.
        if urls and status == "created":
            self._last_submission_url = urls[-1]
        else:
            self._last_submission_url = urls[0] if urls else ""
        if status == "created":
            print("Successfully executed komac")
            print(result.stdout)
            return "created"
        if status == "skipped":
            url_text = f": {self._last_submission_url}" if self._last_submission_url else ""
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
            reason = "Komac is not installed, so inherited installer rows cannot be removed safely"
            print(f"Skipping update for {pkg_id}: {reason}")
            self._record_outcome(package, "skipped", reason, actionable=True, version=version)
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
                reason = "komac dry-run timed out"
                print(f"Skipping update for {pkg_id}: {reason}")
                self._record_outcome(package, "skipped", reason, actionable=True, version=version)
                return True
            except Exception as exc:
                reason = f"komac dry-run failed: {exc}"
                print(f"Skipping update for {pkg_id}: {reason}")
                self._record_outcome(package, "skipped", reason, actionable=True, version=version)
                return True
            if result.returncode != 0:
                print(f"  komac dry-run failed with return code {result.returncode}")
                print(f"  STDOUT: {result.stdout}")
                print(f"  STDERR: {result.stderr}")
                reason = f"komac dry-run exited {result.returncode}"
                print(f"Skipping update for {pkg_id}: {reason}")
                self._record_outcome(package, "skipped", reason, actionable=True, version=version)
                return True
            manifest_path = self._installer_manifest_path(output_dir)
            if manifest_path is None:
                reason = "komac dry-run did not write an installer manifest"
                print(f"Skipping update for {pkg_id}: {reason}")
                self._record_outcome(package, "skipped", reason, actionable=True, version=version)
                return True
            original = manifest_path.read_text(encoding="utf-8")
            self._ensure_installer_sha256(installers, original)
            rewritten, rewrite_error = rebuild_installer_manifest(original, installers)
            if rewritten is None:
                print(f"Skipping update for {pkg_id}: {rewrite_error}")
                self._record_outcome(
                    package, "skipped", rewrite_error or "manifest rewrite failed",
                    actionable=True, version=version,
                )
                return True
            problem = cleaned_manifest_problems(rewritten, installers, dropped)
            if problem:
                print(f"Skipping update for {pkg_id}: {problem}")
                self._record_outcome(package, "skipped", problem, actionable=True, version=version)
                return True
            manifest_path.write_text(rewritten, encoding="utf-8")
            duplicate = self._duplicate_reason_in_output(output_dir, result.stdout or "")
            if duplicate:
                print(f"Skipping update for {pkg_id}: {duplicate}")
                self._record_outcome(package, "skipped", duplicate, actionable=True, version=version)
                return True
            submit = build_komac_submit_command(output_dir)
            status = self._execute_komac_update(pkg_id, submit)
            self._record_submission(package, version, status)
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
            self._record_outcome(package, "skipped", reason, actionable=True, version=version)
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
        self._log_architecture_overrides(installers)
        komac_urls = komac_update_urls(installers)
        dry_reason = self._dry_run_duplicate_reason(
            winget_id, version, komac_urls, installers
        )
        if dry_reason:
            print(f"Skipping update for {pkg_id}: {dry_reason}")
            self._record_outcome(package, "skipped", dry_reason, actionable=True, version=version)
            return True
        corrected_dir = self._corrected_manifest_dir
        self._corrected_manifest_dir = ""
        if corrected_dir:
            try:
                command = build_komac_submit_command(corrected_dir)
                status = self._execute_komac_update(pkg_id, command)
            finally:
                shutil.rmtree(corrected_dir, ignore_errors=True)
        else:
            skip_pr_check = (winget_id, version) in self._skip_pr_check_keys
            if skip_pr_check:
                print(
                    f"  Passing --skip-pr-check so Komac can resubmit {winget_id} {version} "
                    "after a stale close"
                )
            command = build_komac_update_command(
                winget_id, version, komac_urls, submit=True, skip_pr_check=skip_pr_check
            )
            status = self._execute_komac_update(pkg_id, command)
        self._record_submission(package, version, status)
        if status == "failed":
            self.submission_failures.append(pkg_id)
            return False
        return True

    def _record_outcome(
        self,
        package: Dict[str, Any],
        status: str,
        reason: str,
        *,
        actionable: bool = False,
        version: str = "",
        url: str = "",
    ) -> None:
        self.outcomes.append(
            {
                "id": package.get("id") or "",
                "winget_id": package.get("winget-id") or "",
                "status": status,
                "reason": reason,
                "actionable": actionable,
                "version": version,
                "url": url,
            }
        )

    def _record_submission(self, package: Dict[str, Any], version: str, status: str) -> None:
        url = self._last_submission_url
        if status == "created":
            self._record_outcome(
                package,
                "submitted",
                f"submitted {version}",
                version=version,
                url=url,
            )
            return
        if status == "skipped":
            reason = "komac left an existing pull request in place"
            if url:
                reason = f"{reason}: {url}"
            self._record_outcome(package, "skipped", reason, version=version, url=url)
            return
        detail = "komac submission failed"
        if url:
            detail = f"{detail}: {url}"
        self._record_outcome(
            package, "failed", detail, actionable=True, version=version, url=url
        )

    def _repository_owner(self) -> str:
        owner = (os.environ.get("GITHUB_REPOSITORY_OWNER") or "").strip()
        if owner:
            return owner
        repository = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
        if "/" in repository:
            return repository.split("/", 1)[0]
        return ""

    def _search_open_pull_requests(self, query: str) -> Optional[List[Dict[str, Any]]]:
        """One page of open pull requests. None when the search cannot be read."""
        try:
            response = self._get(
                "https://api.github.com/search/issues",
                params={"q": query, "per_page": 100},
                timeout=30,
            )
            response.raise_for_status()
            items = response.json().get("items", [])
            if not isinstance(items, list):
                return None
            return items
        except Exception as exc:
            print(f"  Warning: failed to search open pull requests ({query}): {exc}")
            return None

    def _collect_validation_errors(self) -> None:
        """Find open winget-pkgs PRs with a validation-error label.

        Uses the repository owner's open pull requests plus a few searches for
        tracked package ids. An API error is recorded and does not fail the job.
        """
        packages = self.config.get("packages") or []
        winget_ids = [str(package.get("winget-id") or "") for package in packages]
        owner = self._repository_owner()
        queries = validation_search_queries(owner, winget_ids)
        if not queries:
            self.validation_error = "no repository owner or tracked packages to search"
            print(f"Warning: {self.validation_error}")
            return
        collected: List[Dict[str, Any]] = []
        errors: List[str] = []
        for query in queries:
            items = self._search_open_pull_requests(query)
            if items is None:
                errors.append(query)
                continue
            collected.extend(items)
        if errors and not collected:
            self.validation_error = "GitHub search failed for validation-error pull requests"
        elif errors:
            self.validation_error = (
                f"GitHub search failed for {len(errors)} validation-error quer"
                + ("y" if len(errors) == 1 else "ies")
            )
        if self.validation_error:
            print(f"Warning: {self.validation_error}")
        self.validation_pull_requests = select_validation_error_pull_requests(
            collected, owner=owner, winget_ids=winget_ids
        )
        if not self.validation_pull_requests:
            print("No open winget-pkgs pull requests with a validation-error label")
            return
        print("Open winget-pkgs pull requests with validation errors:")
        for pull_request in self.validation_pull_requests:
            labels = ", ".join(pull_request.get("labels") or [])
            print(
                f"  Validation error: {pull_request.get('title')} "
                f"#{pull_request.get('number')} [{labels}]"
            )
            if pull_request.get("url"):
                print(f"  {pull_request['url']}")

    def _write_step_summary(self) -> None:
        summary = render_step_summary(
            self.outcomes,
            self.validation_pull_requests,
            self.validation_error,
        )
        print("\n" + summary)
        path = os.environ.get("GITHUB_STEP_SUMMARY")
        if not path:
            return
        try:
            with open(path, "a", encoding="utf-8") as handle:
                if not summary.startswith("\n"):
                    handle.write("\n")
                handle.write(summary)
                if not summary.endswith("\n"):
                    handle.write("\n")
        except OSError as exc:
            print(f"Warning: could not write GITHUB_STEP_SUMMARY: {exc}")

    def run_checks(self) -> int:
        """Run version detection. Returns the number of failed submissions."""
        packages = self.config.get("packages", [])

        for package in packages:
            pkg_id = package["id"]
            self._skip_reason = ""
            self._version_note = ""
            self._winget_note = ""
            self._pr_block_reason = ""
            self._pr_block_actionable = False
            print(f"\nChecking package: {pkg_id}")

            latest_version = self._get_latest_version(package)
            if not latest_version:
                reason = self._version_note or f"failed to get latest version for {pkg_id}"
                print(f"Failed to get latest version for {pkg_id}")
                self._record_outcome(package, "skipped", reason, actionable=True)
                continue

            print(f"Latest version: {latest_version}")

            current_version = self._get_current_winget_version(package)
            if not current_version:
                reason = self._winget_note or f"failed to get current winget version for {pkg_id}"
                print(f"Failed to get current winget version for {pkg_id}")
                self._record_outcome(
                    package, "skipped", reason, actionable=True, version=latest_version
                )
                continue

            print(f"Current version: {current_version}")

            comparison = self._compare_versions(latest_version, current_version)
            if comparison <= 0:
                print(f"No update needed for {pkg_id}")
                self._record_outcome(
                    package,
                    "skipped",
                    f"no update needed ({current_version})",
                    version=current_version,
                )
                continue

            print(f"Update available: {current_version} -> {latest_version}")
            winget_id = package["winget-id"]
            if self._version_already_published(package, latest_version):
                reason = f"version {latest_version} is already published"
                print(f"Skipping update for {pkg_id}: {reason}")
                self._record_outcome(package, "skipped", reason, version=latest_version)
                continue
            if self._has_existing_pr(winget_id, latest_version):
                reason = self._pr_block_reason or f"PR already exists for {latest_version}"
                print(f"Skipping update for {pkg_id}: {reason}")
                self._record_outcome(
                    package,
                    "skipped",
                    reason,
                    actionable=self._pr_block_actionable,
                    version=latest_version,
                )
                continue

            installers = self._resolve_update_installers(package, current_version, latest_version)
            if installers is None:
                reason = self._skip_reason or f"update skipped for {latest_version}"
                self._record_outcome(
                    package, "skipped", reason, actionable=True, version=latest_version
                )
                continue
            self._submit_update(package, latest_version, installers)

        try:
            self._collect_validation_errors()
        except Exception as exc:
            self.validation_error = f"validation-error check failed: {exc}"
            print(f"Warning: {self.validation_error}")
        self._write_step_summary()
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
