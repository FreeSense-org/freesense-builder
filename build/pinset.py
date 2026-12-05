"""The pinned FreeBSD base package set: what FreeBSD publishes as `base_weekly`, kept in our own R2 so a build never depends
on upstream still having it.

A set is the repository catalogue (packagesite.pkg) and the package files of the appliance base. lock.json freebsd_base
names it by `set` (the newest package timestamp, 20261129114322) and `catalogue_sha256`; every package file is checked
against the checksum in that catalogue. The signature FreeBSD put into the catalogue is checked against the key
fingerprint the lock records. The mirror keeps the newest set and the two before it (PIN_KEEP): scripts/ci/pin_mirror.py.

Layout under <mirror>/ (R2 prefix pin/freebsd-16-amd64/, public through pkg2.freesense.org):
  current.json                    which set is the newest; the build never reads it, only people and the renewal
  index.json                      the retained sets, newest first
  sets/<set>/pin.json             id, catalogue sha256, key fingerprint, upstream dates, the files with sizes and checksums
  sets/<set>/packagesite.pkg      FreeBSD's catalogue as published
  sets/<set>/Hashed/<name>~<hash>.pkg   the package files, at the paths the catalogue names
Builds read sets/<set>/ by its exact path: a set is written once and never changed.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

import line
import source

# The newest set and the ones before it that the mirror keeps: one constant, used by the renewal and its checks.
PIN_KEEP = 3
PREFIX = line.active().data["r2"]["pin_prefix"]
SET_ID = re.compile(r"[0-9]{14}")
# Never on an appliance: debug symbols, 32-bit libraries, the test suite and the source tree.
LEFT_OUT = re.compile(r"-(dbg|lib32|tests)(-|$)|^FreeBSD-(set-(src|tests|lib32|.*-dbg)|src|tests)")


def members(archive: Path) -> dict[str, bytes]:
    """packagesite.yaml and its signature files out of a catalogue archive."""
    found = {}
    for name in ("packagesite.yaml", "packagesite.yaml.sig", "packagesite.yaml.pub"):
        result = subprocess.run(["tar", "-xOf", str(archive), name], capture_output=True)
        if result.returncode or not result.stdout:
            raise ValueError(f"{archive.name} has no {name}")
        found[name] = result.stdout
    return found


def rows(text: bytes) -> list[dict]:
    return [json.loads(line) for line in text.decode("utf-8").splitlines() if line.strip()]


def key_sha256(public_key: bytes) -> str:
    """The fingerprint the lock records: SHA-256 of the key file as FreeBSD ships it."""
    return hashlib.sha256(public_key).hexdigest()


def verify_signature(archive: Path) -> str:
    """Check FreeBSD's signature of the catalogue (pkg's scheme: RSA over the hex SHA-256 of packagesite.yaml) and return
    the fingerprint of the key. The key travels in the archive, so the caller compares the fingerprint with the lock's."""
    found = members(archive)
    digest = hashlib.sha256(found["packagesite.yaml"]).hexdigest().encode("ascii")
    with tempfile.TemporaryDirectory(prefix="freesense-pin.") as directory:
        folder = Path(directory)
        for name, name_file in (("packagesite.yaml.pub", "key.pub"), ("packagesite.yaml.sig", "catalogue.sig")):
            (folder / name_file).write_bytes(found[name])
        (folder / "digest").write_bytes(digest)
        result = subprocess.run(["openssl", "dgst", "-sha256", "-verify", "key.pub", "-signature", "catalogue.sig", "digest"],
                                cwd=folder, capture_output=True, text=True)
    if result.returncode:
        raise ValueError(f"the signature of {archive.name} does not verify: {(result.stdout + result.stderr).strip()[-200:]}")
    return key_sha256(found["packagesite.yaml.pub"])


def read(archive: Path, lock_entry: dict | None = None) -> list[dict]:
    """The packages of a catalogue whose signature verifies; with a lock entry its checksum and key must be the pinned ones."""
    fingerprint = verify_signature(archive)
    if lock_entry:
        if (got := source.sha256(archive)) != lock_entry["catalogue_sha256"]:
            raise ValueError(f"the base catalogue has sha256 {got}, the lock says {lock_entry['catalogue_sha256']}")
        if fingerprint != lock_entry["key_sha256"]:
            raise ValueError(f"the base catalogue is signed with key {fingerprint}, the lock records {lock_entry['key_sha256']}")
    return rows(members(archive)["packagesite.yaml"])


def set_id(entries: list[dict]) -> str:
    """The newest package timestamp of the FreeBSD- packages (16.snap20261129114322 -> 20261129114322)."""
    stamps = [found[1] for entry in entries if entry["name"].startswith("FreeBSD-")
              if (found := re.fullmatch(r"[0-9]+\.snap([0-9]{14})", entry["version"]))]
    if not stamps:
        raise ValueError("the catalogue has no FreeBSD base package with a snapshot version")
    return max(stamps)


def appliance(entries: list[dict]) -> list[dict]:
    """The packages an appliance could take (record_base.py and the mirror both use this)."""
    return [entry for entry in entries if entry["name"].startswith("FreeBSD-") and not LEFT_OUT.search(entry["name"])]


def package_path(entry: dict) -> str:
    """Hashed/FreeBSD-runtime-16.snap...~2$abcd1234.pkg: the path of the file below the repository."""
    path = entry["repopath"]
    if not re.fullmatch(r"(\./)?[A-Za-z0-9][A-Za-z0-9._+~$-]*(/[A-Za-z0-9][A-Za-z0-9._+~$-]*)*\.pkg", path) or ".." in path:
        raise ValueError(f"unexpected package path {path!r}")
    return path.removeprefix("./")


def set_url(lock_entry: dict, path: str) -> str:
    return f"{lock_entry['mirror']}/sets/{lock_entry['set']}/{path}"


def upstream_url(lock_entry: dict, path: str) -> str:
    return f"{lock_entry['repository']}/{path}"


def urls(lock_entry: dict, path: str) -> list[str]:
    """Our mirror first, then FreeBSD; the checksum decides whether a copy is the pinned one."""
    return [set_url(lock_entry, path), upstream_url(lock_entry, path)]


def retained(ids: list[str], keep: int = PIN_KEEP) -> list[str]:
    """The newest `keep` set ids, newest first."""
    for value in ids:
        if not SET_ID.fullmatch(value):
            raise ValueError(f"not a set id: {value!r}")
    return sorted(set(ids), reverse=True)[:keep]


def pin_is_kept(lock_set: str, ids: list[str], keep: int = PIN_KEEP) -> bool:
    """The set the lock names is always one of the newest `keep` the mirror holds."""
    return lock_set in retained(ids, keep)
