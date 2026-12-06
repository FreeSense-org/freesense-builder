#!/usr/bin/env python3
"""Publish a signed Optional repository of the active line to its immutable pkg2 fingerprint URL."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import publish

LINE = publish.LINE
PUBLIC_KEY = LINE.path("pub_key_path")
TEST_KEY_SHA256 = "dc60fc4b846d2b20ec13e1ca7af065c3714f5bf39e781fecdd5ee1fa8c8d284f"
# The 2026-12-03 key (id faeaec3aacecae05) is revoked in trust/root.json version 2; its public file hash.
REVOKED_KEY_SHA256 = "209a280ad09a38592215984239245be92cafd538496b7830c24209b31b6ad16f"
RETIRED_KEYS = frozenset({TEST_KEY_SHA256, REVOKED_KEY_SHA256})
PUBLIC = LINE.data["r2"]["host_pkg"]
ROOT = LINE.optional_root
CATALOGUES = {f"{name}.{ext}" for name in ("data", "packagesite", "filesite", "meta")
              for ext in ("pkg", "txz", "tzst")} | {"meta", "meta.conf"}
# FreeBSD base package files end in ~<n>$<hash> (FreeBSD-at-16.snap20261127161414~2$xjaqbws9.pkg).
PACKAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+,~$-]*\.pkg")


class OptionalSession(publish.Session):
    role = LINE.role("optional")
    bucket = LINE.data["r2"]["bucket_pkg"]


def require_release_key(pin: str, public_key: Path) -> None:
    publish.require(publish.HEX.fullmatch(pin) and pin not in RETIRED_KEYS and publish.sha256(public_key) == pin,
                    "the package repositories need their approved production signing key")


def members(archive: Path, staging: Path, label: str = "Optional") -> dict[str, Path]:
    """Accept only native catalogues and flat package filenames. Never extract an archive-selected filesystem path."""
    found = {}
    (staging / "All").mkdir()
    with tarfile.open(archive, "r:") as source:
        for member in source:
            name = member.name.removeprefix("./")
            if member.isdir() and name in (".", "", "All"):
                continue
            publish.require(member.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and (name in CATALOGUES or
                            name.startswith("All/") and PACKAGE.fullmatch(name[4:])), f"unexpected {label} repository member")
            publish.require(name not in found and 0 < member.size <= publish.MAX_OBJECT, "duplicate, empty or oversized repository member")
            # A regular member cannot contain more file bytes than the verified, uncompressed tar.
            dest = staging / name
            with source.extractfile(member) as reader, dest.open("xb") as writer:
                shutil.copyfileobj(reader, writer)
            found[name] = dest
    publish.require("packagesite.pkg" in found and "meta.conf" in found, "the native repository catalogue is incomplete")
    return found


def snapshot(archive: Path, record: Path, archive_hash: str, record_hash: str, staging: Path,
             repository: str = LINE.optional.repository, schema: str = LINE.optional.schema, label: str = "Optional") -> list:
    publish.require(all(publish.HEX.fullmatch(d) for d in (archive_hash, record_hash)), "invalid signing job checksum")
    publish.require(publish.sha256(archive) == archive_hash and publish.sha256(record) == record_hash,
                    f"the {label} handoff differs from the signing job checksums")
    inventory = publish.load(record)
    publish.require(inventory.get("repository") == repository, f"unexpected repository in {label} build record")
    expected = {}
    for entry in inventory["packages"]:
        name = entry["file"]
        publish.require(isinstance(name, str) and PACKAGE.fullmatch(name) and name not in expected
                        and isinstance(entry["sha256"], str) and publish.HEX.fullmatch(entry["sha256"])
                        and type(entry["size"]) is int and entry["size"] > 0, f"invalid {label} package record")
        expected[name] = entry
    publish.require(expected, f"the {label} build record has no packages")
    found = members(archive, staging, label)
    publish.require(set(expected) == {n[4:] for n in found if n.startswith("All/")}, "package inventory mismatch")
    objects = []
    # Publish payloads first so package clients can never observe a signed catalogue with missing payloads.
    for name in sorted(found, key=lambda n: (not n.startswith("All/"), n == "packagesite.pkg", n)):
        path = found[name]
        digest = publish.sha256(path)
        if name.startswith("All/"):
            entry = expected[name[4:]]
            publish.require(path.stat().st_size == entry["size"] and digest == entry["sha256"],
                            f"{name} differs from the build record")
        objects.append((name, path, digest))
    # Receipt describes this exact repository; a later build with identical signed bytes gets the same receipt.
    receipt = staging / "complete.json"
    receipt.write_text(json.dumps({"schema": schema, "architecture": LINE.arch, "fingerprint": archive_hash,
                                   "files": [{"path": name, "size": path.stat().st_size, "sha256": digest}
                                             for name, path, digest in objects]}, indent=1) + "\n", encoding="utf-8", newline="\n")
    return [*objects, ("complete.json", receipt, publish.sha256(receipt))]


def verify_public(key: str, path: Path, digest: str) -> None:
    url = PUBLIC + "/" + urllib.parse.quote(key, safe="/")
    opener = urllib.request.build_opener(publish.NoRedirect)
    # The edge refuses the default Python user agent with 403.
    request = urllib.request.Request(url, headers={"User-Agent": LINE.user_agent})
    for attempt in range(1, publish.ATTEMPTS + 1):
        try:
            with opener.open(request, timeout=60) as response:
                hashed = hashlib.sha256()
                count = 0
                while chunk := response.read(1024 * 1024):
                    count += len(chunk)
                    publish.require(count <= path.stat().st_size, f"oversized response for {key}")
                    hashed.update(chunk)
                publish.require(count == path.stat().st_size and hashed.hexdigest() == digest,
                                f"public checksum differs for {key}")
            return
        except urllib.error.HTTPError as error:
            if error.code not in (404, 429, 500, 502, 503, 504) or attempt == publish.ATTEMPTS:
                raise
        except OSError:
            if attempt == publish.ATTEMPTS:
                raise
        time.sleep(attempt * attempt)


def upload(objects: list, fingerprint: str, session: publish.Session, run=publish.aws, verify=verify_public,
           root: str = ROOT) -> str:
    publish.require(publish.HEX.fullmatch(fingerprint), "invalid repository fingerprint")
    prefix = f"{root}/{fingerprint}/{LINE.arch}"
    for name, path, digest in objects:
        key = publish.put_immutable(f"{prefix}/{name}", path, digest, session, run)
        verify(key, path, digest)
    return f"{PUBLIC}/{prefix}/"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-id", required=True)
    parser.add_argument("--artifact", type=Path, required=True)
    parser.add_argument("--repository-sha256", required=True)
    parser.add_argument("--record-sha256", required=True)
    args = parser.parse_args()
    publish.require(publish.BUILD_ID.fullmatch(args.build_id), f"invalid {LINE.name} build ID")
    require_release_key(os.environ.get("OPTIONAL_RELEASE_KEY_SHA256", ""), PUBLIC_KEY)
    with tempfile.TemporaryDirectory(prefix="freesense-optional-publish.") as staging:
        objects = snapshot(args.artifact / "optional-repository.tar", args.artifact / "optional.json",
                           args.repository_sha256, args.record_sha256, Path(staging))
        url = upload(objects, args.repository_sha256, OptionalSession(dict(os.environ)))
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(f"## Verified Optional repository for {args.build_id}\n\n{url}\n")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError, tarfile.TarError, subprocess.SubprocessError) as error:
        sys.exit(f"FAIL: {error}")
