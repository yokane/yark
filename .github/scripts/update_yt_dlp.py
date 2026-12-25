#!/usr/bin/env python3
"""Update yt-dlp version and file hashes in pyproject.toml and poetry.lock."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

UPSTREAM_REPO = "yt-dlp/yt-dlp"
GITHUB_API_URL = f"https://api.github.com/repos/{UPSTREAM_REPO}/releases/latest"
PYPI_RELEASE_URL_TEMPLATE = "https://pypi.org/pypi/yt-dlp/{version}/json"
USER_AGENT = "yark-yt-dlp-updater"

PYPROJECT_SECTION_RE = re.compile(
    r"(?ms)^(\[tool\.poetry\.dependencies\]\s*\n)(.*?)(?=^\[|\Z)"
)
PYPROJECT_YTDLP_RE = re.compile(r'(?m)^(\s*yt-dlp\s*=\s*")([^"]+)(".*)$')

LOCK_PACKAGE_RE = re.compile(r"(?ms)^\[\[package\]\]\n.*?(?=^\[\[package\]\]|\Z)")
LOCK_NAME_YTDLP_RE = re.compile(r'(?m)^name\s*=\s*"yt-dlp"\s*$')
LOCK_VERSION_RE = re.compile(r'(?m)^(version\s*=\s*")([^"]+)("\s*)$')
LOCK_FILES_RE = re.compile(r"(?ms)^(files\s*=\s*\[)(.*?)(\n\])")


def normalize_version(version: str) -> str:
    """Normalize a dot-separated calendar version to PEP 440 form (e.g. 2026.12.06 -> 2026.12.6)."""
    parts = version.strip().lstrip("v").split(".")
    normalized = [str(int(part)) if part.isdigit() else part for part in parts]
    return ".".join(normalized)


def http_get_json(url: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
    """Perform an HTTP GET request and parse the JSON response."""
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    request = urllib.request.Request(url, headers=req_headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_latest_github_release() -> dict[str, str]:
    """Fetch the latest release metadata from yt-dlp/yt-dlp on GitHub."""
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    data = http_get_json(GITHUB_API_URL, headers=headers)
    tag_name = data.get("tag_name")
    if not tag_name:
        raise RuntimeError("GitHub API response did not contain 'tag_name'")
    return {
        "tag_name": str(tag_name),
        "html_url": str(
            data.get(
                "html_url",
                f"https://github.com/{UPSTREAM_REPO}/releases/tag/{tag_name}",
            )
        ),
        "published_at": str(data.get("published_at", "")),
    }


def fetch_pypi_release(version: str) -> dict[str, Any] | None:
    """Fetch yt-dlp release metadata and distribution hashes from PyPI.

    Returns None if the release has not been published to PyPI yet.
    """
    url = PYPI_RELEASE_URL_TEMPLATE.format(version=version)
    try:
        data = http_get_json(url)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise

    pypi_version = data.get("info", {}).get("version")
    urls = data.get("urls", [])
    files: list[dict[str, str]] = []
    for item in urls:
        packagetype = item.get("packagetype")
        filename = item.get("filename")
        sha256 = item.get("digests", {}).get("sha256")
        if packagetype in ("bdist_wheel", "sdist") and filename and sha256:
            files.append({"file": str(filename), "hash": f"sha256:{sha256}"})

    files.sort(key=lambda entry: entry["file"])
    has_wheel = any(entry["file"].endswith(".whl") for entry in files)
    has_sdist = any(entry["file"].endswith(".tar.gz") for entry in files)
    if not pypi_version or not (has_wheel and has_sdist):
        return None

    return {
        "version": str(pypi_version),
        "files": files,
    }


def update_pyproject(content: str, target_version: str) -> tuple[str, str, bool]:
    """Update yt-dlp version in [tool.poetry.dependencies] of pyproject.toml."""
    section_match = PYPROJECT_SECTION_RE.search(content)
    if not section_match:
        raise RuntimeError(
            "Could not find [tool.poetry.dependencies] in pyproject.toml"
        )

    section_body = section_match.group(2)
    dep_match = PYPROJECT_YTDLP_RE.search(section_body)
    if not dep_match:
        raise RuntimeError(
            "Could not find yt-dlp dependency in [tool.poetry.dependencies]"
        )

    current_version = dep_match.group(2)
    if normalize_version(current_version) == normalize_version(target_version):
        return content, current_version, False

    new_section_body = (
        section_body[: dep_match.start()]
        + f"{dep_match.group(1)}{target_version}{dep_match.group(3)}"
        + section_body[dep_match.end() :]
    )
    new_content = (
        content[: section_match.start(2)]
        + new_section_body
        + content[section_match.end(2) :]
    )
    return new_content, current_version, True


def update_poetry_lock(
    content: str, target_version: str, files: list[dict[str, str]]
) -> tuple[str, bool]:
    """Update yt-dlp version and file hashes in poetry.lock."""
    for match in LOCK_PACKAGE_RE.finditer(content):
        block = match.group(0)
        if not LOCK_NAME_YTDLP_RE.search(block):
            continue

        version_match = LOCK_VERSION_RE.search(block)
        files_match = LOCK_FILES_RE.search(block)
        if not version_match or not files_match:
            raise RuntimeError(
                "Found yt-dlp package block in poetry.lock, but could not parse version or files"
            )

        updated_block = LOCK_VERSION_RE.sub(
            rf"\g<1>{target_version}\g<3>", block, count=1
        )
        formatted_files = "\n" + "\n".join(
            f'    {{file = "{entry["file"]}", hash = "{entry["hash"]}"}},'
            for entry in files
        )
        updated_block = LOCK_FILES_RE.sub(
            rf"\g<1>{formatted_files}\g<3>", updated_block, count=1
        )

        if updated_block == block:
            return content, False

        new_content = content[: match.start()] + updated_block + content[match.end() :]
        return new_content, True

    raise RuntimeError('Could not find [[package]] entry for name = "yt-dlp" in poetry.lock')


def write_github_outputs(output_path: str | None, outputs: dict[str, str]) -> None:
    """Append key-value pairs to GITHUB_OUTPUT if configured."""
    if not output_path:
        return
    with open(output_path, "a", encoding="utf-8") as fh:
        for key, value in outputs.items():
            fh.write(f"{key}={value}\n")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Update yt-dlp version and hashes in pyproject.toml and poetry.lock."
    )
    parser.add_argument(
        "--pyproject",
        type=Path,
        default=Path("pyproject.toml"),
        help="Path to pyproject.toml (default: pyproject.toml)",
    )
    parser.add_argument(
        "--lockfile",
        type=Path,
        default=Path("poetry.lock"),
        help="Path to poetry.lock (default: poetry.lock)",
    )
    parser.add_argument(
        "--version",
        default="",
        help="Optional yt-dlp release tag/version override (defaults to latest GitHub release)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check for updates without modifying files",
    )
    parser.add_argument(
        "--github-output",
        default=os.environ.get("GITHUB_OUTPUT", ""),
        help="Path to GitHub Actions output file (defaults to $GITHUB_OUTPUT)",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    github_output = args.github_output or None

    requested_version = args.version.strip()
    if requested_version:
        release_info = {
            "tag_name": requested_version,
            "html_url": f"https://github.com/{UPSTREAM_REPO}/releases/tag/{requested_version}",
            "published_at": "",
        }
    else:
        release_info = fetch_latest_github_release()

    release_tag = release_info["tag_name"]
    pypi_info = fetch_pypi_release(release_tag)
    if pypi_info is None:
        print(
            f"yt-dlp release {release_tag} is not yet available with wheel/sdist on PyPI; skipping.",
            file=sys.stderr,
        )
        write_github_outputs(
            github_output,
            {
                "updated": "false",
                "release_tag": release_tag,
                "release_url": release_info["html_url"],
                "skipped_reason": "pypi_not_published",
            },
        )
        return 0

    pypi_version = pypi_info["version"]
    pypi_files = pypi_info["files"]

    pyproject_text = args.pyproject.read_text(encoding="utf-8")
    lockfile_text = args.lockfile.read_text(encoding="utf-8")

    new_pyproject_text, current_version, pyproject_changed = update_pyproject(
        pyproject_text, pypi_version
    )
    new_lockfile_text, lockfile_changed = update_poetry_lock(
        lockfile_text, pypi_version, pypi_files
    )

    updated = pyproject_changed or lockfile_changed
    if updated and not args.dry_run:
        if pyproject_changed:
            args.pyproject.write_text(new_pyproject_text, encoding="utf-8")
        if lockfile_changed:
            args.lockfile.write_text(new_lockfile_text, encoding="utf-8")

    if updated:
        mode = "[dry-run] " if args.dry_run else ""
        print(
            f"{mode}Updated yt-dlp: {current_version} -> {pypi_version} "
            f"(pyproject.toml={pyproject_changed}, poetry.lock={lockfile_changed})"
        )
    else:
        print(f"Already up to date (yt-dlp {pypi_version}).")

    write_github_outputs(
        github_output,
        {
            "updated": "true" if updated else "false",
            "current_version": current_version,
            "release_tag": release_tag,
            "pypi_version": pypi_version,
            "release_url": release_info["html_url"],
            "published_at": release_info["published_at"],
        },
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
