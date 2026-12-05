"""Keys, signatures, trust metadata, release manifests and channels (scripts/ci/trust.py, trust_sign.py, promote_sign.py)."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import base64
from datetime import datetime, timedelta, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from trust_fixtures import openssl_key, pkg_key_files
import trust

COMPONENT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
RELEASE = "2.0.0-dev.20261203.1"
A = "a" * 64


def script(name: str):
    spec = spec_from_file_location(name, COMPONENT / "scripts" / f"{name}.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Keys:
    """A root, a signing (pkg format) and a promote key, and trust metadata signed by the root."""

    def __init__(self, directory: Path):
        self.root_path, self.root_public = openssl_key(directory, "root")
        self.promote_path, self.promote_public = openssl_key(directory, "promote")
        private, public = pkg_key_files(b"s" * 32)
        self.signing = trust.PkgKey(private)
        self.signing_file = public
        self.document = trust.build_root(1, NOW + timedelta(days=180), [trust.key_entry("signing", self.signing.public),
                                                                         trust.key_entry("promote", self.promote_public)])
        self.root_bytes = trust.canonical(self.document)
        self.root_signature = trust.sign_with_pem(self.root_path, self.root_bytes)


class TrustTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.dir = Path(work.name)
        self.keys = Keys(self.dir)

    def test_the_pkg_key_file_signs_what_openssl_verifies(self):
        key = self.keys.signing
        self.assertEqual(key.public, trust.pkg_public_raw(self.keys.signing_file))
        signature = key.sign(b"message")
        self.assertTrue(trust.verify(key.public, b"message", signature))
        self.assertFalse(trust.verify(key.public, b"messagE", signature))
        self.assertFalse(trust.verify(self.keys.promote_public, b"message", signature))
        self.assertFalse(trust.verify(key.public, b"message", signature[:-1] + bytes([signature[-1] ^ 1])))

    def test_the_committed_signing_key_is_a_valid_pkg_key_and_root_json_is_signed_by_the_root(self):
        committed = trust.pkg_public_raw((COMPONENT / "keys/freesense-2.0-pkg.pub").read_bytes())
        data = (COMPONENT / "trust/root.json").read_bytes()
        document = trust.verify_root(data, (COMPONENT / "trust/root.json.sig").read_bytes(),
                                     trust.load_public_pem(COMPONENT / "keys/freesense-2.0-root.pub"), NOW)
        self.assertIn(trust.key_id(committed), [entry["id"] for entry in document["keys"] if entry["role"] == "signing"])
        self.assertIn(trust.key_id(trust.load_public_pem(COMPONENT / "keys/freesense-2.0-promote.pub")),
                      [entry["id"] for entry in document["keys"] if entry["role"] == "promote"])

    def test_the_signing_key_must_be_the_committed_one(self):
        pub = self.dir / "pkg.pub"
        pub.write_bytes(self.keys.signing_file)
        private, _ = pkg_key_files(b"s" * 32)
        self.assertEqual(self.keys.signing.public, trust.load_signing_key(base64.b64encode(private).decode(), pub).public)
        other, _ = pkg_key_files(b"t" * 32)
        with self.assertRaisesRegex(trust.TrustError, "not the committed"):
            trust.load_signing_key(base64.b64encode(other).decode(), pub)
        with self.assertRaises(trust.TrustError):
            trust.load_signing_key("not base64 !", pub)

    def test_root_metadata(self):
        k = self.keys
        document = trust.verify_root(k.root_bytes, trust.encode_signature(k.root_signature), k.root_public, NOW)
        self.assertEqual(1, document["version"])
        self.assertEqual(["promote", "signing"], sorted(e["role"] for e in document["keys"]))
        for bad in (k.root_bytes.replace(b'"version": 1', b'"version": 2'), k.root_bytes + b" "):
            with self.assertRaises(trust.TrustError):
                trust.verify_root(bad, trust.encode_signature(k.root_signature), k.root_public, NOW)
        with self.assertRaisesRegex(trust.TrustError, "expired"):
            trust.verify_root(k.root_bytes, trust.encode_signature(k.root_signature), k.root_public, NOW + timedelta(days=181))
        other_path, other_public = openssl_key(self.dir, "other")
        with self.assertRaisesRegex(trust.TrustError, "root signature"):
            trust.verify_root(k.root_bytes, trust.encode_signature(trust.sign_with_pem(other_path, k.root_bytes)), k.root_public, NOW)
        # Not the canonical form even when the signature is right.
        loose = b'{"schema":"freesense.v2-trust/v1"}\n'
        with self.assertRaises(trust.TrustError):
            trust.verify_root(loose, trust.encode_signature(trust.sign_with_pem(k.root_path, loose)), k.root_public, NOW)

    def test_key_ids_and_entries_are_checked(self):
        entry = trust.key_entry("signing", self.keys.signing.public)
        self.assertEqual(16, len(entry["id"]))
        broken = dict(self.keys.document)
        broken["keys"] = [dict(entry, id="0" * 16)]
        with self.assertRaisesRegex(trust.TrustError, "key id"):
            trust.check_root_document(broken)
        with self.assertRaises(trust.TrustError):
            trust.key_entry("root", self.keys.signing.public)

    def channel(self, name="test", sequence=1, signer=None, now=NOW):
        document = trust.build_channel(name, sequence, now, RELEASE, A)
        data = trust.canonical(document)
        return data, trust.encode_signature((signer or self.keys.signing.sign)(data))

    def test_a_channel_needs_a_signer_the_trust_metadata_allows_for_it(self):
        k, root = self.keys, self.keys.document
        data, signature = self.channel("test")
        self.assertEqual(1, trust.verify_channel(data, signature, root, "test", NOW)["sequence"])
        promoted, promoted_signature = self.channel("test", signer=lambda m: trust.sign_with_pem(k.promote_path, m))
        trust.verify_channel(promoted, promoted_signature, root, "test", NOW)
        # devel is promote's alone: the CI signing key, whatever it signed, cannot move it.
        devel, devel_signature = self.channel("devel")
        with self.assertRaisesRegex(trust.TrustError, "signature"):
            trust.verify_channel(devel, devel_signature, root, "devel", NOW)
        devel, devel_signature = self.channel("devel", signer=lambda m: trust.sign_with_pem(k.promote_path, m))
        self.assertEqual("devel", trust.verify_channel(devel, devel_signature, root, "devel", NOW)["channel"])
        # A file for another channel is not accepted under this name.
        with self.assertRaises(trust.TrustError):
            trust.verify_channel(devel, devel_signature, root, "test", NOW)
        with self.assertRaisesRegex(trust.TrustError, "expired"):
            trust.verify_channel(data, signature, root, "test", NOW + timedelta(days=31))
        with self.assertRaises(trust.TrustError):
            trust.verify_channel(data.replace(b'"sequence": 1', b'"sequence": 9'), signature, root, "test", NOW)

    def test_a_revoked_or_retired_key_is_not_trusted(self):
        data, signature = self.channel("test")
        signing_id = trust.key_id(self.keys.signing.public)
        for change in ({"revoked": [signing_id]},):
            root = dict(self.keys.document, **change)
            with self.assertRaisesRegex(trust.TrustError, "signature"):
                trust.verify_channel(data, signature, root, "test", NOW)
        retired = dict(self.keys.document)
        retired["keys"] = [dict(entry, status="retired") if entry["role"] == "signing" else entry for entry in retired["keys"]]
        with self.assertRaises(trust.TrustError):
            trust.verify_channel(data, signature, retired, "test", NOW)

    def test_a_release_manifest_is_signed_by_the_signing_key(self):
        manifest = {"schema": trust.RELEASE_SCHEMA, "id": RELEASE, "created": trust.stamp(NOW), "minimum_updater": "2.0.0",
                    "reboot_required": True, "security": False}
        for layer in trust.LAYERS:
            digest = A if layer == "base" else "b" * 64
            manifest[layer] = {"digest": digest, "url": f"https://pkg2.freesense.org/v2/{layer}/{digest}/amd64/"}
        data = trust.canonical(manifest)
        signature = trust.encode_signature(self.keys.signing.sign(data))
        self.assertEqual(RELEASE, trust.verify_manifest(data, signature, self.keys.document)["id"])
        promote_signed = trust.encode_signature(trust.sign_with_pem(self.keys.promote_path, data))
        with self.assertRaises(trust.TrustError):
            trust.verify_manifest(data, promote_signed, self.keys.document)
        wrong_url = trust.canonical({**manifest, "base": {"digest": A, "url": "https://example.org/"}})
        with self.assertRaisesRegex(trust.TrustError, "base entry"):
            trust.verify_manifest(wrong_url, trust.encode_signature(self.keys.signing.sign(wrong_url)), self.keys.document)

    def test_signature_text_is_strict(self):
        self.assertEqual(64, len(trust.decode_signature(base64.b64encode(bytes(64)) + b"\n")))
        for bad in ("", "AAAA", "!" * 88):
            with self.assertRaises(trust.TrustError):
                trust.decode_signature(bad)

    def test_pem_keys_round_trip(self):
        self.assertEqual(self.keys.promote_public, trust.raw_from_pem(trust.pem_public(self.keys.promote_public)))
        with self.assertRaises(trust.TrustError):
            trust.raw_from_pem("-----BEGIN PUBLIC KEY-----\nAAAA\n-----END PUBLIC KEY-----\n")

    def test_the_owner_scripts(self):
        trust_sign, promote_sign = script("trust_sign"), script("promote_sign")
        self.assertIn("promote_signature", promote_sign.__doc__)
        self.assertIn("root key", trust_sign.__doc__)


class PromoteProposalTests(unittest.TestCase):
    def test_a_proposal_is_signed_and_names_the_next_sequence(self):
        with tempfile.TemporaryDirectory() as directory:
            k = Keys(Path(directory))
            promote_sign = script("promote_sign")
            manifest = {"schema": trust.RELEASE_SCHEMA, "id": RELEASE, "created": trust.stamp(NOW), "minimum_updater": "2.0.0",
                        "reboot_required": False, "security": True}
            for layer in trust.LAYERS:
                manifest[layer] = {"digest": A, "url": f"https://pkg2.freesense.org/v2/{layer}/{A}/amd64/"}
            manifest_bytes = trust.canonical(manifest)
            test_data = trust.canonical(trust.build_channel("test", 4, NOW, RELEASE, trust.sha256_hex(manifest_bytes)))
            test_signature = trust.encode_signature(k.signing.sign(test_data))
            devel = trust.canonical(trust.build_channel("devel", 6, NOW - timedelta(days=2), RELEASE, A))
            files = {"v2/trust/root.json": k.root_bytes, "v2/trust/root.json.sig": trust.encode_signature(k.root_signature),
                     "v2/channels/test.json": test_data, "v2/channels/test.json.sig": test_signature,
                     "v2/channels/devel.json": devel, f"v2/releases/{RELEASE}.json": manifest_bytes,
                     f"v2/releases/{RELEASE}.json.sig": trust.encode_signature(k.signing.sign(manifest_bytes))}

            def fetch(key, optional=False):
                return files.get(key)

            class Arguments:
                key = k.promote_path
                release = "test"
                channel = "devel"
                out = Path(directory) / "out"

            # The committed public keys are not the test keys: point the tool at the test ones.
            with patch.object(trust, "load_public_pem", lambda path: k.promote_public if "promote" in str(path) else k.root_public):
                document = promote_sign.propose(Arguments, fetch, NOW + timedelta(minutes=1))
            self.assertEqual(7, document["sequence"])
            data = (Arguments.out / "devel.json").read_bytes()
            signature = (Arguments.out / "devel.json.sig").read_bytes()
            self.assertEqual("devel", trust.verify_channel(data, signature, k.document, "devel", NOW + timedelta(minutes=1))["channel"])


if __name__ == "__main__":
    unittest.main()
