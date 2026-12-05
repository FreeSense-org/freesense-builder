#!/usr/bin/env python3
"""The owner's local tool for promoting a release to the devel channel (scripts/ci/signing.md, "Promote").

usage: promote_sign.py propose --key FILE [--release ID|test] [--channel devel] [--out DIR]
       promote_sign.py show DIR

propose reads the public pkg2 (trust root, the test and devel channels, the release manifest), writes the proposed channel
file OUT/devel.json (sequence = live devel + 1, updated now, expires in 30 days) and OUT/devel.json.sig, signed with the
promote private key (OpenSSL Ed25519; the key stays on this machine), and prints the exact bytes' SHA-256 plus the two values
to type into the v2-promote.yml dispatch: promote_document (base64 of devel.json) and promote_signature. --release test (the default)
proposes the release the test channel names now; a release id proposes that release (a rollback: dispatch with rollback=true).
The workflow checks everything again; nothing here changes anything on pkg2. The proposal is valid for 24 hours.
show prints those values again for an existing OUT.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import argparse
import base64
from datetime import datetime, timezone
from pathlib import Path
import sys
import urllib.error
import urllib.request

COMPONENT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(COMPONENT / "scripts/ci"))
sys.dont_write_bytecode = True
import trust  # noqa: E402

LINE = trust.LINE
PUBLIC = LINE.data["r2"]["host_pkg"]
SIGNING = LINE.data["signing"]


def get(key: str, optional: bool = False) -> bytes | None:
    request = urllib.request.Request(f"{PUBLIC}/{key}", headers={"User-Agent": "freesense-promote-sign", "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read(trust.MAX_JSON + 1)
    except urllib.error.HTTPError as error:
        if optional and error.code == 404:
            return None
        raise


def propose(args, fetch=get, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc).replace(microsecond=0)
    promote_public = trust.load_public_pem(COMPONENT / SIGNING["promote_pub_path"])
    trust.require(trust.public_of_pem_private(args.key) == promote_public, f"that private key is not the one of {SIGNING['promote_pub_path']}")
    root_key, test_key = LINE.key("trust", "root.json"), LINE.key("channels", f"{LINE.build_channel}.json")
    metadata = trust.verify_root(fetch(root_key), fetch(root_key + ".sig"), trust.load_public_pem(COMPONENT / SIGNING["root_pub_path"]), now)
    test = trust.verify_channel(fetch(test_key), fetch(test_key + ".sig"), metadata, LINE.build_channel, now)
    release = test["release"]
    if args.release != LINE.build_channel:
        manifest_bytes = fetch(trust.manifest_key(args.release))
        release = {"id": args.release, "manifest": trust.manifest_key(args.release), "sha256": trust.sha256_hex(manifest_bytes)}
        trust.verify_manifest(manifest_bytes, fetch(trust.manifest_key(args.release) + ".sig"), metadata)
    current = fetch(LINE.key("channels", f"{args.channel}.json"), True)
    sequence = 0 if current is None else trust.check_channel(trust.parse(current), args.channel)["sequence"]
    document = trust.build_channel(args.channel, sequence + 1, now, release["id"], release["sha256"])
    data = trust.canonical(document)
    signature = trust.sign_with_pem(args.key, data)
    trust.require(trust.verify(promote_public, data, signature), "the signature does not verify")
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / f"{LINE.promote_channel}.json").write_bytes(data)
    (args.out / f"{LINE.promote_channel}.json.sig").write_bytes(trust.encode_signature(signature))
    return document


def show(directory: Path) -> None:
    data = (directory / f"{LINE.promote_channel}.json").read_bytes()
    document = trust.check_channel(trust.parse(data), LINE.promote_channel)
    print(f"channel {document['channel']} sequence {document['sequence']} release {document['release']['id']} expires {document['expires']}")
    print(f"sha256 of the exact bytes: {trust.sha256_hex(data)}")
    print("promote_document  = " + base64.b64encode(data).decode())
    print("promote_signature = " + (directory / f"{LINE.promote_channel}.json.sig").read_text().strip())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("propose")
    make.add_argument("--key", type=Path, required=True)
    make.add_argument("--release", default=LINE.build_channel)
    make.add_argument("--channel", default=LINE.promote_channel, choices=(LINE.promote_channel,))
    make.add_argument("--out", type=Path, default=Path("promotion"))
    view = commands.add_parser("show")
    view.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "propose":
            propose(args)
            show(args.out)
        else:
            show(args.directory)
    except (ValueError, OSError) as error:
        sys.exit(f"FAIL: {error}")


if __name__ == "__main__":
    main()
