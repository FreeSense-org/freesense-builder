"""Offline publication of a 2.0 release (layers, signed manifest, trust root, test channel) and the promotion to devel."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import base64
import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
import urllib.error
from unittest.mock import patch

from trust_fixtures import openssl_key, pkg_key_files
import publish
import publish_optional
import publish_system as system
import sign_release
import trust

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
BUILD = "2.0.0-dev.20261203.1"
NEXT_BUILD = "2.0.0-dev.20261204.2"
OPTIONAL = "c" * 64
# What the broker role v2-system-writer may write (docs/credential-broker.md of the broker diff).
SYSTEM_WRITER = ("v2/base/", "v2/system/", "v2/releases/")
SYSTEM_OBJECTS = {"v2/channels/test.json", "v2/channels/test.json.sig", "v2/trust/root.json", "v2/trust/root.json.sig"}
PROMOTE_OBJECTS = {"v2/channels/devel.json", "v2/channels/devel.json.sig"}


class Bucket:
    """A fake freesense-pkg2 that honours If-Match and If-None-Match like R2."""

    def __init__(self):
        self.objects = {}
        self.puts = []

    def __call__(self, command, environment):
        args = dict(zip(command[2:-1:2], command[3::2])) if command[1] == "get-object" else dict(zip(command[2::2], command[3::2]))
        key = args["--key"]
        if command[1] == "head-object":
            found = self.objects.get(key)
            return (0, json.dumps({"ContentLength": len(found[0]), "ETag": found[1], "Metadata": {"sha256": found[2]}})) if found else (254, "404")
        if command[1] == "get-object":
            if "--if-match" in args and args["--if-match"] != self.objects[key][1]:
                return 254, "412"
            Path(command[-1]).write_bytes(self.objects[key][0])
            return 0, "{}"
        body = Path(args["--body"]).read_bytes()
        if "--if-none-match" in args and key in self.objects:
            return 254, "412"
        if "--if-match" in args and (key not in self.objects or self.objects[key][1] != args["--if-match"]):
            return 254, "412"
        self.objects[key] = (body, f'"etag{len(self.puts)}"', args["--metadata"].removeprefix("sha256="))
        self.puts.append(key)
        return 0, "{}"

    def public(self, key, limit=0):
        if key not in self.objects:
            raise urllib.error.HTTPError(key, 404, "not found", {}, None)
        return self.objects[key][0]


def tar_of(path: Path, name: str, body: bytes) -> list:
    contents = {f"All/{name}.pkg": body, "meta": b"m", "meta.conf": b"m", "packagesite.pkg": b"signed" + body}
    with tarfile.open(path, "w") as tar:
        for member_name, data in contents.items():
            member = tarfile.TarInfo("./" + member_name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return [{"file": f"{name}.pkg", "sha256": hashlib.sha256(body).hexdigest(), "size": len(body)}]


class Environment(unittest.TestCase):
    """Keys, committed trust files, a bucket and a signed release artifact, all in a temporary directory."""

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.dir = Path(work.name)
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        self.bucket = Bucket()
        self.session = system.SystemSession({})
        for target, value in ((self.session, {}),):
            patcher = patch.object(target, "credentials", return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.root_path, self.root_public = openssl_key(self.dir, "root")
        self.promote_path, self.promote_public = openssl_key(self.dir, "promote")
        private, public = pkg_key_files(b"k" * 32)
        self.key_b64 = base64.b64encode(private).decode()
        self.signing = trust.PkgKey(private)
        keys = self.dir / "keys"
        keys.mkdir()
        (keys / "pkg.pub").write_bytes(public)
        (keys / "root.pub").write_text(trust.pem_public(self.root_public), encoding="ascii")
        self.trust_dir = self.dir / "trust"
        self.trust_dir.mkdir()
        self.write_root(1)
        for target, name, value in ((system, "ROOT_PUBLIC", keys / "root.pub"), (system, "TRUST_ROOT", self.trust_dir / "root.json"),
                                    (sign_release, "PUBLIC_KEY", keys / "pkg.pub")):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.public = self.bucket.public
        self.layers = {}

    def write_root(self, version, revoked=(), expires=None):
        document = trust.build_root(version, expires or NOW + timedelta(days=180),
                                    [trust.key_entry("signing", self.signing.public), trust.key_entry("promote", self.promote_public)],
                                    list(revoked))
        data = trust.canonical(document)
        (self.trust_dir / "root.json").write_bytes(data)
        (self.trust_dir / "root.json.sig").write_bytes(trust.encode_signature(trust.sign_with_pem(self.root_path, data)))
        self.document = document
        return data

    def artifact(self, build_id=BUILD, sequence_before=0, security=False, mutate=None):
        """The signing job's output for one build, and the arguments the publisher gets."""
        folder = self.dir / f"artifact-{build_id}"
        folder.mkdir()
        digests, records = {}, {}
        for layer in ("base", "system"):
            archive, record = folder / f"{layer}-repository.tar", folder / f"{layer}.json"
            packages = tar_of(archive, f"FreeSense-{layer}-{build_id}", layer.encode() + build_id.encode())
            record.write_text(json.dumps({"repository": f"FreeSense-{layer}", "packages": packages}), encoding="utf-8")
            digests[layer], records[layer] = publish.sha256(archive), publish.sha256(record)
        unsigned = self.dir / f"unsigned-{build_id}.json"
        unsigned.write_text(json.dumps({"id": build_id, "reboot_required": False, "changes": ["x"],
                                        "sources": {"freebsd_snapshot": "20261117"}}), encoding="utf-8")
        arguments = SimpleNamespace(build_id=build_id, manifest_unsigned=unsigned, output=folder, base_tar=folder / "base-repository.tar",
                                    system_tar=folder / "system-repository.tar", optional_digest=OPTIONAL,
                                    security="true" if security else "false", packages_json=None, key_file=None)
        if mutate:
            mutate(arguments)
        sign_release.release(arguments, {sign_release.SIGNING_ENV: self.key_b64}, NOW, lambda channel: sequence_before)
        return SimpleNamespace(build_id=build_id, artifact=folder, optional_digest=OPTIONAL, base_repository_sha256=digests["base"],
                               base_record_sha256=records["base"], system_repository_sha256=digests["system"],
                               system_record_sha256=records["system"])

    def optional_receipt(self):
        receipt = {"schema": "freesense.v2-optional/v1", "architecture": "amd64", "fingerprint": OPTIONAL, "files": [{"path": "x"}]}
        self.bucket.objects[f"v2/optional/{OPTIONAL}/amd64/complete.json"] = (json.dumps(receipt).encode(), '"o"', "x")

    def publish(self, args, now=NOW):
        self.optional_receipt()
        return system.publish_build(args, self.session, now, self.bucket, self.public, lambda key, path, digest: None, lambda _: None)

    def stored(self, key):
        return self.bucket.objects[key][0]


class BuildPublicationTests(Environment):
    def test_a_build_publishes_layers_manifest_root_and_the_test_channel_in_that_order(self):
        args = self.artifact()
        self.publish(args)
        puts = self.bucket.puts
        layers = [key for key in puts if key.startswith(("v2/base/", "v2/system/"))]
        self.assertEqual(layers, puts[:len(layers)])
        self.assertTrue(layers[len(layers) // 2 - 1].endswith("/complete.json") and layers[-1].endswith("/complete.json"))
        self.assertEqual([f"v2/releases/{BUILD}.json", f"v2/releases/{BUILD}.json.sig", "v2/trust/root.json", "v2/trust/root.json.sig",
                          "v2/channels/test.json", "v2/channels/test.json.sig"], puts[len(layers):])
        # Everything is inside what the broker role allows.
        self.assertTrue(all(key.startswith(SYSTEM_WRITER) or key in SYSTEM_OBJECTS for key in puts), puts)
        self.assertFalse(any("devel" in key for key in puts))
        document = trust.verify_channel(self.stored("v2/channels/test.json"), self.stored("v2/channels/test.json.sig"), self.document, "test", NOW)
        self.assertEqual((1, BUILD), (document["sequence"], document["release"]["id"]))
        manifest = trust.verify_manifest(self.stored(f"v2/releases/{BUILD}.json"), self.stored(f"v2/releases/{BUILD}.json.sig"), self.document)
        self.assertEqual(f"https://pkg2.freesense.org/v2/system/{args.system_repository_sha256}/amd64/", manifest["system"]["url"])
        self.assertEqual(OPTIONAL, manifest["optional"]["digest"])
        self.assertEqual(document["release"]["sha256"], trust.sha256_hex(self.stored(f"v2/releases/{BUILD}.json")))
        self.assertEqual(trust.canonical(document), self.stored("v2/channels/test.json"))

    def test_the_next_build_raises_the_sequence_by_one_and_a_rerun_changes_nothing(self):
        self.publish(self.artifact())
        count = len(self.bucket.puts)
        second = self.artifact(NEXT_BUILD, sequence_before=1, security=True)
        self.publish(second)
        channel = json.loads(self.stored("v2/channels/test.json"))
        self.assertEqual((2, NEXT_BUILD), (channel["sequence"], channel["release"]["id"]))
        self.assertTrue(json.loads(self.stored(f"v2/releases/{NEXT_BUILD}.json"))["security"])
        self.assertGreater(len(self.bucket.puts), count)
        # The trust root was live already: not written again.
        self.assertEqual(1, self.bucket.puts.count("v2/trust/root.json"))

    def test_the_same_release_again_writes_nothing(self):
        args = self.artifact()
        self.publish(args)
        count = len(self.bucket.puts)
        self.publish(args)
        self.assertEqual(count, len(self.bucket.puts))

    def test_a_stale_sequence_is_refused(self):
        self.publish(self.artifact())
        stale = self.artifact(NEXT_BUILD, sequence_before=0)
        with self.assertRaisesRegex(ValueError, "sequence 1, the stored one is 1"):
            self.publish(stale)
        self.assertEqual(BUILD, json.loads(self.stored("v2/channels/test.json"))["release"]["id"])

    def test_a_channel_of_the_earlier_format_is_replaced_and_a_foreign_one_is_not(self):
        old = json.dumps({"schema": "freesense.v2-channel/v1", "channel": "test", "repositories": {}}).encode()
        self.bucket.objects["v2/channels/test.json"] = (old, '"old"', "x")
        self.publish(self.artifact())
        self.assertEqual(1, json.loads(self.stored("v2/channels/test.json"))["sequence"])
        self.bucket.objects["v2/channels/test.json"] = (b'{"schema": "other"}', '"x"', "x")
        with self.assertRaises(ValueError):
            self.publish(self.artifact(NEXT_BUILD, sequence_before=1))

    def test_a_concurrent_channel_change_is_refused_by_the_etag(self):
        self.publish(self.artifact())
        args = self.artifact(NEXT_BUILD, sequence_before=1)
        real = system.replace_object

        def moved(key, body, etag, *rest):
            if key == "v2/channels/test.json":
                self.bucket.objects[key] = (self.bucket.objects[key][0], '"changed"', "x")
            return real(key, body, etag, *rest)

        with patch.object(system, "replace_object", moved), self.assertRaises(ValueError):
            self.publish(args)
        self.assertEqual(BUILD, json.loads(self.stored("v2/channels/test.json"))["release"]["id"])

    def test_a_tampered_signature_publishes_nothing(self):
        for change in ("release.json.sig", "test.json.sig"):
            self.setUp()
            args = self.artifact()
            (args.artifact / change).write_bytes(trust.encode_signature(bytes(64)))
            with self.assertRaisesRegex(ValueError, "signature"):
                self.publish(args)
            self.assertEqual([], self.bucket.puts)

    def test_the_run_and_the_artifact_must_agree(self):
        args = self.artifact()
        args.optional_digest = "d" * 64
        with self.assertRaisesRegex(ValueError, "optional digest"):
            self.publish(args)
        with self.assertRaisesRegex(ValueError, "another build"):
            self.publish(SimpleNamespace(**{**vars(args), "build_id": NEXT_BUILD, "optional_digest": OPTIONAL}))
        self.assertEqual([], self.bucket.puts)

    def test_a_key_the_root_revoked_cannot_publish(self):
        args = self.artifact()
        self.write_root(2, revoked=[trust.key_id(self.signing.public)])
        with self.assertRaisesRegex(ValueError, "manifest signature"):
            self.publish(args)

    def test_the_manifest_tool_cannot_change_a_digest(self):
        def wrong(arguments):
            unsigned = json.loads(arguments.manifest_unsigned.read_text())
            unsigned["system"] = {"digest": "e" * 64}
            arguments.manifest_unsigned.write_text(json.dumps(unsigned))
        with self.assertRaisesRegex(ValueError, "not the one built in this run"):
            self.artifact(mutate=wrong)

    def test_layer_snapshots_use_their_own_record_schema(self):
        args = self.artifact()
        for layer, schema in (("base", "freesense.v2-base/v1"), ("system", "freesense.v2-system/v1")):
            staging = self.dir / f"staging-{layer}"
            staging.mkdir()
            objects = system.snapshot(layer, args.artifact / f"{layer}-repository.tar", args.artifact / f"{layer}.json",
                                      getattr(args, f"{layer}_repository_sha256"), getattr(args, f"{layer}_record_sha256"), staging)
            self.assertEqual(("complete.json", schema), (objects[-1][0], json.loads(objects[-1][1].read_bytes())["schema"]))
        # A System record is not a Base record.
        with self.assertRaisesRegex(ValueError, "unexpected repository"):
            system.snapshot("base", args.artifact / "base-repository.tar", args.artifact / "system.json",
                            args.base_repository_sha256, args.system_record_sha256, self.dir / "staging-base")

    def test_the_build_command_cannot_name_devel(self):
        with patch("sys.argv", ["publish_system.py", "--build-id", BUILD, "--channel", "devel"]), self.assertRaises(SystemExit):
            system.main()

    def test_a_release_needs_every_layer(self):
        with patch("sys.argv", ["publish_system.py", "--build-id", BUILD, "--artifact", "x"]), self.assertRaisesRegex(ValueError, "checksums"):
            system.main()


class TrustRootPublicationTests(Environment):
    def test_the_root_is_published_when_newer_and_never_downgraded(self):
        self.assertTrue(system.publish_root(self.session, NOW, self.bucket, self.public, lambda _: None))
        self.assertEqual(["v2/trust/root.json", "v2/trust/root.json.sig"], self.bucket.puts)
        self.assertFalse(system.publish_root(self.session, NOW, self.bucket, self.public, lambda _: None))
        self.assertEqual(2, len(self.bucket.puts))
        self.write_root(2)
        self.assertTrue(system.publish_root(self.session, NOW, self.bucket, self.public, lambda _: None))
        self.assertEqual(2, json.loads(self.stored("v2/trust/root.json"))["version"])
        # The repository's copy is older than the live one: skipped.
        self.write_root(1)
        self.assertFalse(system.publish_root(self.session, NOW, self.bucket, self.public, lambda _: None))
        self.assertEqual(2, json.loads(self.stored("v2/trust/root.json"))["version"])

    def test_the_same_version_with_other_content_is_refused(self):
        system.publish_root(self.session, NOW, self.bucket, self.public, lambda _: None)
        self.write_root(1, revoked=["0" * 16])
        with self.assertRaisesRegex(ValueError, "other content"):
            system.publish_root(self.session, NOW, self.bucket, self.public, lambda _: None)

    def test_the_root_signature_is_checked_before_anything_is_uploaded(self):
        (self.trust_dir / "root.json.sig").write_bytes(trust.encode_signature(bytes(64)))
        with self.assertRaisesRegex(ValueError, "root signature"):
            system.publish_root(self.session, NOW, self.bucket, self.public, lambda _: None)
        self.assertEqual([], self.bucket.puts)
        self.write_root(1, expires=NOW - timedelta(days=1))
        with self.assertRaisesRegex(ValueError, "expired"):
            system.publish_root(self.session, NOW, self.bucket, self.public, lambda _: None)


class PromotionTests(Environment):
    def setUp(self):
        super().setUp()
        self.publish(self.artifact())
        self.promote_session = system.PromoteSession({})
        patcher = patch.object(self.promote_session, "credentials", return_value={})
        patcher.start()
        self.addCleanup(patcher.stop)

    def proposal(self, release_id=BUILD, sequence=1, now=NOW, signer=None, sha=None):
        manifest = self.stored(f"v2/releases/{release_id}.json")
        document = trust.build_channel("devel", sequence, now, release_id, sha or trust.sha256_hex(manifest))
        data = trust.canonical(document)
        signature = (signer or (lambda m: trust.sign_with_pem(self.promote_path, m)))(data)
        return base64.b64encode(data).decode(), base64.b64encode(signature).decode()

    def promote(self, document, signature, rollback=False, now=NOW):
        return system.promote(self.promote_session, document, signature, rollback, self.bucket, self.public, lambda: now, lambda _: None)

    def test_a_signed_proposal_moves_devel_and_nothing_else(self):
        before = len(self.bucket.puts)
        entry = self.promote(*self.proposal())
        self.assertEqual(1, entry["sequence"])
        self.assertEqual(["v2/channels/devel.json", "v2/channels/devel.json.sig"], self.bucket.puts[before:])
        self.assertTrue(set(self.bucket.puts[before:]) <= PROMOTE_OBJECTS)
        document = trust.verify_channel(self.stored("v2/channels/devel.json"), self.stored("v2/channels/devel.json.sig"), self.document, "devel", NOW)
        self.assertEqual(BUILD, document["release"]["id"])
        # The next promotion (also the same release again, which renews the expiry) is sequence 2 and nothing else.
        later = NOW + timedelta(days=20)
        self.promote(*self.proposal(sequence=2, now=later), now=later)
        self.assertEqual(2, json.loads(self.stored("v2/channels/devel.json"))["sequence"])
        with self.assertRaisesRegex(ValueError, "sequence 2, the stored one is 2"):
            self.promote(*self.proposal(sequence=2, now=later), now=later)

    def test_the_signature_must_be_the_promote_keys(self):
        for signer in (self.signing.sign, lambda m: bytes(64)):
            with self.assertRaisesRegex(ValueError, "devel channel signature"):
                self.promote(*self.proposal(signer=signer))
        other, _ = openssl_key(self.dir, "other")
        with self.assertRaisesRegex(ValueError, "devel channel signature"):
            self.promote(*self.proposal(signer=lambda m: trust.sign_with_pem(other, m)))
        # A signature over other bytes than the document.
        document, signature = self.proposal()
        changed = base64.b64encode(base64.b64decode(document).replace(b'"sequence": 1', b'"sequence": 5')).decode()
        with self.assertRaisesRegex(ValueError, "signature"):
            self.promote(changed, signature)
        self.assertFalse(any("devel" in key for key in self.bucket.puts))

    def test_a_revoked_promote_key_cannot_promote(self):
        self.write_root(2, revoked=[trust.key_id(self.promote_public)])
        with self.assertRaisesRegex(ValueError, "devel channel signature"):
            self.promote(*self.proposal())

    def test_the_proposal_must_name_the_test_release_unless_it_is_a_rollback(self):
        self.publish(self.artifact(NEXT_BUILD, sequence_before=1))
        with self.assertRaisesRegex(ValueError, "not the release of the test channel"):
            self.promote(*self.proposal(BUILD))
        self.assertEqual(BUILD, self.promote(*self.proposal(BUILD), rollback=True)["release"]["id"])
        with self.assertRaisesRegex(ValueError, "rollback names another release"):
            self.promote(*self.proposal(NEXT_BUILD, sequence=2), rollback=True)
        self.promote(*self.proposal(NEXT_BUILD, sequence=2))
        # Rolling back is a new sequence pointing at an older release, never a lower sequence.
        self.promote(*self.proposal(BUILD, sequence=3), rollback=True)
        self.assertEqual((3, BUILD), (lambda d: (d["sequence"], d["release"]["id"]))(json.loads(self.stored("v2/channels/devel.json"))))

    def test_the_manifest_and_layers_must_be_live_and_match(self):
        self.publish(self.artifact(NEXT_BUILD, sequence_before=1))
        with self.assertRaisesRegex(ValueError, "not the one the proposal names"):
            self.promote(*self.proposal(BUILD, sha="f" * 64), rollback=True)
        manifest = json.loads(self.stored(f"v2/releases/{BUILD}.json"))
        del self.bucket.objects[f"v2/system/{manifest['system']['digest']}/amd64/complete.json"]
        with self.assertRaises(urllib.error.HTTPError):
            self.promote(*self.proposal(BUILD), rollback=True)

    def test_an_old_or_future_proposal_is_refused(self):
        with self.assertRaisesRegex(ValueError, "older than 24 hours"):
            self.promote(*self.proposal(), now=NOW + timedelta(hours=25))
        with self.assertRaisesRegex(ValueError, "older than 24 hours"):
            self.promote(*self.proposal(now=NOW + timedelta(hours=2)))

    def test_an_expired_test_channel_blocks_promotion(self):
        later = NOW + timedelta(days=31)
        with self.assertRaisesRegex(ValueError, "expired"):
            self.promote(*self.proposal(now=later), now=later)

    def test_promotion_takes_no_build_options_and_a_plain_rollback_flag(self):
        with patch("sys.argv", ["publish_system.py", "--promote", "--build-id", BUILD]), self.assertRaisesRegex(ValueError, "no build"):
            system.main()

    def test_a_broken_document_is_refused(self):
        for document in ("not base64!", base64.b64encode(b"{}").decode()):
            with self.assertRaises(ValueError):
                self.promote(document, base64.b64encode(bytes(64)).decode())


class BrokerRoleTests(unittest.TestCase):
    def test_dedicated_broker_roles_and_bucket(self):
        from test_publish import Broker
        from test_publish import OIDC
        for session_class, role in ((system.SystemSession, "v2-system-writer"), (system.PromoteSession, "v2-promote-writer")):
            broker = Broker(bucket=session_class.bucket)
            session = session_class(OIDC, fetcher=broker, now=lambda: broker.clock[0], say=lambda _: None)
            session.credentials()
            self.assertEqual(role, json.loads(broker.requests[-1].data)["role"])
        wrong = Broker()
        with self.assertRaisesRegex(ValueError, "another bucket"):
            system.SystemSession(OIDC, fetcher=wrong, now=lambda: wrong.clock[0], say=lambda _: None).credentials()

    def test_layer_urls_are_immutable_digest_paths(self):
        self.assertEqual("https://pkg2.freesense.org/v2/base/" + "a" * 64 + "/amd64/", sign_release.layer_url("base", "a" * 64))


if __name__ == "__main__":
    unittest.main()
