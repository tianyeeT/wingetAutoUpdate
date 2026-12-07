"""Add one winget package to config/packages.yaml.

The package must already be in microsoft/winget-pkgs. Given a winget package
identifier, the latest merged installer manifest is read with
``sync_installers._fetch_latest_manifest``. Given a GitHub repository, winget-pkgs
is searched for installer manifests whose URLs point at that repository.
New-package submissions (not in winget yet) are out of scope.

The generated entry matches the existing schema: GitHub Releases as the version
source, one installer row per architecture, and ``{version}`` /
``{version_underscore}`` URL templates. Templates are checked with the same
helpers as the sync script, then the latest GitHub release is substituted and
the URL is HEAD/GET-verified.

Packages that other winget updaters have touched in the last
``BOT_ACTIVITY_DAYS`` are skipped so this repo does not race them.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlencode

import yaml

from sync_installers import _fetch_latest_manifest, _get, _github_session
from winget_lib import (
    find_duplicate_reason,
    normalize_arch,
    normalize_template,
    substitute_version,
    url_resolves,
    url_to_template,
    winget_package_dir,
)

# Skip a package when one of these accounts authored a commit or PR for it in
# microsoft/winget-pkgs during the window below. Match is a case-insensitive
# substring of the GitHub login or git author name. Extend this tuple for new
# bots; do not add human reviewers.
BOT_ACTIVITY_DAYS = 90

AUTOMATED_UPDATER_MARKERS: Tuple[str, ...] = (
    # Dumplings (SpecterShell). Version PRs are opened by spectopo
    # (display name spectobot).
    "spectershell",
    "spectopo",
    "spectobot",
    "dumpling",
    # Anthelion (UnownPlain / UnownBot).
    "anthelion",
    "unownbot",
    "unownplain",
    # vedantmgoyal winget-pkgs automation (vedantmgoyal9 and similarly named bots).
    "vedantmgoyal",
    # Microsoft wingetbot and lookalike accounts.
    "wingetbot",
    "winget-bot",
)

_WRITE_PERMISSIONS = {"admin", "maintain", "write"}

_KNOWN_INSTALLER_TYPES = {
    "msix",
    "msi",
    "appx",
    "exe",
    "zip",
    "inno",
    "nullsoft",
    "wix",
    "burn",
    "portable",
    "pwa",
    "msstore",
}

_BLANK_VALUES = {
    "",
    "_no response_",
    "no response",
    "无",
    "不指定",
    "none",
    "n/a",
    "null",
    "~",
}

_WINGET_ID = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9+\-_.]*(\.[A-Za-z0-9][A-Za-z0-9+\-_.]*)+$"
)
_RELEASE_TAG = re.compile(r"^[vV]?(\d+(?:\.\d+)*)$")
_GITHUB_HTTP = re.compile(
    r"https?://(?:www\.)?github\.com/(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)
_GITHUB_SSH = re.compile(
    r"git@github\.com:(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)
_GITHUB_RAW = re.compile(
    r"https?://raw\.githubusercontent\.com/(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)
_PACKAGE_URL = re.compile(r"(?m)^PackageUrl:\s*['\"]?(https?://\S+?)['\"]?\s*$")
_ID_LINE = re.compile(r"(?m)^[ \t]*#?[ \t]*-[ \t]*id:[ \t]*['\"]?([^'\"#\s]+)")
_WINGET_LINE = re.compile(
    r"(?m)^[ \t#]*winget-id:[ \t]*['\"]?([A-Za-z0-9][^'\"#\s]*)"
)
_HEADINGS = {
    "winget 包标识": "winget_id",
    "winget包标识": "winget_id",
    "packageidentifier": "winget_id",
    "winget-id": "winget_id",
    "winget id": "winget_id",
    "github 仓库": "github_repo",
    "github仓库": "github_repo",
    "github repo": "github_repo",
    "github 仓库地址": "github_repo",
    "安装类型": "installer_type",
    "installer type": "installer_type",
    "installer-type": "installer_type",
    "安装范围": "scope",
    "scope": "scope",
    "备注": "notes",
    "notes": "notes",
}

_SECRET = re.compile(r"\b(?:ghp_|github_pat_|gho_|ghu_|ghs_|ghr_)[A-Za-z0-9_]+")


@dataclass
class PackageRequest:
    winget_id: str = ""
    github_repo: str = ""
    installer_type: str = ""
    scope: str = ""
    notes: str = ""
    issue_number: Optional[int] = None
    author: str = ""
    repository_owner: str = ""
    author_permission: str = ""


@dataclass
class Plan:
    status: str
    message_zh: str
    winget_id: str = ""
    package_id: str = ""
    owner: str = ""
    repo: str = ""
    release_tag: str = ""
    release_version: str = ""
    yaml_text: str = ""
    checked_urls: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "message_zh": self.message_zh,
            "winget_id": self.winget_id,
            "package_id": self.package_id,
            "owner": self.owner,
            "repo": self.repo,
            "release_tag": self.release_tag,
            "release_version": self.release_version,
            "yaml": self.yaml_text,
            "checked_urls": list(self.checked_urls),
        }


def author_may_add(author: str, owner: str, permission: str) -> bool:
    """True when the issue author is the repo owner or has write access.

    ``maintain`` is included because that role can push branches. ``triage``
    and ``read`` cannot.
    """
    author = (author or "").strip()
    owner = (owner or "").strip()
    if not author:
        return False
    if owner and author.casefold() == owner.casefold():
        return True
    return (permission or "").strip().casefold() in _WRITE_PERMISSIONS


def _blank(value: str) -> bool:
    return (value or "").strip().casefold() in _BLANK_VALUES


def _strip_ticks(value: str) -> str:
    text = (value or "").strip()
    if len(text) >= 2 and text[0] == "`" and text[-1] == "`":
        return text[1:-1].strip()
    return text


def _heading_key(heading: str) -> Optional[str]:
    text = heading.strip().lower()
    text = text.replace("（可选）", "").replace("(optional)", "").strip()
    return _HEADINGS.get(text)


def parse_issue_body(body: str) -> Dict[str, str]:
    """Parse a GitHub issue form body.

    Headings are the Chinese labels from the issue form. ``_No response_`` and
    ``不指定`` are treated as empty. Scalar fields use their first non-empty line.
    """
    fields = {
        "winget_id": "",
        "github_repo": "",
        "installer_type": "",
        "scope": "",
        "notes": "",
    }
    text = (body or "").replace("\r\n", "\n").replace("\r", "\n")
    parts = re.split(r"(?m)^###\s+", text)
    for part in parts[1:]:
        lines = part.split("\n")
        key = _heading_key(lines[0])
        if not key:
            continue
        raw = "\n".join(lines[1:]).strip()
        if key == "notes":
            fields[key] = "" if _blank(raw) else raw
            continue
        value = ""
        for line in raw.split("\n"):
            line = line.strip()
            if line:
                value = line
                break
        value = _strip_ticks(value)
        fields[key] = "" if _blank(value) else value
    return fields


def _clean_repo(owner: str, repo: str) -> Optional[Tuple[str, str]]:
    repo = re.sub(r"\.git$", "", repo or "", flags=re.IGNORECASE)
    owner = (owner or "").strip()
    # A trailing dot is not part of the repo name (widget.). Do not strip
    # leading dots: a repository can be named .dotfiles.
    repo = repo.strip().rstrip(".")
    if not owner or not repo or owner in {".", ".."} or repo in {".", ".."}:
        return None
    if owner.casefold() == "microsoft" and repo.casefold() == "winget-pkgs":
        return None
    return owner, repo


def github_repo_from_url(url: str) -> Optional[Tuple[str, str]]:
    """Return ``(owner, repo)`` from a GitHub URL, or None.

    Accepts ``https://github.com/owner/repo/...``, ``git@github.com:owner/repo.git``,
    and ``raw.githubusercontent.com`` URLs. The winget-pkgs repository itself
    is not an upstream.
    """
    if not url:
        return None
    for pattern in (_GITHUB_HTTP, _GITHUB_SSH, _GITHUB_RAW):
        match = pattern.search(url)
        if match:
            return _clean_repo(match.group("owner"), match.group("repo"))
    return None


def parse_github_repo_input(text: str) -> Optional[Tuple[str, str]]:
    """Parse an issue field: ``owner/repo`` or any URL ``github_repo_from_url`` accepts."""
    text = _strip_ticks((text or "").strip())
    if not text or _blank(text):
        return None
    simple = re.fullmatch(r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", text)
    if simple:
        return _clean_repo(simple.group(1), simple.group(2))
    return github_repo_from_url(text)


def parse_release_tag(tag: str) -> Optional[str]:
    """Return the numeric version from a tag like ``v1.2.3`` or ``1.2.3``."""
    match = _RELEASE_TAG.fullmatch((tag or "").strip())
    if not match:
        return None
    return match.group(1)


def build_version_parser(tag: str) -> Optional[Dict[str, str]]:
    """Regex parser matching the shape of ``tag``.

    A leading ``v`` makes ``v`` optional, which is how most entries in
    ``packages.yaml`` are written. Tags that are not a bare version are rejected:
    only GitHub Releases whose tag is the version are supported.
    """
    version = parse_release_tag(tag)
    if not version:
        return None
    body = r"\.".join([r"\d+"] * len(version.split(".")))
    if (tag or "").strip()[:1] in {"v", "V"}:
        pattern = rf"^v?({body})$"
        tag_filter = rf"^v?{body}$"
    else:
        pattern = rf"^({body})$"
        tag_filter = rf"^{body}$"
    return {"type": "regex", "pattern": pattern, "tag-filter": tag_filter}


def parser_extracts(parser: Dict[str, str], tag: str) -> Optional[str]:
    """Apply a regex version-parser the same way ``VersionChecker._parse_version`` does."""
    if parser.get("type") != "regex":
        return None
    tag_filter = parser.get("tag-filter") or ""
    if tag_filter and not re.match(tag_filter, tag):
        return None
    match = re.search(parser.get("pattern") or "", tag)
    if not match:
        return None
    return match.group(1)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def existing_package_ids(config_text: str) -> List[str]:
    return [match.group(1) for match in _ID_LINE.finditer(config_text or "")]


def existing_winget_ids(config_text: str) -> List[str]:
    return [match.group(1) for match in _WINGET_LINE.finditer(config_text or "")]


def choose_package_id(winget_id: str, repo: str, existing: Sequence[str]) -> str:
    """Pick a short id that is not already present, including commented entries."""
    taken = {item.casefold() for item in existing}
    last = winget_id.split(".")[-1] if winget_id else ""
    candidates: List[str] = []
    for candidate in (_slug(last), _slug(repo), _slug(winget_id.replace(".", "-"))):
        if candidate and candidate not in candidates:
            candidates.append(candidate)
    for candidate in candidates:
        if candidate.casefold() not in taken:
            return candidate
    base = candidates[-1] if candidates else "package"
    number = 2
    while f"{base}-{number}".casefold() in taken:
        number += 1
    return f"{base}-{number}"


def find_duplicate(config_text: str, winget_id: str) -> Optional[str]:
    """Return a Chinese reason when ``winget_id`` is already configured.

    Commented entries count. They were left in the file on purpose.
    """
    for existing in existing_winget_ids(config_text):
        if existing.casefold() == (winget_id or "").casefold():
            return (
                f"`config/packages.yaml` 里已经有 winget-id `{existing}`"
                "（包含被注释掉的条目），没有重复添加。"
            )
    return None


def matching_updater_marker(login: str, name: str = "") -> Optional[str]:
    """Return the marker that matched this author, or None for a human account."""
    blob = f"{login or ''} {name or ''}".casefold()
    if not blob.strip():
        return None
    for marker in AUTOMATED_UPDATER_MARKERS:
        if marker.casefold() in blob:
            return marker
    return None


def _title_has_package(title: str, winget_id: str) -> bool:
    if not title or not winget_id:
        return False
    return (
        re.search(
            rf"(?<![\w.]){re.escape(winget_id)}(?![\w.])",
            title,
            re.IGNORECASE,
        )
        is not None
    )


def activity_hits(
    commits: Sequence[Dict[str, Any]],
    pull_requests: Sequence[Dict[str, Any]],
    winget_id: str,
) -> List[str]:
    """Describe bot-authored commits and PRs. Empty when none match the marker list."""
    hits: List[str] = []
    seen = set()
    for commit in commits or []:
        author = commit.get("author") or {}
        git_author = ((commit.get("commit") or {}).get("author") or {})
        login = author.get("login") or ""
        name = git_author.get("name") or ""
        marker = matching_updater_marker(login, name)
        key = ("commit", (login or name).casefold())
        if marker and key not in seen:
            seen.add(key)
            hits.append(f"提交 `{login or name}`")
    for pull in pull_requests or []:
        if not _title_has_package(str(pull.get("title") or ""), winget_id):
            continue
        user = pull.get("user") or {}
        login = user.get("login") or ""
        marker = matching_updater_marker(login, user.get("name") or "")
        key = ("pr", login.casefold())
        if marker and key not in seen:
            seen.add(key)
            hits.append(f"PR `{login}`")
    return hits


def _api_message(response: Any) -> str:
    data = None
    try:
        data = response.json()
    except Exception:
        data = None
    if isinstance(data, dict) and data.get("message"):
        text = str(data["message"])
    else:
        text = str(getattr(response, "text", "") or "")
    return text.replace("\n", " ").strip()[:180]


def _search_code(http_get: Callable[[str], Any], query: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    collected: List[Dict[str, Any]] = []
    for page in (1, 2):
        url = "https://api.github.com/search/code?" + urlencode(
            {"q": query, "per_page": "50", "page": str(page)}
        )
        response = http_get(url)
        status = getattr(response, "status_code", 599)
        if status >= 400:
            return [], (
                f"搜索 microsoft/winget-pkgs 失败（HTTP {status}）：{_api_message(response)}"
            )
        data = response.json()
        if not isinstance(data, dict):
            return [], "搜索 microsoft/winget-pkgs 的返回无法解析。"
        items = data.get("items") or []
        if not isinstance(items, list):
            return [], "搜索 microsoft/winget-pkgs 的返回无法解析。"
        collected.extend(item for item in items if isinstance(item, dict))
        total = int(data.get("total_count") or 0)
        if page * 50 >= total or not items:
            break
    return collected, None


def winget_id_from_manifest_path(path: str) -> Optional[str]:
    match = re.search(r"/([^/]+)\.installer\.yaml$", (path or "").replace("\\", "/"))
    if not match:
        return None
    package_id = match.group(1)
    if not _WINGET_ID.fullmatch(package_id):
        return None
    return package_id


def _ids_from_search_items(items: Sequence[Dict[str, Any]]) -> List[str]:
    found: List[str] = []
    seen = set()
    for item in items:
        package_id = winget_id_from_manifest_path(str(item.get("path") or ""))
        if not package_id:
            continue
        key = package_id.casefold()
        if key in seen:
            continue
        seen.add(key)
        found.append(package_id)
    return found


def search_candidate_ids(
    http_get: Callable[[str], Any], owner: str, repo: str
) -> Tuple[List[str], Optional[str]]:
    """Search winget-pkgs for installer manifests that mention this GitHub repo.

    A strict ``/releases`` query runs first. When it returns no installer file,
    a broader query is used. Callers still have to open the latest manifest and
    check that an installer URL points at the repo.
    """
    queries = [
        f'repo:microsoft/winget-pkgs path:manifests "github.com/{owner}/{repo}/releases"',
        f"repo:microsoft/winget-pkgs path:manifests github.com/{owner}/{repo} extension:yaml",
    ]
    for query in queries:
        items, error = _search_code(http_get, query)
        if error:
            return [], error
        package_ids = _ids_from_search_items(items)
        if package_ids:
            return package_ids, None
    return [], None


def _commits_url(winget_id: str, since: datetime) -> Optional[str]:
    package_dir = winget_package_dir(winget_id)
    if not package_dir:
        return None
    query = urlencode(
        {
            "path": package_dir,
            "since": since.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "per_page": "30",
        }
    )
    return f"https://api.github.com/repos/microsoft/winget-pkgs/commits?{query}"


def _pulls_url(winget_id: str, since_date: str) -> str:
    query = urlencode(
        {
            "q": (
                f'repo:microsoft/winget-pkgs is:pr in:title "{winget_id}" '
                f"created:>={since_date}"
            ),
            "per_page": "30",
        }
    )
    return f"https://api.github.com/search/issues?{query}"


def find_automated_activity(
    http_get: Callable[[str], Any],
    winget_id: str,
    *,
    now: Optional[datetime] = None,
) -> Optional[str]:
    """Return a Chinese skip reason when a known updater touched this package.

    Commits are limited with ``since``. PRs are limited with ``created:>=``.
    Only the author is considered, not the committer and not commenters, so a
    human pull request that a bot merged or reviewed is not a hit. API failures
    skip the package: we do not add it when the race check could not be made.
    """
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    since = moment - timedelta(days=BOT_ACTIVITY_DAYS)
    commits_url = _commits_url(winget_id, since)
    if not commits_url:
        return f"`{winget_id}` 不是合法的 winget 包标识，无法检查最近的自动更新。"
    commits_response = http_get(commits_url)
    if getattr(commits_response, "status_code", 599) >= 400:
        return (
            f"无法确认 `{winget_id}` 最近 {BOT_ACTIVITY_DAYS} 天在 microsoft/winget-pkgs "
            f"的提交是否由自动更新账号产生（HTTP {commits_response.status_code}："
            f"{_api_message(commits_response)}）。为避免和别的机器人抢改，已跳过。"
        )
    commits = commits_response.json()
    if not isinstance(commits, list):
        return (
            f"无法确认 `{winget_id}` 最近 {BOT_ACTIVITY_DAYS} 天的提交记录，已跳过。"
        )
    pulls_response = http_get(_pulls_url(winget_id, since.strftime("%Y-%m-%d")))
    if getattr(pulls_response, "status_code", 599) >= 400:
        return (
            f"无法确认 `{winget_id}` 最近 {BOT_ACTIVITY_DAYS} 天在 microsoft/winget-pkgs "
            f"的 PR 是否由自动更新账号产生（HTTP {pulls_response.status_code}："
            f"{_api_message(pulls_response)}）。为避免和别的机器人抢改，已跳过。"
        )
    pulls_data = pulls_response.json()
    pulls = pulls_data.get("items") if isinstance(pulls_data, dict) else None
    if not isinstance(pulls, list):
        return (
            f"无法确认 `{winget_id}` 最近 {BOT_ACTIVITY_DAYS} 天的 PR 记录，已跳过。"
        )
    hits = activity_hits(commits, pulls, winget_id)
    if not hits:
        return None
    shown = "、".join(hits[:6])
    return (
        f"最近 {BOT_ACTIVITY_DAYS} 天内，`{winget_id}` 在 microsoft/winget-pkgs "
        f"有自动更新账号参与：{shown}。为避免和这些机器人抢改清单，已跳过。"
        "名单在 `scripts/add_package.py` 顶部的 `AUTOMATED_UPDATER_MARKERS`，可按需增删。"
    )


def repos_in_urls(urls: Sequence[str]) -> List[Tuple[str, str]]:
    """GitHub repos referenced by ``urls``, most frequent first."""
    counts: Dict[Tuple[str, str], int] = {}
    order: List[Tuple[str, str]] = []
    for url in urls:
        repo = github_repo_from_url(url or "")
        if not repo:
            continue
        key = (repo[0].casefold(), repo[1].casefold())
        if key not in counts:
            counts[key] = 0
            order.append(repo)
        counts[key] += 1
    order.sort(key=lambda item: counts[(item[0].casefold(), item[1].casefold())], reverse=True)
    return order


def _same_repo(left: Tuple[str, str], right: Tuple[str, str]) -> bool:
    return left[0].casefold() == right[0].casefold() and left[1].casefold() == right[1].casefold()


def installers_point_at(manifest: Dict[str, Any], repo: Tuple[str, str]) -> bool:
    for installer in manifest.get("installers") or []:
        found = github_repo_from_url(str(installer.get("url") or ""))
        if found and _same_repo(found, repo):
            return True
    return False


def package_homepage_urls(
    http_get: Callable[[str], Any], winget_id: str, version_directory: str
) -> List[str]:
    """PackageUrl values from the latest manifest directory.

    Installer URLs are preferred by the caller. This is only the fallback when
    every installer URL is off GitHub.
    """
    package_dir = winget_package_dir(winget_id)
    if not package_dir or not version_directory:
        return []
    listing_url = (
        "https://api.github.com/repos/microsoft/winget-pkgs/contents/"
        f"{package_dir}/{version_directory}"
    )
    response = http_get(listing_url)
    if getattr(response, "status_code", 599) >= 400:
        return []
    payload = response.json()
    if not isinstance(payload, list):
        return []
    names = [
        str(item.get("name") or "")
        for item in payload
        if isinstance(item, dict) and item.get("type") == "file"
    ]
    preferred = [name for name in names if name.endswith(".locale.en-US.yaml")]
    others = [
        name
        for name in names
        if name.endswith(".yaml") and not name.endswith(".installer.yaml") and name not in preferred
    ]
    found: List[str] = []
    for name in preferred + others:
        raw = (
            "https://raw.githubusercontent.com/microsoft/winget-pkgs/master/"
            f"{package_dir}/{version_directory}/{name}"
        )
        file_response = http_get(raw)
        if getattr(file_response, "status_code", 599) >= 400:
            continue
        for match in _PACKAGE_URL.finditer(getattr(file_response, "text", "") or ""):
            found.append(match.group(1).rstrip("'\""))
        if found:
            break
    return found


def fetch_latest_release(
    http_get: Callable[[str], Any], owner: str, repo: str
) -> Tuple[str, str, Optional[str]]:
    """Return ``(tag, version, error)``. Only a bare version tag is accepted."""
    url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
    response = http_get(url)
    status = getattr(response, "status_code", 599)
    if status == 404:
        return (
            "",
            "",
            f"`{owner}/{repo}` 没有可用的 GitHub Release（/releases/latest）。"
            "目前只支持用 GitHub Releases 作为版本来源。",
        )
    if status >= 400:
        return (
            "",
            "",
            f"读取 `{owner}/{repo}` 的最新 Release 失败（HTTP {status}）。"
            "目前只支持用 GitHub Releases 作为版本来源。",
        )
    data = response.json()
    tag = str((data or {}).get("tag_name") or "").strip() if isinstance(data, dict) else ""
    version = parse_release_tag(tag)
    if not version:
        shown = tag or "(空)"
        return (
            tag,
            "",
            f"最新 Release 的 tag `{shown}` 不是带可选 v 前缀的纯版本号，无法生成 version-parser。"
            "目前只支持这种 GitHub Releases。",
        )
    parser = build_version_parser(tag)
    if not parser or parser_extracts(parser, tag) != version:
        return tag, "", f"无法为 tag `{tag}` 生成 version-parser。"
    return tag, version, None


def _yaml_pattern(pattern: str) -> str:
    if re.fullmatch(r"[\w.^$?+*()\\|-]+", pattern or "") and "#" not in (pattern or ""):
        return pattern
    return "'" + (pattern or "").replace("'", "''") + "'"


def _yaml_scalar(value: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+\-]*", value or "") and value.lower() not in {
        "true",
        "false",
        "yes",
        "no",
        "on",
        "off",
        "null",
    }:
        return value
    return json.dumps(value, ensure_ascii=False)


def render_package_yaml(
    entry: Dict[str, Any],
    *,
    issue_number: Optional[int] = None,
    notes: str = "",
) -> str:
    """Render one packages.yaml list item in the same shape as the existing file."""
    lines = [f"  # {entry['id']}"]
    if issue_number:
        lines.append(f"  # issue #{issue_number}")
    note_lines = []
    for raw_line in (notes or "").replace("\r\n", "\n").split("\n"):
        text = raw_line.strip()
        if text:
            note_lines.append(text[:200])
        if len(note_lines) >= 20:
            break
    for text in note_lines:
        lines.append(f"  # {text}")
    source = entry["version-source"]
    parser = entry["version-parser"]
    lines.extend(
        [
            f"  - id: {_yaml_scalar(entry['id'])}",
            f"    winget-id: {_yaml_scalar(entry['winget-id'])}",
            "    version-source:",
            "      type: github",
            f"      owner: {_yaml_scalar(source['owner'])}",
            f"      repo: {_yaml_scalar(source['repo'])}",
            "    version-parser:",
            "      type: regex",
            f"      pattern: {_yaml_pattern(parser['pattern'])}",
            f"      tag-filter: {_yaml_pattern(parser['tag-filter'])}",
            "    installers:",
        ]
    )
    for installer in entry["installers"]:
        lines.append(f"      - architecture: {_yaml_scalar(installer['architecture'])}")
        url = installer["url"]
        if re.search(r"[\s#]", url):
            lines.append(f"        url: {json.dumps(url, ensure_ascii=False)}")
        else:
            lines.append(f"        url: {url}")
        lines.append(f"        installer-type: {_yaml_scalar(installer['installer-type'])}")
        if installer.get("scope"):
            lines.append(f"        scope: {_yaml_scalar(installer['scope'])}")
        if installer.get("locale"):
            lines.append(f"        locale: {_yaml_scalar(installer['locale'])}")
    lines.append("    skip-checks: []")
    return "\n".join(lines) + "\n"


def build_installer_rows(
    installers: Sequence[Dict[str, Any]],
    manifest_version: str,
    release_version: str,
    *,
    installer_type: str = "",
    scope: str = "",
    url_ok: Callable[[str], bool],
) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str], List[str]]:
    """Template every installer and verify the latest release URL.

    One failure rejects the whole package. A partial entry would hide an
    architecture that the manifest still ships.
    """
    problems: List[str] = []
    prepared: List[Dict[str, Any]] = []
    override_type = (installer_type or "").strip().lower()
    override_scope = (scope or "").strip().lower()
    for installer in installers:
        url = str(installer.get("url") or "").strip()
        architecture = normalize_arch(installer.get("architecture"))
        label = architecture or "?"
        if not architecture:
            problems.append(f"{label}: 清单里的安装包没有 Architecture")
            continue
        if not url or re.search(r"\s", url):
            problems.append(f"{label}: 安装包 URL 为空或含空白")
            continue
        template = url_to_template(url, manifest_version)
        live = substitute_version(url, manifest_version, release_version)
        if template is None or live is None:
            problems.append(f"{label}: URL 里没有可替换的版本号，无法生成模板 {url}")
            continue
        row_type = override_type or str(installer.get("installer_type") or "").strip().lower()
        if not row_type:
            problems.append(f"{label}: 清单里没有 InstallerType，请在 issue 里填写安装类型")
            continue
        row_scope = override_scope or str(installer.get("scope") or "").strip().lower()
        if row_scope not in {"", "user", "machine"}:
            row_scope = ""
        prepared.append(
            {
                "architecture": architecture,
                "installer_type": row_type,
                "nested_installer_type": installer.get("nested_installer_type") or "",
                "scope": row_scope,
                "locale": str(installer.get("locale") or "").strip(),
                "url": normalize_template(template),
                "live_url": live,
            }
        )
    if problems:
        detail = "\n".join(f"- {item}" for item in problems)
        return None, f"下列安装包无法生成版本模板，已跳过整个软件包：\n{detail}", []
    if not prepared:
        return None, "最新清单里没有安装包。", []

    deduped: List[Dict[str, Any]] = []
    seen = set()
    for row in prepared:
        key = (
            row["architecture"],
            row["installer_type"],
            row["scope"],
            row["locale"],
            row["url"],
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(row)

    reason = find_duplicate_reason(deduped)
    if reason:
        return None, f"生成的安装包会在 winget 里被判定为重复项（{reason}），已跳过。", []

    scopes = {row["scope"] for row in deduped}
    locales = {row["locale"] for row in deduped}
    write_scope = bool(override_scope) or len(scopes) > 1
    write_locale = len(locales) > 1
    checked: List[str] = []
    failed: List[str] = []
    emitted: List[Dict[str, Any]] = []
    for row in deduped:
        live = row["live_url"]
        checked.append(live)
        if not url_ok(live):
            failed.append(f"{row['architecture']}: {live}")
            continue
        emitted.append(
            {
                "architecture": row["architecture"],
                "url": row["url"],
                "installer-type": row["installer_type"],
                "scope": row["scope"] if write_scope else "",
                "locale": row["locale"] if write_locale else "",
            }
        )
    if failed:
        detail = "\n".join(f"- {item}" for item in failed)
        return (
            None,
            "用最新 GitHub Release 校验 URL 失败（HEAD，失败再 GET），已跳过整个软件包：\n"
            + detail,
            checked,
        )
    return emitted, None, checked


def _skip(message: str) -> Plan:
    text = (message or "").strip()
    if "保持打开" not in text:
        text += "本 issue 保持打开。"
    return Plan(status="skipped", message_zh=text)


def _manifest_failure(winget_id: str, error: str) -> str:
    lowered = (error or "").lower()
    if "no manifest directory" in lowered or "invalid winget-id" in lowered:
        return (
            f"winget-pkgs 的 master 上没有 `{winget_id}` 的清单。"
            "请核对包标识。新软件包的首次提交不在这个流程范围内。"
        )
    if "no installer" in lowered or "no numeric version" in lowered:
        return (
            f"`{winget_id}` 在 winget-pkgs 上没有可用的安装清单。"
            "新软件包的首次提交不在这个流程范围内。"
        )
    return f"读取 `{winget_id}` 的最新 winget 清单失败：{error}"


def _validate_request(request: PackageRequest) -> Tuple[str, str, Optional[str]]:
    """Return ``(winget_id, github_text, error)``."""
    winget_id = _strip_ticks(request.winget_id.strip())
    github_text = _strip_ticks(request.github_repo.strip())
    installer_type = _strip_ticks(request.installer_type.strip())
    scope = _strip_ticks(request.scope.strip())
    if _blank(winget_id):
        winget_id = ""
    if _blank(github_text):
        github_text = ""
    if _blank(installer_type):
        installer_type = ""
    if _blank(scope):
        scope = ""
    request.installer_type = installer_type.lower()
    request.scope = scope.lower()
    if request.installer_type and request.installer_type not in _KNOWN_INSTALLER_TYPES:
        allowed = "、".join(sorted(_KNOWN_INSTALLER_TYPES))
        return "", "", (
            f"安装类型 `{request.installer_type}` 不在支持范围内。可选：{allowed}。"
            "留空则使用清单里的 InstallerType。"
        )
    if request.scope and request.scope not in {"user", "machine"}:
        return "", "", "安装范围无效。请留空，或填写 user / machine。"
    if not winget_id and not github_text:
        return "", "", "请填写 winget 包标识（例如 `Casey.Just`）或 GitHub 仓库，至少一项。"
    if winget_id and not _WINGET_ID.fullmatch(winget_id):
        return "", "", (
            f"winget 包标识 `{winget_id}` 无法识别。它应该类似 `Casey.Just`。"
            "仓库地址请填在 GitHub 仓库一栏。"
        )
    if github_text and parse_github_repo_input(github_text) is None:
        return "", "", (
            f"GitHub 仓库 `{github_text}` 无法解析。请填写 `https://github.com/owner/repo`。"
        )
    return winget_id, github_text, None


def _success_message(plan: Plan, *, preview: bool) -> str:
    lines = [
        f"已生成 `{plan.winget_id}` 的配置（id: `{plan.package_id}`）。",
        f"版本来源：GitHub Releases `{plan.owner}/{plan.repo}`。",
        f"最新 Release：`{plan.release_tag}`（版本 {plan.release_version}）。",
    ]
    if plan.checked_urls:
        lines.append("已校验的 URL：")
        for url in plan.checked_urls:
            lines.append(f"- {url}")
    if preview:
        lines.append("这是预览，没有修改 `config/packages.yaml`，也没有打开 Pull Request。")
    else:
        lines.append("请查看 Pull Request。合并后会关闭对应 issue。")
    return "\n".join(lines)


def render_pr_body(plan: Plan, issue_number: int, notes: str = "") -> str:
    note = (notes or "").strip().replace("```", "'''")
    lines = [
        f"将 `{plan.winget_id}`（id: `{plan.package_id}`）加入 `config/packages.yaml`。",
        (
            f"版本来源为 GitHub Releases `{plan.owner}/{plan.repo}`，"
            f"最新 tag `{plan.release_tag}`。"
        ),
        "",
        f"Closes #{issue_number}",
        "",
        "清单里的每个架构都生成了 `{version}` 模板（文件名使用下划线版本时写 `{version_underscore}`），"
        "并用该 Release 做了 HEAD/GET 校验。合并前请再看一眼 diff。",
        "",
    ]
    if note:
        lines.extend(["备注：", "", note, ""])
    lines.extend(["```yaml", plan.yaml_text.rstrip(), "```", ""])
    return "\n".join(lines)


def plan_package(
    config_text: str,
    request: PackageRequest,
    *,
    manifest_fetcher: Callable[[str], Dict[str, Any]],
    http_get: Callable[[str], Any],
    url_ok: Callable[[str], bool],
    now: Optional[datetime] = None,
    preview: bool = False,
    verbose: bool = False,
) -> Plan:
    """Resolve one request into a packages.yaml snippet, or a Chinese skip reason."""

    def log(message: str) -> None:
        if verbose:
            print(message)

    if request.author and not author_may_add(
        request.author, request.repository_owner, request.author_permission
    ):
        return _skip(
            f"未添加软件包：issue 作者 `{request.author}` 不是仓库所有者，"
            "也没有 write / maintain / admin 权限。为避免陌生人改配置，此请求已跳过。"
        )

    winget_id, github_text, error = _validate_request(request)
    if error:
        return _skip(error)
    repo_hint = parse_github_repo_input(github_text) if github_text else None

    manifest: Optional[Dict[str, Any]] = None
    if not winget_id:
        if repo_hint is None:
            return _skip("请填写 winget 包标识（例如 `Casey.Just`）或 GitHub 仓库，至少一项。")
        log(f"Searching winget-pkgs for {repo_hint[0]}/{repo_hint[1]}")
        candidates, search_error = search_candidate_ids(http_get, repo_hint[0], repo_hint[1])
        if search_error:
            return _skip(search_error)
        if len(candidates) > 8:
            preview_ids = "、".join(f"`{item}`" for item in candidates[:8])
            return _skip(
                f"搜索到超过 8 个可能的 winget 包指向 "
                f"`{repo_hint[0]}/{repo_hint[1]}`（例如 {preview_ids}）。"
                "请在 issue 里填写 winget 包标识后重试。"
            )
        matched: List[Tuple[str, Dict[str, Any]]] = []
        for candidate in candidates:
            log(f"Checking manifest {candidate}")
            fetched = manifest_fetcher(candidate)
            if fetched.get("error"):
                continue
            if installers_point_at(fetched, repo_hint):
                matched.append((candidate, fetched))
        if not matched:
            return _skip(
                f"在 microsoft/winget-pkgs 中没有找到安装包 URL 指向 "
                f"`{repo_hint[0]}/{repo_hint[1]}` 的清单。"
                "该软件包可能还没有进入 winget。新软件包的首次提交不在这个流程范围内。"
            )
        if len(matched) > 1:
            names = "、".join(f"`{item[0]}`" for item in matched)
            return _skip(
                f"有多个 winget 包的安装 URL 指向 `{repo_hint[0]}/{repo_hint[1]}`：{names}。"
                "请在 issue 里填写 winget 包标识后重试。"
            )
        winget_id, manifest = matched[0]

    duplicate = find_duplicate(config_text, winget_id)
    if duplicate:
        return _skip(duplicate)

    if manifest is None:
        log(f"Fetching latest manifest for {winget_id}")
        manifest = manifest_fetcher(winget_id)
    if manifest.get("error"):
        return _skip(_manifest_failure(winget_id, str(manifest["error"])))

    installer_urls = [str(item.get("url") or "") for item in manifest.get("installers") or []]
    repos = repos_in_urls(installer_urls)
    if not repos:
        log(f"No GitHub installer URL for {winget_id}; trying PackageUrl")
        homepages = package_homepage_urls(
            http_get, winget_id, str(manifest.get("version_directory") or "")
        )
        repos = repos_in_urls(homepages)
    if not repos:
        return _skip(
            f"无法从 `{winget_id}` 的 InstallerUrl 或 PackageUrl 解析出 GitHub 仓库。"
            "目前只支持 GitHub Releases 作为版本来源。"
        )
    if repo_hint and not any(_same_repo(repo, repo_hint) for repo in repos):
        found = ", ".join(f"`{owner}/{repo}`" for owner, repo in repos)
        return _skip(
            f"包标识 `{winget_id}` 解析出的 GitHub 仓库是 {found}，"
            f"与 issue 里的 `{repo_hint[0]}/{repo_hint[1]}` 不一致。"
            "请只保留正确的一项后重试。"
        )
    owner, repo_name = repo_hint or repos[0]

    log(f"Checking recent winget-pkgs activity for {winget_id}")
    activity = find_automated_activity(http_get, winget_id, now=now)
    if activity:
        return _skip(activity)

    log(f"Reading latest release {owner}/{repo_name}")
    tag, release_version, release_error = fetch_latest_release(http_get, owner, repo_name)
    if release_error:
        return _skip(release_error)
    parser = build_version_parser(tag)
    if not parser:
        return _skip(f"无法为 tag `{tag}` 生成 version-parser。")

    manifest_version = str(manifest.get("version") or manifest.get("version_directory") or "")
    rows, row_error, checked = build_installer_rows(
        manifest.get("installers") or [],
        manifest_version,
        release_version,
        installer_type=request.installer_type,
        scope=request.scope,
        url_ok=url_ok,
    )
    if row_error or not rows:
        plan = _skip(row_error or "没有生成安装包。")
        plan.checked_urls = checked
        plan.winget_id = winget_id
        return plan

    package_id = choose_package_id(winget_id, repo_name, existing_package_ids(config_text))
    entry = {
        "id": package_id,
        "winget-id": winget_id,
        "version-source": {"type": "github", "owner": owner, "repo": repo_name},
        "version-parser": parser,
        "installers": rows,
        "skip-checks": [],
    }
    yaml_text = render_package_yaml(
        entry, issue_number=request.issue_number, notes=request.notes
    )
    try:
        loaded = yaml.safe_load("packages:\n" + yaml_text)
    except yaml.YAMLError as exc:
        return _skip(f"生成的 YAML 无法解析：{exc}")
    if not isinstance(loaded, dict) or not loaded.get("packages"):
        return _skip("生成的 YAML 不是一条 packages 记录。")

    plan = Plan(
        status="ok",
        message_zh="",
        winget_id=winget_id,
        package_id=package_id,
        owner=owner,
        repo=repo_name,
        release_tag=tag,
        release_version=release_version,
        yaml_text=yaml_text,
        checked_urls=checked,
    )
    plan.message_zh = _success_message(plan, preview=preview)
    return plan


def append_package_yaml(path: str, snippet: str) -> None:
    """Append ``snippet`` and restore the file if the result is not valid YAML."""
    with open(path, "r", encoding="utf-8") as handle:
        original = handle.read()
    probe = yaml.safe_load("packages:\n" + snippet)
    if not isinstance(probe, dict) or not probe.get("packages"):
        raise ValueError("generated package YAML is empty")
    updated = original
    if updated and not updated.endswith("\n"):
        updated += "\n"
    if updated and not updated.endswith("\n\n"):
        updated += "\n"
    updated += snippet
    if not updated.endswith("\n"):
        updated += "\n"
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(updated)
    try:
        loaded = yaml.safe_load(updated)
        packages = (loaded or {}).get("packages") if isinstance(loaded, dict) else None
        if not isinstance(packages, list) or not packages:
            raise ValueError("packages.yaml did not parse as a non-empty list")
    except Exception:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(original)
        raise


def render_comment(plan: Plan) -> str:
    return plan.message_zh.rstrip() + "\n"


def _redact(text: str) -> str:
    return _SECRET.sub("***", text or "")


def default_http_get() -> Callable[[str], Any]:
    session = _github_session()

    def http_get(url: str) -> Any:
        return _get(session, url, timeout=30)

    return http_get


def default_manifest_fetcher() -> Callable[[str], Dict[str, Any]]:
    session = _github_session()

    def fetch(winget_id: str) -> Dict[str, Any]:
        return _fetch_latest_manifest(session, winget_id)

    return fetch


def default_url_ok() -> Callable[[str], bool]:
    # No Authorization header. url_resolves only HEAD/GETs the installer itself.
    session = _github_session()

    def url_ok(url: str) -> bool:
        return url_resolves(url, session=session, timeout=20)

    return url_ok


def _load_request(args: argparse.Namespace, http_get: Callable[[str], Any]) -> PackageRequest:
    fields = {
        "winget_id": "",
        "github_repo": "",
        "installer_type": "",
        "scope": "",
        "notes": "",
    }
    if args.issue_body_file:
        with open(args.issue_body_file, "r", encoding="utf-8") as handle:
            fields.update(parse_issue_body(handle.read()))
    elif args.issue_number and not (args.winget_id or args.github_repo):
        if not args.repository:
            raise RuntimeError("读取 issue 需要 --repository owner/name")
        url = f"https://api.github.com/repos/{args.repository}/issues/{args.issue_number}"
        response = http_get(url)
        if getattr(response, "status_code", 599) >= 400:
            raise RuntimeError(
                f"读取 issue #{args.issue_number} 失败（HTTP {response.status_code}）"
            )
        data = response.json()
        fields.update(parse_issue_body((data or {}).get("body") or ""))
    return PackageRequest(
        winget_id=args.winget_id or fields["winget_id"],
        github_repo=args.github_repo or fields["github_repo"],
        installer_type=args.installer_type or fields["installer_type"],
        scope=args.scope or fields["scope"],
        notes=args.notes if args.notes is not None else fields["notes"],
        issue_number=args.issue_number,
        author=args.author or "",
        repository_owner=args.repository_owner or "",
        author_permission=args.author_permission or "",
    )


def _write_text(path: Optional[str], text: str) -> None:
    if not path:
        return
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Add a winget package to config/packages.yaml")
    parser.add_argument("--config", default="config/packages.yaml")
    parser.add_argument("--winget-id", default="")
    parser.add_argument("--github-repo", default="")
    parser.add_argument("--installer-type", default="")
    parser.add_argument("--scope", default="")
    parser.add_argument("--notes", default=None)
    parser.add_argument("--issue-body-file")
    parser.add_argument("--issue-number", type=int)
    parser.add_argument("--repository", help="This repo, owner/name, used to read an issue")
    parser.add_argument("--author", default="", help="Issue author login. Empty skips the permission check")
    parser.add_argument("--repository-owner", default="")
    parser.add_argument("--author-permission", default="")
    parser.add_argument("--write", action="store_true", help="Append the entry. Does not commit or push")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Resolve and print the entry. Does not write, even with --write",
    )
    parser.add_argument("--result-file")
    parser.add_argument("--comment-file")
    parser.add_argument("--pr-body-file")
    args = parser.parse_args(argv)

    http_get = default_http_get()
    preview = bool(args.dry_run or not args.write)
    try:
        with open(args.config, "r", encoding="utf-8") as handle:
            config_text = handle.read()
        request = _load_request(args, http_get)
        plan = plan_package(
            config_text,
            request,
            manifest_fetcher=default_manifest_fetcher(),
            http_get=http_get,
            url_ok=default_url_ok(),
            preview=preview,
            verbose=True,
        )
        if plan.status == "ok" and args.write and not args.dry_run:
            append_package_yaml(args.config, plan.yaml_text)
            print(f"Wrote {args.config}")
        elif args.dry_run:
            print("dry-run: config file was not written")
    except Exception as exc:
        traceback.print_exc()
        plan = Plan(status="error", message_zh=f"处理时出错：{_redact(str(exc))}。本 issue 保持打开。")

    print(f"status: {plan.status}")
    print(plan.message_zh)
    if plan.yaml_text:
        print(plan.yaml_text, end="" if plan.yaml_text.endswith("\n") else "\n")

    _write_text(args.result_file, json.dumps(plan.to_dict(), ensure_ascii=False, indent=2) + "\n")
    _write_text(args.comment_file, render_comment(plan))
    if args.pr_body_file and plan.status == "ok" and args.issue_number:
        _write_text(
            args.pr_body_file,
            render_pr_body(plan, args.issue_number, request.notes if "request" in locals() else ""),
        )
    return 0 if plan.status in {"ok", "skipped"} else 1


if __name__ == "__main__":
    sys.exit(main())
