"""Offline publication of the signed Optional package snapshot."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
import unittest.mock
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/ci"))
import publish
import publish_optional as optional


class OptionalTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.archive = self.root / "optional-repository.tar"
        self.record = self.root / "optional.json"
        self.staging = self.root / "objects"
        self.staging.mkdir()
        self.contents = {"All/example-1.0_2,1.pkg": b"synthetic package", "meta": b"metadata", "meta.conf": b"metadata", "packagesite.pkg": b"signed catalogue"}
        self.packages = [{"file": "example-1.0_2,1.pkg", "sha256": hashlib.sha256(b"synthetic package").hexdigest(),
                          "size": len(b"synthetic package")}]

    def snapshot(self, extra=None, **digests):
        with tarfile.open(self.archive, "w") as archive:
            for name, body in self.contents.items():
                member = tarfile.TarInfo("./" + name)
                member.size = len(body)
                archive.addfile(member, io.BytesIO(body))
            if extra is not None:
                archive.addfile(extra)
        self.record.write_text(json.dumps({"repository": "FreeSense-optional", "packages": self.packages}), encoding="utf-8")
        self.fingerprint = publish.sha256(self.archive)
        return optional.snapshot(self.archive, self.record, digests.get("tar", self.fingerprint),
                                 digests.get("record", publish.sha256(self.record)), self.staging)

    def test_package_names_may_carry_the_hash_of_a_base_package(self):
        for name in ("FreeBSD-at-16.snap20261127161414~2$xjaqbws9.pkg", "example-1.0_2,1.pkg"):
            self.assertTrue(optional.PACKAGE.fullmatch(name), name)
        for name in ("../x.pkg", "a/b.pkg", "x$.txt", "$x.pkg", "a b.pkg"):
            self.assertFalse(optional.PACKAGE.fullmatch(name), name)

    def test_inventory_and_manifest_complete_last(self):
        objects = self.snapshot()
        self.assertEqual(list(self.contents) + ["complete.json"], [name for name, _, _ in objects])
        manifest = json.loads(objects[-1][1].read_bytes())
        self.assertEqual(self.fingerprint, manifest["fingerprint"])
        self.assertEqual(set(self.contents), {row["path"] for row in manifest["files"]})
        for row in manifest["files"]:
            self.assertEqual(hashlib.sha256(self.contents[row["path"]]).hexdigest(), row["sha256"])

    def test_partial_run_resumes_without_overwriting_and_exposes_receipt_last(self):
        objects = self.snapshot()
        stored = {}
        order = []

        def aws(command, environment):
            self.assertEqual({}, environment)
            args = dict(zip(command[2::2], command[3::2]))
            self.assertEqual(optional.OptionalSession.bucket, args["--bucket"])
            key = args["--key"]
            if command[1] == "head-object":
                return (0, json.dumps(stored[key])) if key in stored else (254, "404")
            self.assertEqual(["s3api", "put-object"], command[:2])
            self.assertEqual("*", args["--if-none-match"])
            self.assertNotIn(key, stored)
            stored[key] = {"ContentLength": Path(args["--body"]).stat().st_size,
                           "Metadata": {"sha256": args["--metadata"].removeprefix("sha256=")}}
            order.append(key)
            return 0, "{}"

        def verify(key, path, digest):
            self.assertEqual(stored[key]["Metadata"]["sha256"], digest)
            self.assertEqual(publish.sha256(path), digest)

        session = optional.OptionalSession({})
        with patch.object(session, "credentials", return_value={}):
            def offline(*_):
                raise ValueError("public verification failed")

            with self.assertRaisesRegex(ValueError, "public verification"):
                optional.upload(objects, self.fingerprint, session, aws, offline)
            self.assertEqual(1, len(order))
            self.assertFalse(any(key.endswith("complete.json") for key in stored))
            self.assertEqual(f"{optional.PUBLIC}/v2/optional/{self.fingerprint}/amd64/",
                             optional.upload(objects, self.fingerprint, session, aws, verify))
            self.assertEqual(len(objects), len(order))
            self.assertTrue(order[-1].endswith("/complete.json"))
            stored[order[0]]["Metadata"]["sha256"] = "other"
            with self.assertRaisesRegex(ValueError, "other content"):
                optional.upload(objects, self.fingerprint, session, aws, verify)
            self.assertEqual(len(objects), len(order))

    def test_rejects_wrong_checksum_or_inventory(self):
        for digests in ({"tar": "f" * 64}, {"record": "f" * 64}, {"tar": "../other"}):
            with self.subTest(digests), self.assertRaises(ValueError):
                self.snapshot(**digests)
        self.packages[0]["size"] += 1
        with self.assertRaisesRegex(ValueError, "differs from the build record"):
            self.snapshot()

    def test_rejects_unlisted_payload(self):
        self.contents["All/other-1.pkg"] = b"other"
        with self.assertRaisesRegex(ValueError, "inventory mismatch"):
            self.snapshot()

    def test_refuses_link_or_parent_and_duplicate_catalogue(self):
        for name, kind in (("All/escape.pkg", tarfile.SYMTYPE), ("All/escape.pkg", tarfile.LNKTYPE),
                           ("All/../escape.pkg", tarfile.REGTYPE), ("meta.conf", tarfile.REGTYPE)):
            self.staging = Path(tempfile.mkdtemp(dir=self.root))
            member = tarfile.TarInfo(name)
            member.type = kind
            with self.subTest(name=name, kind=kind), self.assertRaises(ValueError):
                self.snapshot(extra=member)

    def test_release_key_must_match_configured_pin_and_never_the_test_key(self):
        key = self.root / "synthetic-pub"
        key.write_bytes(b"synthetic production public key")
        optional.require_release_key(publish.sha256(key), key)
        for pin in ("", "f" * 64, optional.TEST_KEY_SHA256):
            with self.subTest(pin), self.assertRaises(ValueError):
                optional.require_release_key(pin, key)

    def test_the_revoked_2026_12_03_key_is_rejected_even_when_the_pin_matches_it(self):
        key = self.root / "synthetic-pub"
        key.write_bytes(b"synthetic production public key")
        self.assertEqual(64, len(optional.REVOKED_KEY_SHA256))
        with unittest.mock.patch.object(publish, "sha256", return_value=optional.REVOKED_KEY_SHA256),                 self.assertRaises(ValueError):
            optional.require_release_key(optional.REVOKED_KEY_SHA256, key)

    def test_dedicated_broker_response_and_target(self):
        from test_publish import Broker
        from test_publish import OIDC
        broker = Broker(bucket=optional.OptionalSession.bucket)
        session = optional.OptionalSession(OIDC, fetcher=broker, now=lambda: broker.clock[0], say=lambda _: None)
        session.credentials()
        self.assertEqual("v2-optional-writer", json.loads(broker.requests[-1].data)["role"])
        wrong = Broker()
        with self.assertRaisesRegex(ValueError, "another bucket"):
            optional.OptionalSession(OIDC, fetcher=wrong, now=lambda: wrong.clock[0], say=lambda _: None).credentials()
