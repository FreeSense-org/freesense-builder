#!/usr/bin/env python3
"""Keys, signatures and the signed formats of the 2.0 update trust model (planning/update-formats.md).

Library for the publishers (scripts/ci/publish_system.py, sign_release.py) and for the owner's local scripts
(scripts/trust_sign.py, scripts/promote_sign.py). No third-party module: verification and the owner's signing use the
`openssl` binary (Ed25519, `pkeyutl -rawin`); the CI signing key is a pkg(8) key file (see PkgKey), which keeps only
the expanded secret, so it signs with the short RFC 8032 implementation below (tested against `openssl` verification).

Formats: every JSON file is UTF-8, LF, sorted keys, two-space indentation, ending in a newline (`canonical`). A
signed file X has a sibling X.sig with the raw 64-byte Ed25519 signature in base64 on one line. Key ids are the first
16 hex characters of the SHA-256 of the raw 32-byte public key.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "build"))
import line  # noqa: E402

LINE = line.active()
TRUST_SCHEMA = LINE.schema("trust")
RELEASE_SCHEMA = LINE.schema("release")
CHANNEL_SCHEMA = LINE.schema("channel")
ROLES = ("root", "signing", "promote")
KEY_ROLES = ("signing", "promote")
CHANNELS = ("test", "devel", "stable")
CHANNEL_VALIDITY = timedelta(days=30)
SPKI_PREFIX = bytes.fromhex("302a300506032b6570032100")
HEX64 = re.compile(r"[0-9a-f]{64}")
KEY_ID = re.compile(r"[0-9a-f]{16}")
RELEASE_ID = LINE.build_id_pattern
TIME = "%Y-%m-%dT%H:%M:%SZ"
MAX_JSON = 1024 * 1024


class TrustError(ValueError):
    """A signature, key set, format or date that must not be trusted."""


def require(condition, message: str) -> None:
    if not condition:
        raise TrustError(message)


# --- formats -----------------------------------------------------------------------------------------------------

def canonical(document) -> bytes:
    return (json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")


def parse(data: bytes, what: str = "document") -> dict:
    require(len(data) <= MAX_JSON, f"{what} is too large")
    try:
        document = json.loads(data.decode("utf-8"))
    except ValueError:
        raise TrustError(f"{what} is not JSON") from None
    require(isinstance(document, dict), f"{what} is not an object")
    return document


def is_canonical(data: bytes) -> bool:
    try:
        return canonical(json.loads(data.decode("utf-8"))) == data
    except ValueError:
        return False


def stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime(TIME)


def moment(text) -> datetime:
    require(isinstance(text, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", text), f"bad time {text!r}")
    return datetime.strptime(text, TIME).replace(tzinfo=timezone.utc)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def key_id(raw: bytes) -> str:
    require(len(raw) == 32, "an Ed25519 public key is 32 bytes")
    return hashlib.sha256(raw).hexdigest()[:16]


def encode_signature(signature: bytes) -> bytes:
    require(len(signature) == 64, "an Ed25519 signature is 64 bytes")
    return base64.b64encode(signature) + b"\n"


def decode_signature(text: bytes | str) -> bytes:
    if isinstance(text, bytes):
        text = text.decode("ascii", "replace")
    try:
        signature = base64.b64decode(text.strip(), validate=True)
    except ValueError:
        raise TrustError("the signature is not base64") from None
    require(len(signature) == 64, "the signature is not 64 bytes")
    return signature


# --- Ed25519 through openssl -------------------------------------------------------------------------------------

def pem_public(raw: bytes) -> str:
    body = base64.b64encode(SPKI_PREFIX + raw).decode()
    return "-----BEGIN PUBLIC KEY-----\n" + body + "\n-----END PUBLIC KEY-----\n"


def raw_from_pem(text: str) -> bytes:
    match = re.fullmatch(r"\s*-----BEGIN PUBLIC KEY-----\s*([A-Za-z0-9+/=\s]+?)\s*-----END PUBLIC KEY-----\s*", text)
    require(match, "not a PEM public key")
    der = base64.b64decode("".join(match[1].split()))
    require(len(der) == 44 and der.startswith(SPKI_PREFIX), "not an Ed25519 public key")
    return der[12:]


def load_public_pem(path: Path) -> bytes:
    return raw_from_pem(Path(path).read_text(encoding="ascii"))


def openssl(arguments: list[str], binary: str = "openssl") -> subprocess.CompletedProcess:
    return subprocess.run([binary, *arguments], capture_output=True, timeout=60)


def verify(raw_public: bytes, message: bytes, signature: bytes, binary: str = "openssl") -> bool:
    """True when `signature` is a valid Ed25519 signature of exactly `message` by the 32-byte key."""
    if len(raw_public) != 32 or len(signature) != 64:
        return False
    with tempfile.TemporaryDirectory(prefix="freesense-verify.") as directory:
        base = Path(directory)
        (base / "key.pem").write_text(pem_public(raw_public), encoding="ascii")
        (base / "message").write_bytes(message)
        (base / "signature").write_bytes(signature)
        result = openssl(["pkeyutl", "-verify", "-pubin", "-inkey", str(base / "key.pem"), "-rawin", "-in", str(base / "message"),
                          "-sigfile", str(base / "signature")], binary)
    return result.returncode == 0


def sign_with_pem(private_key: Path, message: bytes, binary: str = "openssl") -> bytes:
    """The owner's local signing with an OpenSSL private key file (root, promote)."""
    with tempfile.TemporaryDirectory(prefix="freesense-sign.") as directory:
        base = Path(directory)
        (base / "message").write_bytes(message)
        result = openssl(["pkeyutl", "-sign", "-inkey", str(private_key), "-rawin", "-in", str(base / "message"),
                          "-out", str(base / "signature")], binary)
        require(result.returncode == 0 and (base / "signature").is_file(), "openssl could not sign (wrong key file?)")
        return (base / "signature").read_bytes()


def public_of_pem_private(private_key: Path, binary: str = "openssl") -> bytes:
    result = openssl(["pkey", "-in", str(private_key), "-pubout"], binary)
    require(result.returncode == 0, "openssl could not read the private key")
    return raw_from_pem(result.stdout.decode("ascii"))


# --- the pkg signing key (libecc WEI25519 file format) ---------------------------------------------------------------

_P = 2 ** 255 - 19
_Q = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, -1, _P) % _P
_A = 486662
# libecc keeps Ed25519 on the Weierstrass form of curve25519; the Edwards x is c * u / v with c squared = -(A + 2).
_C = pow(-(_A + 2) % _P, (_P + 3) // 8, _P)
if _C * _C % _P != -(_A + 2) % _P:
    _C = _C * pow(2, (_P - 1) // 4, _P) % _P
# The sign was fixed against a key pair made by pkg 2.9.3 (the Edwards point of the private key is the one decoded here).
_C = _P - _C
PKG_HEADER = bytes.fromhex("3081900c03706b670201010c036563630c085745493235353139")
PKG_PUBLIC_HEADER = bytes.fromhex("305e0c03706b670201010c036563630c085745493235353139")


def _add(p1, p2):
    x1, y1 = p1
    x2, y2 = p2
    t = _D * x1 * x2 * y1 * y2 % _P
    return ((x1 * y2 + x2 * y1) * pow(1 + t, -1, _P) % _P, (y1 * y2 + x1 * x2) * pow(1 - t, -1, _P) % _P)


def _mul(scalar: int, point):
    result = (0, 1)
    while scalar:
        if scalar & 1:
            result = _add(result, point)
        point = _add(point, point)
        scalar >>= 1
    return result


def _x_from_y(y: int, sign: int) -> int:
    x2 = (y * y - 1) * pow(_D * y * y + 1, -1, _P) % _P
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P:
        x = x * pow(2, (_P - 1) // 4, _P) % _P
    return x if x & 1 == sign else _P - x


_BASE = (_x_from_y(4 * pow(5, -1, _P) % _P, 0), 4 * pow(5, -1, _P) % _P)


def _compress(point) -> bytes:
    return (point[1] | (point[0] & 1) << 255).to_bytes(32, "little")


def _decompress(raw: bytes):
    value = int.from_bytes(raw, "little")
    y = value & ((1 << 255) - 1)
    return (_x_from_y(y, value >> 255), y)


def pkg_public_raw(file_bytes: bytes) -> bytes:
    """The raw 32-byte Ed25519 key of a pkg(8) public key file (the WEI25519 point x, y, big endian)."""
    require(len(file_bytes) == 96 and file_bytes.startswith(PKG_PUBLIC_HEADER), "not a pkg Ed25519 public key file")
    point = file_bytes[-65:]
    require(point[0] == 4, "unexpected public key encoding")
    x, y = int.from_bytes(point[1:33], "big"), int.from_bytes(point[33:], "big")
    u = (x - _A * pow(3, -1, _P)) % _P
    require(u + 1 != 0 and y != 0, "not a valid public key")
    edwards_y = (u - 1) * pow(u + 1, -1, _P) % _P
    edwards_x = _C * u * pow(y, -1, _P) % _P
    raw = _compress((edwards_x, edwards_y))
    require(_decompress(raw) == (edwards_x, edwards_y), "the public key is not on the curve")
    return raw


class PkgKey:
    """The CI signing key: a pkg(8) eddsa private key file. It stores SHA-512 of the seed (scalar half, prefix half)."""

    def __init__(self, file_bytes: bytes):
        require(len(file_bytes) == 147 and file_bytes.startswith(PKG_HEADER), "not a pkg Ed25519 private key file")
        expanded = file_bytes[-64:]
        scalar = int.from_bytes(expanded[:32], "little") & ((1 << 254) - 8) | 1 << 254
        self._scalar, self._prefix = scalar, expanded[32:]
        self.public = _compress(_mul(scalar, _BASE))

    def sign(self, message: bytes) -> bytes:
        r = int.from_bytes(hashlib.sha512(self._prefix + message).digest(), "little") % _Q
        point = _compress(_mul(r, _BASE))
        k = int.from_bytes(hashlib.sha512(point + self.public + message).digest(), "little") % _Q
        return point + ((r + k * self._scalar) % _Q).to_bytes(32, "little")


def load_signing_key(b64: str, public_file: Path) -> PkgKey:
    """The key of the CI secret; it must be the one whose public half is the committed pkg key."""
    try:
        data = base64.b64decode("".join(b64.split()), validate=True)
    except ValueError:
        raise TrustError("the signing key is not base64") from None
    key = PkgKey(data)
    require(key.public == pkg_public_raw(Path(public_file).read_bytes()), "the signing key is not the committed public key")
    return key


# --- trust metadata ----------------------------------------------------------------------------------------------

def key_entry(role: str, raw: bytes, status: str = "active") -> dict:
    require(role in KEY_ROLES and status in ("active", "retired"), "bad key entry")
    return {"id": key_id(raw), "role": role, "public": base64.b64encode(raw).decode(), "status": status}


def build_root(version: int, expires: datetime, keys: list[dict], revoked: list[str] | None = None,
               channel_roles: dict | None = None) -> dict:
    document = {"schema": TRUST_SCHEMA, "version": version, "expires": stamp(expires),
                "keys": sorted(keys, key=lambda entry: (entry["role"], entry["id"])), "revoked": sorted(revoked or []),
                "channel_roles": channel_roles or {"test": ["signing", "promote"], "devel": ["promote"], "stable": ["promote"]}}
    check_root_document(document)
    return document


def check_root_document(document: dict) -> None:
    require(document.get("schema") == TRUST_SCHEMA and type(document.get("version")) is int and document["version"] >= 1,
            "not trust metadata of this schema")
    moment(document.get("expires"))
    keys = document.get("keys")
    require(isinstance(keys, list) and keys, "the key set is empty")
    seen = set()
    for entry in keys:
        require(isinstance(entry, dict) and entry.get("role") in KEY_ROLES and entry.get("status") in ("active", "retired")
                and isinstance(entry.get("id"), str) and KEY_ID.fullmatch(entry["id"]), "invalid key entry")
        try:
            raw = base64.b64decode(entry.get("public", ""), validate=True)
        except ValueError:
            raw = b""
        require(len(raw) == 32 and key_id(raw) == entry["id"], "a key id is not that of its public key")
        require(entry["id"] not in seen, "duplicate key id")
        seen.add(entry["id"])
    revoked = document.get("revoked")
    require(isinstance(revoked, list) and all(isinstance(item, str) and KEY_ID.fullmatch(item) for item in revoked), "invalid revoked list")
    roles = document.get("channel_roles")
    require(isinstance(roles, dict) and set(roles) <= set(CHANNELS) and {"test", "devel"} <= set(roles)
            and all(isinstance(value, list) and value and set(value) <= set(KEY_ROLES) for value in roles.values()),
            "invalid channel roles")


def verify_root(data: bytes, signature: bytes | str, root_public: bytes, now: datetime | None = None, binary: str = "openssl",
                check_expiry: bool = True) -> dict:
    """The trust metadata, after the root signature, the format and (unless disabled) the expiry check."""
    require(verify(root_public, data, decode_signature(signature), binary), "the root signature is not valid")
    document = parse(data, "root.json")
    require(is_canonical(data), "root.json is not in the canonical form")
    check_root_document(document)
    if check_expiry:
        require(moment(document["expires"]) > (now or datetime.now(timezone.utc)), "the trust metadata has expired")
    return document


def allowed_keys(root: dict, channel: str) -> list[tuple[str, bytes]]:
    """(key id, raw key) of the active, not revoked keys whose role may sign `channel`."""
    require(channel in root["channel_roles"], f"trust metadata does not know the channel {channel}")
    roles = set(root["channel_roles"][channel])
    return [(entry["id"], base64.b64decode(entry["public"])) for entry in root["keys"]
            if entry["role"] in roles and entry["status"] == "active" and entry["id"] not in root["revoked"]]


def signer_of(root: dict, role_names: tuple[str, ...], data: bytes, signature: bytes, binary: str = "openssl") -> str | None:
    """The id of the active, not revoked key of one of the roles that made `signature`, else None."""
    for entry in root["keys"]:
        if entry["role"] in role_names and entry["status"] == "active" and entry["id"] not in root["revoked"]:
            if verify(base64.b64decode(entry["public"]), data, signature, binary):
                return entry["id"]
    return None


# --- release manifest and channel --------------------------------------------------------------------------------

LAYERS = (*LINE.layer_names, "optional")


def check_manifest(document: dict) -> None:
    """The structure the contract names; extra keys of a newer tool are tolerated, the ones used here are required."""
    require(document.get("schema") == RELEASE_SCHEMA and RELEASE_ID.fullmatch(str(document.get("id"))), "not a release manifest")
    moment(document.get("created"))
    for layer in LAYERS:
        found = document.get(layer)
        require(isinstance(found, dict) and HEX64.fullmatch(str(found.get("digest")))
                and found.get("url") == f"{LINE.public_url}/{layer}/{found['digest']}/{LINE.arch}/",
                f"the {layer} entry of the manifest is not valid")
    for name in ("reboot_required", "security"):
        require(type(document.get(name)) is bool, f"the manifest has no boolean {name}")
    require(isinstance(document.get("minimum_updater"), str) and document["minimum_updater"], "the manifest has no minimum_updater")


def manifest_key(release_id: str) -> str:
    require(RELEASE_ID.fullmatch(release_id), "invalid release id")
    return LINE.key("releases", f"{release_id}.json")


def verify_manifest(data: bytes, signature: bytes | str, root: dict, binary: str = "openssl") -> dict:
    require(signer_of(root, ("signing",), data, decode_signature(signature), binary), "the release manifest signature is not valid")
    require(is_canonical(data), "the release manifest is not in the canonical form")
    document = parse(data, "the release manifest")
    check_manifest(document)
    return document


def build_channel(channel: str, sequence: int, now: datetime, release_id: str, manifest_sha256: str,
                  validity: timedelta = CHANNEL_VALIDITY) -> dict:
    require(channel in CHANNELS and type(sequence) is int and sequence >= 1 and HEX64.fullmatch(manifest_sha256),
            "bad channel arguments")
    return {"schema": CHANNEL_SCHEMA, "channel": channel, "sequence": sequence, "updated": stamp(now),
            "expires": stamp(now + validity),
            "release": {"id": release_id, "manifest": manifest_key(release_id), "sha256": manifest_sha256}}


def check_channel(document: dict, channel: str | None = None) -> dict:
    require(document.get("schema") == CHANNEL_SCHEMA and document.get("channel") in CHANNELS
            and (channel is None or document["channel"] == channel), "not a channel file of this schema")
    require(type(document.get("sequence")) is int and document["sequence"] >= 1, "invalid channel sequence")
    updated, expires = moment(document.get("updated")), moment(document.get("expires"))
    require(expires > updated, "the channel expires before it was written")
    release = document.get("release")
    require(isinstance(release, dict) and RELEASE_ID.fullmatch(str(release.get("id")))
            and release.get("manifest") == manifest_key(release["id"]) and HEX64.fullmatch(str(release.get("sha256"))),
            "invalid channel release entry")
    return document


def verify_channel(data: bytes, signature: bytes | str, root: dict, channel: str, now: datetime | None = None,
                   binary: str = "openssl") -> dict:
    """A channel file after the signature of a key the trust metadata allows for it, the format and the expiry."""
    roles = tuple(root["channel_roles"].get(channel, ()))
    require(roles, f"trust metadata has no signer for the channel {channel}")
    require(signer_of(root, roles, data, decode_signature(signature), binary), f"the {channel} channel signature is not valid")
    require(is_canonical(data), "the channel file is not in the canonical form")
    document = check_channel(parse(data, "the channel file"), channel)
    require(moment(document["expires"]) > (now or datetime.now(timezone.utc)), f"the {channel} channel has expired")
    return document
