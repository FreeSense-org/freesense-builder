#!/usr/bin/env python3
"""Helper of v2-nightly.yml: has a source commit changed since the download the website offers?

usage: nightly.py compare --head NAME=COMMIT ... [--force]   (prints changed=true|false and reason=... for GITHUB_OUTPUT)

The heads are the commits of the line's source branch in freesense, freesense-system-ports and freesense-packages and of
the builder's own branch, as `git ls-remote` reports them. They are compared with `sources` of the public pointer
v2/releases/devel/latest.json on the download host (scripts/ci/publish.py writes it after every published build). A
change in any of them, a missing or unreadable pointer, or --force means build. It changes nothing.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import argparse
import json
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "build"))
import line  # noqa: E402

LINE = line.active()
LATEST = f"{LINE.data['r2']['host_downloads']}/{LINE.prefix}/releases/devel/latest.json"
REPOSITORIES = ("freesense", "freesense-system-ports", "freesense-packages", "freesense-builder")
COMMIT = re.compile(r"[0-9a-f]{40}")


def fetch(url: str = LATEST) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": LINE.user_agent, "Cache-Control": "no-cache"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read(65537)


def published_sources(get=fetch) -> tuple[str | None, dict | None]:
    """(build ID, sources) of the pointer; (None, None) when there is none yet."""
    try:
        document = json.loads(get())
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None, None
        raise
    sources = document.get("sources")
    return document.get("build_id"), sources if isinstance(sources, dict) else None


def compare(heads: dict, force: bool = False, get=fetch) -> tuple[bool, str]:
    missing = [name for name in REPOSITORIES if not COMMIT.fullmatch(heads.get(name, ""))]
    if missing:
        raise ValueError(f"no head commit for {', '.join(missing)}")
    if force:
        return True, "forced"
    build_id, sources = published_sources(get)
    if sources is None:
        return True, "no published build to compare with"
    changed = [name for name in REPOSITORIES if sources.get(name) != heads[name]]
    if changed:
        return True, f"new commits since {build_id} in {', '.join(changed)}"
    return False, f"no new commits since {build_id}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("compare")
    one.add_argument("--head", action="append", default=[], metavar="NAME=COMMIT")
    one.add_argument("--force", action="store_true")
    args = parser.parse_args()
    heads = dict(entry.split("=", 1) for entry in args.head if "=" in entry)
    changed, reason = compare(heads, args.force)
    print(f"changed={'true' if changed else 'false'}\nreason={reason}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError) as error:
        sys.exit(f"FAIL: {error}")
