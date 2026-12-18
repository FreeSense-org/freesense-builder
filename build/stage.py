"""Staging of the package farm: every package poudriere finishes is in our R2 within seconds, so a run that stops - failed,
cancelled, timed out or crashed - loses nothing, and the next run gives poudriere what is staged (build/farm-build).

The farm VM writes each package it built to a virtio port (build/guest/farm.sh) as one frame:
    FSSTAGE1 <sha256> <size> <name>\\n<size bytes>
The VM's port is a file on the runner. Receiver reads the frames from it as they arrive and keeps each package whose
size and sha256 match its header; Uploader puts it to
    pin/freebsd-16-amd64/staging/<base set>/<sha256>/<name>
with the broker role v2-farm-stager (add and list below staging/ only, nothing else; the farm job, environment stage-2.0).
The object name holds the checksum, so an object is never replaced and nothing has to be deleted on the runner's
credential. Before the next run, restore() lists the staged packages of the base set and downloads, per package name, the
newest one, checked against the sha256 in its name. Nothing a build or a device installs reads staging/: packages are
trusted only in a catalogue signed by the farm key (scripts/ci/signing.md). publish-farm clears staging/<set>/ after a
complete run, and the pin renewal clears it with its base set.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

from datetime import datetime, timezone
import hashlib
import hmac
import os
from pathlib import Path
import queue
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree

BUILD = Path(__file__).resolve().parent
sys.path.insert(0, str(BUILD))
sys.path.insert(0, str(BUILD.parent / "scripts/ci"))
import line as release_line  # noqa: E402

LINE = release_line.active()
ENDPOINT = LINE.data["r2"]["endpoint"]
BUCKET = LINE.data["r2"]["bucket_pkg"]
PIN_PREFIX = LINE.data["r2"]["pin_prefix"]
STAGING = f"{PIN_PREFIX}/staging"
MAGIC = b"FSSTAGE1 "
NAME = r"[A-Za-z0-9][A-Za-z0-9._+,~-]*\.pkg"
HEADER = re.compile(rb"FSSTAGE1 ([0-9a-f]{64}) ([0-9]{1,12}) (" + NAME.encode() + rb")\n")
HEADER_MAX = 512
STAGED_KEY = re.compile(r"([0-9a-f]{64})/(" + NAME + r")")
SET = re.compile(r"[0-9]{14}")
ATTEMPTS = 5
BLOCK = 1 << 20


def say_now(text: str) -> None:
    """Print at once: the job log is a pipe, and the runner's viewer follows it live."""
    print(text, flush=True)


def enabled(environment=os.environ) -> bool:
    """Only in the farm job (FREESENSE_FARM_STAGE=true, with the job's OIDC identity); a local run stages nothing."""
    return (environment.get("FREESENSE_FARM_STAGE") == "true" and bool(environment.get("ACTIONS_ID_TOKEN_REQUEST_URL"))
            and bool(environment.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")))


def session(environment=os.environ):
    """The temporary credential of the broker role v2-farm-stager (scripts/ci/publish.py Session)."""
    import publish

    class StageSession(publish.Session):
        role = LINE.role("stage")
        bucket = BUCKET
        prefix = PIN_PREFIX.split("/")[0]
    return StageSession(dict(environment))


def prefix(set_id: str) -> str:
    if not SET.fullmatch(set_id):
        raise ValueError(f"unexpected base set {set_id!r}")
    return f"{STAGING}/{set_id}/"


def key(set_id: str, digest: str, name: str) -> str:
    if not STAGED_KEY.fullmatch(f"{digest}/{name}"):
        raise ValueError(f"unexpected staged package {digest}/{name}")
    return prefix(set_id) + f"{digest}/{name}"


# AWS Signature Version 4, which R2 speaks; path-style requests on the account endpoint.

def _hmac(secret: bytes, text: str) -> bytes:
    return hmac.new(secret, text.encode("utf-8"), hashlib.sha256).digest()


def _quote(text: str, safe: str = "-_.~") -> str:
    return urllib.parse.quote(text, safe=safe)


def authorization(method: str, host: str, path: str, query: dict, headers: dict, payload_sha256: str, access_key: str,
                  secret_key: str, stamp: str, region: str = "auto", service: str = "s3") -> tuple[str, dict]:
    """The Authorization header of one request, and the headers it signs (host and x-amz-* included)."""
    signed = {"host": host, "x-amz-content-sha256": payload_sha256, "x-amz-date": stamp,
              **{name.lower(): str(value).strip() for name, value in headers.items()}}
    names = sorted(signed)
    canonical = "\n".join([
        method,
        _quote(path, safe="-_.~/"),
        "&".join(f"{_quote(name)}={_quote(str(query[name]))}" for name in sorted(query)),
        "".join(f"{name}:{signed[name]}\n" for name in names),
        ";".join(names),
        payload_sha256,
    ])
    scope = f"{stamp[:8]}/{region}/{service}/aws4_request"
    text = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode("utf-8")).hexdigest()])
    signing = _hmac(_hmac(_hmac(_hmac(("AWS4" + secret_key).encode("utf-8"), stamp[:8]), region), service), "aws4_request")
    signature = hmac.new(signing, text.encode("utf-8"), hashlib.sha256).hexdigest()
    return (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, SignedHeaders={';'.join(names)}, Signature={signature}",
            {name: value for name, value in signed.items() if name != "host"})


class Store:
    """HEAD, PUT if absent and LIST below staging/ with the temporary credential of `session` (publish.Session)."""

    def __init__(self, session, opener=urllib.request.urlopen, now=lambda: datetime.now(timezone.utc), pause=time.sleep):
        self.session, self.opener, self.now, self.pause = session, opener, now, pause
        self.host = urllib.parse.urlsplit(ENDPOINT).netloc

    def _send(self, method: str, object_key: str, query: dict | None = None, body=None, length: int = 0,
              payload_sha256: str = hashlib.sha256(b"").hexdigest(), headers: dict | None = None):
        values = self.session.credentials()
        extra = {"x-amz-security-token": values["AWS_SESSION_TOKEN"], **(headers or {})}
        path = f"/{BUCKET}/{object_key}" if object_key else f"/{BUCKET}"
        header, signed = authorization(method, self.host, path, query or {}, extra, payload_sha256,
                                       values["AWS_ACCESS_KEY_ID"], values["AWS_SECRET_ACCESS_KEY"],
                                       self.now().strftime("%Y%m%dT%H%M%SZ"))
        url = f"https://{self.host}{_quote(path, safe='-_.~/')}"
        if query:
            url += "?" + "&".join(f"{_quote(name)}={_quote(str(query[name]))}" for name in sorted(query))
        request = urllib.request.Request(url, data=body, method=method, headers={**signed, "Authorization": header})
        if body is not None:
            request.add_header("Content-Length", str(length))
        return self.opener(request, timeout=600)

    def _retry(self, attempt_once, what: str):
        for attempt in range(1, ATTEMPTS + 1):
            try:
                return attempt_once()
            except urllib.error.HTTPError as error:
                if error.code < 500 and error.code != 429:
                    raise
                problem = f"HTTP {error.code}"
            except (urllib.error.URLError, OSError, TimeoutError) as error:
                problem = str(error)
            if attempt == ATTEMPTS:
                raise OSError(f"{what}: {problem}")
            self.pause(min(60, 2 ** attempt))
        return None

    def exists(self, object_key: str) -> bool:
        def once():
            try:
                with self._send("HEAD", object_key):
                    return True
            except urllib.error.HTTPError as error:
                if error.code == 404:
                    return False
                raise
        return self._retry(once, f"HEAD {object_key}")

    def put(self, object_key: str, path: Path, digest: str) -> bool:
        """Put the file unless the object exists; False when it was there already. R2 checks the signed sha256."""
        def once():
            try:
                with path.open("rb") as stream, self._send("PUT", object_key, body=stream, length=path.stat().st_size,
                                                           payload_sha256=digest,
                                                           headers={"if-none-match": "*", "x-amz-meta-sha256": digest}):
                    return True
            except urllib.error.HTTPError as error:
                if error.code == 412:
                    return False
                raise
        return self._retry(once, f"PUT {object_key}")

    def list(self, below: str) -> list[dict]:
        """Every object below `below`: Key, LastModified and Size."""
        found, token = [], None
        namespace = "{http://s3.amazonaws.com/doc/2006-03-01/}"
        while True:
            query = {"list-type": "2", "prefix": below, **({"continuation-token": token} if token else {})}

            def once():
                with self._send("GET", "", query) as response:
                    return response.read()
            tree = ElementTree.fromstring(self._retry(once, f"LIST {below}"))
            for entry in tree.iter(f"{namespace}Contents"):
                found.append({"Key": entry.findtext(f"{namespace}Key"), "LastModified": entry.findtext(f"{namespace}LastModified"),
                              "Size": int(entry.findtext(f"{namespace}Size") or 0)})
            if tree.findtext(f"{namespace}IsTruncated") != "true":
                return found
            token = tree.findtext(f"{namespace}NextContinuationToken")


class Receiver:
    """Reads the frames the VM writes to `stream` and keeps every package whose size and sha256 match in `target`.
    A frame that does not match is dropped and reading continues at the next frame; the VM is never trusted to frame
    correctly, and a dropped package is only built again by the next run."""

    def __init__(self, stream: Path, target: Path, deliver, say=say_now):
        self.stream, self.target, self.deliver, self.say = stream, target, deliver, say
        self.position, self.received, self.dropped = 0, 0, 0
        target.mkdir(parents=True, exist_ok=True)

    def poll(self) -> None:
        if not self.stream.is_file():
            return
        with self.stream.open("rb") as source:
            while True:
                size = self.stream.stat().st_size
                source.seek(self.position)
                head = source.read(HEADER_MAX)
                if len(head) < len(MAGIC):
                    return
                start = head.find(MAGIC)
                if start < 0:
                    self.position += len(head) - len(MAGIC) + 1
                    continue
                if start:
                    self.position += start
                    continue
                match = HEADER.match(head)
                if match is None:
                    if b"\n" in head or len(head) == HEADER_MAX:
                        self.position += 1
                        self.dropped += 1
                        if self.dropped in (1, 10, 100):
                            self.say(f"  stage: {self.dropped} damaged frame(s) from the VM; those packages are not staged")
                        continue
                    return
                digest, length, name = match[1].decode(), int(match[2]), match[3].decode()
                if size < self.position + match.end() + length:
                    return
                source.seek(self.position + match.end())
                partial = self.target / f".{name}.part"
                hasher, left = hashlib.sha256(), length
                with partial.open("wb") as sink:
                    while left:
                        block = source.read(min(BLOCK, left))
                        if not block:
                            break
                        hasher.update(block)
                        sink.write(block)
                        left -= len(block)
                if left or hasher.hexdigest() != digest:
                    partial.unlink(missing_ok=True)
                    self.say(f"  stage: {name} did not arrive intact; it is left to the next run")
                    self.position += 1
                    self.dropped += 1
                    continue
                final = self.target / name
                os.replace(partial, final)
                self.position += match.end() + length
                self.received += 1
                self.deliver(final, digest)


class Uploader:
    """Uploads the received packages in the background; a failed upload never fails the farm."""

    def __init__(self, store: Store, set_id: str, say=say_now, workers: int = 2):
        self.store, self.set_id, self.say = store, set_id, say
        self.queue: queue.Queue = queue.Queue()
        self.uploaded, self.present, self.failed = 0, 0, 0
        self.lock = threading.Lock()
        self.threads = [threading.Thread(target=self._work, daemon=True) for _ in range(workers)]
        for thread in self.threads:
            thread.start()

    def add(self, path: Path, digest: str) -> None:
        self.queue.put((path, digest))

    def _work(self) -> None:
        while (item := self.queue.get()) is not None:
            path, digest = item
            try:
                size = path.stat().st_size
                put = self.store.put(key(self.set_id, digest, path.name), path, digest)
                with self.lock:
                    if put:
                        self.uploaded += 1
                    else:
                        self.present += 1
                # One line per package for the runner's viewer (fsrunner-log packages).
                self.say(f"  stage: {'uploaded' if put else 'already staged'} {path.name} ({size // 1024} KiB, sha256 {digest[:12]})")
                path.unlink(missing_ok=True)
            except (OSError, ValueError, urllib.error.HTTPError) as error:
                with self.lock:
                    self.failed += 1
                self.say(f"  stage: {path.name} was not uploaded ({error}); the next run builds it again if needed")
            finally:
                self.queue.task_done()

    def finish(self) -> None:
        for _ in self.threads:
            self.queue.put(None)
        for thread in self.threads:
            thread.join()


class Stager:
    """A Receiver polling in the background and an Uploader, for the time the farm VM runs."""

    def __init__(self, store: Store, set_id: str, work: Path, say=say_now, interval: float = 5):
        self.stream = work / "stage.stream"
        self.stream.unlink(missing_ok=True)
        self.uploader = Uploader(store, set_id, say)
        self.receiver = Receiver(self.stream, work / "staged", self.uploader.add, say)
        self.say, self.interval = say, interval
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._poll, daemon=True)
        self.thread.start()

    def _poll(self) -> None:
        while not self.stopped.wait(self.interval):
            self._once()

    def _once(self) -> None:
        try:
            self.receiver.poll()
        except OSError as error:
            self.say(f"  stage: reading the VM's packages failed ({error})")

    def finish(self) -> None:
        self.stopped.set()
        self.thread.join()
        self._once()
        self.uploader.finish()
        self.stream.unlink(missing_ok=True)
        self.say(f"  stage: {self.receiver.received} packages received, {self.uploader.uploaded} uploaded, "
                 f"{self.uploader.present} already staged, {self.uploader.failed + self.receiver.dropped} lost")


def newest(objects: list[dict], set_id: str) -> dict[str, tuple[str, str]]:
    """Per package file name, the newest staged object of the base set: name -> (sha256, key)."""
    below, chosen = prefix(set_id), {}
    for entry in objects:
        match = STAGED_KEY.fullmatch(entry["Key"].removeprefix(below)) if entry["Key"].startswith(below) else None
        if match is None:
            continue
        name = match[2]
        if name not in chosen or entry["LastModified"] > chosen[name][0]:
            chosen[name] = (entry["LastModified"], match[1], entry["Key"])
    return {name: (digest, object_key) for name, (_, digest, object_key) in chosen.items()}


def restore(store: Store, lock: dict, target: Path, have: dict[str, str], fetch_file, say=say_now) -> list[Path]:
    """Download the staged packages of the pinned base set that `have` (name -> sha256) does not hold, each checked against
    the sha256 in its name; fetch_file is source.fetch_file."""
    base = lock["freebsd_base"]
    if not base["mirror"].endswith("/" + PIN_PREFIX):
        raise ValueError("the base set's mirror is not the pin prefix of this line")
    host = base["mirror"].removesuffix(PIN_PREFIX)
    staged = newest(store.list(prefix(base["set"])), base["set"])
    files = []
    for name, (digest, object_key) in sorted(staged.items()):
        if have.get(name) == digest:
            continue
        files.append(fetch_file(target / name, [host + object_key], digest, None))
    say(f"  stage: {len(staged)} packages staged for base set {base['set']}, {len(files)} newer than the last signed run")
    return files
