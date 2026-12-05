#!/usr/bin/env python3
"""The signing job's part of a release: layer records, the signed release manifest and the signed test channel.

usage: sign_release.py record-layer LAYER REPOSITORY OUTPUT
       sign_release.py fetch-previous OUTPUT
       sign_release.py release --build-id ID --manifest-unsigned FILE --output DIR
                               --base-tar FILE --system-tar FILE --optional-digest HEX [--security true|false]

record-layer (LAYER base or system) writes OUTPUT/<layer>.json, the inventory of REPOSITORY/All, for the publisher (OUTPUT
already holds <layer>-repository.tar made from REPOSITORY) and prints repository_sha256 and record_sha256 for
GITHUB_OUTPUT.

fetch-previous writes the manifest the live test channel names (signatures verified) to OUTPUT for build/record_release.py
--previous and prints previous=OUTPUT, or previous= when there is none.

release takes the unsigned manifest of build/record_release.py, fills what the contract needs and the tool left out
(schema, id, created, the layer URLs), refuses a manifest whose digests are not those of the tars and the Optional digest
of this run, and writes in OUTPUT: release.json + release.json.sig (the manifest, signed by the signing key), test.json +
test.json.sig (channel test, sequence = the live one + 1, expires in 30 days). The signing key (base64 of the pkg key file) is read from --key-file or the
environment FREESENSE_2_PKG_SIGNING_KEY_B64 and must be the committed keys/freesense-2.0-pkg.pub. Nothing is uploaded;
v2-publish-system.yml verifies every signature again before it publishes and checks the sequence against the stored file.
Formats: planning/update-formats.md of refactor2.0, scripts/ci/signing.md.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import urllib.error
import urllib.request

import trust
import weekly

LINE = trust.LINE
PUBLIC = LINE.data["r2"]["host_pkg"]
COMPONENT = LINE.root
PUBLIC_KEY = LINE.path("pub_key_path")
SIGNING_ENV = LINE.data["signing"]["key_secret"]
LAYER_REPOSITORIES = {layer.name: layer.repository for layer in LINE.layers}
DEFAULT_MINIMUM_UPDATER = LINE.data["build_id"]["minimum_updater"]


def sha256_file(path: Path) -> str:
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def record_layer(layer: str, repository: Path, output: Path) -> dict:
    trust.require(layer in LAYER_REPOSITORIES, f"unknown layer {layer!r}")
    packages = [{"file": path.name, "sha256": sha256_file(path), "size": path.stat().st_size}
                for path in sorted((repository / "All").glob("*.pkg"))]
    if not packages or not (repository / "packagesite.pkg").is_file():
        raise ValueError(f"{repository} is not a {layer} package repository with a catalogue")
    archive = output / f"{layer}-repository.tar"
    if not archive.is_file():
        raise ValueError("the repository archive is missing")
    record = output / f"{layer}.json"
    record.write_text(json.dumps({"repository": LAYER_REPOSITORIES[layer], "packages": packages}, indent=1) + "\n",
                      encoding="utf-8", newline="\n")
    return {"repository_sha256": sha256_file(archive), "record_sha256": sha256_file(record)}


def layer_url(layer: str, digest: str) -> str:
    return f"{LINE.public_url}/{layer}/{digest}/{LINE.arch}/"


def public_sequence(channel: str, fetch=None) -> int:
    """The sequence of the live channel file through the edge; 0 when there is none or it is not of the new schema."""
    request = urllib.request.Request(f"{PUBLIC}/{LINE.key('channels', channel + '.json')}",
                                     headers={"User-Agent": LINE.user_agent, "Cache-Control": "no-cache"})
    try:
        with (fetch or urllib.request.urlopen)(request, timeout=60) as response:
            document = trust.parse(response.read(trust.MAX_JSON + 1), "the live channel file")
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return 0
        raise
    if document.get("schema") != trust.CHANNEL_SCHEMA:
        return 0
    trust.require(type(document.get("sequence")) is int and document["sequence"] >= 1, "the live channel file has no sequence")
    return document["sequence"]


def manifest(unsigned: dict, build_id: str, digests: dict, security: bool | None, now: datetime, deps_digest: str | None = None) -> dict:
    """The manifest to sign. `digests` holds the digest of each layer as this run built it."""
    trust.require(unsigned.get("id", build_id) == build_id, "the manifest tool wrote another build id")
    document = dict(unsigned)
    document.update({"schema": trust.RELEASE_SCHEMA, "id": build_id})
    document.setdefault("created", trust.stamp(now))
    document.setdefault("train", LINE.train)
    document.setdefault("minimum_updater", DEFAULT_MINIMUM_UPDATER)
    # An unknown reboot need is a reboot.
    document.setdefault("reboot_required", True)
    if security is not None:
        trust.require(document.get("security", security) is security, "the manifest tool and the run disagree on security")
        document["security"] = security
    document.setdefault("security", False)
    if deps_digest:
        # What v2-weekly.yml compares the upstream package set with.
        document["sources"] = {**(document.get("sources") or {}), "deps_digest": deps_digest}
    for layer, digest in digests.items():
        found = dict(document.get(layer) or {})
        trust.require(found.get("digest", digest) == digest, f"the {layer} digest of the manifest is not the one built in this run")
        found.update({"digest": digest, "url": layer_url(layer, digest)})
        document[layer] = found
    trust.check_manifest(document)
    return document


def previous_release(output: Path, get=weekly.fetch, now: datetime | None = None) -> bool:
    """Write the manifest the live test channel names to `output`, after every signature check. False when there is none.
    build/record_release.py compares with it to decide reboot_required."""
    try:
        metadata = trust.verify_root((COMPONENT / LINE.data["signing"]["root_json_path"]).read_bytes(),
                                     (COMPONENT / LINE.data["signing"]["root_json_path"]).with_name("root.json.sig").read_bytes(),
                                     trust.load_public_pem(COMPONENT / LINE.data["signing"]["root_pub_path"]), now)
        channel_file = LINE.key("channels", f"{LINE.build_channel}.json")
        channel = trust.verify_channel(get(channel_file), get(channel_file + ".sig"), metadata, LINE.build_channel, now)
        key = channel["release"]["manifest"]
        data = get(key)
        trust.require(trust.sha256_hex(data) == channel["release"]["sha256"], "the previous manifest is not the one the channel names")
        trust.verify_manifest(data, get(key + ".sig"), metadata)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return False
        raise
    except trust.TrustError as error:
        # An expired or unreadable previous release is not a reason to stop a build: the manifest then says reboot.
        print(f"no usable previous release: {error}", file=sys.stderr)
        return False
    output.write_bytes(data)
    return True


def release(arguments, environment: dict, now: datetime | None = None, sequence=public_sequence) -> dict:
    now = now or datetime.now(timezone.utc).replace(microsecond=0)
    text = (base64.b64encode(Path(arguments.key_file).read_bytes()).decode() if getattr(arguments, "key_file", None)
            else environment.get(SIGNING_ENV, ""))
    key = trust.load_signing_key(text, PUBLIC_KEY)
    digests = {name: sha256_file(getattr(arguments, f"{name}_tar")) for name in LINE.layer_names} | {"optional": arguments.optional_digest}
    trust.require(all(trust.HEX64.fullmatch(value) for value in digests.values()), "invalid layer digest")
    unsigned = trust.parse(Path(arguments.manifest_unsigned).read_bytes(), "the unsigned manifest")
    security = None if arguments.security is None else arguments.security == "true"
    deps = weekly.deps_digest(json.loads(Path(arguments.packages_json).read_text(encoding="utf-8"))) if arguments.packages_json else None
    document = manifest(unsigned, arguments.build_id, digests, security, now, deps)
    body = trust.canonical(document)
    channel = trust.build_channel(LINE.build_channel, sequence(LINE.build_channel) + 1, now, document["id"], trust.sha256_hex(body))
    output = Path(arguments.output)
    output.mkdir(parents=True, exist_ok=True)
    for name, data in (("release.json", body), (f"{LINE.build_channel}.json", trust.canonical(channel))):
        (output / name).write_bytes(data)
        (output / f"{name}.sig").write_bytes(trust.encode_signature(key.sign(data)))
    return channel


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    layer = commands.add_parser("record-layer")
    layer.add_argument("layer")
    layer.add_argument("repository", type=Path)
    layer.add_argument("output", type=Path)
    previous = commands.add_parser("fetch-previous")
    previous.add_argument("output", type=Path)
    rel = commands.add_parser("release")
    rel.add_argument("--build-id", required=True)
    rel.add_argument("--manifest-unsigned", type=Path, required=True)
    rel.add_argument("--output", type=Path, required=True)
    for name in LINE.layer_names:
        rel.add_argument(f"--{name}-tar", type=Path, required=True)
    rel.add_argument("--optional-digest", required=True)
    rel.add_argument("--security", choices=("true", "false"))
    rel.add_argument("--packages-json", type=Path, help="out/packages.json of build check: its digest goes into sources.deps_digest")
    rel.add_argument("--key-file", type=Path, help="the decoded pkg signing key file (default: the environment named by signing.key_secret of the line)")
    args = parser.parse_args()
    if args.command == "record-layer":
        for name, value in record_layer(args.layer, args.repository, args.output).items():
            print(f"{name}={value}")
        return
    if args.command == "fetch-previous":
        print("previous=" + str(args.output) if previous_release(args.output) else "previous=")
        return
    channel = release(args, dict(os.environ))
    print(f"release={channel['release']['id']}\nsequence={channel['sequence']}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, OSError) as error:
        sys.exit(f"FAIL: {error}")
