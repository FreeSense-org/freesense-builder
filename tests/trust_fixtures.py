"""Synthetic keys for the trust tests: a pkg-format signing key, OpenSSL root and promote keys. No real key is read."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import hashlib
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/ci"))
sys.dont_write_bytecode = True
import trust  # noqa: E402


def pkg_key_files(seed: bytes) -> tuple[bytes, bytes]:
    """(private file, public file) in the pkg(8) format for a made-up seed."""
    expanded = hashlib.sha512(seed).digest()
    scalar = int.from_bytes(expanded[:32], "little") & ((1 << 254) - 8) | 1 << 254
    x, y = trust._mul(scalar, trust._BASE)
    u = (1 + y) * pow(1 - y, -1, trust._P) % trust._P
    v = trust._C * u * pow(x, -1, trust._P) % trust._P
    weierstrass_x = (u + trust._A * pow(3, -1, trust._P)) % trust._P
    private = trust.PKG_HEADER + bytes([1, 1, 0, 3, 0x74, 0, 0x88]) + bytes(50) + expanded
    public = trust.PKG_PUBLIC_HEADER + bytes.fromhex("0101ff03420004") + weierstrass_x.to_bytes(32, "big") + v.to_bytes(32, "big")
    assert len(private) == 147 and len(public) == 96
    return private, public


def openssl_key(directory: Path, name: str) -> tuple[Path, bytes]:
    """(private PEM path, raw public key) of a fresh OpenSSL Ed25519 key."""
    path = Path(directory) / f"{name}.key"
    subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", str(path)], check=True, capture_output=True)
    return path, trust.public_of_pem_private(path)
