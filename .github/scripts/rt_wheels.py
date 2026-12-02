#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# FORK-ONLY(rehearsal-parents): this whole module.
# Fork testing only (rehearsal mode): the wheel source for a downstream repository's CI. A rehearsal release is never
# on PyPI; the GitHub-first train's publish job attaches its sdist and wheel(s) to the fork's prerelease, titled
# "X.Y.Z (release-train rehearsal, not an official release)". This downloads, for each rehearsal parent (owner/repo),
# the newest such prerelease's assets into one directory and points pip and uv at it (PIP_FIND_LINKS and
# UV_FIND_LINKS in GITHUB_ENV), so a dependency on the rehearsal version resolves; everything else still comes from
# PyPI. The bump planner (rt_bump.py) uses the same choice of release and reads a wheel's Requires-Dist here.
#
#   python3 rt_wheels.py <dest dir> <owner/repo>...
#
# Stdlib only; anonymous reads of public releases (GITHUB_TOKEN, when set, only raises the rate limit). Each asset
# must be a plain file name served from github.com, match its size and, when GitHub reports one, its sha256 digest.
from __future__ import annotations

import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable

__all__ = ["REHEARSAL_SUFFIX", "WheelError", "newest_rehearsal", "fetch_assets", "wheel_requires", "run", "main"]

REHEARSAL_SUFFIX = "(release-train rehearsal, not an official release)"
VERSION = re.compile(r"([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})")
ASSET_NAME = re.compile(r"(?!\.)[A-Za-z0-9._+-]{1,200}")
REPO_NAME = re.compile(r"[A-Za-z0-9-]{1,39}/(?!\.+$)[A-Za-z0-9._-]{1,100}")
MAX_ASSET_BYTES = 500 * 1024 * 1024
DIST_SUFFIXES = (".whl", ".tar.gz")


class WheelError(Exception):
    pass


def _is_dist(name: str) -> bool:
    return name.endswith(DIST_SUFFIXES)


def complete(release: dict[str, Any]) -> bool:
    """A titled rehearsal prerelease of an X.Y.Z tag with at least one wheel and an sdist."""
    tag: str = str(release.get("tag_name", ""))
    names: list[str] = [str(a.get("name", "")) for a in release.get("assets") or [] if isinstance(a, dict)]
    return bool(release.get("prerelease")) and not release.get("draft") and VERSION.fullmatch(tag) is not None \
        and str(release.get("name", "")) == f"{tag} {REHEARSAL_SUFFIX}" \
        and any(n.endswith(".whl") for n in names) and any(n.endswith(".tar.gz") for n in names)


def newest_rehearsal(releases: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The highest-versioned complete rehearsal release; one without assets is an incomplete publish."""
    found: list[dict[str, Any]] = [r for r in releases if isinstance(r, dict) and complete(r)]
    if not found:
        return None
    return max(found, key=lambda r: tuple(int(x) for x in VERSION.fullmatch(str(r["tag_name"])).groups()))  # type: ignore[union-attr]


def _check_asset(asset: dict[str, Any]) -> tuple[str, str, int, str]:
    name: str = str(asset.get("name", ""))
    if not ASSET_NAME.fullmatch(name):
        raise WheelError(f"refusing asset name {name[:120]!r}")
    url: str = str(asset.get("browser_download_url", ""))
    if urllib.parse.urlsplit(url).scheme != "https" or urllib.parse.urlsplit(url).hostname != "github.com":
        raise WheelError(f"{name}: the asset must download from https://github.com")
    size: Any = asset.get("size")
    if type(size) is not int or not 0 < size <= MAX_ASSET_BYTES:
        raise WheelError(f"{name}: bad size")
    # GitHub reports every asset's sha256; one without it cannot be checked, so it is not installed.
    digest: str = str(asset.get("digest") or "")
    if not digest:
        raise WheelError(f"{name}: no sha256 digest")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise WheelError(f"{name}: unexpected digest {digest[:80]!r}")
    return name, url, size, digest


def fetch_one(asset: dict[str, Any], download: Callable[[str, int], bytes]) -> tuple[str, bytes]:
    """One asset's bytes, checked against its size and digest."""
    import hashlib

    name, url, size, digest = _check_asset(asset)
    data: bytes = download(url, size)
    if len(data) != size:
        raise WheelError(f"{name}: got {len(data)} bytes, not {size}")
    if digest != f"sha256:{hashlib.sha256(data).hexdigest()}":
        raise WheelError(f"{name}: the sha256 digest does not match the release's")
    return name, data


def fetch_assets(release: dict[str, Any], dest: Path, download: Callable[[str, int], bytes]) -> list[Path]:
    dest.mkdir(parents=True, exist_ok=True)
    out: list[Path] = []
    for asset in release.get("assets") or []:
        if not isinstance(asset, dict) or not _is_dist(str(asset.get("name", ""))):
            continue
        name, data = fetch_one(asset, download)
        path: Path = dest / name
        path.write_bytes(data)
        out.append(path)
    return out


def wheel_requires(data: bytes) -> list[str]:
    """The Requires-Dist lines of a wheel's METADATA headers."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names: list[str] = [n for n in z.namelist() if n.endswith(".dist-info/METADATA") and n.count("/") == 1]
        if len(names) != 1:
            raise WheelError("the wheel has no single .dist-info/METADATA")
        text: str = z.read(names[0]).decode()
    headers: str = text.replace("\r\n", "\n").split("\n\n", 1)[0]
    return [line.split(":", 1)[1].strip() for line in headers.splitlines() if line.startswith("Requires-Dist:")]


def _headers() -> dict[str, str]:
    headers: dict[str, str] = {"Accept": "application/vnd.github+json", "User-Agent": "release-train-workflow"}
    token: str = os.environ.get("GITHUB_TOKEN", "")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def list_releases(repo: str) -> list[dict[str, Any]]:
    base: str = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    req = urllib.request.Request(f"{base}/repos/{repo}/releases?per_page=30", headers=_headers())
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - the GitHub API
        doc: Any = json.loads(resp.read())
    return doc if isinstance(doc, list) else []


def download(url: str, limit: int) -> bytes:
    # No token: browser_download_url redirects to a storage host, which must not see it.
    req = urllib.request.Request(url, headers={"User-Agent": "release-train-workflow"})
    with urllib.request.urlopen(req, timeout=300) as resp:  # noqa: S310 - https://github.com (checked)
        return bytes(resp.read(limit + 1))


def run(repos: list[str], dest: Path, env_file: Path | None,
        releases_of: Callable[[str], list[dict[str, Any]]] = list_releases,
        fetch: Callable[[str, int], bytes] = download) -> int:
    for repo in repos:
        if not REPO_NAME.fullmatch(repo):
            print(f"::error::{repo[:120]!r} is not an owner/repo")
            return 1
    for repo in repos:
        try:
            release: dict[str, Any] | None = newest_rehearsal(releases_of(repo))
            if release is None:
                print(f"::error::{repo} has no rehearsal prerelease with an sdist and a wheel")
                return 1
            got: list[Path] = fetch_assets(release, dest, fetch)
        except (WheelError, OSError, ValueError) as e:
            print(f"::error::{repo}: {type(e).__name__}: {e}"[:500])
            return 1
        print(f"{repo} {release['tag_name']}: {', '.join(p.name for p in got)}")
    if env_file is not None:
        with open(env_file, "a", encoding="utf-8") as f:
            f.write(f"PIP_FIND_LINKS={dest}\nUV_FIND_LINKS={dest}\n")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("usage: rt_wheels.py <dest dir> <owner/repo>...", file=sys.stderr)
        return 2
    repos: list[str] = [r for r in re.split(r"[\s,]+", " ".join(argv[2:])) if r]
    env_file: str = os.environ.get("GITHUB_ENV", "")
    return run(repos, Path(argv[1]).resolve(), Path(env_file) if env_file else None)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
