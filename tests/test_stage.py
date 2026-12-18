"""Staging of the package farm (build/stage.py)."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import hashlib
import io
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "build"))
import stage  # noqa: E402

EMPTY = hashlib.sha256(b"").hexdigest()
SET = "20261213000000"


def frame(data: bytes, name: str, digest: str | None = None, size: int | None = None) -> bytes:
    return (f"FSSTAGE1 {digest or hashlib.sha256(data).hexdigest()} {len(data) if size is None else size} {name}\n".encode()
            + data)


class SignatureTests(unittest.TestCase):
    """The examples of the AWS Signature Version 4 documentation for S3 (its published example key, split so that no scanner
    takes it for a real one)."""
    ACCESS, SECRET = "AKIA" + "IOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/" + "bPxRfiCYEXAMPLEKEY"

    def test_get_object(self):
        header, _ = stage.authorization("GET", "examplebucket.s3.amazonaws.com", "/test.txt", {}, {"Range": "bytes=0-9"},
                                        EMPTY, self.ACCESS, self.SECRET, "20130524T000000Z", "us-east-1")
        self.assertEqual(header, f"AWS4-HMAC-SHA256 Credential={self.ACCESS}/20130524/us-east-1/s3/aws4_request, "
                                 "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, "
                                 "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41")

    def test_list_objects(self):
        header, _ = stage.authorization("GET", "examplebucket.s3.amazonaws.com", "/", {"max-keys": "2", "prefix": "J"}, {},
                                        EMPTY, self.ACCESS, self.SECRET, "20130524T000000Z", "us-east-1")
        self.assertTrue(header.endswith("Signature=34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7"), header)


class FakeSession:
    def credentials(self):
        return {"AWS_ACCESS_KEY_ID": "id", "AWS_SECRET_ACCESS_KEY": "secret", "AWS_SESSION_TOKEN": "token"}


class FakeOpener:
    """R2 as urllib sees it: HEAD, PUT with If-None-Match and LIST."""

    def __init__(self, failures: int = 0):
        self.objects, self.requests, self.failures = {}, [], failures

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        if self.failures:
            self.failures -= 1
            raise urllib.error.HTTPError(request.full_url, 503, "busy", {}, None)
        path = request.full_url.split("/freesense-pkg2/", 1)[-1].split("?", 1)[0]
        if request.get_method() == "PUT":
            if request.get_header("If-none-match") == "*" and path in self.objects:
                raise urllib.error.HTTPError(request.full_url, 412, "exists", {}, None)
            data = request.data.read()
            if hashlib.sha256(data).hexdigest() != request.get_header("X-amz-content-sha256"):
                raise urllib.error.HTTPError(request.full_url, 400, "XAmzContentSHA256Mismatch", {}, None)
            self.objects[path] = data
            return io.BytesIO(b"")
        if request.get_method() == "HEAD":
            if path not in self.objects:
                raise urllib.error.HTTPError(request.full_url, 404, "missing", {}, None)
            return io.BytesIO(b"")
        raise AssertionError(request.get_method())


class StoreTests(unittest.TestCase):
    def test_put_signs_the_content_and_never_replaces(self):
        opener = FakeOpener()
        store = stage.Store(FakeSession(), opener, pause=lambda _: None)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "php86-8.6.1.pkg"
            path.write_bytes(b"package")
            digest = hashlib.sha256(b"package").hexdigest()
            name = stage.key(SET, digest, path.name)
            self.assertTrue(store.put(name, path, digest))
            self.assertFalse(store.put(name, path, digest))
            self.assertTrue(store.exists(name))
            self.assertFalse(store.exists(name + "x"))
            request = opener.requests[0]
            self.assertIn("x-amz-security-token", request.get_header("Authorization"))
            self.assertEqual(request.get_header("X-amz-meta-sha256"), digest)
            self.assertTrue(request.full_url.startswith(f"{stage.ENDPOINT}/{stage.BUCKET}/{stage.STAGING}/{SET}/{digest}/"))

    def test_a_busy_store_is_asked_again(self):
        opener = FakeOpener(failures=2)
        store = stage.Store(FakeSession(), opener, pause=lambda _: None)
        self.assertFalse(store.exists("pin/freebsd-16-amd64/staging/x"))
        self.assertEqual(len(opener.requests), 3)

    def test_keys_stay_below_the_staging_prefix_of_a_set(self):
        for bad_set, bad_name in (("../sets", "a.pkg"), (SET, "../a.pkg"), (SET, "a.txt"), (SET, "/a.pkg")):
            with self.assertRaises(ValueError):
                stage.key(bad_set, "0" * 64, bad_name)


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.stream = self.root / "stream"
        self.got = []
        self.receiver = stage.Receiver(self.stream, self.root / "staged", lambda path, digest: self.got.append(
            (path.name, path.read_bytes(), digest)), say=lambda _: None)

    def tearDown(self):
        self.directory.cleanup()

    def append(self, data: bytes) -> None:
        with self.stream.open("ab") as sink:
            sink.write(data)

    def test_frames_arrive_whole_and_a_partial_frame_waits(self):
        whole = frame(b"first", "a-1.pkg")
        second = frame(b"second package", "b-2.pkg")
        self.append(whole + second[:20])
        self.receiver.poll()
        self.assertEqual([name for name, _, _ in self.got], ["a-1.pkg"])
        self.append(second[20:])
        self.receiver.poll()
        self.assertEqual([(name, data) for name, data, _ in self.got], [("a-1.pkg", b"first"), ("b-2.pkg", b"second package")])
        self.assertEqual(self.receiver.dropped, 0)

    def test_a_damaged_frame_is_dropped_and_the_next_one_kept(self):
        self.append(b"noise" + frame(b"good", "c-1.pkg", digest="0" * 64) + frame(b"kept", "d-1.pkg"))
        self.receiver.poll()
        self.assertEqual([name for name, _, _ in self.got], ["d-1.pkg"])
        self.assertEqual(self.receiver.dropped, 1)
        self.assertFalse(list((self.root / "staged").glob(".*.part")))

    def test_a_frame_with_a_bad_name_is_not_written(self):
        self.append(frame(b"x", "../../evil.pkg") + frame(b"y", "e-1.pkg"))
        self.receiver.poll()
        self.assertEqual([name for name, _, _ in self.got], ["e-1.pkg"])
        self.assertEqual(sorted(path.name for path in (self.root / "staged").iterdir()), ["e-1.pkg"])


class RestoreTests(unittest.TestCase):
    def test_the_newest_staged_package_of_each_name_and_nothing_else(self):
        below = stage.prefix(SET)
        a1, a2, b = "a" * 64, "b" * 64, "c" * 64
        objects = [
            {"Key": f"{below}{a1}/php86-8.6.1.pkg", "LastModified": "2026-12-18T10:00:00.000Z"},
            {"Key": f"{below}{a2}/php86-8.6.1.pkg", "LastModified": "2026-12-18T11:00:00.000Z"},
            {"Key": f"{below}{b}/meson-1.12.1.pkg", "LastModified": "2026-12-18T09:00:00.000Z"},
            {"Key": f"{below}{b}/not-a-package.txt", "LastModified": "2026-12-18T12:00:00.000Z"},
            {"Key": f"{stage.STAGING}/20261206000000/{b}/old-1.pkg", "LastModified": "2026-12-18T12:00:00.000Z"},
        ]
        self.assertEqual(stage.newest(objects, SET), {"php86-8.6.1.pkg": (a2, f"{below}{a2}/php86-8.6.1.pkg"),
                                                      "meson-1.12.1.pkg": (b, f"{below}{b}/meson-1.12.1.pkg")})

        class Listing:
            def list(self, prefix):
                return objects
        fetched = []

        def fetch_file(path, urls, digest, _):
            fetched.append((path.name, urls, digest))
            return path
        lock = {"freebsd_base": {"set": SET, "mirror": f"https://pkg2.example/{stage.PIN_PREFIX}"}}
        files = stage.restore(Listing(), lock, Path("/x"), {"meson-1.12.1.pkg": b}, fetch_file, say=lambda _: None)
        self.assertEqual([path.name for path in files], ["php86-8.6.1.pkg"])
        self.assertEqual(fetched, [("php86-8.6.1.pkg", [f"https://pkg2.example/{below}{a2}/php86-8.6.1.pkg"], a2)])

    def test_staging_only_in_the_farm_job(self):
        job = {"FREESENSE_FARM_STAGE": "true", "ACTIONS_ID_TOKEN_REQUEST_URL": "https://t", "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "x"}
        self.assertTrue(stage.enabled(job))
        self.assertFalse(stage.enabled({**job, "FREESENSE_FARM_STAGE": "false"}))
        self.assertFalse(stage.enabled({"FREESENSE_FARM_STAGE": "true"}))
        self.assertEqual(stage.session(job).role, "v2-farm-stager")


if __name__ == "__main__":
    unittest.main()
