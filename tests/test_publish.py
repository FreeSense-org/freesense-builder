"""The 2.0 publisher (scripts/ci/publish.py) against a fake GitHub identity, broker and bucket. No network."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
import unittest.mock

CI = Path(__file__).resolve().parents[1] / "scripts/ci"
sys.dont_write_bytecode = True
sys.path.insert(0, str(CI))
import publish  # noqa: E402

BUILD = "2.0.0-dev.20261129.7"
NOW = datetime(2026, 11, 29, 22, 0, tzinfo=timezone.utc)
OIDC = {"ACTIONS_ID_TOKEN_REQUEST_URL": "https://actions.example.test/token?api=1", "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-token"}


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    return path


class Build:
    """The three artifacts of a tested build, with synthetic files."""

    def __init__(self, root: Path, signed: bool = True):
        self.installer, self.cloud, self.results = root / "installer", root / "cloud", root / "results"
        self.staging = root / "staging"
        self.staging.mkdir()
        self.iso = write(self.installer / f"FreeSense-{BUILD}-amd64.iso", "iso")
        write(self.results / "iso/manifest.json", json.dumps({"build_id": BUILD, "iso": self.iso.name, "sha256": digest(self.iso),
                                                              "repository_signed": signed}))
        write(self.results / "smoke.json", json.dumps({"sha256": digest(self.iso), "result": "passed"}))
        write(self.results / "CHANGES.md", "# Changes\n")
        write(self.results / "sources.json", json.dumps({"build_id": BUILD, "repositories": {
            name: hashlib.sha1(name.encode()).hexdigest() for name in publish.SOURCES}}))
        files = []
        for filesystem in ("ufs", "zfs"):
            for form in ("raw", "qcow2", "vmdk"):
                path = write(self.cloud / f"cloud/FreeSense-{BUILD}-amd64-{filesystem}.{form}.xz", filesystem + form)
                files.append({"file": path.name, "filesystem": filesystem, "format": form, "compression": "xz",
                              "sha256": digest(path), "size": path.stat().st_size})
        self.sums = write(self.cloud / "cloud/SHA256SUMS", "".join(f"{e['sha256']}  {e['file']}\n" for e in files))
        write(self.cloud / "cloud/manifest.json", json.dumps({"build_id": BUILD, "repository_signed": signed, "files": files}))
        write(self.cloud / "cloud-smoke.json", json.dumps({"result": "passed", "images": [
            {"file": e["file"], "sha256": e["sha256"]} for e in files]}))

    def release(self, **changes):
        values = {"build_id": BUILD, "installer": self.installer, "cloud": self.cloud, "results": self.results,
                  "iso_sha256": digest(self.iso), "sums_sha256": digest(self.sums), "staging": self.staging}
        return publish.release(**{**values, **changes})


class Bucket:
    """head-object and conditional put-object of one bucket, as the aws command would."""

    def __init__(self):
        self.objects, self.puts, self.environments = {}, [], []

    def __call__(self, arguments, environment):
        self.environments.append(environment)
        value = lambda name: arguments[arguments.index(name) + 1]
        assert value("--bucket") == publish.BUCKET and value("--endpoint-url") == publish.ENDPOINT
        key = value("--key")
        if arguments[:2] == ["s3api", "head-object"]:
            if key not in self.objects:
                return 254, "An error occurred (404) when calling the HeadObject operation: Not Found"
            body, sha = self.objects[key]
            return 0, json.dumps({"ContentLength": len(body), "Metadata": {"sha256": sha}})
        if arguments[:2] == ["s3api", "get-object"]:
            if key not in self.objects:
                return 254, "An error occurred (NoSuchKey) when calling the GetObject operation"
            Path(arguments[-1]).write_bytes(self.objects[key][0])
            return 0, json.dumps({"ETag": self.etag(key)})
        assert arguments[:2] == ["s3api", "put-object"], arguments
        if key == publish.LATEST:
            assert value("--cache-control") == publish.LATEST_CACHE
            if "--if-match" in arguments:
                if key not in self.objects or value("--if-match") != self.etag(key):
                    return 254, "PreconditionFailed"
            elif value("--if-none-match") != "*" or key in self.objects:
                return 254, "PreconditionFailed"
        else:
            assert value("--if-none-match") == "*" and value("--cache-control") == publish.CACHE
            if key in self.objects:
                return 254, "PreconditionFailed"
        self.objects[key] = (Path(value("--body")).read_bytes(), value("--metadata").removeprefix("sha256="))
        self.puts.append(key)
        return 0, "{}"

    def etag(self, key):
        return '"' + hashlib.md5(self.objects[key][0]).hexdigest() + '"'


class Broker:
    def __init__(self, lifetime=timedelta(minutes=30), **changes):
        self.requests, self.lifetime, self.changes, self.clock = [], lifetime, changes, [NOW]

    def __call__(self, request):
        self.requests.append(request)
        if request.full_url.startswith("https://actions.example.test/"):
            return 200, json.dumps({"value": "identity.jwt.value"}).encode()
        assert request.full_url == publish.BROKER and request.get_method() == "POST"
        answer = {"schema_version": publish.RESPONSE_SCHEMA, "access_key_id": "a" * 32, "secret_access_key": "b" * 64,
                  "session_token": base64.b64encode(b"jwt/x.y.z").decode(), "endpoint": publish.ENDPOINT, "region": "auto",
                  "bucket": publish.BUCKET, "prefix": "v2", "expires_at": (self.clock[0] + self.lifetime).isoformat().replace("+00:00", "Z")}
        return 200, json.dumps({**answer, **self.changes}).encode()


def session(broker: Broker, said: list) -> publish.Session:
    return publish.Session(OIDC, fetcher=broker, now=lambda: broker.clock[0], say=said.append)


class ReleaseTests(unittest.TestCase):
    def test_the_release_lists_every_file_and_ends_with_the_complete_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            build = Build(Path(tmp))
            objects = build.release()
            names = [name for name, _, _ in objects]
            self.assertEqual("complete.json", names[-1])
            self.assertEqual(["SHA256SUMS", "CHANGES.md", "manifest.json"], names[-4:-1])
            self.assertEqual(11, len(names))
            manifest = json.loads((build.staging / "manifest.json").read_text())
            self.assertTrue(manifest["experimental"])
            self.assertIsNone(manifest["channel"])
            self.assertEqual(7, len(manifest["files"]))
            self.assertEqual(7, len((build.staging / "SHA256SUMS").read_text().splitlines()))
            complete = json.loads((build.staging / "complete.json").read_text())
            self.assertEqual(names[:-1], [entry["file"] for entry in complete["objects"]])
            for _, path, sha in objects:
                self.assertEqual(digest(path), sha)
            # The same artifacts give the same objects, so a repeated publish job finds them as they are.
            self.assertEqual([sha for _, _, sha in objects], [sha for _, _, sha in build.release()])

    def test_anything_that_differs_from_what_was_built_and_tested_is_refused(self):
        def changed(act, message, signed=True, **values):
            with tempfile.TemporaryDirectory() as tmp:
                build = Build(Path(tmp), signed)
                checksums = {"iso_sha256": digest(build.iso), "sums_sha256": digest(build.sums)}
                act(build)
                with self.assertRaisesRegex(ValueError, message):
                    build.release(**{**checksums, **values})

        image = f"cloud/FreeSense-{BUILD}-amd64-zfs.vmdk.xz"
        changed(lambda b: b.iso.write_text("other"), "build runner made and tested")
        changed(lambda b: (b.cloud / image).write_text("other"), "differs from its checksum")
        changed(lambda b: b.sums.write_text("x"), "checksum list")
        changed(lambda b: (b.results / "smoke.json").write_text("{}"), "made and tested")
        changed(lambda b: (b.cloud / "cloud-smoke.json").write_text('{"result": "passed", "images": []}'), "tested")
        changed(lambda b: None, "signed repository", signed=False)
        changed(lambda b: (b.results / "CHANGES.md").unlink(), "CHANGES.md")
        changed(lambda b: (b.results / "sources.json").unlink(), "sources.json is missing")
        changed(lambda b: write(b.results / "sources.json", json.dumps({"build_id": "2.0.0-dev.20261128.6", "repositories": {}})),
                "another build")
        changed(lambda b: write(b.results / "sources.json", json.dumps({"build_id": BUILD, "repositories": {"freesense": "x"}})),
                "a commit for each")
        changed(lambda b: None, "build ID", build_id="1.2.0-dev.20261129.7")
        changed(lambda b: None, "build ID", build_id="../x")
        changed(lambda b: None, "checksums are missing", iso_sha256="")

    def test_an_object_too_large_for_one_put_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp, unittest.mock.patch.object(publish, "MAX_OBJECT", 2):
            with self.assertRaisesRegex(ValueError, "larger than one object"):
                Build(Path(tmp)).release()


class UploadTests(unittest.TestCase):
    def test_everything_goes_below_the_build_and_a_repeat_uploads_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            objects = Build(Path(tmp)).release()
            bucket, broker, said = Bucket(), Broker(), []
            keys = publish.upload(BUILD, objects, session(broker, said), run=bucket, say=said.append)
            self.assertEqual(keys, bucket.puts)
            self.assertTrue(all(key.startswith(f"v2/releases/devel/{BUILD}/") for key in keys))
            self.assertTrue(keys[-1].endswith("/complete.json"))
            self.assertEqual(2, len(broker.requests), "one identity and one credential")
            bucket.puts.clear()
            publish.upload(BUILD, objects, session(Broker(), said), run=bucket, say=said.append)
            self.assertEqual([], bucket.puts)

    def test_an_object_with_other_content_is_never_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            objects = Build(Path(tmp)).release()
            bucket = Bucket()
            key = f"v2/releases/devel/{BUILD}/{objects[2][0]}"
            bucket.objects[key] = (b"other", "0" * 64)
            with self.assertRaisesRegex(ValueError, "nothing is replaced"):
                publish.upload(BUILD, objects, session(Broker(), []), run=bucket, say=lambda _: None)
            self.assertEqual(b"other", bucket.objects[key][0])
            self.assertFalse([k for k in bucket.objects if k.endswith("complete.json")])

    def test_a_failed_upload_stops_before_the_complete_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            objects = Build(Path(tmp)).release()
            bucket = Bucket()

            def run(arguments, environment):
                if arguments[1] == "put-object" and any("manifest.json" in a for a in arguments):
                    return 254, "AccessDenied"
                return bucket(arguments, environment)

            with self.assertRaisesRegex(ValueError, "AccessDenied"):
                publish.upload(BUILD, objects, session(Broker(), []), run=run, say=lambda _: None)
            self.assertFalse([k for k in bucket.objects if k.endswith("complete.json")])


def latest(build: Build, build_id: str = BUILD, now: datetime = NOW) -> dict:
    document = publish.latest_document(BUILD, build.staging / "manifest.json", build.results, now)
    return {**document, "build_id": build_id}


class LatestTests(unittest.TestCase):
    def test_the_pointer_names_the_build_its_files_and_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            build = Build(Path(tmp))
            build.release()
            document = latest(build)
            base = f"https://downloads.freesense.org/v2/releases/devel/{BUILD}/"
            self.assertEqual("freesense.v2-latest/v1", document["schema"])
            self.assertEqual("2026-11-29T22:00:00Z", document["published_at"])
            self.assertEqual((base, base + "SHA256SUMS", base + "CHANGES.md"),
                             (document["url"], document["checksums_url"], document["changes_url"]))
            self.assertEqual(7, len(document["files"]))
            self.assertTrue(all(entry["url"] == base + entry["file"] for entry in document["files"]))
            self.assertEqual(["installer"] + ["cloud"] * 6, [entry["kind"] for entry in document["files"]])
            self.assertEqual({"freesense", "freesense-system-ports", "freesense-packages", "freesense-builder"},
                             set(document["sources"]))

    def test_the_pointer_moves_forward_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            build = Build(Path(tmp))
            build.release()
            bucket, said = Bucket(), []
            move = lambda build_id: publish.move_latest(latest(build, build_id), build.staging, session(Broker(), said),
                                                        run=bucket, say=said.append)
            self.assertTrue(move(BUILD), "the first build creates it")
            self.assertEqual(BUILD, json.loads(bucket.objects[publish.LATEST][0])["build_id"])
            self.assertFalse(move(BUILD), "a repeat of the same build changes nothing")
            self.assertTrue(move("2.0.0-dev.20261130.8"), "a newer build moves it")
            self.assertFalse(move("2.0.0-dev.20261129.9"), "an older build leaves it")
            self.assertEqual("2.0.0-dev.20261130.8", json.loads(bucket.objects[publish.LATEST][0])["build_id"])
            self.assertEqual(2, bucket.puts.count(publish.LATEST), "created once, moved once")

    def test_a_pointer_changed_by_another_run_meanwhile_is_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            build = Build(Path(tmp))
            build.release()
            bucket = Bucket()
            bucket.objects[publish.LATEST] = (json.dumps({"build_id": "2.0.0-dev.20261128.1"}).encode(), "0" * 64)

            def run(arguments, environment):
                answer = bucket(arguments, environment)
                if arguments[1] == "get-object":
                    bucket.objects[publish.LATEST] = (b'{"build_id": "2.0.0-dev.20261128.2"}', "1" * 64)
                return answer

            with self.assertRaisesRegex(ValueError, "another run"):
                publish.move_latest(latest(build), build.staging, session(Broker(), []), run=run, say=lambda _: None)
            self.assertIn(b"20261128.2", bucket.objects[publish.LATEST][0])

    def test_a_failed_read_is_not_taken_for_a_missing_pointer(self):
        with tempfile.TemporaryDirectory() as tmp:
            build = Build(Path(tmp))
            build.release()
            with self.assertRaisesRegex(ValueError, "AccessDenied"):
                publish.move_latest(latest(build), build.staging, session(Broker(), []),
                                    run=lambda arguments, environment: (254, "AccessDenied"), say=lambda _: None)


class CredentialTests(unittest.TestCase):
    def test_the_role_is_asked_for_with_the_job_identity_and_secrets_are_masked_not_exported(self):
        broker, said = Broker(), []
        values = session(broker, said).credentials()
        identity, request = broker.requests
        self.assertIn("audience=https%3A%2F%2Fr2-credentials.freesense.org", identity.full_url)
        self.assertEqual("Bearer request-token", identity.get_header("Authorization"))
        self.assertEqual("Bearer identity.jwt.value", request.get_header("Authorization"))
        self.assertEqual({"schema_version": "fsbuild.credential-request/v1", "role": "v2-download-writer"}, json.loads(request.data))
        self.assertEqual(3, len([line for line in said if line.startswith("::add-mask::")]))
        self.assertEqual("a" * 32, values["AWS_ACCESS_KEY_ID"])
        self.assertNotIn("a" * 32, publish.os.environ.values())

    def test_a_session_near_its_end_is_renewed(self):
        broker = Broker()
        current = session(broker, [])
        current.credentials()
        current.credentials()
        self.assertEqual(2, len(broker.requests))
        broker.clock[0] = NOW + timedelta(minutes=20)
        current.credentials()
        self.assertEqual(4, len(broker.requests))

    def test_another_bucket_prefix_endpoint_or_lifetime_is_refused(self):
        for broker in (Broker(bucket="freesense-pkg"), Broker(prefix="v1"), Broker(endpoint="https://example.test"),
                       Broker(schema_version="x"), Broker(lifetime=timedelta(minutes=1)), Broker(lifetime=timedelta(hours=30)),
                       Broker(access_key_id="")):
            with self.assertRaises(ValueError):
                session(broker, []).credentials()

    def test_refusals_are_not_retried_and_a_job_without_identity_is_told_so(self):
        calls = []

        def denied(request):
            calls.append(request)
            return 403, b""

        with self.assertRaisesRegex(ValueError, "answered 403"):
            publish.request_json(publish.urllib.request.Request("https://example.test"), "the broker", denied, pause=calls.append)
        self.assertEqual(1, len(calls))
        busy = iter([(503, b""), (200, b'{"a": 1}')])
        self.assertEqual({"a": 1}, publish.request_json(publish.urllib.request.Request("https://example.test"), "x",
                                                        lambda _: next(busy), pause=lambda _: None))
        with self.assertRaisesRegex(ValueError, "no OIDC identity"):
            publish.Session({}).credentials()


if __name__ == "__main__":
    unittest.main()
