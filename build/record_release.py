#!/usr/bin/env python3
"""Write the unsigned release manifest of a build (planning/update-formats.md, "Release manifest").

usage: record_release.py --base out/repo-base.json --system out/repo-system.json --optional out/optional.json \\
           --digest base=SHA256 --digest system=SHA256 --digest optional=SHA256 \\
           [--id ID] [--previous MANIFEST_PATH_OR_URL] [--security] [--change TEXT ...] [--changes-file FILE] \\
           [--freesense-commit SHA] [--lock lines/<line>/lock.json] [--output FILE]

The three layer records are the stage records of the repo stage (out/repo-base.json, out/repo-system.json) and of the
Optional build (out/optional.json). The digests are the SHA-256 of the three repository tar files the publisher made
(record_system.py prints them). The id is FREESENSE_BUILD_ID unless given; the FreeSense commit is FREESENSE_COMMIT or
GITHUB_SHA unless given. The CI publisher signs the result; this tool signs nothing.

reboot_required is false only when a previous manifest is given, carries base.os_sha256, and that equals this build's:
the FreeBSD packages (world, kernel, libraries) are unchanged. Without a previous manifest, or one written before the
field existed, it is true.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import urllib.request

sys.dont_write_bytecode = True
BUILD = Path(__file__).resolve().parent
sys.path.insert(0, str(BUILD))
import layers  # noqa: E402
import line as release_line  # noqa: E402

SCHEMA = release_line.active().schema("release")
URL_PREFIX = release_line.active().public_url
ID = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:-dev\.\d{8}\.\d+)?")
DIGEST = re.compile(r"[a-f0-9]{64}")
COMMIT = re.compile(r"[a-f0-9]{40}")
MAX_CHANGES = 50
MAX_CHANGE_LENGTH = 200


def release_id(value: str | None) -> tuple[str, str, str]:
    """-> (id, X.Y.Z, X.Y)"""
    found = ID.fullmatch(value or "")
    if not found:
        raise ValueError(f"the release id must be X.Y.Z or X.Y.Z-dev.YYYYMMDD.N: {value}")
    return value, ".".join(found.groups()), ".".join(found.groups()[:2])


def snapshot(lock: dict) -> str:
    """20261129 from the base set 20261129114322."""
    found = re.fullmatch(r"([0-9]{8})[0-9]{6}", lock["freebsd_base"]["set"])
    if not found:
        raise ValueError("no FreeBSD snapshot date in lock.json freebsd_base")
    return found[1]


def clean_changes(lines: list[str]) -> list[str]:
    changes = []
    for line in lines:
        line = " ".join(line.split())
        if line and line not in changes:
            changes.append(line)
    if len(changes) > MAX_CHANGES or any(len(line) > MAX_CHANGE_LENGTH for line in changes):
        raise ValueError(f"at most {MAX_CHANGES} change lines of {MAX_CHANGE_LENGTH} characters")
    return changes


def reboot_required(base: dict, previous: dict | None) -> bool:
    if not previous:
        return True
    before = (previous.get("base") or {}).get("os_sha256")
    return not (isinstance(before, str) and before == base["os_sha256"])


def build_manifest(base: dict, system: dict, optional: dict, digests: dict, lock: dict, *, identifier: str, created: str,
                   previous: dict | None = None, security: bool = False, changes: list[str] = (), freesense_commit: str = "",
                   minimum_updater: str | None = None, url_prefix: str = URL_PREFIX) -> dict:
    """The manifest as a dict. All inputs are checked; every problem is reported together."""
    identifier, version, train = release_id(identifier)
    abi = lock["base_abi"]
    problems = []
    for name in ("base", "system", "optional"):
        if not DIGEST.fullmatch(digests.get(name, "")):
            problems.append(f"the {name} repository digest must be 64 lowercase hex characters")
    if not COMMIT.fullmatch(freesense_commit):
        problems.append("the FreeSense commit must be a full 40 character SHA")
    if (base.get("layer"), system.get("layer")) != ("base", "system"):
        problems.append("--base and --system must be the records of the base and the system layer")
    if not optional.get("packages"):
        problems.append("the Optional record has no packages")
    if layers_problems := layers.abi_problems(abi, layers.load(), base, system):
        problems += layers_problems
    if not isinstance(base.get("os_sha256"), str):
        problems.append("the base record has no os_sha256")
    if problems:
        raise ValueError("\n".join(problems))

    def location(layer: str) -> str:
        return f"{url_prefix}/{layer}/{digests[layer]}/{lock['target']}/"

    return {
        "schema": SCHEMA, "id": identifier, "created": created, "train": train,
        "base": {"digest": digests["base"], "url": location("base"), "abi": abi, "version": lock["freebsd_base"]["version"],
                 "os_sha256": base["os_sha256"]},
        "system": {"digest": digests["system"], "url": location("system"), "version": version,
                   "requires": {"base_abi": [abi, abi]}, "platform_abi": system.get("platform_abi", train)},
        "optional": {"digest": digests["optional"], "url": location("optional"),
                     "requires": {"platform_abi": [train, train]}},
        "minimum_updater": minimum_updater or version, "reboot_required": reboot_required(base, previous),
        "security": bool(security),
        "sources": {"freebsd_snapshot": snapshot(lock), "freebsd_commit": lock["freebsd_source"]["commit"],
                    "ports_commit": lock["ports_source"]["commit"], "freesense_commit": freesense_commit},
        "changes": clean_changes(list(changes)),
    }


def load_json(location: str) -> dict:
    if re.match(r"https://", location):
        with urllib.request.urlopen(location, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))
    return json.loads(Path(location).read_text(encoding="utf-8"))


def text(manifest: dict) -> str:
    return json.dumps(manifest, indent=2, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("base", "system", "optional"):
        parser.add_argument(f"--{name}", type=Path, required=True, help=f"the record of the {name} layer")
    parser.add_argument("--digest", action="append", default=[], metavar="LAYER=SHA256")
    parser.add_argument("--id", default=os.environ.get("FREESENSE_BUILD_ID"))
    parser.add_argument("--created", help="ISO 8601 UTC time (default: now)")
    parser.add_argument("--previous", help="the previous release manifest, a path or an https URL")
    parser.add_argument("--security", action="store_true", help="the release carries upstream security fixes")
    parser.add_argument("--change", action="append", default=[], help="one line of the change list")
    parser.add_argument("--changes-file", type=Path, help="one change per line")
    parser.add_argument("--freesense-commit", default=os.environ.get("FREESENSE_COMMIT") or os.environ.get("GITHUB_SHA"))
    parser.add_argument("--minimum-updater")
    parser.add_argument("--lock", type=Path, default=release_line.active().directory / "lock.json")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    digests = {}
    for item in args.digest:
        layer, _, value = item.partition("=")
        digests[layer] = value
    changes = list(args.change)
    if args.changes_file:
        changes += args.changes_file.read_text(encoding="utf-8").splitlines()
    manifest = build_manifest(*(json.loads(path.read_text(encoding="utf-8")) for path in (args.base, args.system, args.optional)),
                              digests, json.loads(args.lock.read_text(encoding="utf-8")), identifier=args.id,
                              created=args.created or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                              previous=load_json(args.previous) if args.previous else None, security=args.security,
                              changes=changes, freesense_commit=args.freesense_commit or "", minimum_updater=args.minimum_updater)
    if args.output:
        args.output.write_text(text(manifest), encoding="utf-8", newline="\n")
    else:
        sys.stdout.write(text(manifest))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError) as error:
        sys.exit(f"FAIL: {error}")
