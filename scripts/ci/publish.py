#!/usr/bin/env python3
"""Upload one experimental build of the active line to the downloads bucket, with a short-lived credential from the broker.

usage: publish.py --build-id ID --installer DIR --cloud DIR --results DIR --iso-sha256 HEX --cloud-sums-sha256 HEX

DIR installer holds the ISO, cloud the cloud stage's folder (cloud/) and cloud-smoke.json, results the records of the
image job. Everything is verified against the checksums the build runner reported before a credential is asked for.

Runs only in the publish job of v2-publish.yml: the broker accepts the GitHub OIDC identity of that job and nothing
else (freesense-os-base main, docs/credential-broker.md, "2.0 publisher"). The credential may get, head and put below
v2/releases/devel/: no list, delete or multipart. Every object of a build is a conditional single-part PUT that never
replaces another; complete.json is written last, so a build without it did not finish. No channel and no package repository.

After complete.json the one mutable object, v2/releases/devel/latest.json, moves to this build: the small document the
website reads to offer the newest download (schema freesense.v2-latest/v1: build, files with checksums, source commits).
It is replaced only by a conditional PUT on the ETag that was read, and never by an older build, so two runs cannot move it
backwards. A run that finds a newer build there leaves it alone.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "build"))
import line  # noqa: E402

LINE = line.active()
BROKER = LINE.data["broker"]["url"]
AUDIENCE = LINE.data["broker"]["audience"]
ROLE = LINE.role("download")
REQUEST_SCHEMA = "fsbuild.credential-request/v1"
RESPONSE_SCHEMA = "fsbuild.temporary-r2-credentials/v1"
# What the broker must answer with; another bucket, endpoint or prefix is refused. None of these is a secret.
ENDPOINT = LINE.data["r2"]["endpoint"]
BUCKET = LINE.data["r2"]["bucket_downloads"]
PREFIX = LINE.prefix
RELEASES = f"{PREFIX}/releases/devel"
PUBLIC = LINE.data["r2"]["host_downloads"]
BUILD_ID = LINE.build_id_pattern
HEX = re.compile(r"[0-9a-f]{64}")
# One conditional PutObject: R2 takes at most 5 GiB minus 5 MiB.
MAX_OBJECT = 5 * 1024 ** 3 - 5 * 1024 ** 2
CACHE = "public, max-age=31536000, immutable"
LATEST = f"{RELEASES}/latest.json"
LATEST_SCHEMA = f"freesense.{PREFIX}-latest/v1"
LATEST_CACHE = "public, max-age=60"
ORDER = re.compile(r"(\d+)\.(\d+)\.(\d+)-dev\.(\d{8})\.(\d+)")
COMMIT = re.compile(r"[0-9a-f]{40}")
# sources.json of the check job (scripts/ci/change_list.py) by checkout name, and the public name of each repository.
# The builder itself is checked out under the build checkout name (line.json workspace.build_checkout).
SOURCES = {"freesense": "freesense", "freesense-system-ports": "freesense-system-ports",
           "freesense-packages": "freesense-packages", LINE.workspace.build_checkout: "freesense-builder"}
# A session lasts 30 minutes: a new one is asked for before a transfer that would start with less than this left.
RENEW_WITHIN = timedelta(minutes=12)
ATTEMPTS = 4
FILESYSTEMS, FORMATS = ("ufs", "zfs"), ("raw", "qcow2", "vmdk")
TYPES = {".iso": "application/x-iso9660-image", ".xz": "application/x-xz", ".json": "application/json",
         ".md": "text/markdown; charset=utf-8"}


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def require(condition, message: str) -> None:
    if not condition:
        raise ValueError(message)


def verified_iso(build_id: str, installer: Path, results: Path, expected: str) -> tuple[Path, dict]:
    images = sorted(installer.rglob("*.iso"))
    require([path.name for path in images] == [f"FreeSense-{build_id}-{LINE.arch}.iso"], "the installer artifact does not hold this build's ISO")
    manifest = load(results / "iso/manifest.json")
    require(manifest.get("build_id") == build_id and manifest.get("iso") == images[0].name, "the installer manifest is of another build")
    require(manifest.get("repository_signed") is True, "only an installer from a signed repository is published")
    smoke = load(results / "smoke.json")
    digest = sha256(images[0])
    require(digest == expected == manifest.get("sha256") == smoke.get("sha256") and smoke.get("result") == "passed",
            "the ISO is not the one the build runner made and tested")
    return images[0], manifest


def verified_cloud(build_id: str, cloud: Path, expected: str) -> tuple[list[tuple[Path, dict]], dict]:
    folder = cloud / "cloud"
    sums = folder / "SHA256SUMS"
    require(sha256(sums) == expected, "the cloud checksum list is not the one the build runner made")
    manifest = load(folder / "manifest.json")
    require(manifest.get("build_id") == build_id, "the cloud manifest is of another build")
    require(manifest.get("repository_signed") is True, "only images from a signed build are published")
    listed = dict(line.split("  ", 1)[::-1] for line in sums.read_text(encoding="utf-8").splitlines())
    names = {f"FreeSense-{build_id}-{LINE.arch}-{filesystem}.{form}.xz" for filesystem in FILESYSTEMS for form in FORMATS}
    require(set(listed) == names == {entry["file"] for entry in manifest.get("files", [])}, "the cloud image set is not complete")
    smoke = load(cloud / "cloud-smoke.json")
    tested = {entry["file"]: entry["sha256"] for entry in smoke.get("images", [])}
    require(smoke.get("result") == "passed" and tested == listed, "the cloud images are not the ones that were tested")
    files = []
    for entry in manifest["files"]:
        path = folder / entry["file"]
        require(path.is_file() and sha256(path) == listed[entry["file"]] == entry["sha256"], f"{entry['file']} differs from its checksum")
        files.append((path, entry))
    return files, manifest


def release(build_id: str, installer: Path, cloud: Path, results: Path, iso_sha256: str, sums_sha256: str,
            staging: Path) -> list[tuple[str, Path, str]]:
    """The objects of a release as (name, file, sha256), in upload order; complete.json is last."""
    require(BUILD_ID.fullmatch(build_id), f"the build ID is not X.Y.Z-dev.YYYYMMDD.N of the {LINE.name} line")
    require(HEX.fullmatch(iso_sha256) and HEX.fullmatch(sums_sha256), "the build runner's checksums are missing")
    iso, iso_manifest = verified_iso(build_id, installer, results, iso_sha256)
    images, cloud_manifest = verified_cloud(build_id, cloud, sums_sha256)
    changes = results / "CHANGES.md"
    require(changes.is_file(), "CHANGES.md is missing")
    sources(results, build_id)
    files = [(path, entry["sha256"]) for path, entry in images] + [(iso, iso_sha256)]
    listing = [{"file": iso.name, "kind": "installer", "format": "iso", "sha256": iso_sha256, "size": iso.stat().st_size}]
    listing += [{"file": entry["file"], "kind": "cloud", "filesystem": entry["filesystem"], "format": entry["format"],
                 "compression": entry["compression"], "sha256": entry["sha256"], "size": path.stat().st_size}
                for path, entry in images]
    sums = staging / "SHA256SUMS"
    sums.write_text("".join(f"{entry['sha256']}  {entry['file']}\n" for entry in listing), encoding="utf-8", newline="\n")
    manifest = staging / "manifest.json"
    manifest.write_text(json.dumps({"schema": LINE.schema("release"), "build_id": build_id, "line": LINE.name,
                                    "experimental": True, "channel": None, "files": listing, "installer": iso_manifest,
                                    "cloud": cloud_manifest}, indent=1) + "\n", encoding="utf-8", newline="\n")
    files += [(path, sha256(path)) for path in (sums, changes, manifest)]
    complete = staging / "complete.json"
    complete.write_text(json.dumps({"schema": LINE.schema("complete"), "build_id": build_id,
                                    "objects": [{"file": path.name, "sha256": digest, "size": path.stat().st_size}
                                                for path, digest in files]}, indent=1) + "\n", encoding="utf-8", newline="\n")
    files.append((complete, sha256(complete)))
    for path, _ in files:
        require(path.stat().st_size <= MAX_OBJECT, f"{path.name} is larger than one object can be")
    return [(path.name, path, digest) for path, digest in files]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


def fetch(request: urllib.request.Request) -> tuple[int, bytes]:
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=30) as response:
            return response.status, response.read(65537)
    except urllib.error.HTTPError as error:
        return error.code, b""


def aws(arguments: list[str], environment: dict) -> tuple[int, str]:
    result = subprocess.run(["aws", *arguments], env={**os.environ, **environment}, capture_output=True, text=True, timeout=1500)
    return result.returncode, result.stdout if result.returncode == 0 else result.stderr


def request_json(request: urllib.request.Request, what: str, fetcher, pause=time.sleep) -> dict:
    for attempt in range(1, ATTEMPTS + 1):
        try:
            status, body = fetcher(request)
        except OSError as error:
            status, body = 0, str(type(error).__name__).encode()
        if status == 200:
            require(len(body) <= 65536, f"{what}: the answer is too large")
            return json.loads(body)
        if status not in (0, 429, 500, 502, 503, 504) or attempt == ATTEMPTS:
            raise ValueError(f"{what} answered {status}")
        pause(attempt * attempt)
    raise AssertionError("unreachable")


class Session:
    """The temporary credential. It stays in this process and the aws commands it starts."""

    role = ROLE
    bucket = BUCKET
    prefix = PREFIX

    def __init__(self, environment: dict, fetcher=fetch, now=lambda: datetime.now(timezone.utc), say=print):
        self.environment, self.fetcher, self.now, self.say = environment, fetcher, now, say
        self.values, self.expires = None, None

    def credentials(self) -> dict:
        if self.values is None or self.expires - self.now() < RENEW_WITHIN:
            self.acquire()
        return self.values

    def acquire(self) -> None:
        url = self.environment.get("ACTIONS_ID_TOKEN_REQUEST_URL", "")
        token = self.environment.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "")
        require(url.startswith("https://") and token, "this job has no OIDC identity (id-token: write, in GitHub Actions)")
        separator = "&" if "?" in url else "?"
        identity = request_json(urllib.request.Request(url + separator + "audience=" + urllib.parse.quote(AUDIENCE, safe=""),
                                                       headers={"Authorization": f"Bearer {token}"}),
                                "the GitHub OIDC endpoint", self.fetcher)["value"]
        answer = request_json(urllib.request.Request(
            BROKER, data=json.dumps({"schema_version": REQUEST_SCHEMA, "role": self.role}).encode(), method="POST",
            headers={"Authorization": f"Bearer {identity}", "Content-Type": "application/json", "Accept": "application/json",
                     "User-Agent": LINE.user_agent}), "the credential broker", self.fetcher)
        # Mask before anything else can print them.
        for name in ("access_key_id", "secret_access_key", "session_token"):
            require(isinstance(answer.get(name), str) and answer[name] and "\n" not in answer[name], f"the broker answer has no {name}")
            self.say(f"::add-mask::{answer[name]}")
        for name, wanted in (("schema_version", RESPONSE_SCHEMA), ("endpoint", ENDPOINT), ("bucket", self.bucket), ("prefix", self.prefix),
                             ("region", "auto")):
            require(answer.get(name) == wanted, f"the broker answered with another {name}")
        expires = datetime.fromisoformat(str(answer.get("expires_at")).replace("Z", "+00:00"))
        require(timedelta(minutes=5) < expires - self.now() <= timedelta(hours=24), "the credential's lifetime is not usable")
        self.expires = expires
        self.values = {"AWS_ACCESS_KEY_ID": answer["access_key_id"], "AWS_SECRET_ACCESS_KEY": answer["secret_access_key"],
                       "AWS_SESSION_TOKEN": answer["session_token"], "AWS_REGION": "auto", "AWS_DEFAULT_REGION": "auto",
                       "AWS_REQUEST_CHECKSUM_CALCULATION": "when_required", "AWS_RESPONSE_CHECKSUM_VALIDATION": "when_required"}


def head(key: str, session: Session, run) -> dict | None:
    status, output = run(["s3api", "head-object", "--bucket", session.bucket, "--key", key, "--endpoint-url", ENDPOINT],
                         session.credentials())
    return json.loads(output) if status == 0 else None


def same(found: dict, path: Path, digest: str) -> bool:
    return found.get("ContentLength") == path.stat().st_size and found.get("Metadata", {}).get("sha256") == digest


def upload(build_id: str, objects: list, session: Session, run=aws, say=print) -> list[str]:
    """Put each object that is not there yet. An object with other content is never replaced."""
    for name, _, _ in objects:
        require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name), f"unexpected object name {name}")
    return [put_immutable(f"{RELEASES}/{build_id}/{name}", path, digest, session, run, say)
            for name, path, digest in objects]


def put_immutable(key: str, path: Path, digest: str, session: Session, run=aws, say=print) -> str:
    """One conditional PUT, also when a prior attempt finished without acknowledging the upload."""
    found = head(key, session, run)
    if found is not None:
        require(same(found, path, digest), f"{key} exists with other content; nothing is replaced")
        say(f"already there: {key}")
        return key
    status, output = run(["s3api", "put-object", "--bucket", session.bucket, "--key", key, "--body", str(path),
                     "--endpoint-url", ENDPOINT, "--if-none-match", "*", "--cache-control", CACHE,
                     "--content-type", TYPES.get(path.suffix, "application/octet-stream"),
                     "--metadata", f"sha256={digest}"], session.credentials())
    found = head(key, session, run)
    require(found is not None and same(found, path, digest), f"uploading {key} failed (status {status}): {output.strip()[-300:]}")
    say(f"uploaded: {key}")
    return key


def sources(results: Path, build_id: str) -> dict:
    """The source commits of the build, by public repository name, from the check job's sources.json."""
    path = results / "sources.json"
    require(path.is_file(), "sources.json is missing")
    record = load(path)
    require(record.get("build_id") == build_id, "sources.json belongs to another build")
    found = record.get("repositories") or {}
    require(all(isinstance(found.get(name), str) and COMMIT.fullmatch(found[name]) for name in SOURCES),
            f"sources.json does not name a commit for each of {', '.join(sorted(SOURCES))}")
    return {public: found[name] for name, public in SOURCES.items()}


def order(build_id: str) -> tuple | None:
    match = ORDER.fullmatch(build_id) if isinstance(build_id, str) else None
    return tuple(int(part) for part in match.groups()) if match else None


def latest_document(build_id: str, manifest: Path, results: Path, now: datetime) -> dict:
    """The pointer to this build: what the website offers, without having to list the bucket."""
    record = load(manifest)
    require(record.get("build_id") == build_id, "the manifest belongs to another build")
    base = f"{PUBLIC}/{RELEASES}/{build_id}/"
    files = [{**entry, "url": base + entry["file"]} for entry in record["files"]]
    return {"schema": LATEST_SCHEMA, "build_id": build_id, "line": LINE.name,
            "published_at": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "architecture": "amd64", "support_tier": "development", "experimental": True, "url": base,
            "checksums_url": base + "SHA256SUMS", "changes_url": base + "CHANGES.md", "manifest_url": base + "manifest.json",
            "files": files, "sources": sources(results, build_id)}


def move_latest(document: dict, staging: Path, session: Session, run=aws, say=print) -> bool:
    """Point latest.json at this build unless it already names this or a newer one. True when it was moved."""
    require(order(document["build_id"]) is not None, "the build ID cannot be ordered")
    path = staging / "latest.json"
    path.write_text(json.dumps(document, indent=1) + "\n", encoding="utf-8", newline="\n")
    digest = sha256(path)
    stored_path = staging / "latest.stored.json"
    status, output = run(["s3api", "get-object", "--bucket", session.bucket, "--key", LATEST, "--endpoint-url", ENDPOINT,
                          str(stored_path)], session.credentials())
    if status == 0:
        etag = json.loads(output).get("ETag")
        require(isinstance(etag, str) and etag, "latest.json has no ETag")
        try:
            stored = order(json.loads(stored_path.read_text(encoding="utf-8")).get("build_id"))
        except (ValueError, AttributeError):
            stored = None
        if stored is not None and stored > order(document["build_id"]):
            say("latest.json already names a newer build; left as it is")
            return False
        if stored == order(document["build_id"]):
            found = head(LATEST, session, run)
            if found is not None and same(found, path, digest):
                say("latest.json already names this build")
                return False
        condition = ["--if-match", etag]
    elif "NoSuchKey" in output or "(404)" in output:
        condition = ["--if-none-match", "*"]
    else:
        raise ValueError(f"reading latest.json failed (status {status}): {output.strip()[-300:]}")
    status, output = run(["s3api", "put-object", "--bucket", session.bucket, "--key", LATEST, "--body", str(path),
                          "--endpoint-url", ENDPOINT, *condition, "--cache-control", LATEST_CACHE,
                          "--content-type", "application/json", "--metadata", f"sha256={digest}"], session.credentials())
    found = head(LATEST, session, run)
    require(status == 0 and found is not None and same(found, path, digest),
            f"moving latest.json failed (status {status}); another run may have moved it: {output.strip()[-300:]}")
    say(f"moved: {LATEST} -> {document['build_id']}")
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--build-id", required=True)
    parser.add_argument("--installer", type=Path, required=True)
    parser.add_argument("--cloud", type=Path, required=True)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--iso-sha256", required=True)
    parser.add_argument("--cloud-sums-sha256", required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="freesense-publish.") as staging:
        objects = release(args.build_id, args.installer, args.cloud, args.results, args.iso_sha256, args.cloud_sums_sha256,
                          Path(staging))
        session = Session(dict(os.environ))
        keys = upload(args.build_id, objects, session)
        document = latest_document(args.build_id, Path(staging) / "manifest.json", args.results, datetime.now(timezone.utc))
        moved = move_latest(document, Path(staging), session)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(f"## Experimental {LINE.name} build {args.build_id}\n\n" + "".join(f"- {PUBLIC}/{key}\n" for key in keys)
                         + f"\n{PUBLIC}/{LATEST} {'now names this build' if moved else 'was not moved'}.\n")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(f"FAIL: {error}")
