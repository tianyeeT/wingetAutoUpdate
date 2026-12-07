"""Shared helpers for winget version checks, URL templates, and installer identity.

Komac 2.14 copies every installer row from the previous winget manifest and
fills each row from the URLs it was given. Passing fewer URLs than rows makes
several architectures share one URL, which winget rejects as
DuplicateInstallerEntry. These helpers build one URL per distinct installer
and detect that collision before anything is submitted.
"""

from __future__ import annotations

import os
import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

import requests
import yaml

# Winget treats zip/msix/appx as archives and includes the nested installer
# type in the duplicate-installer identity.
ARCHIVE_INSTALLER_TYPES = {"zip", "msix", "appx"}

# How many numeric components to pad so 1.2 and 1.2.0 sort as the same release.
_VERSION_PAD = 8

_VERSION_PLACEHOLDER = "{version}"
_VERSION_UNDERSCORE_PLACEHOLDER = "{version_underscore}"
# Bash-style expansion already present in older configs (OpenWebStart).
_VERSION_UNDERSCORE_ALIAS = "{version//./_}"


def _strip_leading_v(version: str) -> str:
    return re.sub(r"^[vV]", "", (version or "").strip())


def numeric_parts(version: str) -> List[int]:
    """Digit groups of a version, ignoring a single leading ``v``."""
    return [int(part) for part in re.findall(r"\d+", _strip_leading_v(version))]


def _is_prerelease(version: str) -> bool:
    """True when the version text still contains letters after a leading v."""
    return bool(re.search(r"[A-Za-z]", _strip_leading_v(version)))


def version_sort_key(version: str) -> Tuple[Tuple[int, ...], int]:
    """Sort key where 1.10.0 > 1.9.0 and a release sorts after its prerelease.

    Non-numeric directory names (for example ``RC``) sort first, so they are
    never chosen as the latest version when a numeric directory exists.
    """
    parts = numeric_parts(version)
    if len(parts) < _VERSION_PAD:
        padded = tuple(parts + [0] * (_VERSION_PAD - len(parts)))
    else:
        padded = tuple(parts)
    release_rank = 0 if (not parts or _is_prerelease(version)) else 1
    return (padded, release_rank)


def compare_versions(v1: str, v2: str) -> int:
    """Return 1 if v1 > v2, -1 if v1 < v2, and 0 if they are equal."""
    k1 = version_sort_key(v1)
    k2 = version_sort_key(v2)
    if k1 > k2:
        return 1
    if k1 < k2:
        return -1
    return 0


def select_latest_version(versions: Iterable[str]) -> Optional[str]:
    """Pick the newest version directory name.

    Lexicographic order is wrong here: ``1.9.0`` sorts after ``1.10.0``.
    """
    candidates = [version for version in versions if numeric_parts(version)]
    if not candidates:
        return None
    return max(candidates, key=version_sort_key)


def version_token_pattern(token: str) -> re.Pattern[str]:
    """Match ``token`` only when it is not part of a longer version-like string.

    A leading ``.`` or ``_`` is a separator (``Setup.1.2.3``, ``x64_1_2_3``),
    not part of the version. A trailing ``.`` or ``_`` followed by another
    digit means the real version is longer (``1.2.3.4``, ``1_2_3_4``).
    """
    escaped = re.escape(token)
    if "_" in token and "." not in token:
        return re.compile(rf"(?<!\d){escaped}(?!\d)(?!_\d)")
    return re.compile(rf"(?<!\d){escaped}(?!\d)(?!\.\d)")


def normalize_template(template: str) -> str:
    """Rewrite the legacy ``{version//./_}`` alias to ``{version_underscore}``."""
    return (template or "").replace(_VERSION_UNDERSCORE_ALIAS, _VERSION_UNDERSCORE_PLACEHOLDER)


def expand_url(template: str, version: str) -> str:
    """Substitute version placeholders.

    ``{version_underscore}`` (and the legacy ``{version//./_}`` alias) becomes
    ``1_2_3``. ``{version}`` becomes ``1.2.3``. The underscore form is replaced
    first so it is not partially rewritten by ``{version}``.
    """
    if not template:
        return template
    underscore = _strip_leading_v(version).replace(".", "_")
    expanded = template.replace(_VERSION_UNDERSCORE_PLACEHOLDER, underscore)
    expanded = expanded.replace(_VERSION_UNDERSCORE_ALIAS, underscore)
    return expanded.replace(_VERSION_PLACEHOLDER, version)


def url_to_template(url: str, version: str) -> Optional[str]:
    """Replace a literal version in ``url`` with version placeholders.

    Returns None when neither the dotted version nor its underscore form
    appears as a standalone token. A different spelling such as ``1-2-3`` is
    left untouched and therefore cannot be templated.
    """
    if not url or not version:
        return None
    dotted = _strip_leading_v(version)
    if not dotted:
        return None
    underscore = dotted.replace(".", "_")
    templated, dotted_hits = version_token_pattern(dotted).subn(_VERSION_PLACEHOLDER, url)
    underscore_hits = 0
    if underscore and underscore != dotted:
        templated, underscore_hits = version_token_pattern(underscore).subn(
            _VERSION_UNDERSCORE_PLACEHOLDER, templated
        )
    if dotted_hits + underscore_hits == 0:
        return None
    return templated


def substitute_version(url: str, old_version: str, new_version: str) -> Optional[str]:
    """Build the new-version URL from a concrete installer URL.

    Returns None when the old version is not a literal token in the URL, or
    when filling the template back in does not reproduce the original URL.
    """
    template = url_to_template(url, old_version)
    if template is None:
        return None
    if expand_url(template, _strip_leading_v(old_version)) != url and expand_url(template, old_version) != url:
        return None
    return expand_url(template, new_version)


def normalize_arch(architecture: Optional[str]) -> str:
    return (architecture or "").strip().lower()


def installer_identity(installer: Dict[str, Any]) -> Tuple[str, str, str, str, str]:
    """Winget duplicate-installer key.

    The validator treats two installers as the same entry when installer type,
    nested archive type, architecture, and locale match, and scope is either
    equal or either side is unspecified. The same URL on x64 and arm64 is not
    a duplicate. The same URL on x64 user and x64 machine is not a duplicate.
    """
    installer_type = str(
        installer.get("installer_type") or installer.get("installer-type") or ""
    ).strip().lower()
    nested = str(installer.get("nested_installer_type") or "").strip().lower()
    if installer_type not in ARCHIVE_INSTALLER_TYPES:
        nested = ""
    architecture = normalize_arch(
        installer.get("architecture") or installer.get("Architecture")
    )
    locale = str(installer.get("locale") or "").strip().lower()
    scope = str(installer.get("scope") or "").strip().lower()
    return (installer_type, nested, architecture, locale, scope)


def _scopes_collide(left: str, right: str) -> bool:
    """Unknown/empty scope compares equal to every scope, matching winget."""
    if not left or not right:
        return True
    return left == right


def identities_collide(left: Dict[str, Any], right: Dict[str, Any]) -> bool:
    a = installer_identity(left)
    b = installer_identity(right)
    if a[:4] != b[:4]:
        return False
    return _scopes_collide(a[4], b[4])


def find_duplicate_reason(installers: Sequence[Dict[str, Any]]) -> Optional[str]:
    """Return a short reason when the installer list would fail winget validation."""
    rows = [installer for installer in installers if installer]
    for index, left in enumerate(rows):
        for right in rows[index + 1 :]:
            if not identities_collide(left, right):
                continue
            left_arch = normalize_arch(left.get("architecture"))
            right_arch = normalize_arch(right.get("architecture"))
            left_url = left.get("url") or ""
            right_url = right.get("url") or ""
            arch = left_arch or right_arch or "?"
            if left_url and left_url == right_url:
                return (
                    f"duplicate installer entry for architecture {arch} "
                    f"with the same URL {left_url}"
                )
            return (
                f"duplicate installer entry for architecture {arch} "
                f"({left_url or 'no url'} vs {right_url or 'no url'})"
            )
    return None


def unique_urls(installers: Sequence[Dict[str, Any]]) -> List[str]:
    """One URL per distinct installer, preserving order.

    Two scopes that share a file contribute the URL once. Komac matches that
    single URL back onto each previous manifest row.
    """
    urls: List[str] = []
    seen = set()
    for installer in installers:
        url = installer.get("url")
        if not url or url in seen:
            continue
        seen.add(url)
        urls.append(url)
    return urls


def config_installer_template(installer: Dict[str, Any]) -> str:
    raw = installer.get("url") or installer.get("url-template") or ""
    return normalize_template(str(raw))


def expand_config_installers(installers: Sequence[Dict[str, Any]], version: str) -> List[Dict[str, Any]]:
    """Expand config installer templates for ``version``."""
    expanded: List[Dict[str, Any]] = []
    for installer in installers:
        template = config_installer_template(installer)
        if not template:
            continue
        expanded.append(
            {
                "architecture": normalize_arch(installer.get("architecture")),
                "installer_type": installer.get("installer-type") or installer.get("installer_type") or "",
                "nested_installer_type": installer.get("nested-installer-type")
                or installer.get("nested_installer_type")
                or "",
                "scope": installer.get("scope") or "",
                "locale": installer.get("locale") or "",
                "url": expand_url(template, version),
                "template": template,
            }
        )
    return expanded


def previous_coverage_gaps(
    previous: Sequence[Dict[str, Any]], chosen: Sequence[Dict[str, Any]]
) -> List[str]:
    """Architectures in the previous manifest that ``chosen`` does not cover.

    Komac emits every previous row. A missing architecture is filled with some
    other URL and often becomes a duplicate x64 entry.
    """
    gaps: List[str] = []
    for installer in previous:
        architecture = normalize_arch(installer.get("architecture"))
        installer_type = str(installer.get("installer_type") or "").strip().lower()
        scope = str(installer.get("scope") or "").strip().lower()
        covered = False
        for candidate in chosen:
            if normalize_arch(candidate.get("architecture")) != architecture:
                continue
            candidate_type = str(candidate.get("installer_type") or "").strip().lower()
            if installer_type and candidate_type and installer_type != candidate_type:
                continue
            candidate_scope = str(candidate.get("scope") or "").strip().lower()
            if scope and candidate_scope and scope != candidate_scope:
                continue
            covered = True
            break
        if not covered:
            label = architecture or "?"
            if label not in gaps:
                gaps.append(label)
    return gaps


def _yaml_documents(text: str) -> List[Any]:
    """Parse one YAML document, or each document in a multi-manifest dump."""
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError:
        loaded = None
    if isinstance(loaded, dict):
        return [loaded]
    documents: List[Any] = []
    try:
        for document in yaml.safe_load_all(text):
            documents.append(document)
    except yaml.YAMLError:
        return documents
    return documents


def parse_installer_manifest(text: str) -> Dict[str, Any]:
    """Parse a winget installer manifest into a version and installer rows.

    Installer-level Architecture, InstallerType, Scope, and InstallerLocale
    override the same fields at the root of the manifest. PackageVersion is
    read from the raw text so values such as ``1.10`` and ``3.07`` stay strings.
    When several manifests were printed together, the document that contains
    ``Installers`` is used.
    """
    version_match = re.search(r"(?m)^PackageVersion:\s*['\"]?([^'\"#\s]+)", text or "")
    version = version_match.group(1) if version_match else ""
    data: Dict[str, Any] = {}
    for document in _yaml_documents(text or ""):
        if isinstance(document, dict) and document.get("Installers"):
            data = document
            break
    if not data:
        return {"version": version, "installers": []}
    root_type = data.get("InstallerType") or ""
    root_scope = data.get("Scope") or ""
    root_locale = data.get("InstallerLocale") or ""
    root_nested = data.get("NestedInstallerType") or ""
    installers: List[Dict[str, Any]] = []
    for raw in data.get("Installers") or []:
        if not isinstance(raw, dict):
            continue
        url = raw.get("InstallerUrl") or ""
        if not url:
            continue
        installers.append(
            {
                "architecture": normalize_arch(raw.get("Architecture")),
                "installer_type": raw.get("InstallerType") or root_type or "",
                "nested_installer_type": raw.get("NestedInstallerType") or root_nested or "",
                "scope": raw.get("Scope") or root_scope or "",
                "locale": raw.get("InstallerLocale") or root_locale or "",
                "url": url,
            }
        )
    return {"version": version, "installers": installers}


def duplicates_in_manifest_text(text: str) -> Optional[str]:
    parsed = parse_installer_manifest(text)
    return find_duplicate_reason(parsed["installers"])


def plan_installer_updates(
    config_installers: Sequence[Dict[str, Any]],
    manifest_installers: Sequence[Dict[str, Any]],
    manifest_version: str,
) -> Dict[str, List[Any]]:
    """Decide which config installers to relabel or add.

    An architecture is added when the manifest has it and the config does not.
    An entry is relabeled when its URL template is the manifest URL for a
    different architecture (Fluxzy's x64 label on a win-x86 zip). Installers
    whose URLs do not contain the manifest version are skipped. Existing
    config URLs are not rewritten when the architecture label is already correct.
    """
    skipped: List[str] = []
    prepared: List[Dict[str, Any]] = []
    for installer in manifest_installers:
        architecture = normalize_arch(installer.get("architecture"))
        url = installer.get("url") or ""
        template = url_to_template(url, manifest_version)
        label = architecture or "?"
        if template is None:
            skipped.append(
                f"{label}: version {manifest_version} is not a literal token in {url}"
            )
            continue
        if expand_url(template, manifest_version) != url:
            skipped.append(f"{label}: template does not round-trip {url}")
            continue
        prepared.append(
            {
                "architecture": architecture,
                "installer_type": installer.get("installer_type") or "",
                "scope": installer.get("scope") or "",
                "url": url,
                "template": normalize_template(template),
            }
        )

    config_view: List[Dict[str, Any]] = []
    for index, installer in enumerate(config_installers):
        config_view.append(
            {
                "index": index,
                "architecture": normalize_arch(installer.get("architecture")),
                "template": config_installer_template(installer),
                "installer_type": installer.get("installer-type") or installer.get("installer_type") or "",
            }
        )

    groups: Dict[str, List[Dict[str, Any]]] = {}
    for installer in prepared:
        groups.setdefault(installer["template"], []).append(installer)

    relabels: List[Dict[str, Any]] = []
    for template, entries in groups.items():
        manifest_arches: List[str] = []
        for entry in entries:
            if entry["architecture"] not in manifest_arches:
                manifest_arches.append(entry["architecture"])
        for config_entry in config_view:
            if config_entry["template"] != template:
                continue
            if config_entry["architecture"] in manifest_arches:
                continue
            if len(manifest_arches) != 1:
                skipped.append(
                    f"{config_entry['architecture']}: URL matches several manifest "
                    f"architectures ({', '.join(manifest_arches)}); left unchanged"
                )
                continue
            target = manifest_arches[0]
            other_arches = {
                item["architecture"]
                for item in config_view
                if item is not config_entry
            }
            if target in other_arches:
                skipped.append(
                    f"{config_entry['architecture']}: URL matches manifest {target}, "
                    "but that architecture is already configured; left unchanged"
                )
                continue
            relabels.append(
                {
                    "index": config_entry["index"],
                    "from": config_entry["architecture"],
                    "to": target,
                    "template": template,
                    "url": entries[0]["url"],
                }
            )
            config_entry["architecture"] = target

    adds: List[Dict[str, Any]] = []
    seen_adds = set()
    for template, entries in groups.items():
        for entry in entries:
            architecture = entry["architecture"]
            if any(
                item["template"] == template and item["architecture"] == architecture
                for item in config_view
            ):
                continue
            if any(item["architecture"] == architecture for item in config_view):
                continue
            key = (template, architecture)
            if key in seen_adds:
                continue
            seen_adds.add(key)
            adds.append(
                {
                    "architecture": architecture,
                    "installer_type": entry["installer_type"],
                    "scope": entry["scope"],
                    "template": template,
                    "url": entry["url"],
                }
            )
            config_view.append(
                {
                    "index": None,
                    "architecture": architecture,
                    "template": template,
                    "installer_type": entry["installer_type"],
                }
            )

    notes: List[str] = []
    manifest_by_arch: Dict[str, List[Dict[str, Any]]] = {}
    for installer in prepared:
        manifest_by_arch.setdefault(installer["architecture"], []).append(installer)
    # Only compare architectures when at least one manifest URL could be templated.
    # Otherwise every config row would look "missing" from a manifest we skipped.
    if prepared:
        for config_entry in list(config_view):
            if config_entry["index"] is None:
                continue
            manifest_entries = manifest_by_arch.get(config_entry["architecture"]) or []
            if not manifest_entries:
                notes.append(
                    f"{config_entry['architecture']}: config architecture is not in "
                    "the latest manifest; left unchanged"
                )
                continue
            templates = {item["template"] for item in manifest_entries}
            if config_entry["template"] not in templates:
                notes.append(
                    f"{config_entry['architecture']}: config URL does not match the "
                    "manifest URL for this architecture; left unchanged"
                )

    return {"relabels": relabels, "adds": adds, "skipped": skipped, "notes": notes}


def build_komac_update_command(
    winget_id: str,
    version: str,
    urls: Sequence[str],
    *,
    submit: bool = False,
    dry_run: bool = False,
    output: Optional[str] = None,
) -> List[str]:
    """Build a Komac 2.14 ``update`` command.

    ``--dry-run`` prints the generated manifests and does not open a pull
    request. ``--output`` writes them to a directory first, which is how the
    updater checks for duplicate installer entries before ``--submit``.
    """
    distinct: List[str] = []
    for url in urls:
        if url and url not in distinct:
            distinct.append(url)
    command = ["komac", "update", winget_id, "--version", version]
    if distinct:
        command.append("--urls")
        command.extend(distinct)
    if output:
        command.extend(["--output", output])
    if dry_run:
        command.append("--dry-run")
    if submit:
        command.append("--submit")
    return command


def winget_package_dir(winget_id: str) -> Optional[str]:
    """Return the manifests directory for a package identifier."""
    parts = (winget_id or "").split(".")
    if len(parts) < 2 or not parts[0]:
        return None
    publisher = parts[0]
    package_name = ".".join(parts[1:])
    return f"manifests/{publisher[0].lower()}/{publisher}/{package_name}"


def github_read_token() -> str:
    """Token for read-only GitHub API calls.

    ``WINGET_PKGS_TOKEN`` is a classic PAT used to read ``microsoft/winget-pkgs``
    (and other public GitHub APIs) when it is set, so those calls are not
    limited to the Actions ``GITHUB_TOKEN`` rate limit. Otherwise
    ``GITHUB_TOKEN`` is used. Installer URL checks must not send either token.
    """
    return os.environ.get("WINGET_PKGS_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""


def url_resolves(
    url: str,
    session: Optional[requests.Session] = None,
    timeout: int = 20,
    http_get: Optional[Callable[..., Any]] = None,
) -> bool:
    """Return True when HEAD or a streaming GET of ``url`` succeeds.

    GitHub release assets redirect. Some hosts reject HEAD, so a GET that does
    not read the body is the fallback. ``http_get`` overrides the session for
    tests.
    """
    if not url:
        return False
    requester = http_get
    if requester is None:
        http = session or requests
        def requester(method: str, target: str, **kwargs: Any) -> Any:
            return http.request(method, target, **kwargs)

    try:
        head = requester("HEAD", url, allow_redirects=True, timeout=timeout)
        status = getattr(head, "status_code", 599)
        if status < 400:
            return True
        get = requester("GET", url, allow_redirects=True, timeout=timeout, stream=True)
        ok = getattr(get, "status_code", 599) < 400
        close = getattr(get, "close", None)
        if callable(close):
            close()
        return ok
    except Exception:
        return False


def title_matches_package(title: str, winget_id: str, version: str) -> bool:
    """True when a PR title names this package and this exact version."""
    if not title or winget_id not in title:
        return False
    return bool(version_token_pattern(version).search(title))


def pull_request_state_label(pull_request: Dict[str, Any]) -> str:
    """Label a search result as open, merged, or closed."""
    if str(pull_request.get("state") or "").lower() == "open":
        return "open"
    merged_at = (pull_request.get("pull_request") or {}).get("merged_at")
    if merged_at:
        return "merged"
    return "closed"


def pull_request_url(pull_request: Dict[str, Any]) -> str:
    return str(pull_request.get("html_url") or pull_request.get("url") or "")


def matching_pull_requests(
    items: Optional[Sequence[Dict[str, Any]]], winget_id: str, version: str
) -> List[Dict[str, Any]]:
    """Search hits whose title is this package and this exact version."""
    if not items:
        return []
    return [
        item
        for item in items
        if title_matches_package(str(item.get("title") or ""), winget_id, version)
    ]


_PR_URL_PATTERN = re.compile(r"https://github\.com/microsoft/winget-pkgs/pull/\d+")


def extract_winget_pull_request_urls(text: str) -> List[str]:
    """Pull request URLs mentioned in Komac output, in order, without duplicates."""
    found: List[str] = []
    for match in _PR_URL_PATTERN.findall(text or ""):
        if match not in found:
            found.append(match)
    return found


def komac_declined_existing_pr(text: str) -> bool:
    """True when Komac exited without opening a PR because one already exists.

    Komac 2.14 prints ``There is already a closed pull request ...`` and exits 0
    in CI when a closed, open, or merged pull request covers the same version.
    """
    lowered = (text or "").lower()
    if "pull request" not in lowered:
        return False
    if "there is already" in lowered:
        return True
    if "already exists" in lowered:
        return True
    return False


def classify_komac_submit_output(returncode: int, stdout: str, stderr: str) -> str:
    """Classify a ``komac update --submit`` result.

    ``created`` means Komac reported a new pull request.
    ``skipped`` means it declined because a pull request already exists.
    ``failed`` means a non-zero exit or an unexpected successful exit with no PR.
    """
    if returncode != 0:
        return "failed"
    combined = f"{stdout or ''}\n{stderr or ''}"
    if "created a" in combined:
        return "created"
    if komac_declined_existing_pr(combined):
        return "skipped"
    return "failed"
