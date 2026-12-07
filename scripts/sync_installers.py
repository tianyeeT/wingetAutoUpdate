"""Compare config/packages.yaml with the latest merged winget installer manifests.

For every architecture the manifest has and the config lacks, or that the
config labels incorrectly, derive a ``{version}`` / ``{version_underscore}``
URL template and confirm the latest version of that URL resolves. Packages
whose URLs cannot be templated, or whose check fails, are left unchanged and
listed in the report. This script never pushes to a remote; the workflow opens
a pull request after ``--write``.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import requests
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap

from winget_lib import (
    expand_url,
    github_read_token,
    parse_installer_manifest,
    plan_installer_updates,
    select_latest_version,
    url_resolves,
    winget_package_dir,
)


def _github_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": "wingetAutoUpdate"})
    return session


def _get(session: requests.Session, url: str, **kwargs: Any) -> requests.Response:
    timeout = kwargs.pop("timeout", 30)
    headers = dict(kwargs.pop("headers", {}) or {})
    host = urlparse(url).netloc.lower()
    # WINGET_PKGS_TOKEN when set, otherwise GITHUB_TOKEN. See github_read_token.
    token = github_read_token()
    if host == "api.github.com":
        headers.setdefault("Accept", "application/vnd.github+json")
    if token and host in ("api.github.com", "raw.githubusercontent.com"):
        headers["Authorization"] = f"token {token}"
    response = None
    for attempt in range(3):
        response = session.get(url, timeout=timeout, headers=headers, **kwargs)
        if response.status_code not in (429, 500, 502, 503, 504):
            return response
        time.sleep(1 + attempt)
    return response


def _yaml_loader() -> YAML:
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = 4096
    yaml.indent(mapping=2, sequence=4, offset=2)
    return yaml


def _load_config(path: str) -> Any:
    yaml = _yaml_loader()
    with open(path, "r", encoding="utf-8") as handle:
        return yaml.load(handle)


def _dump_config(path: str, data: Any) -> None:
    yaml = _yaml_loader()
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp_path = tempfile.mkstemp(prefix=".packages.", suffix=".yaml", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            yaml.dump(data, handle)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def _fetch_latest_manifest(
    session: requests.Session, winget_id: str
) -> Dict[str, Any]:
    """Return version, installers, and an error string when the lookup fails."""
    package_dir = winget_package_dir(winget_id)
    if not package_dir:
        return {"error": f"invalid winget-id {winget_id}"}
    contents_url = f"https://api.github.com/repos/microsoft/winget-pkgs/contents/{package_dir}"
    response = _get(session, contents_url, timeout=30)
    if response.status_code == 404:
        return {"error": f"no manifest directory at {package_dir}"}
    if response.status_code >= 400:
        return {"error": f"GitHub contents API returned {response.status_code} for {package_dir}"}
    payload = response.json()
    if not isinstance(payload, list):
        return {"error": f"unexpected contents response for {package_dir}"}
    directories = [item["name"] for item in payload if item.get("type") == "dir"]
    latest = select_latest_version(directories)
    if not latest:
        return {"error": f"no numeric version directory in {package_dir}"}
    base = (
        "https://raw.githubusercontent.com/microsoft/winget-pkgs/master/"
        f"{package_dir}/{latest}"
    )
    for name in (f"{winget_id}.installer.yaml", f"{winget_id}.yaml"):
        manifest = _get(session, f"{base}/{name}", timeout=30)
        if manifest.status_code == 404:
            continue
        if manifest.status_code >= 400:
            return {"error": f"{name} returned {manifest.status_code}"}
        parsed = parse_installer_manifest(manifest.text)
        if parsed["installers"]:
            if not parsed["version"]:
                parsed["version"] = latest
            parsed["version_directory"] = latest
            return parsed
    return {"error": f"no installer entries under {package_dir}/{latest}", "version": latest}


def _verify_plan(plan: Dict[str, List[Any]], version: str, session: requests.Session) -> Dict[str, List[Any]]:
    skipped = list(plan["skipped"])
    relabels = []
    for relabel in plan["relabels"]:
        url = expand_url(relabel["template"], version)
        if url_resolves(url, session=session):
            relabels.append(relabel)
        else:
            skipped.append(
                f"relabel {relabel['from']} -> {relabel['to']}: {url} did not resolve"
            )
    adds = []
    for add in plan["adds"]:
        url = expand_url(add["template"], version)
        if url_resolves(url, session=session):
            adds.append(add)
        else:
            skipped.append(f"add {add['architecture']}: {url} did not resolve")
    return {
        "relabels": relabels,
        "adds": adds,
        "skipped": skipped,
        "notes": list(plan["notes"]),
    }


def _apply_plan(package: Dict[str, Any], plan: Dict[str, List[Any]]) -> bool:
    installers = package.get("installers")
    if installers is None:
        return False
    changed = False
    for relabel in plan["relabels"]:
        installers[relabel["index"]]["architecture"] = relabel["to"]
        changed = True
    for add in plan["adds"]:
        entry = CommentedMap()
        entry["architecture"] = add["architecture"]
        entry["url"] = add["template"]
        installer_type = str(add.get("installer_type") or "").strip()
        if installer_type:
            entry["installer-type"] = installer_type.lower()
        installers.append(entry)
        changed = True
    return changed


def _format_report(results: List[Dict[str, Any]], wrote: bool) -> str:
    changes = [result for result in results if result["relabels"] or result["adds"]]
    skipped = [result for result in results if result["skipped"] or result["error"]]
    notes = [result for result in results if result["notes"]]
    lines = [
        "## Installer config sync",
        "",
        "Compared `config/packages.yaml` with the latest merged installer manifests",
        "in `microsoft/winget-pkgs`.",
        "",
        "A config installer is relabeled when its URL is the manifest URL for a",
        "different architecture. An architecture is added when the manifest has it",
        "and the config does not. The new URL is a `{version}` template (and",
        "`{version_underscore}` when the filename uses `1_2_3`). Each candidate",
        "URL is checked with HEAD, falling back to GET. URLs that do not contain",
        "the manifest version, or that do not resolve, are skipped.",
        "",
        "Existing config URLs are not replaced when the architecture label is",
        "already correct. Review the diff before merging; this job does not push",
        "to the default branch.",
        "",
    ]
    if wrote:
        lines.append("`config/packages.yaml` was updated on this branch.")
    elif changes:
        lines.append("Changes below are a dry run; the config file was not written.")
    else:
        lines.append("No config changes.")
    lines.append("")
    lines.append("### Changes")
    lines.append("")
    if not changes:
        lines.append("None.")
        lines.append("")
    for result in changes:
        version = result.get("version") or "?"
        lines.append(f"- **{result['id']}** (`{result['winget_id']}`) manifest {version}")
        for relabel in result["relabels"]:
            lines.append(
                f"  - relabel `{relabel['from']}` → `{relabel['to']}` "
                f"(`{relabel['template']}`)"
            )
        for add in result["adds"]:
            installer_type = add.get("installer_type") or ""
            suffix = f", {installer_type}" if installer_type else ""
            lines.append(
                f"  - add `{add['architecture']}`{suffix}: `{add['template']}`"
            )
    lines.append("")
    lines.append("### Skipped")
    lines.append("")
    if not skipped:
        lines.append("None.")
        lines.append("")
    for result in skipped:
        lines.append(f"- **{result['id']}** (`{result['winget_id']}`)")
        if result.get("error"):
            lines.append(f"  - {result['error']}")
        for item in result["skipped"]:
            lines.append(f"  - {item}")
    lines.append("")
    lines.append("### Notes")
    lines.append("")
    lines.append(
        "These packages were left unchanged. The note is informational "
        "(URL drift or an architecture that is only in the config)."
    )
    lines.append("")
    if not notes:
        lines.append("None.")
        lines.append("")
    for result in notes:
        lines.append(f"- **{result['id']}** (`{result['winget_id']}`)")
        for item in result["notes"]:
            lines.append(f"  - {item}")
    lines.append("")
    return "\n".join(lines)


def sync_config(
    config_path: str,
    *,
    write: bool = False,
    only: Optional[List[str]] = None,
    session: Optional[requests.Session] = None,
) -> Dict[str, Any]:
    session = session or _github_session()
    data = _load_config(config_path)
    packages = data.get("packages") or []
    wanted = set(only or [])
    results: List[Dict[str, Any]] = []
    changed_any = False

    for package in packages:
        pkg_id = str(package.get("id") or "")
        if wanted and pkg_id not in wanted:
            continue
        winget_id = str(package.get("winget-id") or "")
        print(f"\nSyncing {pkg_id} ({winget_id})")
        result: Dict[str, Any] = {
            "id": pkg_id,
            "winget_id": winget_id,
            "version": None,
            "relabels": [],
            "adds": [],
            "skipped": [],
            "notes": [],
            "error": None,
        }
        try:
            manifest = _fetch_latest_manifest(session, winget_id)
        except Exception as exc:
            result["error"] = str(exc)
            results.append(result)
            print(f"  error: {exc}")
            continue
        if manifest.get("error"):
            result["error"] = manifest["error"]
            result["version"] = manifest.get("version")
            results.append(result)
            print(f"  skip: {manifest['error']}")
            continue
        result["version"] = manifest.get("version")
        plan = plan_installer_updates(
            package.get("installers") or [],
            manifest["installers"],
            manifest["version"],
        )
        plan = _verify_plan(plan, manifest["version"], session)
        result["relabels"] = plan["relabels"]
        result["adds"] = plan["adds"]
        result["skipped"] = plan["skipped"]
        result["notes"] = plan["notes"]
        if plan["relabels"] or plan["adds"]:
            if _apply_plan(package, plan):
                changed_any = True
            for relabel in plan["relabels"]:
                print(f"  relabel {relabel['from']} -> {relabel['to']}")
            for add in plan["adds"]:
                print(f"  add {add['architecture']}: {add['template']}")
        else:
            print("  no config changes")
        for item in plan["skipped"]:
            print(f"  skipped: {item}")
        results.append(result)

    if write and changed_any:
        _dump_config(config_path, data)
        print(f"\nWrote {config_path}")
    elif write:
        print("\nNo changes to write")

    return {"results": results, "changed": changed_any, "wrote": bool(write and changed_any)}


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync installer architectures from winget-pkgs")
    parser.add_argument("--config", default="config/packages.yaml")
    parser.add_argument(
        "--write",
        action="store_true",
        help="Update the config file. Does not commit or push.",
    )
    parser.add_argument("--summary-file", help="Write the markdown report to this path")
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        help="Limit to this package id. Can be repeated.",
    )
    args = parser.parse_args()

    outcome = sync_config(args.config, write=args.write, only=args.only)
    report = _format_report(outcome["results"], outcome["wrote"])
    print("\n" + report)
    if args.summary_file:
        with open(args.summary_file, "w", encoding="utf-8") as handle:
            handle.write(report)
    sys.exit(0)


if __name__ == "__main__":
    main()
