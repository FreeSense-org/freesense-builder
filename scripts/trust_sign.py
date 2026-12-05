#!/usr/bin/env python3
"""The owner's local tool for the 2.0 trust root (trust/root.json + .sig). Run it where the offline root key is.

usage: trust_sign.py create --root-key FILE --version N --expires YYYY-MM-DD [--revoke KEYID ...] [--out DIR]
                            [--retire-signing PUBFILE ...]
       trust_sign.py verify [--root FILE] [--public FILE]

create builds root.json from the committed public keys (keys/freesense-2.0-pkg.pub is the active `signing` key,
keys/freesense-2.0-promote.pub the active `promote` key; each --retire-signing PUBFILE adds an old pkg public key as
`retired`), signs the exact bytes with the root key (OpenSSL Ed25519, key file never read by this script) and writes
OUT/root.json and OUT/root.json.sig (default: trust/ of this repository). Commit both, push through a pull request; the
next 2.0 build publishes them to pkg2 when the version is higher than the live one. A leaked signing key is rotated
by a new version that revokes its id (--revoke) and lists the new key. The root key never goes to GitHub or CI.
verify checks root.json against the committed root public key.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import argparse
from datetime import datetime, timezone
from pathlib import Path
import sys

COMPONENT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(COMPONENT / "scripts/ci"))
sys.dont_write_bytecode = True
import trust  # noqa: E402

SIGNING = trust.LINE.data["signing"]


def create(args) -> None:
    root_public = trust.load_public_pem(COMPONENT / SIGNING["root_pub_path"])
    trust.require(trust.public_of_pem_private(args.root_key) == root_public,
                  f"that private key is not the one of {SIGNING['root_pub_path']}")
    expires = datetime.strptime(args.expires, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    trust.require(expires > datetime.now(timezone.utc), "the expiry is in the past")
    keys = [trust.key_entry("signing", trust.pkg_public_raw((COMPONENT / SIGNING["pub_key_path"]).read_bytes())),
            trust.key_entry("promote", trust.load_public_pem(COMPONENT / SIGNING["promote_pub_path"]))]
    keys += [trust.key_entry("signing", trust.pkg_public_raw(Path(path).read_bytes()), "retired") for path in args.retire_signing]
    document = trust.build_root(args.version, expires, keys, args.revoke)
    data = trust.canonical(document)
    signature = trust.sign_with_pem(args.root_key, data)
    assert trust.verify(root_public, data, signature)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "root.json").write_bytes(data)
    (args.out / "root.json.sig").write_bytes(trust.encode_signature(signature))
    print(f"wrote {args.out / 'root.json'} (version {args.version}, expires {document['expires']}) and root.json.sig")


def check(args) -> None:
    data = args.root.read_bytes()
    document = trust.verify_root(data, args.root.with_name(args.root.name + ".sig").read_bytes(), trust.load_public_pem(args.public))
    print(f"ok: version {document['version']}, expires {document['expires']}, "
          f"{len(document['keys'])} keys, {len(document['revoked'])} revoked")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("create")
    make.add_argument("--root-key", type=Path, required=True)
    make.add_argument("--version", type=int, required=True)
    make.add_argument("--expires", required=True)
    make.add_argument("--revoke", action="append", default=[])
    make.add_argument("--retire-signing", action="append", default=[])
    make.add_argument("--out", type=Path, default=(COMPONENT / SIGNING["root_json_path"]).parent)
    verify = commands.add_parser("verify")
    verify.add_argument("--root", type=Path, default=COMPONENT / SIGNING["root_json_path"])
    verify.add_argument("--public", type=Path, default=COMPONENT / SIGNING["root_pub_path"])
    args = parser.parse_args()
    try:
        create(args) if args.command == "create" else check(args)
    except (ValueError, OSError) as error:
        sys.exit(f"FAIL: {error}")


if __name__ == "__main__":
    main()
