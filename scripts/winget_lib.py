"""Shared helpers for winget version checks, URL templates, and installer identity.

These helpers build one URL per distinct installer, choose Windows assets from
a GitHub release when templates miss, and rebuild a dry-run installer manifest
so added or removed rows are what ``komac submit`` sends. When the installer
set is unchanged, a URL with one established architecture is passed as
``url|arch`` so Komac keeps that architecture. Komac 2.17.2 is the pinned
release. In CI it exits 0 without opening a pull request when one already
exists; ``--skip-pr-check`` is reserved for a stale close.
"""

from __future__ import annotations

import copy
import os
import re
from io import StringIO
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap

import requests
import yaml

# Winget treats zip/msix/appx as archives and includes the nested installer
# type in the duplicate-installer identity.
ARCHIVE_INSTALLER_TYPES = {"zip", "msix", "appx"}

# Names Komac 2.17 accepts after ``url|`` (``Architecture::from_str``).
KOMAC_ARCHITECTURES = frozenset({"x86", "x64", "arm", "arm64", "neutral"})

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


def architecture_overrides(
    installers: Sequence[Dict[str, Any]],
) -> Dict[str, Optional[str]]:
    """Map each installer URL to the architecture Komac must keep.

    The value is that architecture when every selected row for the URL names
    the same Komac architecture. The value is None when the URL is shared by
    more than one architecture, or the only name is not one Komac accepts on
    a ``url|arch`` suffix. Callers must not pick an architecture for a None
    entry.
    """
    grouped: Dict[str, List[str]] = {}
    for installer in installers:
        url = str(installer.get("url") or "")
        if not url:
            continue
        arches = grouped.setdefault(url, [])
        arch = normalize_arch(installer.get("architecture"))
        if arch and arch not in arches:
            arches.append(arch)
    overrides: Dict[str, Optional[str]] = {}
    for url, arches in grouped.items():
        if len(arches) == 1 and arches[0] in KOMAC_ARCHITECTURES and "|" not in url:
            overrides[url] = arches[0]
        else:
            overrides[url] = None
    return overrides


def komac_update_urls(installers: Sequence[Dict[str, Any]]) -> List[str]:
    """``--urls`` arguments for a same-shape ``komac update``.

    A URL whose architecture is already established is passed as ``url|arch``.
    Komac 2.17 applies that suffix after it reads the installer, so an Inno
    file that reports x86 still keeps the architecture from the previous
    manifest. A URL used by more than one architecture is passed unchanged.
    """
    overrides = architecture_overrides(installers)
    arguments: List[str] = []
    seen = set()
    for installer in installers:
        url = str(installer.get("url") or "")
        if not url or url in seen:
            continue
        seen.add(url)
        arch = overrides.get(url)
        if arch:
            arguments.append(f"{url}|{arch}")
        else:
            arguments.append(url)
    return arguments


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
                "sha256": str(raw.get("InstallerSha256") or ""),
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


_WINDOWS_INSTALLER_EXTENSIONS = {"exe", "msi", "msix", "appx", "zip", "7z"}
_EXE_INSTALLER_TYPES = {"exe", "nullsoft", "inno", "burn"}
_MSI_INSTALLER_TYPES = {"msi", "wix"}

# Platform tokens and extensions that are not Windows installers. "win" is not
# matched inside "winget" or "swing".
_NON_WINDOWS_MARKERS = re.compile(
    r"(?:^|[^a-z0-9])(?:linux|macos|osx|darwin|freebsd|android|appimage)(?:[^a-z0-9]|$)"
    r"|\.(?:deb|rpm|dmg|pkg|appimage)(?:[^a-z0-9]|$)",
    re.IGNORECASE,
)
_NON_INSTALLER_NAME = re.compile(
    r"(?:sha256|sha512|checksum|blockmap|\.sig$|\.asc$|\.txt$|\.zsync$|source[\W_]?code)",
    re.IGNORECASE,
)
_ARCH_ARM64 = re.compile(r"aarch64|(?<![a-z0-9])arm64(?![a-z0-9])", re.IGNORECASE)
_ARCH_X64 = re.compile(
    r"x86[_-]64|(?<![a-z0-9])amd64(?![a-z0-9])|(?<![a-z0-9])win64(?![a-z0-9])|(?<![a-z0-9])x64(?![a-z0-9])",
    re.IGNORECASE,
)
_ARCH_X86 = re.compile(r"(?<![a-z0-9])(?:win32|ia32|x86)(?![a-z0-9])", re.IGNORECASE)


def asset_extension(name: str) -> str:
    """Return the installer extension, preserving compound suffixes like tar.gz."""
    lower = (name or "").lower().split("?", 1)[0].rstrip("/")
    lower = lower.rsplit("/", 1)[-1]
    if lower.endswith(".tar.gz") or lower.endswith(".tar.zst"):
        return lower.rsplit(".", 2)[-2] + "." + lower.rsplit(".", 1)[-1]
    if "." not in lower:
        return ""
    return lower.rsplit(".", 1)[-1]


def windows_installer_rejection(name: str, url: str = "") -> Optional[str]:
    """Why ``name`` is not a Windows installer, or None when it is one.

    A file qualifies when it uses an installer extension (exe, msi, msix, appx,
    zip, 7z) or its name says win/windows, after linux, macOS, dmg, and
    AppImage names are excluded. Checksums and metadata files are excluded
    even when the name contains "win".
    """
    label = name or url.rsplit("/", 1)[-1]
    text = f"{label} {url}"
    if _NON_WINDOWS_MARKERS.search(text):
        return "non-Windows platform marker"
    if _NON_INSTALLER_NAME.search(label):
        return "checksum, signature, or metadata file"
    extension = asset_extension(label) or asset_extension(url)
    if extension in _WINDOWS_INSTALLER_EXTENSIONS:
        return None
    if re.search(r"(?<![a-z0-9])win(?:dows|32|64)?(?![a-z0-9])", label, re.IGNORECASE):
        return f"extension {extension or 'unknown'} is not a Windows installer type"
    return "not a Windows installer name or extension"


def infer_architecture(name: str) -> Optional[str]:
    """Read x64, x86, or arm64 from a filename.

    ``x86_64`` and ``amd64`` are x64. ``x86`` is not read out of ``x86_64`` or
    ``amd64``. Names without one of these tokens return None instead of a guess.
    """
    if _ARCH_ARM64.search(name or ""):
        return "arm64"
    if _ARCH_X64.search(name or ""):
        return "x64"
    if _ARCH_X86.search(name or ""):
        return "x86"
    return None


def file_type_of(url: str, installer_type: str = "", name: str = "") -> str:
    """Coarse installer family used to prefer exe over zip over 7z."""
    for source in (name, url):
        extension = asset_extension(source)
        if extension in _WINDOWS_INSTALLER_EXTENSIONS:
            return extension
    kind = (installer_type or "").strip().lower()
    if kind in _EXE_INSTALLER_TYPES:
        return "exe"
    if kind in _MSI_INSTALLER_TYPES:
        return "msi"
    if kind in _WINDOWS_INSTALLER_EXTENSIONS:
        return kind
    return ""


def _asset_basename(url_or_name: str) -> str:
    return (url_or_name or "").split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]


def _separator_key(filename: str) -> str:
    """Compare installer names when only ``-`` and ``_`` differ."""
    return re.sub(r"[-_]+", "_", _asset_basename(filename).lower())


def github_asset_sha256(digest: Optional[str]) -> str:
    """Uppercase hex from a GitHub asset ``digest`` such as ``sha256:abc``."""
    text = (digest or "").strip()
    if text.lower().startswith("sha256:"):
        text = text.split(":", 1)[1].strip()
    if re.fullmatch(r"[0-9a-fA-F]{64}", text):
        return text.upper()
    return ""


def _release_asset_view(asset: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    name = str(asset.get("name") or _asset_basename(str(asset.get("url") or "")))
    url = str(asset.get("url") or "")
    reason = windows_installer_rejection(name, url)
    if reason:
        return None
    return {
        "name": name,
        "url": url,
        "sha256": github_asset_sha256(str(asset.get("sha256") or asset.get("digest") or "")),
        "arch": infer_architecture(name),
        "file_type": file_type_of(url, "", name),
    }


def _installer_from_previous(previous: Dict[str, Any], asset: Dict[str, Any]) -> Dict[str, Any]:
    """Previous installer row pointed at a release asset."""
    previous_type = file_type_of(
        str(previous.get("url") or ""),
        str(previous.get("installer_type") or ""),
    )
    installer_type = previous.get("installer_type") or asset["file_type"]
    nested = previous.get("nested_installer_type") or ""
    if asset["file_type"] and previous_type and asset["file_type"] != previous_type:
        installer_type = asset["file_type"]
        if asset["file_type"] not in ARCHIVE_INSTALLER_TYPES:
            nested = ""
    return {
        "architecture": normalize_arch(previous.get("architecture")),
        "installer_type": installer_type or "",
        "nested_installer_type": nested or "",
        "scope": previous.get("scope") or "",
        "locale": previous.get("locale") or "",
        "url": asset["url"],
        "sha256": asset.get("sha256") or "",
        "file_type": asset["file_type"],
        "asset_name": asset["name"],
    }


def _installer_from_config(config: Dict[str, Any], asset: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "architecture": normalize_arch(config.get("architecture") or asset.get("arch")),
        "installer_type": config.get("installer_type") or asset["file_type"] or "",
        "nested_installer_type": config.get("nested_installer_type") or "",
        "scope": config.get("scope") or "",
        "locale": config.get("locale") or "",
        "url": asset["url"],
        "sha256": asset.get("sha256") or "",
        "file_type": asset["file_type"],
        "asset_name": asset["name"],
        "new": True,
    }


def _installer_from_new_arch(asset: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "architecture": asset["arch"],
        "installer_type": asset["file_type"] or "",
        "nested_installer_type": "",
        "scope": "",
        "locale": "",
        "url": asset["url"],
        "sha256": asset.get("sha256") or "",
        "file_type": asset["file_type"],
        "asset_name": asset["name"],
        "new": True,
    }


def _copy_sibling_metadata(selected: List[Dict[str, Any]]) -> None:
    """New arches reuse nested-installer metadata from the sibling of the same file type."""
    for installer in selected:
        if not installer.get("new"):
            continue
        siblings = [
            other
            for other in selected
            if other is not installer
            and not other.get("new")
            and other.get("file_type")
            and other.get("file_type") == installer.get("file_type")
        ]
        if len(siblings) != 1:
            continue
        sibling = siblings[0]
        for key in ("installer_type", "nested_installer_type", "scope", "locale"):
            if not installer.get(key) and sibling.get(key):
                installer[key] = sibling[key]


def _name_matches_asset(asset: Dict[str, Any], expected_url: str) -> bool:
    if not expected_url:
        return False
    if asset["url"] == expected_url:
        return True
    expected_name = _asset_basename(expected_url)
    if not expected_name:
        return False
    return _separator_key(asset["name"]) == _separator_key(expected_name)


def match_release_assets(
    assets: Sequence[Dict[str, Any]],
    previous: Sequence[Dict[str, Any]],
    config_installers: Sequence[Dict[str, Any]],
    *,
    old_version: str,
    new_version: str,
) -> Dict[str, Any]:
    """Choose Windows installers from GitHub release assets.

    Previous-manifest filenames are tried first, including a hyphen/underscore
    rename of the same name. An architecture is dropped only when the release
    has no asset for it. A template that merely 404s is not enough: a renamed
    file for that architecture is kept. Ambiguous files are ignored. When a
    previous architecture is itself ambiguous, the package must be skipped, so
    this returns no installers and no drops.

    New architectures are included when one Windows installer clearly belongs
    to that architecture. ``config_installers`` are already expanded for
    ``new_version`` and are hints, not a requirement.
    """
    ignored: List[str] = []
    windows: List[Dict[str, Any]] = []
    for raw in assets:
        viewed = _release_asset_view(raw)
        if viewed is None:
            name = str(raw.get("name") or raw.get("url") or "?")
            reason = windows_installer_rejection(
                str(raw.get("name") or ""),
                str(raw.get("url") or ""),
            )
            ignored.append(f"{name}: {reason or 'ignored'}")
            continue
        windows.append(viewed)

    expected_urls: List[str] = []
    for installer in previous:
        expected_urls.append(
            substitute_version(str(installer.get("url") or ""), old_version, new_version) or ""
        )

    assigned: Dict[int, int] = {}
    ambiguous: List[str] = []
    ambiguous_prev = set()

    for index, expected in enumerate(expected_urls):
        if not expected:
            continue
        hits = [asset_index for asset_index, asset in enumerate(windows) if _name_matches_asset(asset, expected)]
        if len(hits) == 1:
            assigned[index] = hits[0]
        elif len(hits) > 1:
            names = ", ".join(windows[hit]["name"] for hit in hits)
            arch = normalize_arch(previous[index].get("architecture")) or "?"
            ambiguous.append(
                f"architecture {arch}: {len(hits)} assets match { _asset_basename(expected) } ({names})"
            )
            ambiguous_prev.add(index)

    def _used_assets() -> set:
        return set(assigned.values())

    for index, installer in enumerate(previous):
        if index in assigned or index in ambiguous_prev:
            continue
        architecture = normalize_arch(installer.get("architecture"))
        if not architecture:
            continue
        preferred = file_type_of(
            str(installer.get("url") or ""),
            str(installer.get("installer_type") or ""),
        )
        candidates = [
            asset_index
            for asset_index, asset in enumerate(windows)
            if asset_index not in _used_assets() and asset["arch"] == architecture
        ]
        if not candidates:
            continue
        typed = [asset_index for asset_index in candidates if windows[asset_index]["file_type"] == preferred]
        if len(candidates) > 1:
            # A configured filename picks one asset when several share an architecture.
            # GEDKeeper 3.12+ publishes win64.exe next to portable/cli/terminal zips;
            # the previous manifest's zip name is gone, so the config URL is the match.
            config_hits = [
                asset_index
                for asset_index in candidates
                if any(
                    _name_matches_asset(windows[asset_index], str(config.get("url") or ""))
                    for config in config_installers
                )
            ]
            if len(config_hits) == 1:
                assigned[index] = config_hits[0]
            elif len(typed) == 1:
                assigned[index] = typed[0]
            else:
                names = ", ".join(windows[asset_index]["name"] for asset_index in candidates)
                ambiguous.append(
                    f"architecture {architecture}: {len(candidates)} Windows installers "
                    f"and no unique {preferred or 'file'} match ({names})"
                )
                ambiguous_prev.add(index)
            continue
        only = candidates[0]
        arch_already_covered = any(
            normalize_arch(previous[other].get("architecture")) == architecture and other in assigned
            for other in range(len(previous))
        )
        types_match = not preferred or windows[only]["file_type"] == preferred
        if types_match or not arch_already_covered:
            assigned[index] = only

    unassigned = [
        index
        for index in range(len(previous))
        if index not in assigned and index not in ambiguous_prev
    ]
    free_no_arch = [
        asset_index
        for asset_index, asset in enumerate(windows)
        if asset_index not in _used_assets() and not asset["arch"]
    ]
    if unassigned and free_no_arch:
        pairable: List[Tuple[int, int]] = []
        blocked = False
        for index in unassigned:
            preferred = file_type_of(
                str(previous[index].get("url") or ""),
                str(previous[index].get("installer_type") or ""),
            )
            same_type_previous = [
                other
                for other in unassigned
                if file_type_of(
                    str(previous[other].get("url") or ""),
                    str(previous[other].get("installer_type") or ""),
                )
                == preferred
            ]
            matches = [
                asset_index
                for asset_index in free_no_arch
                if windows[asset_index]["file_type"] == preferred
            ]
            if len(same_type_previous) == 1 and len(matches) == 1:
                pairable.append((index, matches[0]))
            else:
                blocked = True
                arch = normalize_arch(previous[index].get("architecture")) or "?"
                names = ", ".join(windows[asset_index]["name"] for asset_index in free_no_arch)
                ambiguous.append(
                    f"architecture {arch}: unmatched file {names or 'none'} is ambiguous"
                )
                ambiguous_prev.add(index)
        if not blocked:
            for index, asset_index in pairable:
                assigned[index] = asset_index

    if ambiguous:
        return {"installers": [], "dropped": [], "ambiguous": ambiguous, "ignored": ignored}

    selected: List[Dict[str, Any]] = []
    for index, installer in enumerate(previous):
        if index not in assigned:
            continue
        selected.append(_installer_from_previous(installer, windows[assigned[index]]))

    used = _used_assets()
    for asset_index, asset in enumerate(windows):
        if asset_index in used:
            continue
        matched_config = None
        for config in config_installers:
            config_url = str(config.get("url") or "")
            if _name_matches_asset(asset, config_url):
                matched_config = config
                break
        if matched_config is None:
            continue
        candidate = _installer_from_config(matched_config, asset)
        architecture = candidate["architecture"]
        if any(item["architecture"] == architecture for item in selected):
            ignored.append(
                f"{asset['name']}: architecture {architecture} already has an installer"
            )
            used.add(asset_index)
            continue
        if any(identities_collide(candidate, item) for item in selected):
            ignored.append(f"{asset['name']}: would duplicate an existing installer entry")
            used.add(asset_index)
            continue
        selected.append(candidate)
        used.add(asset_index)

    grouped: Dict[str, List[int]] = {}
    for asset_index, asset in enumerate(windows):
        if asset_index in used or not asset["arch"]:
            continue
        if any(item["architecture"] == asset["arch"] for item in selected):
            ignored.append(
                f"{asset['name']}: architecture {asset['arch']} already has an installer"
            )
            used.add(asset_index)
            continue
        grouped.setdefault(asset["arch"], []).append(asset_index)

    for architecture, asset_indexes in grouped.items():
        chosen_indexes = asset_indexes
        config_types = []
        for config in config_installers:
            if normalize_arch(config.get("architecture")) != architecture:
                continue
            config_types.append(
                file_type_of(str(config.get("url") or ""), str(config.get("installer_type") or ""))
            )
        preferred = config_types[0] if len(set(config_types)) == 1 and config_types[0] else ""
        if len(asset_indexes) > 1:
            typed = [
                asset_index
                for asset_index in asset_indexes
                if preferred and windows[asset_index]["file_type"] == preferred
            ]
            if len(typed) == 1:
                chosen_indexes = typed
            else:
                names = ", ".join(windows[asset_index]["name"] for asset_index in asset_indexes)
                ignored.append(
                    f"{names}: ambiguous new architecture {architecture}; left out"
                )
                continue
        for asset_index in asset_indexes:
            if asset_index not in chosen_indexes:
                ignored.append(
                    f"{windows[asset_index]['name']}: not selected for new architecture {architecture}"
                )
        for asset_index in chosen_indexes:
            selected.append(_installer_from_new_arch(windows[asset_index]))
            used.add(asset_index)

    for asset_index, asset in enumerate(windows):
        if asset_index in used:
            continue
        if asset["arch"]:
            ignored.append(
                f"{asset['name']}: architecture {asset['arch']} was not selected"
            )
        else:
            ignored.append(
                f"{asset['name']}: no architecture in the filename and no unique "
                "previous-manifest or config match"
            )

    _copy_sibling_metadata(selected)
    dropped = [previous[index] for index in range(len(previous)) if index not in assigned]
    return {
        "installers": selected,
        "dropped": dropped,
        "ambiguous": [],
        "ignored": ignored,
    }


def needs_manifest_rewrite(
    previous: Sequence[Dict[str, Any]],
    selected: Sequence[Dict[str, Any]],
    dropped: Sequence[Dict[str, Any]],
) -> bool:
    """True when ``komac update --urls`` would keep a stale row or skip a new one.

    An unchanged installer identity can still be relabeled: Komac often reads
    an Inno installer as ``x86``. That case stays on the normal update path,
    which passes ``url|arch`` and restores the previous architecture when the
    dry-run disagrees. It is not a structural rewrite.
    """
    if dropped:
        return True
    previous_ids = [installer_identity(item) for item in previous]
    for item in selected:
        if installer_identity(item) not in previous_ids:
            return True
    return False


def _round_trip_yaml() -> YAML:
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = 4096
    return yaml


def _clone_installer_node(node: Any) -> CommentedMap:
    cloned = CommentedMap()
    for key, value in node.items():
        cloned[key] = copy.deepcopy(value)
    return cloned


def _portable_command_alias(items: Sequence[Any]) -> str:
    """Find PortableCommandAlias, including Komac's copy nested under a file entry."""
    for node in items:
        if not isinstance(node, dict):
            continue
        if node.get("PortableCommandAlias"):
            return str(node.get("PortableCommandAlias"))
        for entry in node.get("NestedInstallerFiles") or []:
            if isinstance(entry, dict) and entry.get("PortableCommandAlias"):
                return str(entry.get("PortableCommandAlias"))
    return ""


def _apply_portable_alias(node: CommentedMap, alias: str, installer: Dict[str, Any]) -> None:
    """Put PortableCommandAlias back on the nested file Komac analyzed.

    Zip installers store the alias on NestedInstallerFiles. A second inherited
    row sometimes keeps the only copy, so removing that row would drop it.
    """
    if not alias:
        return
    files = node.get("NestedInstallerFiles")
    if isinstance(files, list) and len(files) == 1 and isinstance(files[0], dict):
        files[0].setdefault("PortableCommandAlias", alias)
        node.pop("PortableCommandAlias", None)
        return
    nested = str(installer.get("nested_installer_type") or "").strip().lower()
    kind = str(installer.get("installer_type") or "").strip().lower()
    if nested == "portable" or kind == "portable":
        node["PortableCommandAlias"] = alias


def _template_score(node: Any, root: Any, installer: Dict[str, Any]) -> int:
    node_url = str(node.get("InstallerUrl") or "")
    node_arch = normalize_arch(str(node.get("Architecture") or ""))
    desired_arch = normalize_arch(installer.get("architecture"))
    desired_url = str(installer.get("url") or "")
    desired_type = file_type_of(
        desired_url,
        str(installer.get("installer_type") or ""),
        str(installer.get("asset_name") or ""),
    )
    node_type = file_type_of(
        node_url,
        str(node.get("InstallerType") or root.get("InstallerType") or ""),
    )
    nested = str(installer.get("nested_installer_type") or "").strip().lower()
    node_nested = str(
        node.get("NestedInstallerType") or root.get("NestedInstallerType") or ""
    ).strip().lower()
    score = 0
    if desired_url and node_url == desired_url:
        score += 8
    if desired_arch and node_arch == desired_arch:
        score += 4
    if nested and node_nested == nested:
        score += 2
    if desired_type and node_type == desired_type:
        score += 1
    return score


def rebuild_installer_manifest(
    text: str,
    selected: Sequence[Dict[str, Any]],
) -> Tuple[Optional[str], Optional[str]]:
    """Replace the Installers list with ``selected``.

    Komac's dry-run manifest still contains every previous architecture. SHA256
    values Komac already computed are kept when the URL matches. Otherwise the
    release asset digest on the selected installer is used. Returns
    ``(None, reason)`` when a selected installer has no hash, because winget
    rejects an installer row without InstallerSha256.
    """
    if not selected:
        return None, "no installers selected for the cleaned manifest"
    yaml = _round_trip_yaml()
    try:
        data = yaml.load(text or "")
    except Exception as exc:
        return None, f"installer manifest could not be parsed for rewrite: {exc}"
    if not isinstance(data, dict) or not data.get("Installers"):
        return None, "installer manifest has no Installers list to rewrite"
    old_items = [item for item in data.get("Installers") or [] if isinstance(item, dict)]
    portable_alias = _portable_command_alias(old_items)
    rewritten = []
    for installer in selected:
        ranked = sorted(
            old_items,
            key=lambda node: _template_score(node, data, installer),
            reverse=True,
        )
        if ranked and _template_score(ranked[0], data, installer) > 0:
            node = _clone_installer_node(ranked[0])
        elif old_items:
            node = _clone_installer_node(old_items[0])
        else:
            node = CommentedMap()
        url = str(installer.get("url") or "")
        sha = ""
        if str(node.get("InstallerUrl") or "") == url and node.get("InstallerSha256"):
            sha = str(node.get("InstallerSha256"))
        if not sha:
            sha = github_asset_sha256(str(installer.get("sha256") or ""))
        if not sha:
            return None, f"missing InstallerSha256 for {installer.get('architecture')} {url}"
        node["Architecture"] = normalize_arch(installer.get("architecture"))
        node["InstallerUrl"] = url
        node["InstallerSha256"] = sha.upper()
        _apply_portable_alias(node, portable_alias, installer)
        desired_type = file_type_of(url, str(installer.get("installer_type") or ""))
        node_type = file_type_of(
            url,
            str(node.get("InstallerType") or data.get("InstallerType") or ""),
        )
        if desired_type and node_type and desired_type != node_type:
            node["InstallerType"] = desired_type
        rewritten.append(node)
    data["Installers"] = rewritten
    buffer = StringIO()
    yaml.dump(data, buffer)
    return buffer.getvalue(), None


def cleaned_manifest_problems(
    text: str,
    selected: Sequence[Dict[str, Any]],
    dropped: Sequence[Dict[str, Any]],
) -> Optional[str]:
    """Reject a cleaned manifest that still has a dropped architecture or a stale URL."""
    parsed = parse_installer_manifest(text)
    rows = parsed["installers"]
    if len(rows) != len(list(selected)):
        return (
            "cleaned manifest installer count does not match the release selection "
            f"({len(rows)} vs {len(list(selected))})"
        )
    reason = find_duplicate_reason(rows)
    if reason:
        return reason
    found_urls = [item["url"] for item in rows]
    for installer in selected:
        if installer.get("url") not in found_urls:
            return f"cleaned manifest is missing {installer.get('url')}"
    found_arches = {item["architecture"] for item in rows}
    selected_arches = {normalize_arch(item.get("architecture")) for item in selected}
    selected_urls = {item.get("url") for item in selected}
    for installer in dropped:
        architecture = normalize_arch(installer.get("architecture"))
        if architecture and architecture not in selected_arches and architecture in found_arches:
            return f"cleaned manifest still contains dropped architecture {architecture}"
        old_url = installer.get("url") or ""
        if old_url and old_url not in selected_urls and old_url in found_urls:
            return f"cleaned manifest still contains stale installer URL {old_url}"
    return None


_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_KOMAC_MANIFEST_HEADER = re.compile(r"(?m)^# Created with komac\b")


def split_komac_printed_manifests(stdout: str) -> List[str]:
    """Split a Komac dry-run printout into manifest documents.

    Komac 2.17.2 prints each manifest, starting with ``# Created with komac``,
    and returns before it writes ``--output`` when ``--dry-run`` is set. A
    leading status line is ignored. Only chunks that parse as a mapping with
    ``ManifestType`` are returned.
    """
    text = _ANSI_ESCAPE.sub("", stdout or "").replace("\r\n", "\n").replace("\r", "\n")
    starts = [match.start() for match in _KOMAC_MANIFEST_HEADER.finditer(text)]
    if not starts:
        return []
    chunks: List[str] = []
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(text)
        chunk = text[start:end].strip() + "\n"
        try:
            loaded = yaml.safe_load(chunk)
        except yaml.YAMLError:
            continue
        if isinstance(loaded, dict) and loaded.get("ManifestType"):
            chunks.append(chunk)
    return chunks


def _selected_architectures_by_url(
    selected: Sequence[Dict[str, Any]],
) -> Dict[str, set]:
    grouped: Dict[str, set] = {}
    for installer in selected:
        url = str(installer.get("url") or "")
        if not url:
            continue
        arch = normalize_arch(installer.get("architecture"))
        if arch:
            grouped.setdefault(url, set()).add(arch)
    return grouped


def align_installer_architectures(
    text: str,
    selected: Sequence[Dict[str, Any]],
) -> Tuple[Optional[str], Optional[str]]:
    """Restore established Architecture values that Komac replaced.

    Returns ``(yaml, None)``. ``yaml`` is ``text`` when every label already
    matches. Returns ``(None, reason)`` when a URL has several selected
    architectures and Komac wrote one that is not among them: that label is
    ambiguous, so it is left unchanged and the caller skips the submission.
    """
    overrides = architecture_overrides(selected)
    allowed = _selected_architectures_by_url(selected)
    yaml = _round_trip_yaml()
    try:
        data = yaml.load(text or "")
    except Exception as exc:
        return None, f"installer manifest could not be parsed to keep architecture: {exc}"
    installers = data.get("Installers") if isinstance(data, dict) else None
    if not isinstance(installers, list):
        return None, "installer manifest has no Installers list to keep architecture"
    changed = False
    for node in installers:
        if not isinstance(node, dict):
            continue
        url = str(node.get("InstallerUrl") or "")
        if not url or (url not in overrides and url not in allowed):
            continue
        current = normalize_arch(str(node.get("Architecture") or ""))
        desired = overrides.get(url)
        if not desired:
            choices = allowed.get(url) or set()
            if choices and current and current not in choices:
                labels = ", ".join(sorted(choices))
                written = current or "?"
                return None, (
                    f"ambiguous architecture for {url}: previous manifest has {labels}, "
                    f"Komac wrote {written}"
                )
            continue
        if current != desired:
            node["Architecture"] = desired
            changed = True
    if not changed:
        return text, None
    buffer = StringIO()
    yaml.dump(data, buffer)
    return buffer.getvalue(), None


def build_komac_update_command(
    winget_id: str,
    version: str,
    urls: Sequence[str],
    *,
    submit: bool = False,
    dry_run: bool = False,
    output: Optional[str] = None,
    skip_pr_check: bool = False,
) -> List[str]:
    """Build a Komac 2.17 ``update`` command.

    ``--dry-run`` prints the generated manifests and does not open a pull
    request. ``--output`` writes them to a directory first, which is how the
    updater checks for duplicate installer entries before ``--submit``.

    ``--skip-pr-check`` is only for a version whose earlier pull request was
    closed as stale. Komac 2.17.2 in CI otherwise exits 0 without creating a
    pull request whenever any pull request for that version already exists,
    including one closed without merge. ``komac submit`` does not check
    existing pull requests and does not accept this flag.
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
    if skip_pr_check:
        command.append("--skip-pr-check")
    return command


def build_komac_submit_command(manifest_dir: str) -> List[str]:
    """Submit manifests Komac already wrote, without inheriting installer rows.

    ``komac update`` starts from the previous manifest. ``submit`` sends the
    YAML files in ``manifest_dir`` as they are and does not consult existing
    pull requests. ``--yes`` skips the interactive prompt (Komac aliases it as
    ``--submit``).
    """
    return ["komac", "submit", manifest_dir, "--yes"]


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
_PR_NUMBER_PATTERN = re.compile(r"microsoft/winget-pkgs#(\d+)")


def extract_winget_pull_request_urls(text: str) -> List[str]:
    """Pull request URLs mentioned in Komac output, in order, without duplicates.

    Komac 2.17.2 prints ``microsoft/winget-pkgs#123`` (sometimes as a terminal
    hyperlink) instead of only a full ``https://`` pull request URL.
    """
    found: List[str] = []
    source = text or ""
    for match in _PR_URL_PATTERN.findall(source):
        if match not in found:
            found.append(match)
    for number in _PR_NUMBER_PATTERN.findall(source):
        url = f"https://github.com/microsoft/winget-pkgs/pull/{number}"
        if url not in found:
            found.append(url)
    return found


def komac_declined_existing_pr(text: str) -> bool:
    """True when Komac exited without opening a PR because one already exists.

    Komac prints ``There is already a closed pull request ...`` when it declines
    an existing pull request. Komac 2.17.2 only prints that line outside CI; in
    CI it returns before the message. Callers that already decided a closed
    pull request was stale pass ``--skip-pr-check`` so this decline does not
    happen on the resubmit path.
    """
    lowered = (text or "").lower()
    if "pull request" not in lowered and "pull-request" not in lowered:
        return False
    if "there is already" in lowered:
        return True
    if "already exists" in lowered:
        return True
    return False


def komac_created_pull_request(text: str) -> bool:
    """True when Komac's output says a pull request was created.

    Komac 2.14 says ``created a pull request``. Komac 2.17.2 says
    ``Successfully created microsoft/winget-pkgs#123`` (the URL may be a
    terminal hyperlink rather than a plain ``https://`` link).
    """
    lowered = (text or "").lower()
    if "created a" in lowered:
        return True
    if "successfully created" in lowered:
        return True
    return False


def classify_komac_submit_output(returncode: int, stdout: str, stderr: str) -> str:
    """Classify a ``komac update --submit`` or ``komac submit`` result.

    ``created`` means Komac reported a new pull request. That wins even when
    the output also mentions an older closed pull request, which is what a
    stale resubmission looks like.
    ``skipped`` means it declined because a pull request already exists.
    ``failed`` means a non-zero exit, or an exit 0 that neither created a pull
    request nor explained that one already exists. Komac 2.17.2's silent CI
    decline is the second case, so it is a failure instead of a hidden skip.
    """
    if returncode != 0:
        return "failed"
    combined = f"{stdout or ''}\n{stderr or ''}"
    if komac_created_pull_request(combined):
        return "created"
    if komac_declined_existing_pr(combined):
        return "skipped"
    return "failed"


_STALE_CLOSE_TEXT = re.compile(
    r"close(?:d|ing)?\s+with\s+reason\s*:\s*stale\b"
    r"|clos(?:e|ed|ing)\s+as\s+stale\b"
    r"|automatically closed\b[\s\S]{0,240}\bstale\b"
    r"|\bstale\b[\s\S]{0,120}\bautomatically closed\b",
    re.IGNORECASE,
)
_STALE_LABEL = re.compile(r"(?i)(?:^|[^a-z0-9])stale(?:[^a-z0-9]|$)")
# URL-Validation-Error, Manifest-Validation-Error, and Validation-Executable-Error.
_VALIDATION_ERROR_LABEL = re.compile(
    r"(?i)(?:^|[^a-z0-9])validation(?:-[a-z0-9]+)*-error(?:[^a-z0-9]|$)"
)
_SEARCH_QUERY_LIMIT = 256


def label_names(pull_request: Dict[str, Any]) -> List[str]:
    """Label names from a GitHub issue or pull request search hit."""
    names: List[str] = []
    for label in pull_request.get("labels") or []:
        if isinstance(label, str):
            name = label
        elif isinstance(label, dict):
            name = str(label.get("name") or "")
        else:
            name = ""
        if name:
            names.append(name)
    return names


def is_stale_label(name: str) -> bool:
    return bool(_STALE_LABEL.search(name or ""))


def is_validation_error_label(name: str) -> bool:
    """True for ``URL-Validation-Error`` and any other ``*Validation-Error*`` label."""
    return bool(_VALIDATION_ERROR_LABEL.search(name or ""))


def validation_error_labels(pull_request: Dict[str, Any]) -> List[str]:
    found: List[str] = []
    for name in label_names(pull_request):
        if is_validation_error_label(name) and name not in found:
            found.append(name)
    return found


def closed_as_stale(
    pull_request: Dict[str, Any], comments: Optional[Sequence[str]] = None
) -> bool:
    """True when a closed, unmerged pull request was closed as stale.

    A label whose name contains ``stale`` counts. Otherwise a comment or the
    body must say the pull request was closed as stale, for example
    ``Close with reason: Stale``. An empty comment list is not stale.
    ``comments is None`` means the comments were not loaded; only labels and
    the body are checked.
    """
    if any(is_stale_label(name) for name in label_names(pull_request)):
        return True
    texts: List[str] = [str(pull_request.get("body") or "")]
    if comments:
        texts.extend(str(comment or "") for comment in comments)
    return any(_STALE_CLOSE_TEXT.search(text) for text in texts)


def validation_search_queries(owner: str, winget_ids: Sequence[str]) -> List[str]:
    """Few GitHub search queries for open winget-pkgs pull requests.

    One query is the repository owner's open pull requests. The rest quote
    tracked package ids, grouped so each query stays within GitHub's 256
    character search limit. Parentheses keep ``OR`` from escaping the
    ``repo:`` qualifier.
    """
    queries: List[str] = []
    login = (owner or "").strip()
    if login:
        queries.append(f"repo:microsoft/winget-pkgs is:pr is:open author:{login}")
    prefix = "repo:microsoft/winget-pkgs is:pr is:open ("
    suffix = ")"
    budget = _SEARCH_QUERY_LIMIT - len(prefix) - len(suffix)
    group: List[str] = []
    group_len = 0
    seen = set()
    for winget_id in winget_ids:
        identifier = (winget_id or "").strip()
        if not identifier or identifier in seen:
            continue
        seen.add(identifier)
        part = f'"{identifier}"'
        extra = len(part) if not group else len(" OR ") + len(part)
        if group and group_len + extra > budget:
            queries.append(prefix + " OR ".join(group) + suffix)
            group = [part]
            group_len = len(part)
        else:
            group.append(part)
            group_len += extra
    if group:
        queries.append(prefix + " OR ".join(group) + suffix)
    return queries


def select_validation_error_pull_requests(
    items: Optional[Sequence[Dict[str, Any]]],
    *,
    owner: str,
    winget_ids: Sequence[str],
) -> List[Dict[str, Any]]:
    """Open pull requests with a validation-error label that we should notice.

    A pull request qualifies when its author is the repository owner (the
    account that opens winget-pkgs pull requests) or its title names a tracked
    package. Other labels, including ``Validation-Guide`` alone, are ignored.
    """
    owner_login = (owner or "").strip().lower()
    tracked = [identifier.strip() for identifier in winget_ids if identifier and identifier.strip()]
    selected: List[Dict[str, Any]] = []
    seen = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        labels = validation_error_labels(item)
        if not labels:
            continue
        number = item.get("number")
        if number in seen:
            continue
        author = str((item.get("user") or {}).get("login") or "")
        title = str(item.get("title") or "")
        by_owner = bool(owner_login) and author.lower() == owner_login
        tracked_hit = any(identifier in title for identifier in tracked)
        if not by_owner and not tracked_hit:
            continue
        seen.add(number)
        selected.append(
            {
                "number": number,
                "title": title,
                "url": pull_request_url(item),
                "author": author,
                "labels": labels,
            }
        )
    return selected


def _summary_text(value: str) -> str:
    return " ".join((value or "").split())


def render_step_summary(
    outcomes: Sequence[Dict[str, Any]],
    validation_pull_requests: Sequence[Dict[str, Any]],
    validation_error: str = "",
) -> str:
    """Markdown for ``GITHUB_STEP_SUMMARY``.

    Actionable skips (package not found, tag filter, dry-run, and similar)
    are listed under Needs attention. Other skips stay in their own section.
    """
    submitted = [item for item in outcomes if item.get("status") == "submitted"]
    failed = [item for item in outcomes if item.get("status") == "failed"]
    attention = [
        item
        for item in outcomes
        if item.get("status") == "skipped" and item.get("actionable")
    ]
    skipped = [
        item
        for item in outcomes
        if item.get("status") == "skipped" and not item.get("actionable")
    ]

    def bullets(items: Sequence[Dict[str, Any]], *, emphasize: bool) -> List[str]:
        if not items:
            return ["None."]
        lines: List[str] = []
        for item in items:
            name = item.get("id") or item.get("winget_id") or "?"
            winget_id = item.get("winget_id") or ""
            identity = f"**{name}**"
            if winget_id and winget_id != name:
                identity += f" (`{winget_id}`)"
            version = item.get("version") or ""
            if version:
                identity += f" {version}"
            reason = _summary_text(str(item.get("reason") or ""))
            url = str(item.get("url") or "")
            detail = reason
            if url:
                detail = f"{detail} — {url}" if detail else url
            if emphasize and detail:
                detail = f"**{detail}**"
            lines.append(f"- {identity}" + (f" — {detail}" if detail else ""))
        return lines

    parts = ["## Winget update summary", "", "### Submitted updates", *bullets(submitted, emphasize=False)]
    parts.extend(["", "### Needs attention", *bullets(attention, emphasize=True)])
    parts.extend(["", "### Skipped", *bullets(skipped, emphasize=False)])
    parts.extend(["", "### Failed", *bullets(failed, emphasize=True)])
    parts.extend(["", "### Open pull requests with validation errors"])
    if validation_error:
        parts.append(f"Validation-error check could not be completed: {_summary_text(validation_error)}")
    if not validation_pull_requests:
        parts.append("None." if not validation_error else "No flagged pull requests were retrieved.")
    else:
        for pull_request in validation_pull_requests:
            labels = ", ".join(f"`{label}`" for label in pull_request.get("labels") or [])
            number = pull_request.get("number")
            title = _summary_text(str(pull_request.get("title") or f"#{number}"))
            url = pull_request.get("url") or ""
            link = f"[{title} #{number}]({url})" if url else f"{title} #{number}"
            parts.append(f"- {link} — {labels}")
    return "\n".join(parts) + "\n"
