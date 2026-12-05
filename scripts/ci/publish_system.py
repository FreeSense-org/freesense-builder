#!/usr/bin/env python3
"""Publish a 2.0 release: the Base and System layers, the signed release manifest, the trust root and the test channel;
or move the devel channel with the owner's detached signature.

usage: publish_system.py --build-id ID --artifact DIR --optional-digest HEX
                         --base-repository-sha256 HEX --base-record-sha256 HEX
                         --system-repository-sha256 HEX --system-record-sha256 HEX
       publish_system.py --promote --evidence TEXT      (environment: PROMOTE_DOCUMENT_B64, PROMOTE_SIGNATURE_B64, PROMOTE_ROLLBACK)

A build run (v2-publish-system.yml, broker role v2-system-writer) publishes to pkg2, in this order and each object
verified live: the Base layer v2/base/<digest>/amd64/ and the System layer v2/system/<digest>/amd64/ (payloads first,
complete.json last), the signed release manifest v2/releases/<build id>.json + .sig (immutable), the trust root
v2/trust/root.json + .sig when the committed trust/root.json has a higher version than the live one (its root signature is
checked first; the root key is never in CI), and last the channel `test` (v2/channels/test.json + .sig). The Optional digest
was published by the job before; its receipt must be live. Manifest and channel were signed by the sign job (the signing
key is only there); this job verifies both signatures against the committed public key and the trust root, that the
digests are those of the tars, and that the channel sequence is exactly the stored one + 1. The channel is replaced with a
conditional PUT (If-Match on the ETag that was read, If-None-Match when it does not exist). A build never names devel.

`--promote` (v2-promote.yml, broker role v2-promote-writer: v2/channels/devel.json + .sig only) takes the proposed devel
channel file and its detached Ed25519 signature that the owner made locally with scripts/promote_sign.py (the promote
private key is never in GitHub). It verifies the signature against the trust root (role promote for devel), that the
sequence is the stored one + 1, that the release is the one of the test channel (or an older release with
PROMOTE_ROLLBACK=true), that the signed manifest and every layer receipt are live, and then writes devel.json + .sig.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import argparse
import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

import publish
import publish_optional as shared
import trust

LINE = publish.LINE
COMPONENT = LINE.root
ROOT_PUBLIC = LINE.path("root_pub_path")
SIGNING_PUBLIC = shared.PUBLIC_KEY
PROMOTE_PUBLIC = LINE.path("promote_pub_path")
TRUST_ROOT = LINE.path("root_json_path")
TRUST_ROOT_KEY = LINE.key("trust", "root.json")
LAYERS = {layer.name: (LINE.layer_root(layer.name), layer.schema, layer.repository) for layer in LINE.layers}
OPTIONAL_ROOT = shared.ROOT
RECEIPTS = {name: (root, schema) for name, (root, schema, _) in LAYERS.items()}
RECEIPTS["optional"] = (OPTIONAL_ROOT, LINE.optional.schema)
CHANNELS = LINE.channels
BUILD_CHANNEL = LINE.build_channel
PROMOTE_CHANNEL = LINE.promote_channel
# The one earlier channel format a build may replace: build 35 wrote it and no device ever read it.
OLD_CHANNEL_SCHEMA = LINE.schema("old_channel")
# The channel files and root.json are read by devices on every check; the edge must revalidate them.
CHANNEL_CACHE = "no-cache"
MAX_CHANNEL = 65536
PROPOSAL_MAX_AGE = timedelta(hours=24)


def channel_key(channel: str) -> str:
    publish.require(channel in CHANNELS, f"unknown channel {channel!r}")
    return LINE.key("channels", f"{channel}.json")


class SystemSession(publish.Session):
    role = LINE.role("system")
    bucket = LINE.data["r2"]["bucket_pkg"]


class PromoteSession(publish.Session):
    role = LINE.role("promote")
    bucket = LINE.data["r2"]["bucket_pkg"]


def public_url(key: str) -> str:
    return shared.PUBLIC + "/" + urllib.parse.quote(key, safe="/")


def public_bytes(key: str, limit: int = MAX_CHANNEL, fetch=None) -> bytes:
    """A small public object through pkg2, with the publisher's user agent (the edge refuses the default one)."""
    opener = urllib.request.build_opener(publish.NoRedirect)
    request = urllib.request.Request(public_url(key), headers={"User-Agent": LINE.user_agent, "Cache-Control": "no-cache"})
    for attempt in range(1, publish.ATTEMPTS + 1):
        try:
            with (fetch or opener.open)(request, timeout=60) as response:
                body = response.read(limit + 1)
            publish.require(len(body) <= limit, f"oversized response for {key}")
            return body
        except urllib.error.HTTPError as error:
            if error.code not in (404, 429, 500, 502, 503, 504) or attempt == publish.ATTEMPTS:
                raise
        except OSError:
            if attempt == publish.ATTEMPTS:
                raise
        time.sleep(attempt * attempt)
    raise AssertionError("unreachable")


def public_optional(key: str, public=public_bytes) -> bytes | None:
    """A public object, None when it does not exist."""
    try:
        return public(key)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


def verify_receipt(kind: str, digest: str, fetch=public_bytes) -> None:
    """The repository named by a digest is complete on pkg2: its receipt is live and names exactly that digest."""
    root, schema = RECEIPTS[kind]
    publish.require(publish.HEX.fullmatch(digest), f"invalid {kind} digest")
    receipt = json.loads(fetch(f"{root}/{digest}/{LINE.arch}/complete.json", 4 * 1024 * 1024))
    publish.require(receipt.get("schema") == schema and receipt.get("fingerprint") == digest
                    and receipt.get("architecture") == LINE.arch and receipt.get("files"),
                    f"the {kind} receipt on pkg2 is not that of {digest}")


# --- stored objects (read and replace with a condition) ----------------------------------------------------------------

def read_stored(key: str, session: publish.Session, run=publish.aws) -> tuple[bytes | None, str | None]:
    """An object as stored (not through the edge) and its ETag; (None, None) when it does not exist."""
    found = publish.head(key, session, run)
    if found is None:
        return None, None
    publish.require(found.get("ContentLength", MAX_CHANNEL + 1) <= MAX_CHANNEL and found.get("ETag"), f"{key} is unusable")
    with tempfile.TemporaryDirectory(prefix="freesense-stored.") as directory:
        target = Path(directory) / "object"
        status, output = run(["s3api", "get-object", "--bucket", session.bucket, "--key", key, "--endpoint-url", publish.ENDPOINT,
                              "--if-match", found["ETag"], str(target)], session.credentials())
        publish.require(status == 0 and target.is_file(), f"reading {key} failed: {output.strip()[-200:]}")
        return target.read_bytes(), found["ETag"]


def replace_object(key: str, body: bytes, etag: str | None, session: publish.Session, run=publish.aws, public=public_bytes) -> None:
    """One conditional PUT that may replace the object that was read (If-Match) or creates it (If-None-Match)."""
    with tempfile.TemporaryDirectory(prefix="freesense-replace.") as directory:
        path = Path(directory) / "object"
        path.write_bytes(body)
        condition = ["--if-match", etag] if etag else ["--if-none-match", "*"]
        status, output = run(["s3api", "put-object", "--bucket", session.bucket, "--key", key, "--body", str(path),
                              "--endpoint-url", publish.ENDPOINT, *condition, "--cache-control", CHANNEL_CACHE,
                              "--content-type", "application/json" if key.endswith(".json") else "text/plain",
                              "--metadata", f"sha256={publish.sha256(path)}"], session.credentials())
        found = publish.head(key, session, run)
        publish.require(found is not None and publish.same(found, path, publish.sha256(path)),
                        f"writing {key} failed (status {status}): {output.strip()[-300:]}")
    publish.require(public(key) == body, f"{key} on pkg2 is not the one just written")


def replace_pair(key: str, data: bytes, signature: bytes, session: publish.Session, run=publish.aws, public=public_bytes) -> None:
    """A signed file and its .sig, the file first. A device that reads in between sees a signature that does not match,
    refuses it and reads again at its next check."""
    for name, body in ((key, data), (key + ".sig", signature)):
        _, etag = read_stored(name, session, run)
        replace_object(name, body, etag, session, run, public)


def immutable_pair(key: str, data: bytes, signature: bytes, session: publish.Session, run=publish.aws, verify=shared.verify_public) -> None:
    """An immutable file and its .sig (put once, never replaced)."""
    with tempfile.TemporaryDirectory(prefix="freesense-immutable.") as directory:
        for suffix, body in (("", data), (".sig", signature)):
            path = Path(directory) / f"object{suffix}"
            path.write_bytes(body)
            digest = publish.sha256(path)
            publish.put_immutable(key + suffix, path, digest, session, run)
            verify(key + suffix, path, digest)


# --- trust -------------------------------------------------------------------------------------------------------------

def repository_trust(now: datetime) -> dict:
    """The trust metadata committed in this repository, after the root signature and expiry checks."""
    publish.require(TRUST_ROOT.is_file() and TRUST_ROOT.with_name("root.json.sig").is_file(), "trust/root.json and its .sig are missing")
    return trust.verify_root(TRUST_ROOT.read_bytes(), TRUST_ROOT.with_name("root.json.sig").read_bytes(),
                             trust.load_public_pem(ROOT_PUBLIC), now)


def live_trust(now: datetime, public=public_bytes) -> dict | None:
    """The trust metadata on pkg2 (root signature and format checked, expiry not: the caller decides)."""
    data = public_optional(TRUST_ROOT_KEY, public)
    if data is None:
        return None
    return trust.verify_root(data, public(TRUST_ROOT_KEY + ".sig"), trust.load_public_pem(ROOT_PUBLIC), now, check_expiry=False)


def publish_root(session: publish.Session, now: datetime, run=publish.aws, public=public_bytes, say=print) -> bool:
    """Upload trust/root.json when its version is higher than the live one. The root signature is checked first."""
    document = repository_trust(now)
    data, signature = TRUST_ROOT.read_bytes(), TRUST_ROOT.with_name("root.json.sig").read_bytes()
    stored, _ = read_stored(TRUST_ROOT_KEY, session, run)
    if stored is not None:
        live = trust.parse(stored, "the live root.json")
        if live.get("version", 0) > document["version"]:
            say(f"the live trust metadata (version {live['version']}) is newer than this repository's; not replaced")
            return False
        if live.get("version") == document["version"]:
            publish.require(stored == data, "the live trust metadata has this version with other content; it is not replaced")
            say("trust metadata already live")
            return False
    replace_pair(TRUST_ROOT_KEY, data, signature, session, run, public)
    say(f"trust metadata published: version {document['version']}")
    return True


# --- a build -----------------------------------------------------------------------------------------------------------

def snapshot(layer: str, archive: Path, record: Path, archive_hash: str, record_hash: str, staging: Path) -> list:
    _, schema, repository = LAYERS[layer]
    return shared.snapshot(archive, record, archive_hash, record_hash, staging, repository=repository, schema=schema,
                           label=layer.capitalize())


def signed_release(artifact: Path, build_id: str, digests: dict, now: datetime) -> tuple[bytes, bytes, bytes, bytes, dict]:
    """Manifest and test channel from the signing job, verified: signatures, form, and agreement with this run."""
    metadata = repository_trust(now)
    manifest = (artifact / "release.json").read_bytes()
    manifest_signature = (artifact / "release.json.sig").read_bytes()
    channel = (artifact / f"{BUILD_CHANNEL}.json").read_bytes()
    channel_signature = (artifact / f"{BUILD_CHANNEL}.json.sig").read_bytes()
    document = trust.verify_manifest(manifest, manifest_signature, metadata)
    publish.require(document["id"] == build_id, "the manifest is of another build")
    for layer, digest in digests.items():
        publish.require(document[layer]["digest"] == digest, f"the manifest names another {layer} digest than this run published")
    entry = trust.verify_channel(channel, channel_signature, metadata, BUILD_CHANNEL, now)
    publish.require(entry["release"] == {"id": build_id, "manifest": trust.manifest_key(build_id), "sha256": trust.sha256_hex(manifest)},
                    "the channel does not name this release manifest")
    return manifest, manifest_signature, channel, channel_signature, entry


def update_test_channel(entry: dict, channel: bytes, signature: bytes, session: publish.Session, run=publish.aws,
                        public=public_bytes, say=print) -> bool:
    """Write the signed test channel when its sequence is the stored one + 1. True when it was written."""
    stored, _ = read_stored(channel_key(BUILD_CHANNEL), session, run)
    previous = 0
    if stored is not None:
        current = trust.parse(stored, "the stored test channel")
        if current.get("schema") == OLD_CHANNEL_SCHEMA and current.get("channel") == BUILD_CHANNEL:
            say("replacing the channel file of the earlier format")
        else:
            trust.check_channel(current, BUILD_CHANNEL)
            if current["release"] == entry["release"] and current["sequence"] >= entry["sequence"]:
                say("the test channel already names this release")
                return False
            previous = current["sequence"]
    publish.require(entry["sequence"] == previous + 1,
                    f"the signed channel has sequence {entry['sequence']}, the stored one is {previous}: run the build again")
    replace_pair(channel_key(BUILD_CHANNEL), channel, signature, session, run, public)
    say(f"channel moved: {channel_key(BUILD_CHANNEL)} (sequence {entry['sequence']})")
    return True


def publish_build(args, session: publish.Session, now: datetime, run=publish.aws, public=public_bytes, verify=shared.verify_public,
                  say=print) -> dict:
    digests = {name: getattr(args, f"{name}_repository_sha256") for name in LAYERS} | {"optional": args.optional_digest}
    publish.require(all(publish.HEX.fullmatch(value or "") for value in digests.values()), "every layer needs its digest")
    manifest, manifest_signature, channel, channel_signature, entry = signed_release(args.artifact, args.build_id, digests, now)
    for layer, checksums in ((name, (getattr(args, f"{name}_repository_sha256"), getattr(args, f"{name}_record_sha256")))
                             for name in LAYERS):
        with tempfile.TemporaryDirectory(prefix="freesense-layer-publish.") as staging:
            objects = snapshot(layer, args.artifact / f"{layer}-repository.tar", args.artifact / f"{layer}.json", *checksums, Path(staging))
            shared.upload(objects, checksums[0], session, run, verify, root=LAYERS[layer][0])
        verify_receipt(layer, checksums[0], public)
    verify_receipt("optional", args.optional_digest, public)
    immutable_pair(trust.manifest_key(args.build_id), manifest, manifest_signature, session, run, verify)
    publish_root(session, now, run, public, say)
    update_test_channel(entry, channel, channel_signature, session, run, public, say)
    return digests


# --- promotion ---------------------------------------------------------------------------------------------------------

def promotion_document(document_b64: str, signature_b64: str, metadata: dict, now: datetime) -> tuple[bytes, dict]:
    """The proposed devel channel file after the promote signature, the form and the date checks."""
    try:
        data = base64.b64decode(document_b64.strip(), validate=True)
    except ValueError:
        raise trust.TrustError("the proposed channel file is not base64") from None
    entry = trust.verify_channel(data, signature_b64, metadata, PROMOTE_CHANNEL, now)
    publish.require(trust.moment(entry["updated"]) <= now + timedelta(minutes=5) and now - trust.moment(entry["updated"]) <= PROPOSAL_MAX_AGE,
                    "the proposal is older than 24 hours or from the future: sign a new one")
    return data, entry


def promote(session: publish.Session, document_b64: str, signature_b64: str, rollback: bool, run=publish.aws, public=public_bytes,
            now=lambda: datetime.now(timezone.utc), say=print) -> dict:
    """Write devel.json from the owner's signed proposal. No payload is uploaded; the release must be live and complete."""
    moment = now()
    metadata = repository_trust(moment)
    live = live_trust(moment, public)
    if live is not None:
        # A newer live key set (a rotation) decides; an older one never overrides this repository's.
        metadata = live if live["version"] > metadata["version"] and trust.moment(live["expires"]) > moment else metadata
    data, entry = promotion_document(document_b64, signature_b64, metadata, moment)
    signature = trust.decode_signature(signature_b64)
    test = trust.verify_channel(public(channel_key(BUILD_CHANNEL)), public(channel_key(BUILD_CHANNEL) + ".sig"), metadata, BUILD_CHANNEL, moment)
    release = entry["release"]
    if not rollback:
        publish.require(release == test["release"], "the proposal is not the release of the test channel (a rollback needs PROMOTE_ROLLBACK=true)")
    else:
        publish.require(release != test["release"], "a rollback names another release than the test channel")
    manifest = public(release["manifest"], 1024 * 1024)
    publish.require(trust.sha256_hex(manifest) == release["sha256"], "the manifest on pkg2 is not the one the proposal names")
    document = trust.verify_manifest(manifest, public(release["manifest"] + ".sig"), metadata)
    publish.require(document["id"] == release["id"], "the manifest is of another release")
    for layer in (*LAYERS, "optional"):
        verify_receipt(layer, document[layer]["digest"], public)
    stored, etag = read_stored(channel_key(PROMOTE_CHANNEL), session, run)
    previous = 0
    if stored is not None:
        current = trust.check_channel(trust.parse(stored, f"the stored {PROMOTE_CHANNEL} channel"), PROMOTE_CHANNEL)
        previous = current["sequence"]
    publish.require(entry["sequence"] == previous + 1, f"the proposal has sequence {entry['sequence']}, the stored one is {previous}: sign a new proposal")
    replace_object(channel_key(PROMOTE_CHANNEL), data, etag, session, run, public)
    _, sig_etag = read_stored(channel_key(PROMOTE_CHANNEL) + ".sig", session, run)
    replace_object(channel_key(PROMOTE_CHANNEL) + ".sig", trust.encode_signature(signature), sig_etag, session, run, public)
    say(f"channel moved: {channel_key(PROMOTE_CHANNEL)} (sequence {entry['sequence']}, release {release['id']})")
    return entry


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--build-id")
    parser.add_argument("--channel", default=BUILD_CHANNEL, choices=(BUILD_CHANNEL,),
                        help="a build moves the test channel only; devel is moved by --promote")
    parser.add_argument("--promote", action="store_true", help="write devel.json from the owner's signed proposal (v2-promote.yml)")
    parser.add_argument("--evidence", default="", help="the soak evidence recorded by the promote workflow (for the summary)")
    parser.add_argument("--artifact", type=Path)
    parser.add_argument("--optional-digest", default="")
    for layer in LAYERS:
        parser.add_argument(f"--{layer}-repository-sha256", default="")
        parser.add_argument(f"--{layer}-record-sha256", default="")
    args = parser.parse_args()
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if args.promote:
        publish.require(not (args.build_id or args.artifact or args.optional_digest
                             or any(getattr(args, f"{name}_repository_sha256") for name in LAYERS)), "--promote takes no build or repository options")
        shared.require_release_key(os.environ.get("OPTIONAL_RELEASE_KEY_SHA256", ""), shared.PUBLIC_KEY)
        rollback = os.environ.get("PROMOTE_ROLLBACK", "false")
        publish.require(rollback in ("true", "false"), "rollback is true or false")
        entry = promote(PromoteSession(dict(os.environ)), os.environ.get("PROMOTE_DOCUMENT_B64", ""),
                        os.environ.get("PROMOTE_SIGNATURE_B64", ""), rollback == "true")
        if summary:
            with open(summary, "a", encoding="utf-8") as stream:
                stream.write(f"## Promoted to devel\n\n- release: {entry['release']['id']}\n- sequence: {entry['sequence']}\n"
                             f"- expires: {entry['expires']}\n- evidence: {args.evidence}\n- channel: {public_url(channel_key(PROMOTE_CHANNEL))}\n")
        return
    publish.require(args.build_id and publish.BUILD_ID.fullmatch(args.build_id), f"invalid {LINE.name} build ID")
    publish.require(args.artifact and args.optional_digest and all(getattr(args, f"{name}_{kind}_sha256") for name in LAYERS
                                                                    for kind in ("repository", "record")),
                    "a release needs --artifact, both layers' checksums and --optional-digest")
    shared.require_release_key(os.environ.get("OPTIONAL_RELEASE_KEY_SHA256", ""), shared.PUBLIC_KEY)
    digests = publish_build(args, SystemSession(dict(os.environ)), datetime.now(timezone.utc))
    if summary:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write(f"## Published for {args.build_id}\n\n" + "".join(f"- {name}: {shared.PUBLIC}/{LINE.key(name)}/{value}/{LINE.arch}/\n"
                                                                            for name, value in digests.items())
                         + f"- manifest: {public_url(trust.manifest_key(args.build_id))}\n- channel: {public_url(channel_key(BUILD_CHANNEL))}\n")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError, tarfile.TarError, subprocess.SubprocessError) as error:
        sys.exit(f"FAIL: {error}")
