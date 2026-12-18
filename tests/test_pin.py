"""The pinned FreeBSD base package set: build/pinset.py, scripts/ci/pin_mirror.py and the renewal workflow."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

COMPONENT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(COMPONENT / "build"))
sys.path.insert(0, str(COMPONENT / "scripts/ci"))
import line  # noqa: E402
import pin_mirror  # noqa: E402
import pinset  # noqa: E402
import source  # noqa: E402
import workflow_lint  # noqa: E402

LOCK = line.active().lock()
WORKFLOW = (COMPONENT / ".github/workflows/v2-pin.yml").read_text(encoding="utf-8")
STUB = (COMPONENT / "scripts/ci/stubs/v2-pin-main.yml").read_text(encoding="utf-8")
HAVE_OPENSSL = shutil.which("openssl") and shutil.which("tar")


def row(name, stamp, size=3, repo="Hashed"):
    return {"name": name, "version": f"16.snap{stamp}", "repopath": f"./{repo}/{name}-16.snap{stamp}~2$abcd1234.pkg",
            "sum": "unused", "pkgsize": size, "annotations": {"FreeBSD_version": "1600032"}, "deps": {}, "shlibs_required": [],
            "shlibs_provided": []}


class Catalogue:
    """A catalogue archive signed the way pkg signs one, with a key of this test."""

    def __init__(self, root: Path, entries: list[dict], name="packagesite.pkg"):
        self.root, self.entries = root, entries
        work = root / "build"
        work.mkdir()
        (work / "packagesite.yaml").write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")
        run = lambda *args: subprocess.run(args, cwd=work, check=True, capture_output=True)
        run("openssl", "genrsa", "-out", "key.pem", "2048")
        run("openssl", "rsa", "-in", "key.pem", "-pubout", "-out", "packagesite.yaml.pub")
        (work / "digest").write_bytes(hashlib.sha256((work / "packagesite.yaml").read_bytes()).hexdigest().encode())
        run("openssl", "dgst", "-sha256", "-sign", "key.pem", "-out", "packagesite.yaml.sig", "digest")
        self.archive = root / name
        run("tar", "-cf", str(self.archive), "packagesite.yaml", "packagesite.yaml.sig", "packagesite.yaml.pub")
        self.key = hashlib.sha256((work / "packagesite.yaml.pub").read_bytes()).hexdigest()


class FakeR2:
    """The bucket as aws would see it: s3api head-object, put-object (conditional or not) and delete-objects."""

    def __init__(self):
        self.objects, self.log = {}, []

    def __call__(self, arguments, environment):
        option = lambda name: arguments[arguments.index(name) + 1]
        action = arguments[1]
        keys = [item["Key"] for item in json.loads(option("--delete"))["Objects"]] if action == "delete-objects" else [option("--key")]
        key = keys[0]
        self.log += [(action, name) for name in keys]
        if action == "head-object":
            if key not in self.objects:
                return 254, "not found"
            data, metadata = self.objects[key]
            return 0, json.dumps({"ContentLength": len(data), "Metadata": metadata})
        if action == "put-object":
            if "--if-none-match" in arguments and key in self.objects:
                return 1, "PreconditionFailed"
            metadata = dict(pair.split("=", 1) for pair in option("--metadata").split(",")) if "--metadata" in arguments else {}
            self.objects[key] = (Path(option("--body")).read_bytes(), metadata)
            return 0, ""
        if action == "delete-objects":
            for item in json.loads(option("--delete"))["Objects"]:
                self.objects.pop(item["Key"], None)
            return 0, ""
        return 1, "unknown " + action


class PinsetTests(unittest.TestCase):
    def test_the_lock_names_a_set_and_the_kept_sets_are_a_single_constant(self):
        entry = LOCK["freebsd_base"]
        self.assertRegex(entry["set"], r"^[0-9]{14}$")
        self.assertEqual(f"16.snap{entry['set']}", entry["version"])
        self.assertRegex(entry["catalogue_sha256"], r"^[0-9a-f]{64}$")
        self.assertRegex(entry["key_sha256"], r"^[0-9a-f]{64}$")
        self.assertTrue(entry["mirror"].endswith("/" + pinset.PREFIX))
        self.assertEqual(3, pinset.PIN_KEEP)
        self.assertTrue(LOCK["builder_image"]["mirror"].startswith(entry["mirror"] + "/builder-image/"))
        self.assertIn(LOCK["builder_image"]["sha256"], LOCK["builder_image"]["mirror"])

    def test_the_newest_three_sets_are_kept_and_the_lock_must_be_one_of_them(self):
        ids = ["20261101000000", "20261115000000", "20261122000000", "20261129000000", "20261108000000"]
        self.assertEqual(["20261129000000", "20261122000000", "20261115000000"], pinset.retained(ids))
        self.assertTrue(pinset.pin_is_kept("20261115000000", ids))
        self.assertFalse(pinset.pin_is_kept("20261108000000", ids))
        with self.assertRaises(ValueError):
            pinset.retained(["latest"])

    def test_a_set_is_read_from_its_exact_path_with_our_mirror_first(self):
        entry = LOCK["freebsd_base"]
        mirror, upstream = pinset.urls(entry, "Hashed/FreeBSD-rc-16.snap1~2$ab.pkg")
        self.assertEqual(f"{entry['mirror']}/sets/{entry['set']}/Hashed/FreeBSD-rc-16.snap1~2$ab.pkg", mirror)
        self.assertTrue(upstream.startswith("https://pkg.freebsd.org/FreeBSD:16:amd64/base_weekly/Hashed/"))
        for bad in ("../x.pkg", "Hashed/../../x.pkg", "/etc/passwd", "Hashed/a b.pkg"):
            with self.assertRaises(ValueError):
                pinset.package_path({"repopath": bad})

    def test_the_set_id_is_the_newest_base_package_stamp_and_debug_packages_are_left_out(self):
        entries = [row("FreeBSD-runtime", "20261127161414"), row("FreeBSD-kernel-generic", "20261129010802"),
                   row("FreeBSD-utilities", "20261129114322"), row("FreeBSD-runtime-dbg", "20261129114322"),
                   row("FreeBSD-runtime-lib32", "20261127161414")]
        self.assertEqual("20261129114322", pinset.set_id(entries))
        self.assertEqual(["FreeBSD-runtime", "FreeBSD-kernel-generic", "FreeBSD-utilities"], [e["name"] for e in pinset.appliance(entries)])

    def test_a_download_from_the_mirror_with_another_checksum_falls_back_to_freebsd(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad, good = root / "mirror-copy.bin", root / "upstream-copy.bin"
            bad.write_bytes(b"tampered")
            good.write_bytes(b"genuine")
            digest = source.sha256(good)
            found = source.fetch_file(root / "cache/x.bin", [str(bad), str(good)], digest, None)
            self.assertEqual(b"genuine", found.read_bytes())
            with self.assertRaisesRegex(ValueError, "the lock says"):
                source.fetch_file(root / "cache/y.bin", [str(bad)], digest, None)
            self.assertFalse((root / "cache/y.bin").exists())

    @unittest.skipUnless(HAVE_OPENSSL, "needs openssl and tar")
    def test_the_catalogue_signature_and_the_pinned_key_are_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            made = Catalogue(Path(tmp), [row("FreeBSD-runtime", "20261127161414")])
            self.assertEqual(made.key, pinset.verify_signature(made.archive))
            entry = {"catalogue_sha256": source.sha256(made.archive), "key_sha256": made.key}
            self.assertEqual("FreeBSD-runtime", pinset.read(made.archive, entry)[0]["name"])
            with self.assertRaisesRegex(ValueError, "the lock says"):
                pinset.read(made.archive, {**entry, "catalogue_sha256": "0" * 64})
            with self.assertRaisesRegex(ValueError, "signed with key"):
                pinset.read(made.archive, {**entry, "key_sha256": "1" * 64})
            # One changed byte of the catalogue breaks the signature.
            work = Path(tmp) / "build"
            (work / "packagesite.yaml").write_text("{}\n", encoding="utf-8")
            forged = Path(tmp) / "forged.pkg"
            subprocess.run(["tar", "-cf", str(forged), "packagesite.yaml", "packagesite.yaml.sig", "packagesite.yaml.pub"], cwd=work, check=True)
            with self.assertRaisesRegex(ValueError, "does not verify"):
                pinset.verify_signature(forged)


class RenewalTests(unittest.TestCase):
    def lock(self, pinned="20261122000000"):
        entry = {**LOCK["freebsd_base"], "set": pinned, "version": f"16.snap{pinned}", "mirror": "https://mirror.test/pin",
                 "repository": "https://upstream.test/base_weekly"}
        return {**LOCK, "freebsd_base": entry}

    def test_rotation_keeps_three_sets_and_never_deletes_the_set_the_lock_pins(self):
        held = ["20261115000000", "20261122000000", "20261108000000"]
        kept, doomed, warnings = pin_mirror.rotation(held, "20261129000000", "20261122000000")
        self.assertEqual(["20261129000000", "20261122000000", "20261115000000"], kept)
        self.assertEqual(["20261108000000"], doomed)
        self.assertEqual([], warnings)
        kept, doomed, warnings = pin_mirror.rotation(held, "20261129000000", "20261108000000")
        self.assertIn("20261108000000", kept)
        self.assertEqual([], doomed)
        self.assertTrue(warnings)

    def test_nothing_newer_means_the_pin_stays(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "c.pkg"
            archive.write_bytes(b"x")
            entries = [row("FreeBSD-runtime", "20261122000000")]
            verdict = pin_mirror.decide(self.lock()["freebsd_base"], entries, archive, ["20261122000000"])
            self.assertFalse(verdict["newer"])
            verdict = pin_mirror.decide(self.lock()["freebsd_base"], [row("FreeBSD-runtime", "20261129000000")], archive, [])
            self.assertTrue(verdict["newer"])
            self.assertFalse(verdict["mirrored"])
            # The pinned set itself is mirrored the first time, without a proposal.
            same = pin_mirror.decide(self.lock()["freebsd_base"], entries, archive, [])
            self.assertEqual((False, True), (same["newer"], same["needs_mirror"]))
            self.assertEqual((False, False), (verdict_of(self, entries, archive, ["20261122000000"])["newer"],
                                              verdict_of(self, entries, archive, ["20261122000000"])["needs_mirror"]))

    @unittest.skipUnless(HAVE_OPENSSL, "needs openssl and tar")
    def test_a_newer_set_is_mirrored_pointers_move_and_the_oldest_set_is_pruned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            entries = [row("FreeBSD-runtime", "20261129000000"), row("FreeBSD-rc", "20261128000000"), row("FreeBSD-runtime-dbg", "20261129000000")]
            files = {pinset.package_path(entry): f"package {entry['name']}".encode() for entry in entries}
            # The catalogue's checksum field is pkg's BLAKE2b form: compute it from the content.
            for entry in entries:
                probe = self.write(root / "probe", files[pinset.package_path(entry)])
                entry["sum"] = "2$" + source_sum(probe)
            made = Catalogue(root, entries)
            lock = self.lock("20261122000000")
            lock["freebsd_base"]["key_sha256"] = made.key
            fake = FakeR2()
            # Three older sets are held: the oldest goes, with the files its pin.json lists.
            held = ["20261101000000", "20261115000000", "20261122000000"]
            descriptions = {}
            for old in held:
                body = {"id": old, "files": [{"path": "Hashed/old.pkg", "sha256": "0", "size": 1}]}
                descriptions[f"https://mirror.test/pin/sets/{old}/pin.json"] = body
                fake.objects[pin_mirror.key_of(old, "pin.json")] = (b"{}", {})
                fake.objects[pin_mirror.key_of(old, "Hashed/old.pkg")] = (b"x", {})

            def fetch(url, destination, pause=None):
                path = url.removeprefix("https://upstream.test/base_weekly/")
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(files[path])
                return destination

            session = pin_mirror.PinSession({})
            session.credentials = lambda: {}
            lines = pin_mirror.renew(lock, made.archive, made.entries, made.key, root / "work", session, held, fetch, fake,
                                     descriptions.get)
            keys = sorted(fake.objects)
            self.assertIn(pin_mirror.key_of("20261129000000", "pin.json"), keys)
            self.assertEqual(2, sum("Hashed/FreeBSD-" in key for key in keys))  # the debug package is not mirrored
            self.assertNotIn(pin_mirror.key_of("20261101000000", "pin.json"), keys)
            self.assertNotIn(pin_mirror.key_of("20261101000000", "Hashed/old.pkg"), keys)
            self.assertIn(pin_mirror.key_of("20261115000000", "pin.json"), keys)
            index = json.loads(fake.objects[f"{pinset.PREFIX}/index.json"][0])
            self.assertEqual(["20261129000000", "20261122000000", "20261115000000"], index["sets"])
            self.assertEqual("20261129000000", json.loads(fake.objects[f"{pinset.PREFIX}/current.json"][0])["set"])
            # Only keys below the pin prefix were ever touched, and the pointer files are the only ones replaced.
            self.assertTrue(all(key.startswith(pinset.PREFIX + "/") for _, key in fake.log))
            self.assertTrue(any("pruned set 20261101000000" in line for line in lines))
            pin = json.loads(fake.objects[pin_mirror.key_of("20261129000000", "pin.json")][0])
            self.assertEqual(source.sha256(made.archive), pin["catalogue_sha256"])
            # A second run with the set already mirrored writes nothing new into the set.
            before = dict(fake.objects)
            pin_mirror.renew(lock, made.archive, made.entries, made.key, root / "work2", session, index["sets"], fetch, fake, descriptions.get)
            self.assertEqual({k: v for k, v in before.items() if "/sets/" in k}, {k: v for k, v in fake.objects.items() if "/sets/" in k})

    @unittest.skipUnless(HAVE_OPENSSL, "needs openssl and tar")
    def test_a_failure_while_mirroring_leaves_current_the_index_and_the_old_sets_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            entries = [row("FreeBSD-runtime", "20261129000000"), row("FreeBSD-rc", "20261128000000")]
            files = {pinset.package_path(entry): f"package {entry['name']}".encode() for entry in entries}
            for entry in entries:
                entry["sum"] = "2$" + source_sum(self.write(root / "probe", files[pinset.package_path(entry)]))
            made = Catalogue(root, entries)
            lock = self.lock("20261122000000")
            lock["freebsd_base"]["key_sha256"] = made.key
            fake = FakeR2()
            held = ["20261101000000", "20261115000000", "20261122000000"]
            fake.objects[f"{pinset.PREFIX}/current.json"] = (b'{"set": "20261122000000"}', {})
            fake.objects[f"{pinset.PREFIX}/index.json"] = (b'{"sets": []}', {})
            fake.objects[pin_mirror.key_of("20261101000000", "pin.json")] = (b"{}", {})
            before = dict(fake.objects)
            session = pin_mirror.PinSession({})
            session.credentials = lambda: {}

            def broken_fetch(url, destination, pause=None):
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b"not the package")
                return destination

            with self.assertRaisesRegex(ValueError, "checksum"):
                pin_mirror.renew(lock, made.archive, made.entries, made.key, root / "work", session, held, broken_fetch, fake, {}.get)
            self.assertEqual(before, fake.objects)
            self.assertFalse([entry for entry in fake.log if entry[0] in ("put-object", "delete-objects")])

    def write(self, path: Path, data: bytes) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_a_delete_outside_the_sets_is_refused(self):
        session = pin_mirror.PinSession({})
        session.credentials = lambda: {}
        for key in (f"{pinset.PREFIX}/index.json", "v2/releases/devel/x", f"{pin_mirror.SETS}/../x", "pin/other/sets/1/x"):
            with self.assertRaises(ValueError):
                pin_mirror.delete(key, session, FakeR2())

    def test_the_proposal_names_the_commit_of_the_kernel_package_and_the_new_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "c.pkg"
            archive.write_bytes(b"x")
            entries = [row("FreeBSD-kernel-generic", "20261129010802"), row("FreeBSD-utilities", "20261129114322")]
            seen = []

            def fetch_json(url):
                seen.append(url)
                return [{"sha": "a" * 40}]

            lines = pin_mirror.base_fragment(self.lock(), archive, entries, "k" * 64, Path(tmp) / "out", fetch_json)
            self.assertIn("until=2026-11-29T01:08:02Z", seen[0])
            fields = json.loads((Path(tmp) / "out/lock-base.json").read_text(encoding="utf-8"))
            self.assertEqual("20261129114322", fields["freebsd_base"]["set"])
            self.assertEqual({"commit": "a" * 40, "osversion": 1600032}, fields["freebsd_source"])
            self.assertTrue(lines)
            self.assertTrue((Path(tmp) / "out/base-provides.json").is_file())


class FragmentTests(unittest.TestCase):
    """The parts of a proposal: written by the jobs, applied to a job's checkout, joined for the issue."""

    def fragments(self, root: Path) -> Path:
        proposal = root / "proposal"
        proposal.mkdir()
        (proposal / "lock-base.json").write_text(json.dumps({"freebsd_base": {"set": "20261220000000"},
                                                             "freebsd_source": {"commit": "c" * 40, "osversion": 1600034}}))
        (proposal / "lock-ports.json").write_text(json.dumps({"ports_source": {"commit": "d" * 40}}))
        (proposal / "lock-farm.json").write_text(json.dumps({"packages": {"repository": "https://m/f", "catalogue_sha256": "e" * 64,
                                                                          "key_sha256": "f" * 64}}))
        (proposal / "base-provides.json").write_text('{"set": "20261220000000"}')
        return proposal

    def test_apply_writes_every_fragment_into_the_lock_and_keeps_the_rest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proposal = self.fragments(root)
            lock_path = root / "lines/lock.json"
            lock_path.parent.mkdir()
            lock_path.write_text(json.dumps(LOCK))
            pin_mirror.apply(lock_path, proposal)
            applied = json.loads(lock_path.read_text())
            self.assertEqual("20261220000000", applied["freebsd_base"]["set"])
            self.assertEqual(LOCK["freebsd_base"]["mirror"], applied["freebsd_base"]["mirror"])
            self.assertEqual({"url": LOCK["ports_source"]["url"], "commit": "d" * 40}, applied["ports_source"])
            self.assertEqual({"repository": "https://m/f", "catalogue_sha256": "e" * 64, "key_sha256": "f" * 64}, applied["packages"])
            self.assertEqual('{"set": "20261220000000"}', (root / "lines/base-provides.json").read_text())

    def test_a_fragment_cannot_add_a_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            proposal = Path(tmp)
            (proposal / "lock-farm.json").write_text(json.dumps({"something_new": {"a": 1}}))
            with self.assertRaises(ValueError):
                pin_mirror.merged(LOCK, proposal)

    def test_the_proposal_joins_the_fragments(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pin_mirror.proposal_document(self.fragments(root), root / "out")
            joined = json.loads((root / "out/lock-proposal.json").read_text())
            self.assertEqual({"freebsd_base", "freebsd_source", "ports_source", "packages"}, set(joined))
            self.assertTrue((root / "out/base-provides.json").is_file())
            with self.assertRaises(ValueError):
                pin_mirror.proposal_document(root / "out", root / "again")

    def test_the_ports_fragment_is_the_main_commit_of_freebsd_ports(self):
        with tempfile.TemporaryDirectory() as tmp:
            seen = []
            commit = pin_mirror.ports_fragment(Path(tmp), lambda url: seen.append(url) or {"sha": "9" * 40})
            self.assertEqual("9" * 40, commit)
            self.assertEqual([f"{pin_mirror.PORTS_GITHUB}/commits/main"], seen)
            self.assertEqual({"ports_source": {"commit": "9" * 40}}, json.loads((Path(tmp) / "lock-ports.json").read_text()))
            with self.assertRaises(ValueError):
                pin_mirror.ports_fragment(Path(tmp), lambda url: {"sha": "main"})


class FarmPublicationTests(unittest.TestCase):
    def repository(self, root: Path, catalogue: bytes) -> Path:
        repository = root / "farm"
        (repository / "All").mkdir(parents=True)
        (repository / "All/pkg-2.4.pkg").write_bytes(b"pkg")
        (repository / "All/php86-8.6.1.pkg").write_bytes(b"php")
        (repository / "All/libiconv-1.18,1.pkg").write_bytes(b"epoch")
        (repository / "packagesite.pkg").write_bytes(catalogue)
        (repository / "meta.conf").write_bytes(b"meta")
        return repository

    def session(self):
        session = pin_mirror.PinSession({})
        session.credentials = lambda: {}
        return session

    def test_a_farm_is_uploaded_once_below_its_set_with_farm_json_last_and_older_farms_are_pruned(self):
        lock = json.loads(json.dumps(LOCK))
        identifier = lock["freebsd_base"]["set"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repository = self.repository(root, b"signed catalogue")
            digest = hashlib.sha256(b"signed catalogue").hexdigest()
            fake = FakeR2()
            mirror = lock["freebsd_base"]["mirror"]
            older = ["1" * 16, "2" * 16, "3" * 16]
            documents = {f"{mirror}/sets/{identifier}/packages/index.json": {"farms": older}}
            for old in older:
                documents[f"{mirror}/sets/{identifier}/packages/{old}/farm.json"] = {"files": [{"path": "All/x.pkg"}]}
                fake.objects[pin_mirror.key_of(identifier, f"packages/{old}/All/x.pkg")] = (b"x", {})
                fake.objects[pin_mirror.key_of(identifier, f"packages/{old}/farm.json")] = (b"{}", {})
            # The lock names the oldest of them: it stays although it is not among the newest three.
            lock["packages"] = {"repository": f"{mirror}/sets/{identifier}/packages/{'3' * 16}", "catalogue_sha256": "3" * 64,
                                "key_sha256": "k"}
            key = root / "farm.pub"
            key.write_bytes(b"public key")
            lines = pin_mirror.publish_farm(lock, repository, {"schema": "x"}, root / "out", self.session(), fake, documents.get, key)
            farm_id = digest[:16]
            prefix = pin_mirror.key_of(identifier, f"packages/{farm_id}/")
            written = [key for action, key in fake.log if action == "put-object" and key.startswith(prefix)]
            self.assertEqual(prefix + "farm.json", written[-1])
            self.assertEqual(6, len(set(written)))
            description = json.loads(fake.objects[prefix + "farm.json"][0])
            self.assertEqual(digest, description["catalogue_sha256"])
            self.assertEqual({"All/libiconv-1.18,1.pkg", "All/php86-8.6.1.pkg", "All/pkg-2.4.pkg", "meta.conf", "packagesite.pkg"},
                             {item["path"] for item in description["files"]})
            index = json.loads(fake.objects[pin_mirror.farm_index_key(identifier)][0])
            self.assertEqual([farm_id, "1" * 16, "2" * 16, "3" * 16], index["farms"])
            # Nothing was pruned: the fourth is the locked one. A second farm drops "2...".
            self.assertFalse(any("pruned" in line for line in lines))
            fragment = json.loads((root / "out/lock-farm.json").read_text())["packages"]
            self.assertEqual(f"{mirror}/sets/{identifier}/packages/{farm_id}", fragment["repository"])
            self.assertEqual(digest, fragment["catalogue_sha256"])
            self.assertEqual(hashlib.sha256(b"public key").hexdigest(), fragment["key_sha256"])
            documents[f"{mirror}/sets/{identifier}/packages/index.json"] = index
            repository2 = self.repository(root / "second", b"another catalogue")
            lines = pin_mirror.publish_farm(lock, repository2, {}, root / "out2", self.session(), fake, documents.get, key)
            self.assertEqual(["- pruned farm " + "2" * 16], [line for line in lines if "pruned" in line])
            self.assertNotIn(pin_mirror.key_of(identifier, f"packages/{'2' * 16}/All/x.pkg"), fake.objects)
            self.assertIn(pin_mirror.key_of(identifier, f"packages/{'3' * 16}/All/x.pkg"), fake.objects)
            self.assertTrue(all(key.startswith(pin_mirror.SETS + "/") for _, key in fake.log))

    def test_a_repository_with_a_strange_file_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            repository = self.repository(Path(tmp), b"c")
            (repository / "All/../.hidden").write_bytes(b"x")
            with self.assertRaises(ValueError):
                pin_mirror.farm_files(repository)

    def test_a_pruned_set_takes_its_farms_with_it(self):
        lock = json.loads(json.dumps(LOCK))
        mirror = lock["freebsd_base"]["mirror"]
        fake = FakeR2()
        documents = {f"{mirror}/sets/20261101000000/packages/index.json": {"farms": ["a" * 16]},
                     f"{mirror}/sets/20261101000000/packages/{'a' * 16}/farm.json": {"files": [{"path": "All/x.pkg"}]}}
        for key in ("packages/index.json", f"packages/{'a' * 16}/farm.json", f"packages/{'a' * 16}/All/x.pkg"):
            fake.objects[pin_mirror.key_of("20261101000000", key)] = (b"x", {})
        self.assertEqual(["a" * 16], pin_mirror.farm_ids(lock["freebsd_base"], "20261101000000", documents.get))
        pin_mirror.delete_farm(lock["freebsd_base"], "20261101000000", "a" * 16, self.session(), fake, documents.get)
        self.assertEqual([pin_mirror.key_of("20261101000000", "packages/index.json")], list(fake.objects))


def verdict_of(case, entries, archive, held):
    return pin_mirror.decide(case.lock()["freebsd_base"], entries, archive, held)


def source_sum(path: Path) -> str:
    return source.checksum(path, "2$x")[2:]


class WorkflowTests(unittest.TestCase):
    def test_the_workflow_and_the_main_stub_pass_the_rules(self):
        self.assertEqual([], workflow_lint.lint(WORKFLOW, pin=True))
        self.assertEqual([], workflow_lint.lint(STUB, dispatcher=True))
        self.assertIn("if: vars.V2_PIN_ENABLED == 'true'", STUB)
        self.assertIn("cron: '0 18 * * 0'", STUB)
        self.assertNotIn("v2-build", STUB)
        self.assertNotIn("schedule", " ".join(workflow_lint.code_lines(WORKFLOW)))

    def test_mutations_of_the_workflow_are_refused(self):
        mutations = [WORKFLOW.replace("  workflow_dispatch:\n", "  workflow_dispatch:\n  schedule:\n    - cron: '0 18 * * 0'\n", 1),
                     WORKFLOW.replace("    environment: publish-${{ inputs.line }}\n", ""),
                     WORKFLOW + "      - run: gh workflow run v2-build.yml --ref 2.0\n",
                     WORKFLOW + "      - run: git push origin 2.0\n",
                     WORKFLOW.replace("      id-token: write\n", "      id-token: write\n      contents: write\n"),
                     WORKFLOW.replace("  propose:", "  extra:" + chr(10) + "    runs-on: ubuntu-24.04" + chr(10) + "  propose:"),
                     # The farm key only in sign-farm, the farm only on the gated runner job, the credential only where named.
                     WORKFLOW.replace("    environment: packages-${{ inputs.line }}\n", ""),
                     WORKFLOW.replace("  propose:\n", "  propose:\n    environment: packages-${{ inputs.line }}\n"),
                     WORKFLOW.replace("    needs: [check, seed, gate-farm]\n", "    needs: [check, seed]\n"),
                     WORKFLOW.replace("    runs-on: ubuntu-24.04\n    timeout-minutes: 60\n", "    runs-on: [self-hosted, build-runner]\n    timeout-minutes: 60\n"),
                     WORKFLOW.replace("      - name: Upload the farm once, prune the older farms of the set\n",
                                      "      - uses: actions/upload-artifact@x\n      - name: Upload the farm once, prune the older farms of the set\n"),
                     WORKFLOW.replace("pin_mirror.py farm --work", "pin_mirror.py mirror --work"),
                     WORKFLOW.replace("python3 -B repos/freesense-os-base/scripts/ci/runner.py clean", "true")]
        for text in mutations:
            self.assertTrue(workflow_lint.lint(text, pin=True), text[-200:])


class BuilderImageTests(unittest.TestCase):
    def test_the_image_is_uploaded_once_below_builder_image_and_nothing_else_is_touched(self):
        with tempfile.TemporaryDirectory() as directory:
            image = Path(directory) / "builder.qcow2.xz"
            image.write_bytes(b"image bytes")
            r2 = FakeR2()
            session = pin_mirror.PinSession({})
            session.credentials = lambda: {}
            entry = pin_mirror.seed_image(LOCK, image, session, r2)
            digest = hashlib.sha256(b"image bytes").hexdigest()
            key = f"{pinset.PREFIX}/builder-image/{digest}/{entry['file']}"
            self.assertEqual(list(r2.objects), [key])
            self.assertEqual(entry["mirror"], f"{LOCK['freebsd_base']['mirror']}/builder-image/{digest}/{entry['file']}")
            self.assertEqual((entry["sha256"], entry["size"]), (digest, 11))
            self.assertIn(LOCK["freebsd_base"]["set"], entry["file"])
            self.assertEqual(pin_mirror.seed_image(LOCK, image, session, r2), entry)
            self.assertNotIn(("put-object", key), r2.log[r2.log.index(("put-object", key)) + 1:])


if __name__ == "__main__":
    unittest.main()
