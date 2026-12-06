#!/usr/bin/env python3
"""Keep the pinned FreeBSD base package set in our own R2 and propose the next pin (2.0 only).

usage: pin_mirror.py plan     --lock lines/<line>/lock.json --work DIR
       pin_mirror.py mirror   --lock lines/<line>/lock.json --work DIR          (needs the broker credential; only v2-pin.yml)
       pin_mirror.py propose  --lock lines/<line>/lock.json --work DIR --output DIR
       pin_mirror.py image    --lock lines/<line>/lock.json --work DIR --image FILE.qcow2.xz   (needs the broker credential)

`plan` reads FreeBSD's base_weekly catalogue, verifies its signature, and says whether it is newer than the set the lock
pins (and whether our mirror already holds it). Nothing newer is not a failure: the pin stays.
`mirror` downloads the packages of the appliance base of a newer set, checks each against the catalogue, and writes them
once to sets/<set>/ (conditional PUT, nothing is replaced), then pin.json, then moves current.json and index.json and
deletes the sets older than the newest PIN_KEEP (build/pinset.py) - under pin/freebsd-16-amd64/sets/ only, never the set the lock
pins, and nothing else in R2. `propose` writes what lock.json and base-provides.json should become; a person commits it to
the 2.0 branch (CI checks it like every change) - this workflow never pushes and never starts a build.

The credential is the broker's role v2-mirror-writer (docs/credential-broker.md), issued to v2-pin.yml dispatched on the 2.0 branch.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "build"))
import pinset  # noqa: E402
import publish  # noqa: E402
import record_base  # noqa: E402
import source  # noqa: E402

LINE = publish.LINE
ROLE = LINE.role("mirror")
BUCKET = LINE.data["r2"]["bucket_pkg"]
KEY_PREFIX = LINE.data["r2"]["pin_prefix"].split("/")[0]
SETS = f"{pinset.PREFIX}/sets"
ATTEMPTS = 4
GITHUB = "https://api.github.com/repos/freebsd/freebsd-src"
STAMP = re.compile(r"[0-9]+\.snap([0-9]{14})")


class PinSession(publish.Session):
    role = ROLE
    bucket = BUCKET
    prefix = KEY_PREFIX


def say(message: str) -> None:
    print(message, flush=True)


def summary(lines: list[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    text = "\n".join(lines) + "\n"
    if path:
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(text)
    say(text)


def output(name: str, value: str) -> None:
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(f"{name}={value}\n")


def request(url: str) -> urllib.request.Request:
    """Our public hosts refuse the default Python user agent."""
    return urllib.request.Request(url, headers={"User-Agent": "freesense-pin"})


def download(url: str, destination: Path, pause=time.sleep) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(request(url), timeout=120) as response, destination.open("wb") as stream:
                while block := response.read(1 << 20):
                    stream.write(block)
            return destination
        except urllib.error.HTTPError as error:
            if error.code in (404, 403) or attempt == ATTEMPTS:
                raise ValueError(f"{url} answered {error.code}") from error
        except OSError as error:
            if attempt == ATTEMPTS:
                raise ValueError(f"{url}: {error}") from error
        pause(attempt * attempt)
    raise AssertionError("unreachable")


def public_json(url: str) -> dict | None:
    """A small JSON object of our mirror, or None when it does not exist yet."""
    try:
        with urllib.request.urlopen(request(url), timeout=60) as response:
            return json.loads(response.read(1 << 20))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise ValueError(f"{url} answered {error.code}") from error


def mirror_ids(lock_entry: dict, reader=public_json) -> list[str]:
    found = reader(f"{lock_entry['mirror']}/index.json")
    return pinset.retained(found["sets"]) if found else []


def upstream(lock_entry: dict, work: Path, fetch=download) -> tuple[Path, list[dict], str]:
    """FreeBSD's current base_weekly catalogue, signature verified. A different key than the lock records is an error: the
    owner decides whether to trust it (the renewal never accepts it by itself)."""
    archive = fetch(f"{lock_entry['repository']}/packagesite.pkg", work / "upstream" / "packagesite.pkg")
    fingerprint = pinset.verify_signature(archive)
    if fingerprint != lock_entry["key_sha256"]:
        raise ValueError(f"FreeBSD signs the base catalogue with another key now ({fingerprint}); the lock records "
                         f"{lock_entry['key_sha256']}. Review the key change before pinning anything.")
    return archive, pinset.rows(pinset.members(archive)["packagesite.yaml"]), fingerprint


def decide(lock_entry: dict, entries: list[dict], archive: Path, held: list[str]) -> dict:
    """What the renewal does: pure, so a test can run it without a network."""
    newest = pinset.set_id(entries)
    return {"set": newest, "catalogue_sha256": source.sha256(archive), "pinned": lock_entry["set"],
            "newer": newest > lock_entry["set"], "mirrored": newest in held,
            # The pinned set itself is mirrored first (the first run), without proposing anything.
            "needs_mirror": newest not in held and newest >= lock_entry["set"],
            "kept_ok": pinset.pin_is_kept(lock_entry["set"], held) if held else True}


def package_files(lock_entry: dict, entries: list[dict], archive: Path, work: Path, fetch=download) -> list[tuple[str, Path, str]]:
    """(key below the set, file, sha256) of the catalogue and every appliance package; each package is checked against the
    checksum in FreeBSD's catalogue before anything is uploaded."""
    files = [("packagesite.pkg", archive, source.sha256(archive))]
    for row in sorted(pinset.appliance(entries), key=lambda entry: entry["name"]):
        path = pinset.package_path(row)
        file = fetch(pinset.upstream_url(lock_entry, path), work / "set" / path)
        if (got := source.checksum(file, row["sum"])) != row["sum"]:
            raise ValueError(f"{row['name']}: downloaded file has checksum {got}, the catalogue says {row['sum']}")
        files.append((path, file, source.sha256(file)))
    return files


def pin_json(identifier: str, lock_entry: dict, archive: Path, fingerprint: str, files: list, entries: list[dict]) -> dict:
    stamps = sorted({found[1] for entry in pinset.appliance(entries) if (found := STAMP.fullmatch(entry["version"]))})
    return {"schema": "freesense.base-pin-set/v1", "id": identifier, "repository": lock_entry["repository"],
            "catalogue_sha256": source.sha256(archive), "key_sha256": fingerprint,
            "package_stamps": {"oldest": stamps[0], "newest": stamps[-1]},
            "files": [{"path": path, "sha256": digest, "size": file.stat().st_size} for path, file, digest in files]}


def rotation(held: list[str], new: str, pinned: str, keep: int = pinset.PIN_KEEP) -> tuple[list[str], list[str], list[str]]:
    """(retained ids newest first, ids to delete, warnings) after `new` joins the mirror. The set the lock pins is never
    deleted, even when it would fall out of the newest `keep`: that is reported and the lock must move first."""
    everything = sorted({*held, new}, reverse=True)
    kept = everything[:keep]
    warnings = []
    doomed = [identifier for identifier in everything if identifier not in kept]
    if pinned in doomed:
        doomed.remove(pinned)
        kept.append(pinned)
        warnings.append(f"the lock still pins set {pinned}, which is older than the newest {keep}: it is kept; commit the new pin")
    return kept, doomed, warnings


def key_of(identifier: str, path: str) -> str:
    return f"{SETS}/{identifier}/{path}"


def put_replace(key: str, data: bytes, session: PinSession, run=publish.aws) -> None:
    """The two small pointer objects are the only ones that change after they are written."""
    with tempfile.NamedTemporaryFile(prefix="freesense-pin.", suffix=".json", delete=False) as stream:
        stream.write(data)
        name = stream.name
    try:
        status, text = run(["s3api", "put-object", "--bucket", BUCKET, "--key", key, "--body", name, "--endpoint-url", publish.ENDPOINT,
                            "--cache-control", "no-cache", "--content-type", "application/json"], session.credentials())
        if status:
            raise ValueError(f"writing {key} failed: {text.strip()[-300:]}")
    finally:
        os.unlink(name)


def delete(key: str, session: PinSession, run=publish.aws) -> None:
    if not key.startswith(SETS + "/") or ".." in key:
        raise ValueError(f"refusing to delete {key}: not below {SETS}/")
    status, text = run(["s3api", "delete-objects", "--bucket", BUCKET, "--delete", json.dumps({"Objects": [{"Key": key}], "Quiet": True}),
                        "--endpoint-url", publish.ENDPOINT], session.credentials())
    if status:
        raise ValueError(f"deleting {key} failed: {text.strip()[-300:]}")


def publish_set(identifier: str, files: list, description: dict, session: PinSession, run=publish.aws) -> None:
    """The set's files first, pin.json last: a set without pin.json did not finish and is never read."""
    for path, file, digest in files:
        publish.put_immutable(f"{pinset.PREFIX}/sets/{identifier}/{path}", file, digest, session, run, say)
    with tempfile.TemporaryDirectory(prefix="freesense-pin.") as directory:
        description_file = Path(directory) / "pin.json"
        data = (json.dumps(description, indent=1) + "\n").encode("utf-8")
        description_file.write_bytes(data)
        publish.put_immutable(key_of(identifier, "pin.json"), description_file, source.sha256(description_file), session, run, say)


def read_description(identifier: str, lock_entry: dict, reader=public_json) -> dict:
    found = reader(set_pin_url(lock_entry, identifier))
    if not found or found.get("id") != identifier:
        raise ValueError(f"set {identifier} has no pin.json in the mirror")
    return found


def set_pin_url(lock_entry: dict, identifier: str) -> str:
    return f"{lock_entry['mirror']}/sets/{identifier}/pin.json"


def renew(lock: dict, archive: Path, entries: list[dict], fingerprint: str, work: Path, session: PinSession, held: list[str],
          fetch=download, run=publish.aws, reader=public_json) -> list[str]:
    """Mirror the set, move the pointers and prune. Returns the lines for the job summary.

    The order keeps the current pin on any failure: the set's files and pin.json are written first (a set without pin.json is
    never read), index.json and current.json move only after that, and old sets are deleted only after both have moved."""
    entry = lock["freebsd_base"]
    identifier = pinset.set_id(entries)
    lines = []
    if identifier not in held:
        files = package_files(entry, entries, archive, work, fetch)
        publish_set(identifier, files, pin_json(identifier, entry, archive, fingerprint, files, entries), session, run)
        lines.append(f"- mirrored set {identifier}: {len(files)} files, {sum(file.stat().st_size for _, file, _ in files) // (1 << 20)} MiB")
    else:
        lines.append(f"- set {identifier} is already in the mirror")
    kept, doomed, warnings = rotation(held, identifier, entry["set"])
    put_replace(f"{pinset.PREFIX}/index.json", (json.dumps({"schema": "freesense.base-pin-index/v1", "sets": kept}, indent=1) + "\n").encode(),
                session, run)
    put_replace(f"{pinset.PREFIX}/current.json", (json.dumps({"schema": "freesense.base-pin-current/v1", "set": max(kept)}, indent=1) + "\n").encode(),
                session, run)
    lines.append(f"- current is {max(kept)}; the sets kept: {', '.join(sorted(kept, reverse=True))}")
    for old in doomed:
        old_description = read_description(old, entry, reader)
        for item in old_description["files"]:
            delete(key_of(old, item["path"]), session, run)
        delete(key_of(old, "pin.json"), session, run)
        lines.append(f"- pruned set {old} ({len(old_description['files'])} files)")
    lines += [f"- WARNING: {warning}" for warning in warnings]
    return lines


def snapshot_commit(entries: list[dict], fetch_json) -> tuple[str, int]:
    """The freebsd-src main commit the pinned kernel package was built from, and its __FreeBSD_version: the last commit at or
    before the kernel package's timestamp (the newest full build of the set)."""
    kernel = next(entry for entry in entries if entry["name"] == "FreeBSD-kernel-generic")
    stamp = STAMP.fullmatch(kernel["version"])[1]
    until = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}T{stamp[8:10]}:{stamp[10:12]}:{stamp[12:14]}Z"
    commit = fetch_json(f"{GITHUB}/commits?sha=main&until={until}&per_page=1")[0]["sha"]
    return commit, int(kernel["annotations"]["FreeBSD_version"])


def github_json(url: str):
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "freesense-pin"})
    if token := os.environ.get("GITHUB_TOKEN"):
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read())


def propose(lock: dict, archive: Path, entries: list[dict], fingerprint: str, destination: Path, fetch_json=github_json) -> list[str]:
    """What a commit on the 2.0 branch changes: freebsd_base set fields, freebsd_source, base-provides.json."""
    identifier = pinset.set_id(entries)
    commit, osversion = snapshot_commit(entries, fetch_json)
    destination.mkdir(parents=True, exist_ok=True)
    fields = {"freebsd_base": {"set": identifier, "version": f"{lock['freebsd_base']['version'].split('.')[0]}.snap{identifier}", "catalogue_sha256": source.sha256(archive),
                               "key_sha256": fingerprint},
              "freebsd_source": {"commit": commit, "osversion": osversion}}
    (destination / "lock-proposal.json").write_text(json.dumps(fields, indent=1) + "\n", encoding="utf-8", newline="\n")
    provides = {"comment": "Written by record_base.py from the pinned base package set (lock.json freebsd_base).",
                "freebsd_commit": commit, "base_catalogue_sha256": fields["freebsd_base"]["catalogue_sha256"], "set": identifier,
                "packages": record_base.record(entries)}
    (destination / "base-provides.json").write_text(json.dumps(provides, indent=1) + "\n", encoding="utf-8", newline="\n")
    return [f"- proposed pin: set {identifier}, freebsd-src {commit[:12]} (__FreeBSD_version {osversion}), {len(provides['packages'])} packages"]


def builder_entry(lock: dict, image: Path) -> dict:
    """The lock's builder_image entry for an image file: named for the pinned set, found by its sha256 below builder-image/."""
    digest = source.sha256(image)
    name = f"FreeSense-builder-{lock['freebsd_base']['set']}.qcow2.xz"
    return {"file": name, "sha256": digest, "size": image.stat().st_size,
            "mirror": f"{lock['freebsd_base']['mirror']}/builder-image/{digest}/{name}"}


def seed_image(lock: dict, image: Path, session: PinSession, run=publish.aws) -> dict:
    """Upload the assembled builder image once (conditional PUT, nothing is replaced) and return the entry for lock.json."""
    entry = builder_entry(lock, image)
    publish.put_immutable(f"{pinset.PREFIX}/builder-image/{entry['sha256']}/{entry['file']}", image, entry["sha256"], session, run, say)
    return entry


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("plan", "mirror", "propose", "image"))
    parser.add_argument("--lock", type=Path, default=LINE.directory / "lock.json", help="default: lines/<line>/lock.json")
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--image", type=Path, help="image: the builder image (.qcow2.xz) to upload")
    args = parser.parse_args()
    lock = json.loads(args.lock.read_text(encoding="utf-8"))
    if args.command == "image":
        if not args.image or not args.image.is_file():
            raise ValueError("image needs --image FILE.qcow2.xz")
        found = seed_image(lock, args.image, PinSession(dict(os.environ)))
        summary([f"## {LINE.name} builder image", "- lines/2.0/lock.json builder_image becomes (keep `url` out, the mirror is the source):",
                 "```json", json.dumps(found, indent=1), "```"])
        if args.output:
            args.output.mkdir(parents=True, exist_ok=True)
            (args.output / "builder-image.json").write_text(json.dumps(found, indent=1) + chr(10), encoding="utf-8")
        return
    entry = lock["freebsd_base"]
    archive, entries, fingerprint = upstream(entry, args.work)
    held = mirror_ids(entry)
    verdict = decide(entry, entries, archive, held)
    lines = [f"## {LINE.name} FreeBSD base pin", f"- pinned set {verdict['pinned']}, upstream base_weekly is {verdict['set']}, mirror holds "
             f"{', '.join(held) or 'nothing'}"]
    if not verdict["kept_ok"]:
        lines.append(f"- WARNING: the lock's set {entry['set']} is not among the newest {pinset.PIN_KEEP} of the mirror")
    output("newer", str(verdict["newer"]).lower())
    output("needs_mirror", str(verdict["needs_mirror"]).lower())
    output("set", verdict["set"])
    if not verdict["newer"] and not verdict["needs_mirror"]:
        lines.append("- nothing newer than the pin and the pinned set is in the mirror: the pin stays")
        summary(lines)
        return
    if not verdict["newer"] and verdict["catalogue_sha256"] != entry["catalogue_sha256"]:
        raise ValueError(f"set {entry['set']} is not in the mirror and upstream's catalogue for it has changed "
                         f"({verdict['catalogue_sha256']}); the pinned set must be supplied by a person")
    if args.command == "plan":
        lines.append("- a newer set exists" + ("; our mirror has it" if verdict["mirrored"] else "; our mirror does not have it yet"))
    elif args.command == "mirror":
        if not verdict["needs_mirror"]:
            lines.append("- the mirror already holds that set")
            summary(lines)
            return
        try:
            lines += renew(lock, archive, entries, fingerprint, args.work, PinSession(dict(os.environ)), held)
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            # Whatever went wrong, the pointers and the lock were not moved before the set was complete: the current pin stays.
            lines += [f"- FAILED: {error}", "- the current pin stays: current.json, index.json and lock.json were not changed"]
            summary(lines)
            raise
    elif verdict["newer"]:
        lines += propose(lock, archive, entries, fingerprint, args.output or args.work / "proposal")
    summary(lines)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(f"FAIL: {error}")
