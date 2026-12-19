#!/usr/bin/env python3
"""Keep the pinned FreeBSD base package set in our own R2 and propose the next pin (2.0 only).

usage: pin_mirror.py plan     --lock lines/<line>/lock.json --work DIR [--output DIR]
       pin_mirror.py mirror   --lock lines/<line>/lock.json --work DIR          (needs the broker credential; only v2-pin.yml)
       pin_mirror.py image    --lock lines/<line>/lock.json --work DIR --image FILE.qcow2.xz --output DIR   (broker credential)
       pin_mirror.py apply    --lock lines/<line>/lock.json --work DIR --proposal DIR
       pin_mirror.py records  --lock lines/<line>/lock.json --work DIR --repository DIR --record FILE --output DIR
                                                                 (farm key in FARM_KEY_B64; only the sign-farm job)
       pin_mirror.py farm     --lock lines/<line>/lock.json --work DIR --repository DIR --records DIR --output DIR
                                                                 (broker credential)
       pin_mirror.py propose  --lock lines/<line>/lock.json --work DIR --proposal DIR --output DIR
       pin_mirror.py due      --lock lines/<line>/lock.json --work DIR          (no credential; only reads the mirror)

`plan` reads FreeBSD's base_weekly catalogue, verifies its signature, and says whether it is newer than the set the lock
pins (and whether our mirror already holds it). Nothing newer is not a failure: the pin stays.
`mirror` downloads the packages of the appliance base of a newer set, checks each against the catalogue, and writes them
once to sets/<set>/ (conditional PUT, nothing is replaced), then pin.json, then moves current.json and index.json and
deletes the sets older than the newest PIN_KEEP (build/pinset.py) - under pin/freebsd-16-amd64/sets/ only, never the set the lock
pins, and nothing else in R2. `propose` writes what lock.json and base-provides.json should become; a person commits it to
the 2.0 branch (CI checks it like every change) - this workflow never pushes and never starts a build.

`due` says whether the scheduled renewal (v2-pin-renew.yml) starts v2-pin.yml: the pin lasts farm.pin_days of line.json
(30) from the run that pinned it (current.json `pinned_at`, written by `mirror`). A run of v2-pin.yml started by hand renews
the pin at once, and the days start again from that run.

The parts of a proposal are fragments: lock-base.json (freebsd_base, freebsd_source) and base-provides.json from `plan` when a
newer set exists, lock-ports.json (ports_source: freebsd-ports main now) from `plan` always, lock-image.json (builder_image)
from `image`, lock-farm.json (packages) from `farm`. `apply` writes them into the lock of a job's checkout, so the jobs after
`plan` build with the proposed pin; `propose` joins them into lock-proposal.json.
`records` (in the signing job, beside build/sign-repo) writes the signed records of a farm run (build/farm.py): <id>/farm.json,
runs/<UTC time>.json, latest-run.json and, for a complete run, current.json, each with its Ed25519 signature (.sig) made with
the farm key; the sequence is one more than the newest live record's. `farm` verifies them again, writes the farm repository
once to sets/<set>/packages/<id>/ (id: the start of its catalogue's sha256), then farm.json and the run record, then moves
latest-run.json and current.json (only if no other run moved them since the signing job read them), then index.json, and
deletes the farms of the set older than the newest `farm.keep` of line.json, never the ones the pointers name. A failed farm
run is published too, as status partial: the next run continues from it, a build never takes it. Pruning a whole set
deletes its farms and records too.

The credential is the broker's role v2-mirror-writer (docs/credential-broker.md), issued to v2-pin.yml dispatched on the 2.0 branch.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import argparse
from datetime import datetime, timedelta, timezone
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
import farm  # noqa: E402
import pinset  # noqa: E402
import publish  # noqa: E402
import record_base  # noqa: E402
import source  # noqa: E402

LINE = publish.LINE
ROLE = LINE.role("mirror")
BUCKET = LINE.data["r2"]["bucket_pkg"]
KEY_PREFIX = LINE.data["r2"]["pin_prefix"].split("/")[0]
SETS = f"{pinset.PREFIX}/sets"
STAGING = f"{pinset.PREFIX}/staging"
ATTEMPTS = 4
GITHUB = "https://api.github.com/repos/freebsd/freebsd-src"
PORTS_GITHUB = "https://api.github.com/repos/freebsd/freebsd-ports"
FARM_KEEP = LINE.data["farm"]["keep"]
PIN_DAYS = LINE.data["farm"]["pin_days"]
FRAGMENTS = ("lock-base.json", "lock-ports.json", "lock-image.json", "lock-farm.json")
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
    """The pointer objects (the pin's current.json and index.json, a farm's pointers and their signatures) are the only ones
    that change after they are written."""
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


def clear_staging(identifier: str, session: PinSession, run=publish.aws) -> int:
    """Delete the staged packages of a base set (build/stage.py): after its farm is complete, or with the set."""
    if not re.fullmatch(r"[0-9]{14}", identifier):
        raise ValueError(f"unexpected base set {identifier!r}")
    below = f"{STAGING}/{identifier}/"
    status, text = run(["s3api", "list-objects-v2", "--bucket", BUCKET, "--prefix", below, "--endpoint-url", publish.ENDPOINT],
                       session.credentials())
    if status:
        raise ValueError(f"listing {below} failed: {text.strip()[-300:]}")
    keys = [item["Key"] for item in (json.loads(text) if text.strip() else {}).get("Contents") or []]
    if any(not key.startswith(below) or ".." in key for key in keys):
        raise ValueError(f"the listing of {below} names another key")
    for start in range(0, len(keys), 1000):
        batch = {"Objects": [{"Key": key} for key in keys[start:start + 1000]], "Quiet": True}
        status, text = run(["s3api", "delete-objects", "--bucket", BUCKET, "--delete", json.dumps(batch), "--endpoint-url",
                            publish.ENDPOINT], session.credentials())
        if status:
            raise ValueError(f"deleting below {below} failed: {text.strip()[-300:]}")
    return len(keys)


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


def pinned_at(current: dict) -> datetime:
    """When the mirror's current set was pinned: its pinned_at, or for a pointer written before that field existed, the set
    id (the time of FreeBSD's newest package, a little before the run that pinned it)."""
    if "pinned_at" in current:
        return datetime.strptime(current["pinned_at"], farm.TIME).replace(tzinfo=timezone.utc)
    if not pinset.SET_ID.fullmatch(str(current.get("set", ""))):
        raise ValueError("the mirror's current.json names no set")
    return datetime.strptime(current["set"], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)


def renewal_due(current: dict | None, now: datetime, days: int = PIN_DAYS) -> tuple[bool, str]:
    """(due, why) for the scheduled renewal: the pin stays `days` days (farm.pin_days of line.json) from the run that
    pinned it. A run started by hand renews at once and starts the days again; pure, so a test needs no network."""
    if not current:
        return True, "the mirror has no current set yet"
    since = pinned_at(current)
    age = now - since
    if age.days >= days:
        return True, f"set {current['set']} was pinned {age.days} days ago ({farm.stamp(since)}), the pin lasts {days}"
    return False, (f"set {current['set']} was pinned {age.days} days ago ({farm.stamp(since)}); the pin lasts {days} days, "
                   f"the scheduled renewal starts on {(since + timedelta(days=days)).strftime('%Y-%m-%d')}")


def set_pin_url(lock_entry: dict, identifier: str) -> str:
    return f"{lock_entry['mirror']}/sets/{identifier}/pin.json"


def renew(lock: dict, archive: Path, entries: list[dict], fingerprint: str, work: Path, session: PinSession, held: list[str],
          fetch=download, run=publish.aws, reader=public_json, now: datetime | None = None) -> list[str]:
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
    pointer = {"schema": "freesense.base-pin-current/v1", "set": max(kept),
               "pinned_at": farm.stamp(now or datetime.now(timezone.utc))}
    put_replace(f"{pinset.PREFIX}/current.json", (json.dumps(pointer, indent=1) + "\n").encode(), session, run)
    lines.append(f"- current is {max(kept)}; the sets kept: {', '.join(sorted(kept, reverse=True))}")
    for old in doomed:
        old_description = read_description(old, entry, reader)
        farms = farm_ids(entry, old, reader)
        for identifier in farms:
            delete_farm(entry, old, identifier, session, run, reader)
        delete_farm_records(entry, old, session, run, reader)
        clear_staging(old, session, run)
        if farms:
            delete(key_of(old, "packages/index.json"), session, run)
        for item in old_description["files"]:
            delete(key_of(old, item["path"]), session, run)
        delete(key_of(old, "pin.json"), session, run)
        lines.append(f"- pruned set {old} ({len(old_description['files'])} files, {len(farms)} farm(s))")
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


def base_fragment(lock: dict, archive: Path, entries: list[dict], fingerprint: str, destination: Path, fetch_json=github_json) -> list[str]:
    """lock-base.json (freebsd_base set fields, freebsd_source) and base-provides.json for a newer set."""
    identifier = pinset.set_id(entries)
    commit, osversion = snapshot_commit(entries, fetch_json)
    destination.mkdir(parents=True, exist_ok=True)
    fields = {"freebsd_base": {"set": identifier, "version": f"{lock['freebsd_base']['version'].split('.')[0]}.snap{identifier}", "catalogue_sha256": source.sha256(archive),
                               "key_sha256": fingerprint},
              "freebsd_source": {"commit": commit, "osversion": osversion}}
    (destination / "lock-base.json").write_text(json.dumps(fields, indent=1) + "\n", encoding="utf-8", newline="\n")
    provides = {"comment": "Written by record_base.py from the pinned base package set (lock.json freebsd_base).",
                "freebsd_commit": commit, "base_catalogue_sha256": fields["freebsd_base"]["catalogue_sha256"], "set": identifier,
                "packages": record_base.record(entries)}
    (destination / "base-provides.json").write_text(json.dumps(provides, indent=1) + "\n", encoding="utf-8", newline="\n")
    return [f"- proposed pin: set {identifier}, freebsd-src {commit[:12]} (__FreeBSD_version {osversion}), {len(provides['packages'])} packages"]


def ports_fragment(destination: Path, fetch_json=github_json) -> str:
    """lock-ports.json: the newest freebsd-ports main commit, the tree the farm builds from."""
    commit = fetch_json(f"{PORTS_GITHUB}/commits/main")["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError(f"freebsd-ports main is not a commit: {commit!r}")
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "lock-ports.json").write_text(json.dumps({"ports_source": {"commit": commit}}, indent=1) + "\n",
                                                 encoding="utf-8", newline="\n")
    return commit


def merged(lock: dict, proposal: Path) -> dict:
    """The lock with every fragment of the proposal written into it, section by section."""
    lock = json.loads(json.dumps(lock))
    for name in FRAGMENTS:
        path = proposal / name
        if not path.is_file():
            continue
        for section, values in json.loads(path.read_text(encoding="utf-8")).items():
            if section not in lock or not isinstance(values, dict):
                raise ValueError(f"{name}: {section} is not a section of the lock")
            if section == "packages":
                lock[section] = dict(values)
            else:
                lock[section].update(values)
    return lock


def apply(lock_path: Path, proposal: Path) -> list[str]:
    """Write the proposal into a job's checkout: the lock and, with a newer set, base-provides.json."""
    lock = merged(json.loads(lock_path.read_text(encoding="utf-8")), proposal)
    lock_path.write_text(json.dumps(lock, indent="\t") + "\n", encoding="utf-8", newline="\n")
    applied = [name for name in FRAGMENTS if (proposal / name).is_file()]
    if (proposal / "base-provides.json").is_file():
        (lock_path.parent / "base-provides.json").write_bytes((proposal / "base-provides.json").read_bytes())
        applied.append("base-provides.json")
    return [f"- applied {', '.join(applied) or 'nothing'}"]


def farm_index_key(identifier: str) -> str:
    return key_of(identifier, "packages/index.json")


def farm_ids(lock_entry: dict, identifier: str, reader=public_json) -> list[str]:
    found = reader(f"{lock_entry['mirror']}/sets/{identifier}/packages/index.json")
    ids = found.get("farms", []) if found else []
    if any(not re.fullmatch(r"[0-9a-f]{16}", value) for value in ids):
        raise ValueError(f"sets/{identifier}/packages/index.json names something that is not a farm id")
    return ids


def delete_farm(lock_entry: dict, identifier: str, farm_name: str, session: PinSession, run=publish.aws,
                reader=public_json) -> None:
    """Every file farm.json lists, then farm.json and its signature."""
    description = reader(f"{lock_entry['mirror']}/sets/{identifier}/packages/{farm_name}/farm.json")
    if description is None:
        return
    for item in description["files"]:
        delete(key_of(identifier, f"packages/{farm_name}/{item['path']}"), session, run)
    for name in ("farm.json", "farm.json.sig"):
        delete(key_of(identifier, f"packages/{farm_name}/{name}"), session, run)


def delete_farm_records(lock_entry: dict, identifier: str, session: PinSession, run=publish.aws, reader=public_json) -> None:
    """The run records and pointers of a set that is pruned."""
    latest = reader(f"{lock_entry['mirror']}/sets/{identifier}/packages/latest-run.json") or {}
    names = [name for name in latest.get("history", []) if re.fullmatch(r"runs/[0-9]{8}T[0-9]{6}Z\.json", name)]
    for name in [*names, "latest-run.json", "current.json"]:
        for suffix in ("", ".sig"):
            delete(key_of(identifier, f"packages/{name}{suffix}"), session, run)


def farm_files(repository: Path) -> list[tuple[str, Path, str]]:
    """(path below the farm, file, sha256): the packages and the signed catalogue files of a repository."""
    files = []
    for file in sorted(repository.rglob("*")):
        if file.is_file() and file.name != "farm.json":
            path = file.relative_to(repository).as_posix()
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+~@,-]*(/[A-Za-z0-9][A-Za-z0-9._+~@,-]*)*", path):
                raise ValueError(f"unexpected file in the farm repository: {path!r}")
            files.append((path, file, source.sha256(file)))
    if not any(path == "packagesite.pkg" for path, _, _ in files):
        raise ValueError("the farm repository has no packagesite.pkg")
    return files


def live_sequence(lock: dict, fetch=farm.fetch_bytes, public: bytes | None = None) -> int:
    """The highest sequence of the set's live pointers (signatures verified); 0 before the first farm run."""
    found = [farm.latest_run(lock, fetch, public), farm.fetch_signed(f"{farm.packages_url(lock)}/current.json", fetch, public)]
    return max([document["sequence"] for document in found if document] + [0])


def farm_records(lock: dict, repository: Path, record: dict, signing_key, now, fetch=farm.fetch_bytes,
                 public: bytes | None = None) -> dict[str, tuple[bytes, bytes]]:
    """The signed records of one farm run: path below sets/<set>/packages/ -> (record, signature)."""
    identifier = lock["freebsd_base"]["set"]
    if record.get("status") not in farm.STATUSES:
        raise ValueError(f"the farm record has no known status: {record.get('status')!r}")
    if record.get("freebsd_base_set") != identifier:
        raise ValueError(f"the farm was built on base set {record.get('freebsd_base_set')}, the lock pins {identifier}")
    files = farm_files(repository)
    catalogue_sha256 = dict((path, digest) for path, _, digest in files)["packagesite.pkg"]
    farm_name = farm.farm_id(catalogue_sha256)
    latest = farm.latest_run(lock, fetch, public)
    sequence = live_sequence(lock, fetch, public) + 1
    run_record = farm.run_name(now)
    pointer = {"set": identifier, "sequence": sequence, "farm": farm_name, "status": record["status"],
               "catalogue_sha256": catalogue_sha256, "key_sha256": farm.key_sha256(), "built_at": record["built_at"],
               "ports_commit": record["ports_commit"], "run": run_record}
    description = {**record, **pointer, "schema": farm.RECORD_SCHEMA,
                   "files": [{"path": path, "sha256": digest, "size": file.stat().st_size} for path, file, digest in files]}
    documents = {f"{farm_name}/farm.json": description, run_record: description,
                 "latest-run.json": {**pointer, "schema": farm.LATEST_SCHEMA,
                                     "history": [run_record, *(latest or {}).get("history", [])]}}
    if record["status"] == "complete":
        documents["current.json"] = {**pointer, "schema": farm.CURRENT_SCHEMA, "expires": farm.expiry(now)}
    return {path: farm.signed(document, signing_key) for path, document in documents.items()}


def write_records(records: dict[str, tuple[bytes, bytes]], destination: Path) -> None:
    for path, (data, signature) in records.items():
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.with_name(target.name + ".sig").write_bytes(signature)


def read_records(folder: Path, public: bytes | None = None) -> dict[str, tuple[bytes, bytes, dict]]:
    """The records of the signing job, each verified again with the committed farm key."""
    found = {}
    for file in sorted(folder.rglob("*.json")):
        path = file.relative_to(folder).as_posix()
        if not re.fullmatch(r"[0-9a-f]{16}/farm\.json|runs/[0-9]{8}T[0-9]{6}Z\.json|latest-run\.json|current\.json", path):
            raise ValueError(f"unexpected farm record {path}")
        data, signature = file.read_bytes(), file.with_name(file.name + ".sig").read_bytes()
        found[path] = (data, signature, farm.verified(data, signature, path, public))
    return found


def publish_farm(lock: dict, repository: Path, records: Path, destination: Path, session: PinSession, run=publish.aws,
                 reader=public_json, fetch=farm.fetch_bytes, public: bytes | None = None) -> list[str]:
    """Upload a signed farm run: the repository and its records once, then the pointers, then the index; prune."""
    entry = lock["freebsd_base"]
    identifier = entry["set"]
    documents = read_records(records, public)
    latest = documents.get("latest-run.json")
    if not latest:
        raise ValueError("the signed records have no latest-run.json")
    pointer = latest[2]
    farm.check_pointer(pointer, lock, farm.LATEST_SCHEMA)
    files = farm_files(repository)
    if dict((path, digest) for path, _, digest in files)["packagesite.pkg"] != pointer["catalogue_sha256"]:
        raise ValueError("the signed records are for another farm repository")
    farm_name = pointer["farm"]
    if set(documents) - {f"{farm_name}/farm.json", pointer["run"], "latest-run.json", "current.json"} or \
            ("current.json" in documents) != (pointer["status"] == "complete"):
        raise ValueError("the signed records do not belong together")
    for path, file, digest in files:
        publish.put_immutable(key_of(identifier, f"packages/{farm_name}/{path}"), file, digest, session, run, say)
    with tempfile.TemporaryDirectory(prefix="freesense-farm.") as directory:
        folder = Path(directory)
        for path in (f"{farm_name}/farm.json", pointer["run"]):
            data, signature, _ = documents[path]
            for suffix, body in (("", data), (".sig", signature)):
                written = folder / "record"
                written.write_bytes(body)
                publish.put_immutable(key_of(identifier, f"packages/{path}{suffix}"), written, source.sha256(written), session, run, say)
    # The pointers move only from the state the signing job saw: a sequence is never used twice or lowered.
    if (live := live_sequence(lock, fetch, public)) != pointer["sequence"] - 1:
        raise ValueError(f"the live farm records moved to sequence {live} after these were signed; run the farm again")
    for path in ("latest-run.json", "current.json"):
        if path in documents:
            data, signature, _ = documents[path]
            put_replace(key_of(identifier, f"packages/{path}"), data, session, run)
            put_replace(key_of(identifier, f"packages/{path}.sig"), signature, session, run)
    lines = [f"- farm {farm_name} of set {identifier} ({pointer['status']}, sequence {pointer['sequence']}): {len(files)} files, "
             f"{sum(file.stat().st_size for _, file, _ in files) // (1 << 20)} MiB; record {pointer['run']}"]
    held = farm_ids(entry, identifier, reader)
    ordered = [farm_name, *[value for value in held if value != farm_name]]
    current = reader(f"{entry['mirror']}/sets/{identifier}/packages/current.json") or {}
    named = {farm_name, current.get("farm")}
    kept = [value for value in ordered if value in ordered[:FARM_KEEP] or value in named]
    put_replace(farm_index_key(identifier), (json.dumps({"schema": "freesense.farm-index/v1", "farms": kept}, indent=1) + "\n").encode(),
                session, run)
    for old in ordered:
        if old not in kept:
            delete_farm(entry, identifier, old, session, run, reader)
            lines.append(f"- pruned farm {old}")
    destination.mkdir(parents=True, exist_ok=True)
    if pointer["status"] == "complete":
        lines.append(f"- current.json names farm {farm_name} until {documents['current.json'][2]['expires']}")
        # Everything staged is in the complete farm now, or was not needed.
        lines.append(f"- cleared {clear_staging(identifier, session, run)} staged packages of set {identifier}")
        fragment = {"packages": {"farm": "current", "key_sha256": farm.key_sha256()}}
        (destination / "lock-farm.json").write_text(json.dumps(fragment, indent=1) + "\n", encoding="utf-8", newline="\n")
    return lines


def proposal_document(proposal: Path, destination: Path) -> list[str]:
    """lock-proposal.json: every fragment joined, section by section; base-provides.json beside it."""
    joined: dict = {}
    for name in FRAGMENTS:
        if (proposal / name).is_file():
            for section, values in json.loads((proposal / name).read_text(encoding="utf-8")).items():
                joined.setdefault(section, {}).update(values)
    if not joined:
        raise ValueError("the proposal has no fragment")
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "lock-proposal.json").write_text(json.dumps(joined, indent=1) + "\n", encoding="utf-8", newline="\n")
    if (proposal / "base-provides.json").is_file():
        (destination / "base-provides.json").write_bytes((proposal / "base-provides.json").read_bytes())
    return [f"- lock.json changes: {', '.join(sorted(joined))}"]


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
    parser.add_argument("command", choices=("plan", "mirror", "image", "apply", "records", "farm", "propose", "due"))
    parser.add_argument("--lock", type=Path, default=LINE.directory / "lock.json", help="default: lines/<line>/lock.json")
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--proposal", type=Path, help="apply, propose: the folder of the fragments")
    parser.add_argument("--image", type=Path, help="image: the builder image (.qcow2.xz) to upload")
    parser.add_argument("--repository", type=Path, help="farm: the signed farm repository")
    parser.add_argument("--record", type=Path, help="records: farm-record.json of build/farm-build")
    parser.add_argument("--records", type=Path, help="farm: the signed records of the sign-farm job")
    args = parser.parse_args()
    lock = json.loads(args.lock.read_text(encoding="utf-8"))
    if args.command == "apply":
        summary(apply(args.lock, args.proposal))
        return
    if args.command == "propose":
        summary([f"## {LINE.name} pin proposal", *proposal_document(args.proposal, args.output)])
        return
    if args.command == "image":
        if not args.image or not args.image.is_file() or not args.output:
            raise ValueError("image needs --image FILE.qcow2.xz and --output DIR")
        found = seed_image(lock, args.image, PinSession(dict(os.environ)))
        summary([f"## {LINE.name} builder image", "- lines/2.0/lock.json builder_image becomes (keep `url` out, the mirror is the source):",
                 "```json", json.dumps(found, indent=1), "```"])
        args.output.mkdir(parents=True, exist_ok=True)
        (args.output / "lock-image.json").write_text(json.dumps({"builder_image": found}, indent=1) + chr(10), encoding="utf-8")
        return
    if args.command == "records":
        if not args.repository or not args.record or not args.output:
            raise ValueError("records needs --repository DIR, --record FILE and --output DIR")
        import trust
        key = trust.load_signing_key(os.environ.pop("FARM_KEY_B64", ""), farm.public_key_file())
        record = json.loads(args.record.read_text(encoding="utf-8"))
        records = farm_records(lock, args.repository, record, key, datetime.now(timezone.utc))
        write_records(records, args.output)
        summary([f"## {LINE.name} farm records", *[f"- signed {path}" for path in sorted(records)]])
        return
    if args.command == "farm":
        if not args.repository or not args.records or not args.output:
            raise ValueError("farm needs --repository DIR, --records DIR and --output DIR")
        summary([f"## {LINE.name} package farm",
                 *publish_farm(lock, args.repository, args.records, args.output, PinSession(dict(os.environ)))])
        return
    entry = lock["freebsd_base"]
    if args.command == "due":
        due, why = renewal_due(public_json(f"{entry['mirror']}/current.json"), datetime.now(timezone.utc))
        output("due", str(due).lower())
        summary([f"## {LINE.name} FreeBSD base pin age", f"- {why}",
                 "- the renewal starts now" if due else "- the pin stays; a run of v2-pin.yml started by hand renews it at once"])
        return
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
    if args.command == "plan":
        destination = args.output or args.work / "proposal"
        commit = ports_fragment(destination)
        output("ports_commit", commit)
        lines.append(f"- freebsd-ports main is {commit[:12]} (the lock has {lock['ports_source']['commit'][:12]})")
    if not verdict["newer"] and not verdict["needs_mirror"]:
        lines.append("- nothing newer than the pin and the pinned set is in the mirror: the pin stays")
        summary(lines)
        return
    if not verdict["newer"] and verdict["catalogue_sha256"] != entry["catalogue_sha256"]:
        raise ValueError(f"set {entry['set']} is not in the mirror and upstream's catalogue for it has changed "
                         f"({verdict['catalogue_sha256']}); the pinned set must be supplied by a person")
    if args.command == "plan":
        lines.append("- a newer set exists" + ("; our mirror has it" if verdict["mirrored"] else "; our mirror does not have it yet"))
        if verdict["newer"]:
            lines += base_fragment(lock, archive, entries, fingerprint, args.output or args.work / "proposal")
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
    summary(lines)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(f"FAIL: {error}")
