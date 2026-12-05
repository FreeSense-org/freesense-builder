"""The repository layers: the rule table, the Base ABI gate, and that a layer is reused when only the other changed. No FreeBSD."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import contextlib
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
import unittest.mock

COMPONENT = Path(__file__).resolve().parents[1]
BUILD = COMPONENT / "build"
sys.dont_write_bytecode = True
sys.path.insert(0, str(BUILD))
import layers  # noqa: E402
import packages  # noqa: E402
import source  # noqa: E402
import stages  # noqa: E402

loader = SourceFileLoader("freesense_build", str(BUILD / "build"))
driver = module_from_spec(spec_from_loader(loader.name, loader))
loader.exec_module(driver)

LOCK = json.loads((BUILD / "lock.json").read_text(encoding="utf-8"))
RULES = layers.load()


def member(name, stage, version="1", sha="a"):
    return {"name": name, "version": version, "stage": stage, "origin": f"x/{name}", "file": f"{name}-{version}.pkg", "sha256": sha * 64,
            "path": Path(f"{name}-{version}.pkg")}


# One build: the official base, the catalogue, and what the freesense stage makes.
BUILD_SET = [member("FreeBSD-runtime", "base"), member("FreeBSD-kernel-freesense", "base"), member("php86", "deps"),
             member("openvpn", "deps"), member("FreeSense-base-abi", "freesense", "1"), member("FreeSense-system", "freesense"),
             member("FreeSense-native", "freesense"), member("FreeSense-system-set", "freesense"),
             member("FreeSense-platform-abi", "freesense"), member("FreeSense-cloud-init", "freesense"),
             member("ssh_tunnel_shell", "freesense")]


class RuleTableTests(unittest.TestCase):
    def test_the_lock_names_a_base_abi_counter(self):
        self.assertIsInstance(LOCK["base_abi"], int)
        self.assertGreaterEqual(LOCK["base_abi"], 1)

    def test_every_package_of_a_build_has_exactly_one_layer(self):
        assigned = layers.assign(BUILD_SET, RULES)
        names = {layer: {m["name"] for m in found} for layer, found in assigned.items()}
        self.assertFalse(names["base"] & names["system"])
        self.assertEqual({m["name"] for m in BUILD_SET}, names["base"] | names["system"])
        self.assertEqual({"FreeBSD-runtime", "FreeBSD-kernel-freesense", "php86", "openvpn", "FreeSense-base-abi"}, names["base"])
        self.assertEqual({"FreeSense-system", "FreeSense-native", "FreeSense-system-set", "FreeSense-platform-abi",
                          "FreeSense-cloud-init", "ssh_tunnel_shell"}, names["system"])

    def test_every_port_of_the_system_ports_repository_has_a_layer(self):
        ours, _ = packages.requirements(COMPONENT.parent, LOCK["php"])
        self.assertTrue({"FreeSense-base-abi", "FreeSense-system-set", "FreeSense-system", "FreeSense-native"} <= set(ours))
        self.assertEqual([], layers.port_problems(list(ours), RULES))
        self.assertEqual("base", layers.layer_of("FreeSense-base-abi", "freesense", RULES))
        self.assertEqual("system", layers.layer_of("FreeSense-system-set", "freesense", RULES))

    def test_a_new_port_without_a_rule_is_refused(self):
        self.assertRegex("\n".join(layers.port_problems(["FreeSense-new-thing"], RULES)), "FreeSense-new-thing.*no layer")
        with self.assertRaisesRegex(ValueError, "no layer"):
            layers.assign([*BUILD_SET, member("FreeSense-new-thing", "freesense")], RULES)

    def test_a_name_in_two_layers_or_made_twice_is_refused(self):
        # A System package taken from the catalogue stage would match a Base rule and a System rule.
        with self.assertRaisesRegex(ValueError, "FreeSense-native.*layers base, system"):
            layers.assign([member("FreeSense-native", "deps")], RULES)
        with self.assertRaisesRegex(ValueError, "php86 is made twice"):
            layers.assign([member("php86", "deps"), member("php86", "freesense", "2")], RULES)

    def test_a_malformed_table_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "layers.json"
            path.write_text(json.dumps({**RULES, "rules": [{"name": "x", "stage": "deps", "layer": "base"}]}))
            with self.assertRaisesRegex(ValueError, "exactly one of name or stage"):
                layers.load(path)
            path.write_text(json.dumps({**RULES, "rules": [{"name": "x", "layer": "optional"}]}))
            with self.assertRaises(ValueError):
                layers.load(path)


class AbiGateTests(unittest.TestCase):
    BASE = {"abi_package": {"name": "FreeSense-base-abi", "version": "1"}}
    SYSTEM = {"abi_requires": {"FreeSense-native": "1", "FreeSense-system": "1", "FreeSense-system-set": "1"}}

    def test_a_consistent_build_passes(self):
        self.assertEqual([], layers.abi_problems(1, RULES, self.BASE, self.SYSTEM))

    def test_a_system_package_built_against_another_abi_fails_the_build(self):
        stale = {"abi_requires": {**self.SYSTEM["abi_requires"], "FreeSense-native": "0"}}
        problems = layers.abi_problems(1, RULES, self.BASE, stale)
        self.assertEqual(["FreeSense-native was built against base_abi 0, the Base layer provides 1 (lock.json 1)"], problems)

    def test_a_moved_counter_requires_both_layers_to_follow(self):
        # lock.json says 2 but the System was built for 1 and the Base layer still provides 1.
        problems = "\n".join(layers.abi_problems(2, RULES, self.BASE, self.SYSTEM))
        self.assertIn("the Base layer provides FreeSense-base-abi=1, lock.json base_abi is 2", problems)
        self.assertIn("FreeSense-system was built against base_abi 1", problems)
        moved = {"abi_package": {"name": "FreeSense-base-abi", "version": "2"}}
        self.assertEqual(3, len(layers.abi_problems(2, RULES, moved, self.SYSTEM)))

    def test_a_compiled_package_without_the_dependency_or_a_missing_marker_fails(self):
        without = {"abi_requires": {"FreeSense-native": None, "FreeSense-system": "1"}}
        problems = "\n".join(layers.abi_problems(1, RULES, self.BASE, without))
        self.assertIn("FreeSense-native does not depend on FreeSense-base-abi", problems)
        self.assertIn("FreeSense-system-set is not in the System layer", problems)
        self.assertIn("has no FreeSense-base-abi package", "\n".join(layers.abi_problems(1, RULES, {}, self.SYSTEM)))


class ReuseTests(unittest.TestCase):
    """A System-only change must not rebuild Base; a deps-only change must not rebuild System unless base_abi moves."""

    def keys(self, members, abi=1):
        assigned = layers.assign(members, RULES)
        return (layers.layer_key("base", assigned["base"], abi, RULES, volatile=("FreeSense-base-abi",)),
                layers.layer_key("system", assigned["system"], abi, RULES))

    def replaced(self, name, version="1", sha="b"):
        return [member(name, m["stage"], version, sha) if m["name"] == name else m for m in BUILD_SET]

    def test_a_system_only_change_leaves_the_base_key_alone(self):
        base, system = self.keys(BUILD_SET)
        for changed in (self.replaced("FreeSense-system", "2", "c"), self.replaced("FreeSense-native", sha="c"),
                        # The freesense stage builds the ABI marker again with every System build: the bytes differ.
                        self.replaced("FreeSense-base-abi", sha="d")):
            new_base, new_system = self.keys(changed)
            self.assertEqual(base, new_base)
        self.assertNotEqual(system, self.keys(self.replaced("FreeSense-system", "2", "c"))[1])

    def test_a_deps_only_change_leaves_the_system_key_alone(self):
        base, system = self.keys(BUILD_SET)
        new_base, new_system = self.keys(self.replaced("php86", "2", "c"))
        self.assertNotEqual(base, new_base)
        self.assertEqual(system, new_system)
        self.assertNotEqual(base, self.keys(self.replaced("FreeBSD-kernel-freesense", "2", "c"))[0])

    def test_a_moved_base_abi_changes_both(self):
        base, system = self.keys(BUILD_SET)
        new_base, new_system = self.keys(BUILD_SET, abi=2)
        self.assertNotEqual((base, system), (new_base, new_system))
        self.assertNotEqual(base, new_base)
        self.assertNotEqual(system, new_system)

    def test_a_new_marker_version_or_a_changed_rule_table_changes_the_base_key(self):
        base, _ = self.keys(BUILD_SET)
        self.assertNotEqual(base, self.keys(self.replaced("FreeSense-base-abi", "2"))[0])
        assigned = layers.assign(BUILD_SET, RULES)
        other = dict(RULES, rules=[*RULES["rules"], {"name": "extra", "layer": "base"}])
        self.assertNotEqual(base, layers.layer_key("base", assigned["base"], 1, other, volatile=("FreeSense-base-abi",)))

    def test_the_system_packages_are_built_again_only_for_other_dependency_names_or_a_moved_abi(self):
        check = {"packages": [{"name": "php86", "version": "8.6.0"}, {"name": "nginx-lite", "version": "1.30"}]}
        lock = dict(LOCK)
        wanted = layers.freesense_inputs(check, lock)
        newer = {"packages": [{"name": "php86", "version": "8.6.1"}, {"name": "nginx-lite", "version": "1.31"}]}
        self.assertEqual(wanted, layers.freesense_inputs(newer, lock))
        self.assertNotEqual(wanted, layers.freesense_inputs({"packages": check["packages"][:1]}, lock))
        self.assertNotEqual(wanted, layers.freesense_inputs(check, dict(lock, base_abi=lock["base_abi"] + 1)))

    def test_the_freesense_stage_key_ignores_a_new_deps_record_but_not_the_counter(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            out.mkdir()
            (out / "packages.json").write_text(json.dumps({"packages": [{"name": "php86", "version": "8.6.0"}]}))
            (out / "deps.json").write_text(json.dumps({"packages": [{"file": "php86-8.6.0.pkg", "sha256": "1" * 64}]}))
            context = SimpleNamespace(work=Path(tmp), out=out, workspace=COMPONENT.parent, lock=LOCK)
            # Other work may edit the sources between two calls: only the records are compared here.
            patched = unittest.mock.patch.object(driver, "tree_files", return_value=[])
            patched.start()
            self.addCleanup(patched.stop)
            key = driver.stage_key(context, "freesense")
            (out / "packages.json").write_text(json.dumps({"packages": [{"name": "php86", "version": "8.6.9"}]}))
            (out / "deps.json").write_text(json.dumps({"packages": [{"file": "php86-8.6.9.pkg", "sha256": "2" * 64}]}))
            self.assertEqual(key, driver.stage_key(context, "freesense"), "a dependency update is a Base layer change")
            context.lock = dict(LOCK, base_abi=LOCK["base_abi"] + 1)
            self.assertNotEqual(key, driver.stage_key(context, "freesense"))


class BaseSetTests(unittest.TestCase):
    def test_the_set_pins_every_other_base_package_exactly(self):
        members = [member("FreeBSD-runtime", "base", "16.snap1.202611,1"), member("php86", "deps", "8.6.0_1"),
                   member("FreeSense-base-set", "repo", "1.202612031200")]
        manifest = layers.base_set_manifest("1.202612031200", "FreeBSD:16:amd64", members)
        self.assertEqual({"FreeBSD-runtime": {"origin": "x/FreeBSD-runtime", "version": "16.snap1.202611,1"},
                          "php86": {"origin": "x/php86", "version": "8.6.0_1"}}, manifest["deps"])
        self.assertEqual("FreeSense-base-set", manifest["name"])
        self.assertIn("php86 8.6.0_1\n", layers.base_set_listing("1.202612031200", members))
        self.assertNotIn("FreeSense-base-set 1", layers.base_set_listing("1.202612031200", members))

    def test_the_version_carries_the_counter_and_a_timestamp(self):
        self.assertEqual("1.202612031200", layers.base_set_version(1, "202612031200"))
        for bad in ((0, "202612031200"), (1, "2026"), (1, "x" * 12)):
            with self.assertRaises(ValueError):
                layers.base_set_version(*bad)

    def test_a_reboot_follows_only_the_freebsd_packages(self):
        inventory = [{"name": "FreeBSD-runtime", "version": "1", "stage": "base"}, {"name": "php86", "version": "1", "stage": "deps"}]
        other_php = [inventory[0], {"name": "php86", "version": "2", "stage": "deps"}]
        other_world = [{**inventory[0], "version": "2"}, inventory[1]]
        self.assertEqual(layers.os_sha256(inventory), layers.os_sha256(other_php))
        self.assertNotEqual(layers.os_sha256(inventory), layers.os_sha256(other_world))


class RepoStageTests(unittest.TestCase):
    """The repo stage with the FreeBSD tools replaced: what it rebuilds when one layer's inputs change."""

    def setup_context(self, root: Path) -> SimpleNamespace:
        out = root / "out"
        for stage in ("base", "deps", "freesense"):
            (out / stage).mkdir(parents=True)
        context = SimpleNamespace(work=root, out=out, logs=out / "logs", workspace=COMPONENT.parent, lock=LOCK)
        self.facts = {}
        self.put(context, "base", "FreeBSD-runtime", "1")
        self.put(context, "base", "FreeBSD-kernel-freesense", "1")
        self.put(context, "deps", "php86", "1")
        self.put(context, "deps", "pkg", "1")
        self.put(context, "freesense", "FreeSense-base-abi", str(LOCK["base_abi"]))
        self.put(context, "freesense", "FreeSense-system", "1")
        self.put(context, "freesense", "FreeSense-native", "1")
        self.put(context, "freesense", "FreeSense-system-set", "1")
        self.put(context, "freesense", "FreeSense-platform-abi", "1")
        self.put(context, "freesense", "FreeSense-cloud-init", "1")
        self.put(context, "freesense", "ssh_tunnel_shell", "1")
        return context

    def put(self, context, stage, name, version, content=None):
        path = context.out / stage / f"{name}-{version}.pkg"
        # The stage writes new files (the layers hold links to the old ones), never into the old inode.
        path.unlink(missing_ok=True)
        path.write_text(content or f"{name} {version}", encoding="utf-8")
        for other in (context.out / stage).glob(f"{name}-[0-9]*.pkg"):
            if other != path:
                other.unlink()
        self.facts[path.name] = (name, version, str(LOCK["base_abi"]))
        self.write_stage_records(context)

    def write_stage_records(self, context):
        for stage in ("base", "deps", "freesense"):
            (context.out / f"{stage}.json").write_text(json.dumps({"packages": stages.listing(context.out / stage)}))

    def run_repo(self, context):
        sets = []
        runs = []

        def facts(pkg, path):
            name, version, _ = self.facts[path.name]
            return {"name": name, "version": version, "origin": f"x/{name}", "file": path.name, "path": path,
                    "sha256": source.sha256(path)}

        def make_set(pkg, members, version, abi, directory, scratch):
            path = directory / f"FreeSense-base-set-{version}.pkg"
            path.write_text("set " + ",".join(m["name"] for m in members), encoding="utf-8")
            sets.append(path.name)
            return {"name": "FreeSense-base-set", "version": version, "stage": "repo", "file": path.name, "origin": "x",
                    "path": path, "sha256": source.sha256(path)}

        def run(argv, *_, **__):
            if argv[1] == "repo":
                (Path(argv[3]) / "packagesite.pkg").write_text("catalogue", encoding="utf-8")
            runs.append(argv[1])

        def logged(argv, log, what, show, environment=None):
            runs.append(str(argv[1]).rsplit("/", 1)[-1])
            if str(argv[1]).endswith("repo.sh"):
                (Path(argv[4]) / "All").mkdir(parents=True)
                (Path(argv[4]) / "All" / "x.pkg").write_text("x", encoding="utf-8")

        with unittest.mock.patch.object(stages, "require_builder"), unittest.mock.patch.object(stages, "pkg_static", return_value=Path("pkg")), \
                unittest.mock.patch.object(stages, "package_facts", facts), unittest.mock.patch.object(stages, "make_base_set", make_set), \
                unittest.mock.patch.object(stages, "installer_list", return_value=["FreeSense-system"]), \
                unittest.mock.patch.object(stages, "base_abi_dependencies", lambda pkg, path, marker: self.requires(path)), \
                unittest.mock.patch.object(stages.subprocess, "run", run), unittest.mock.patch.object(stages, "run_logged", logged), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            stages.repo(context)
        return sets, output.getvalue()

    def requires(self, path):
        """The ABI a System package was built for: the counter in force when the file was written."""
        return self.built_for.get(path.name, str(LOCK["base_abi"]))

    def setUp(self):
        self.built_for = {}

    def test_layers_are_made_with_their_own_records_and_reused_when_nothing_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            context = self.setup_context(Path(tmp))
            sets, output = self.run_repo(context)
            self.assertEqual(1, len(sets))
            base = json.loads((context.out / "repo-base.json").read_text())
            system = json.loads((context.out / "repo-system.json").read_text())
            self.assertEqual(("base", "system", layers.RECORD_SCHEMA), (base["layer"], system["layer"], base["schema"]))
            self.assertIn(sets[0], {p["file"] for p in base["packages"]})
            self.assertEqual({"FreeBSD-runtime", "FreeBSD-kernel-freesense", "php86", "pkg", "FreeSense-base-abi", "FreeSense-base-set"},
                             {e["name"] for e in base["inventory"]})
            self.assertEqual({"FreeSense-system", "FreeSense-native", "FreeSense-system-set", "FreeSense-platform-abi",
                              "FreeSense-cloud-init", "ssh_tunnel_shell"}, {e["name"] for e in system["inventory"]})
            self.assertEqual(LOCK["base_abi"], base["base_abi"])
            self.assertEqual({"name": "FreeSense-base-abi", "version": str(LOCK["base_abi"])}, base["abi_package"])
            self.assertEqual(str(LOCK["base_abi"]), system["abi_requires"]["FreeSense-native"])
            self.assertEqual({"base", "system"}, set(json.loads((context.out / "repo.json").read_text())["layers"]))
            self.assertTrue((context.out / "repo-base/packagesite.pkg").is_file())
            sets, output = self.run_repo(context)
            self.assertEqual([], sets)
            self.assertIn("Base layer: unchanged", output)
            self.assertIn("System layer: unchanged", output)

    def test_a_system_only_change_does_not_rebuild_the_base_layer(self):
        with tempfile.TemporaryDirectory() as tmp:
            context = self.setup_context(Path(tmp))
            self.run_repo(context)
            record = (context.out / "repo-base.json").read_text()
            self.put(context, "freesense", "FreeSense-system", "2")
            self.put(context, "freesense", "FreeSense-base-abi", str(LOCK["base_abi"]), "built again, other bytes")
            sets, output = self.run_repo(context)
            self.assertEqual([], sets, "no new base set")
            self.assertIn("Base layer: unchanged", output)
            self.assertIn("System layer: 6 packages", output)
            self.assertEqual(record, (context.out / "repo-base.json").read_text())
            self.assertIn("FreeSense-system-2.pkg", (context.out / "repo-system.json").read_text())

    def test_a_deps_only_change_rebuilds_base_and_keeps_the_system_layer(self):
        with tempfile.TemporaryDirectory() as tmp:
            context = self.setup_context(Path(tmp))
            self.run_repo(context)
            record = (context.out / "repo-system.json").read_text()
            self.put(context, "deps", "php86", "2")
            sets, output = self.run_repo(context)
            self.assertEqual(1, len(sets))
            self.assertIn("System layer: unchanged", output)
            self.assertEqual(record, (context.out / "repo-system.json").read_text())

    def test_a_system_package_built_against_another_abi_stops_the_stage(self):
        with tempfile.TemporaryDirectory() as tmp:
            context = self.setup_context(Path(tmp))
            self.built_for["FreeSense-native-1.pkg"] = "0"
            with self.assertRaisesRegex(ValueError, "FreeSense-native was built against base_abi 0"):
                self.run_repo(context)

    def test_a_marker_for_another_counter_stops_the_base_layer(self):
        with tempfile.TemporaryDirectory() as tmp:
            context = self.setup_context(Path(tmp))
            self.put(context, "freesense", "FreeSense-base-abi", "7")
            with self.assertRaisesRegex(ValueError, "needs FreeSense-base-abi version"):
                self.run_repo(context)


if __name__ == "__main__":
    unittest.main()
