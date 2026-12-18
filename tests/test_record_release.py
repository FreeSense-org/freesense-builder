"""The release manifest tool (build/record_release.py) with synthetic layer records."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

COMPONENT = Path(__file__).resolve().parents[1]
BUILD = COMPONENT / "build"
sys.dont_write_bytecode = True
sys.path.insert(0, str(BUILD))
import layers  # noqa: E402
import line  # noqa: E402
import record_release  # noqa: E402

LOCK = line.active().lock()
ABI = LOCK["base_abi"]
DIGESTS = {"base": "a" * 64, "system": "b" * 64, "optional": "c" * 64}
COMMIT = "d" * 40
ID = "2.0.0-dev.20261203.36"


def inventory(world="1", php="8.6.0"):
    return [{"name": "FreeBSD-runtime", "version": world, "stage": "base", "file": "r.pkg"},
            {"name": "php86", "version": php, "stage": "deps", "file": "p.pkg"}]


def base(world="1", php="8.6.0"):
    return {"layer": "base", "abi_package": {"name": "FreeSense-base-abi", "version": str(ABI)},
            "os_sha256": layers.os_sha256(inventory(world, php)), "inventory": inventory(world, php)}


SYSTEM = {"layer": "system", "platform_abi": "2.0",
          "abi_requires": {"FreeSense-native": str(ABI), "FreeSense-system": str(ABI), "FreeSense-system-set": str(ABI)}}
OPTIONAL = {"packages": [{"file": "x.pkg", "sha256": "e" * 64, "size": 1}]}


def manifest(**kwargs):
    arguments = {"identifier": ID, "created": "2026-12-03T20:00:00Z", "freesense_commit": COMMIT, **kwargs}
    return record_release.build_manifest(kwargs.pop("base_record", base()), SYSTEM, OPTIONAL, DIGESTS, LOCK, **{
        k: v for k, v in arguments.items() if k != "base_record"})


class ManifestTests(unittest.TestCase):
    def test_the_fields_follow_the_contract(self):
        value = manifest(changes=["WebUI: a", "WebUI: a", " Base:  b "], security=True)
        self.assertEqual({"schema", "id", "created", "train", "base", "system", "optional", "minimum_updater", "reboot_required",
                          "security", "sources", "changes"}, set(value))
        self.assertEqual(("freesense.v2-release/v1", ID, "2.0"), (value["schema"], value["id"], value["train"]))
        self.assertEqual({"digest": DIGESTS["base"], "url": f"https://pkg2.freesense.org/v2/base/{DIGESTS['base']}/amd64/", "abi": ABI,
                          "version": LOCK["freebsd_base"]["version"], "os_sha256": base()["os_sha256"]}, value["base"])
        self.assertEqual({"digest": DIGESTS["system"], "url": f"https://pkg2.freesense.org/v2/system/{DIGESTS['system']}/amd64/",
                          "version": "2.0.0", "requires": {"base_abi": [ABI, ABI]}, "platform_abi": "2.0"}, value["system"])
        self.assertEqual({"digest": DIGESTS["optional"], "url": f"https://pkg2.freesense.org/v2/optional/{DIGESTS['optional']}/amd64/",
                          "requires": {"platform_abi": ["2.0", "2.0"]}}, value["optional"])
        self.assertEqual("2.0.0", value["minimum_updater"])
        self.assertIs(True, value["security"])
        self.assertEqual(["WebUI: a", "Base: b"], value["changes"])
        self.assertEqual({"freebsd_snapshot": LOCK["freebsd_base"]["set"][:8], "freebsd_commit": LOCK["freebsd_source"]["commit"],
                          "ports_commit": LOCK["ports_source"]["commit"], "freesense_commit": COMMIT}, value["sources"])

    def test_the_file_is_sorted_two_space_json_with_a_final_newline(self):
        written = record_release.text(manifest())
        self.assertTrue(written.endswith("}\n"))
        self.assertEqual(json.dumps(json.loads(written), indent=2, sort_keys=True) + "\n", written)
        self.assertNotIn("\r", written)

    def test_reboot_follows_the_freebsd_packages_of_the_previous_release(self):
        self.assertTrue(manifest()["reboot_required"], "no previous release")
        previous = manifest()
        self.assertFalse(manifest(previous=previous)["reboot_required"])
        # A new php86 in the Base layer restarts services, not the machine.
        self.assertFalse(manifest(previous=previous, base_record=base(php="8.6.1"))["reboot_required"])
        self.assertTrue(manifest(previous=previous, base_record=base(world="2"))["reboot_required"])
        old = json.loads(json.dumps(previous))
        del old["base"]["os_sha256"]
        self.assertTrue(manifest(previous=old)["reboot_required"], "a manifest from before the field existed")

    def test_a_dev_id_and_a_release_id_are_accepted_and_others_refused(self):
        self.assertEqual("2.1.3", manifest(identifier="2.1.3")["system"]["version"])
        self.assertEqual("2.1", manifest(identifier="2.1.3")["train"])
        for bad in ("", "2.0", "2.0.0-dev.2026.1", "v2.0.0"):
            with self.assertRaises(ValueError, msg=bad):
                manifest(identifier=bad)

    def test_inputs_that_break_the_contract_are_all_reported(self):
        for problem, kwargs in (("FreeSense commit", {"freesense_commit": "abc"}), ("os_sha256", {"base_record": {**base(), "os_sha256": None}}),
                                ("base_abi", {"base_record": {**base(), "abi_package": {"version": "9"}}})):
            with self.assertRaisesRegex(ValueError, problem):
                manifest(**kwargs)
        stale = {**SYSTEM, "abi_requires": {**SYSTEM["abi_requires"], "FreeSense-native": "0"}}
        with self.assertRaisesRegex(ValueError, "FreeSense-native was built against base_abi 0"):
            record_release.build_manifest(base(), stale, OPTIONAL, DIGESTS, LOCK, identifier=ID, created="x", freesense_commit=COMMIT)
        with self.assertRaisesRegex(ValueError, "digest"):
            record_release.build_manifest(base(), SYSTEM, OPTIONAL, {**DIGESTS, "base": "short"}, LOCK, identifier=ID, created="x",
                                          freesense_commit=COMMIT)
        with self.assertRaisesRegex(ValueError, "records of the base and the system layer"):
            record_release.build_manifest(SYSTEM, base(), OPTIONAL, DIGESTS, LOCK, identifier=ID, created="x", freesense_commit=COMMIT)
        with self.assertRaisesRegex(ValueError, "change lines"):
            manifest(changes=[f"line {n}" for n in range(60)])


class LayerRecordTests(unittest.TestCase):
    def test_each_layer_is_recorded_under_its_own_names(self):
        import record_system
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repository, output = root / "repo", root / "out"
            (repository / "All").mkdir(parents=True)
            output.mkdir()
            (repository / "All/a-1.pkg").write_bytes(b"a")
            (repository / "packagesite.pkg").write_bytes(b"catalogue")
            (output / "base-repository.tar").write_bytes(b"tar")
            result = record_system.record(repository, output, "base")
            self.assertEqual({"repository_sha256", "record_sha256"}, set(result))
            self.assertEqual("FreeSense-base", json.loads((output / "base.json").read_text())["repository"])
            with self.assertRaisesRegex(ValueError, "archive is missing"):
                record_system.record(repository, output)
            with self.assertRaisesRegex(ValueError, "unknown layer"):
                record_system.record(repository, output, "optional")


class CommandLineTests(unittest.TestCase):
    def test_the_command_writes_the_manifest_from_record_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, value in (("base", base()), ("system", SYSTEM), ("optional", OPTIONAL)):
                (root / f"{name}.json").write_text(json.dumps(value))
            previous = root / "previous.json"
            previous.write_text(record_release.text(manifest()))
            (root / "changes.txt").write_text("Fleet: one\n\nFleet: two\n")
            output = root / "release.json"
            arguments = ["--base", str(root / "base.json"), "--system", str(root / "system.json"), "--optional", str(root / "optional.json"),
                         *(f"--digest={name}={value}" for name, value in DIGESTS.items()), "--id", ID, "--created", "2026-12-03T20:00:00Z",
                         "--freesense-commit", COMMIT, "--previous", str(previous), "--changes-file", str(root / "changes.txt"),
                         "--change", "Base: three", "--output", str(output)]
            record_release.main(arguments)
            value = json.loads(output.read_text())
            self.assertFalse(value["reboot_required"])
            self.assertEqual(["Base: three", "Fleet: one", "Fleet: two"], value["changes"])
            self.assertEqual("2026-12-03T20:00:00Z", value["created"])
            with contextlib.redirect_stdout(io.StringIO()) as printed:
                record_release.main([a for a in arguments[:-2] if a != str(previous) and a != "--previous"])
            self.assertTrue(json.loads(printed.getvalue())["reboot_required"], "without --previous")


if __name__ == "__main__":
    unittest.main()
