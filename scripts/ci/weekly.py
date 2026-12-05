#!/usr/bin/env python3
"""Helpers of v2-weekly.yml: has the upstream package set changed since the last release, and which run is ours.

usage: weekly.py digest PACKAGES_JSON
       weekly.py compare PACKAGES_JSON [--force]       (prints changed=true|false and reason=... for GITHUB_OUTPUT)
       weekly.py find-run SINCE < runs.json            (prints the id of the first run created at or after SINCE)

PACKAGES_JSON is out/packages.json written by `build/build check`: the third-party packages the build resolved, each with
version and the checksum of the upstream catalogue entry. The deps digest is the SHA-256 of the canonical list of
(name, version, sum). Every release manifest carries it as sources.deps_digest (scripts/ci/sign_release.py). `compare`
reads the release the public test channel names (signatures verified against the committed trust root) and reports a
change when its digest differs or is missing, or when there is no release yet. It changes nothing.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.request

import trust

LINE = trust.LINE
PUBLIC = LINE.data["r2"]["host_pkg"]
COMPONENT = LINE.root


def deps_digest(packages: dict) -> str:
    entries = packages.get("packages")
    trust.require(isinstance(entries, list) and entries, "the package record has no packages")
    listed = sorted(({"name": str(item["name"]), "version": str(item["version"]), "sum": str(item["sum"])} for item in entries),
                    key=lambda item: item["name"])
    return trust.sha256_hex(trust.canonical(listed))


def fetch(key: str) -> bytes:
    request = urllib.request.Request(f"{PUBLIC}/{key}", headers={"User-Agent": f"freesense-{LINE.prefix}-weekly", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read(trust.MAX_JSON + 1)


def released_digest(get=fetch, now: datetime | None = None) -> str | None:
    """The deps digest of the release the live test channel names; None when there is no usable release or digest."""
    try:
        root_key, channel_key = LINE.key("trust", "root.json"), LINE.key("channels", f"{LINE.build_channel}.json")
        metadata = trust.verify_root(get(root_key), get(root_key + ".sig"), trust.load_public_pem(COMPONENT / LINE.data["signing"]["root_pub_path"]), now)
        channel = trust.verify_channel(get(channel_key), get(channel_key + ".sig"), metadata, LINE.build_channel, now)
        manifest_key = channel["release"]["manifest"]
        manifest = get(manifest_key)
        trust.require(trust.sha256_hex(manifest) == channel["release"]["sha256"], "the manifest is not the one the channel names")
        document = trust.verify_manifest(manifest, get(manifest_key + ".sig"), metadata)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise
    value = (document.get("sources") or {}).get("deps_digest")
    return value if isinstance(value, str) and trust.HEX64.fullmatch(value) else None


def compare(packages: dict, force: bool = False, get=fetch, now: datetime | None = None) -> tuple[bool, str]:
    current = deps_digest(packages)
    if force:
        return True, "forced"
    released = released_digest(get, now)
    if released is None:
        return True, "no released dependency digest to compare with"
    if released != current:
        return True, f"the upstream package set changed ({released[:12]} to {current[:12]})"
    return False, "the upstream package set is unchanged"


def find_run(runs: list, since: str) -> str | None:
    start = trust.moment(since)
    found = sorted((trust.moment(run["createdAt"]), run["databaseId"]) for run in runs
                   if run.get("event") == "workflow_dispatch" and run.get("headBranch") == LINE.branch
                   and trust.moment(run["createdAt"]) >= start)
    return str(found[0][1]) if found else None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("digest")
    one.add_argument("packages", type=Path)
    two = commands.add_parser("compare")
    two.add_argument("packages", type=Path)
    two.add_argument("--force", action="store_true")
    three = commands.add_parser("find-run")
    three.add_argument("since")
    args = parser.parse_args()
    if args.command == "find-run":
        run = find_run(json.load(sys.stdin), args.since)
        if run is None:
            sys.exit("no run yet")
        print(run)
        return
    packages = json.loads(args.packages.read_text(encoding="utf-8"))
    if args.command == "digest":
        print(f"deps_digest={deps_digest(packages)}")
        return
    changed, reason = compare(packages, args.force)
    print(f"changed={'true' if changed else 'false'}\nreason={reason}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError) as error:
        sys.exit(f"FAIL: {error}")
