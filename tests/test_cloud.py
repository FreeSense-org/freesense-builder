"""The cloud image stages of build/build and their smoke test. No network, no virtual machine."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import contextlib
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import io
import json
import lzma
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
import unittest.mock

COMPONENT = Path(__file__).resolve().parents[1]
BUILD = COMPONENT / "build"
sys.dont_write_bytecode = True
sys.path.insert(0, str(BUILD))
import smoke_cloud  # noqa: E402
import source  # noqa: E402
import stages  # noqa: E402

loader = SourceFileLoader("freesense_build_cloud", str(BUILD / "build"))
driver = module_from_spec(spec_from_loader(loader.name, loader))
loader.exec_module(driver)
LOCK = json.loads((BUILD / "lock.json").read_text(encoding="utf-8"))


def write(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode())
    return path


class DriverTests(unittest.TestCase):
    def test_the_cloud_stages_follow_the_installer_and_are_asked_for(self):
        self.assertEqual(("smoke", "optional", "cloud", "cloud-smoke"), driver.STAGES[-4:])
        self.assertEqual("smoke", driver.DEFAULT_STAGE)
        self.assertEqual(set(driver.STAGES), set(driver.ACTIONS))
        self.assertEqual(["qemu-tools"], LOCK["build_host"]["cloud_packages"])

    def test_a_linux_build_runs_each_part_where_it_belongs(self):
        calls = []
        saved = driver.run_stages, driver.stale, driver.vm.run_stages
        try:
            driver.run_stages = lambda context, last, forced, **options: calls.append(("host", last, forced))
            driver.vm.run_stages = lambda context, last, forced, base: calls.append(("vm", last, forced))
            for stale, forced, expected in (
                    (False, None, [("host", "check", None), ("host", "smoke", None), ("host", "optional", None),
                                   ("host", "cloud-smoke", None)]),
                    (True, None, [("host", "check", None), ("vm", "iso", None), ("host", "smoke", None),
                                  ("host", "optional", None), ("vm", "cloud", None), ("host", "cloud-smoke", None)]),
                    # Forcing a later stage never forces the build VM of the installer.
                    (False, "optional", [("host", "check", "optional"), ("host", "smoke", "optional"),
                                         ("host", "optional", "optional"), ("vm", "cloud", "cloud"),
                                         ("host", "cloud-smoke", "optional")]),
                    (False, "cloud-smoke", [("host", "check", "cloud-smoke"), ("host", "smoke", "cloud-smoke"),
                                            ("host", "optional", "cloud-smoke"), ("host", "cloud-smoke", "cloud-smoke")])):
                driver.stale = lambda context, names, value=stale: value
                calls.clear()
                with contextlib.redirect_stdout(io.StringIO()):
                    driver.run_on_linux(None, "cloud-smoke", forced)
                self.assertEqual(expected, calls, (stale, forced))
        finally:
            driver.run_stages, driver.stale, driver.vm.run_stages = saved

    def test_freebsd_boots_no_test_machines(self):
        names = tuple(name for name in driver.STAGES if name not in ("smoke", "cloud-smoke"))
        self.assertEqual(("iso", None, names), driver.on_freebsd("smoke", None))
        self.assertEqual(("iso", None, names), driver.on_freebsd("smoke", "smoke"))
        self.assertEqual(("cloud", "optional", names), driver.on_freebsd("cloud-smoke", "smoke"))
        self.assertEqual(("cloud", None, names), driver.on_freebsd("cloud-smoke", "cloud-smoke"))
        self.assertEqual(("cloud", "base", names), driver.on_freebsd("cloud", "base"))

    def test_the_stage_keys_follow_the_recorded_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            out = work / "out"
            for name in ("packages", "base", "deps", "freesense", "repo-base", "repo-system", "optional", "cloud"):
                write(out / f"{name}.json", json.dumps({"packages": [name]}))
            context = SimpleNamespace(work=work, out=out, workspace=COMPONENT.parent, lock=LOCK, public_key=stages.PUBLIC_KEY)
            module = stages.optional_module()
            dep = {"version": "1", "origin": "test/lib", "repopath": "All/lib-1.pkg", "sum": "1" * 64, "pkgsize": 1}
            selected = {"register": {"lib": dep}, "extra": {"lib": dep}}
            with unittest.mock.patch.object(module, "selected", return_value=selected), \
                    unittest.mock.patch.object(stages, "optional_module", return_value=module):
                inputs = {name: driver.stage_inputs(context, name) for name in ("optional", "cloud", "cloud-smoke")}
                key = driver.stage_key(context, "optional")
                dep["sum"] = "2" * 64
                self.assertNotEqual(key, driver.stage_key(context, "optional"))
            self.assertEqual(source.sha256(BUILD / "base-provides.json"), inputs["optional"]["files"]["freesense-os-base/build/base-provides.json"])
            self.assertIn("freesense-packages/publish.list", inputs["optional"]["files"])
            self.assertFalse([name for name in inputs["optional"]["files"] if name.startswith("freesense-packages/tests/")])
            self.assertIn("freesense-os-base/build/guest/cloud.sh", inputs["cloud"]["files"])
            self.assertIn("freesense-os-base/build/smoke_cloud.py", inputs["cloud-smoke"]["files"])
            self.assertNotIn(None, inputs["cloud"]["files"].values())
            key = driver.stage_key(context, "cloud")
            write(out / "optional.json", json.dumps({"packages": ["another"]}))
            self.assertNotEqual(key, driver.stage_key(context, "cloud"))
            (out / "optional.json").unlink()
            with self.assertRaisesRegex(ValueError, "optional stage has no result"):
                driver.stage_key(context, "cloud")


class StageTests(unittest.TestCase):
    def results(self, work: Path, made: dict) -> SimpleNamespace:
        """The records of base, deps, freesense, the two layers and the Optional repository with the given package files."""
        out = work / "out"

        def put(directory: Path, names: list) -> list:
            directory.mkdir(parents=True, exist_ok=True)
            for name in names:
                write(directory / name, name)
            return stages.listing(directory)

        for stage, names in made.items():
            directory = out / ("optional/All" if stage == "optional" else stage)
            write(out / f"{stage}.json", json.dumps({"packages": put(directory, names), "built": ["wrapper.pkg"]}))
        # The layers hold what the stages made: Base the base and deps packages, System the FreeSense ones.
        for layer, stages_in in (("base", ("base", "deps")), ("system", ("freesense",))):
            names = [name for stage in stages_in for name in made.get(stage, [])]
            write(out / f"repo-{layer}.json", json.dumps({"key": layer, "packages": put(out / f"repo-{layer}/All", names)}))
        write(out / "repo.json", json.dumps({"packages": [], "layers": {"base": {"key": "base"}, "system": {"key": "system"}}}))
        write(out / "repo/packagesite.pkg")
        return SimpleNamespace(work=work, out=out, logs=out / "logs", lock=LOCK, workspace=COMPONENT.parent,
                               public_key=stages.PUBLIC_KEY, builder_packages=lambda: ["qemu-tools-1"])

    MADE = {"base": ["FreeBSD-rc-1.pkg"], "deps": ["py312-cloud-init-25.2_1.pkg"],
            "freesense": ["FreeSense-system-2.0.0.a.1.pkg", "FreeSense-cloud-init-2.0.0.pkg"],
            "optional": ["FreeSense-pkg-Qemu-Guest-Agent-1.0.0_2.pkg", "FreeSense-pkg-Open-VM-Tools-1.0.0_1.pkg",
                         "qemu-guest-agent-11.1.3_1.pkg"]}

    def test_only_qualified_signed_amd64_images_can_embed_a_pkg2_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            context = self.results(Path(tmp), self.MADE)
            digest = "b" * 64
            with unittest.mock.patch.dict(stages.os.environ, FREESENSE_PKG2_SNAPSHOT=""):
                self.assertIsNone(stages.optional_snapshot(context, False))
                unsigned_key = driver.stage_key(context, "cloud")
            with unittest.mock.patch.dict(stages.os.environ, FREESENSE_PKG2_SNAPSHOT=digest):
                self.assertEqual(digest, stages.optional_snapshot(context, True))
                self.assertNotEqual(unsigned_key, driver.stage_key(context, "cloud"))
                with self.assertRaises(ValueError):
                    stages.optional_snapshot(context, False)
                context.lock = dict(LOCK, target="arm64")
                with self.assertRaises(ValueError):
                    stages.optional_snapshot(context, True)
                context.lock = LOCK
                context.public_key = write(Path(tmp) / "another.pub")
                with self.assertRaises(ValueError):
                    stages.optional_snapshot(context, True)
            with unittest.mock.patch.dict(stages.os.environ, FREESENSE_PKG2_SNAPSHOT=digest + "/"):
                with self.assertRaisesRegex(ValueError, "digest"):
                    stages.optional_snapshot(context, True)

    def test_the_image_repository_holds_what_every_stage_made(self):
        with tempfile.TemporaryDirectory() as tmp:
            context = self.results(Path(tmp), self.MADE)
            target = Path(tmp) / "repo"
            stages.cloud_repository(context, target)
            self.assertEqual({name for names in self.MADE.values() for name in names},
                             {p.name for layer in target.iterdir() for p in (layer / "All").iterdir()})
            self.assertEqual({"base", "system", "optional"}, {p.name for p in target.iterdir()})
            self.assertEqual({"FreeSense-system-2.0.0.a.1.pkg", "FreeSense-cloud-init-2.0.0.pkg"},
                             {p.name for p in (target / "system/All").iterdir()})

    def test_a_missing_agent_or_a_conflicting_package_stops_the_stage(self):
        for made, message in (({**self.MADE, "optional": self.MADE["optional"][:1]}, "Open-VM-Tools"),
                              ({**self.MADE, "freesense": ["FreeSense-system-2.0.0.a.1.pkg"]}, "FreeSense-cloud-init")):
            with tempfile.TemporaryDirectory() as tmp:
                context = self.results(Path(tmp), made)
                target = Path(tmp) / "repo"
                with self.assertRaisesRegex(ValueError, message):
                    stages.cloud_repository(context, target)
        with tempfile.TemporaryDirectory() as tmp:
            # The same package file in two layers is refused: a name lives in exactly one repository.
            made = {**self.MADE, "freesense": [*self.MADE["freesense"], "FreeBSD-rc-1.pkg"]}
            context = self.results(Path(tmp), made)
            with self.assertRaisesRegex(ValueError, "in two layers"):
                stages.cloud_repository(context, Path(tmp) / "repo")

    def test_the_cloud_stage_records_every_image_with_its_checksum(self):
        with tempfile.TemporaryDirectory() as tmp:
            context = self.results(Path(tmp), self.MADE)
            seen = []

            def run(argv, *_, **__):
                seen.extend(str(a) for a in argv)
                self.assertEqual(["root.json", "root.json.sig", "root.pub"], sorted(p.name for p in Path(argv[9]).iterdir()))
                target = Path(argv[3])
                for entry in stages.cloud_files(argv[7]):
                    write(target / entry["file"], entry["file"])
                write(target / "packages.txt", "FreeSense-system 2.0\n")

            with unittest.mock.patch.object(stages, "require_builder"), unittest.mock.patch.object(stages, "signed", return_value=False), \
                    unittest.mock.patch.object(stages.shutil, "which", return_value="/usr/local/bin/qemu-img"), \
                    unittest.mock.patch.object(stages, "pkg_static", return_value=Path("pkg-static")), \
                    unittest.mock.patch.object(stages, "installer_list", return_value=["FreeSense-system"]), \
                    unittest.mock.patch.object(stages, "run_logged", run), unittest.mock.patch.dict(stages.os.environ, clear=True), \
                    contextlib.redirect_stdout(io.StringIO()):
                stages.cloud(context)
            self.assertIn("FreeSense-2.0.0.a.1-amd64", seen)
            self.assertEqual("-", seen[8], "an unsigned build puts no repository key in the image")
            self.assertEqual(["16", "32"], seen[10:12], "UFS 16 GiB and ZFS 32 GiB, as 1.2")
            self.assertEqual(["FreeSense-system", *stages.CLOUD_PACKAGES], seen[12:])
            record = json.loads((context.out / "cloud.json").read_text())
            self.assertEqual(6, len(record["files"]))
            self.assertEqual({("ufs", 16), ("zfs", 32)}, {(e["filesystem"], e["virtual_size_gib"]) for e in record["files"]})
            self.assertEqual({("ufs", "vmdk"), ("zfs", "vmdk"), ("ufs", "raw")} - {(e["filesystem"], e["format"]) for e in record["files"]},
                             set())
            sums = (context.out / "cloud/SHA256SUMS").read_text().splitlines()
            self.assertEqual([f"{e['sha256']}  {e['file']}" for e in record["files"]], sums)
            manifest = json.loads((context.out / "cloud/manifest.json").read_text())
            self.assertEqual(["FreeSense-system 2.0"], manifest["installed_packages"])
            self.assertFalse((context.out / "cloud/packages.txt").exists())

    def test_an_unsigned_repository_is_refused_when_a_signature_is_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            context = self.results(Path(tmp), self.MADE)
            with unittest.mock.patch.object(stages, "require_builder"), unittest.mock.patch.object(stages, "signed", return_value=False), \
                    unittest.mock.patch.object(stages.shutil, "which", return_value="qemu-img"), \
                    unittest.mock.patch.dict(stages.os.environ, {"FREESENSE_REQUIRE_SIGNED": "1"}):
                with self.assertRaisesRegex(ValueError, "not signed"):
                    stages.cloud(context)

    def test_the_smoke_stage_tests_exactly_the_recorded_images(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            image = write(out / "cloud/a.raw.xz")
            entry = {"file": "a.raw.xz", "sha256": source.sha256(image)}
            write(out / "cloud.json", json.dumps({"files": [entry]}))
            context = SimpleNamespace(out=out, logs=out / "logs")
            with unittest.mock.patch.object(stages.subprocess, "run", return_value=SimpleNamespace(returncode=1)):
                with self.assertRaisesRegex(ValueError, "cloud smoke test failed"):
                    stages.cloud_smoke(context)
            self.assertFalse((out / "cloud-smoke.json").exists())
            with unittest.mock.patch.object(stages.subprocess, "run", return_value=SimpleNamespace(returncode=0)):
                stages.cloud_smoke(context)
            self.assertEqual("passed", json.loads((out / "cloud-smoke.json").read_text())["result"])
            image.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "differs from the stage record"):
                stages.cloud_smoke(context)


class ImageRootTests(unittest.TestCase):
    def test_the_images_carry_the_trust_root_and_the_build_fails_without_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = stages.trust_directory(Path(tmp) / "trust")
            self.assertEqual({"root.pub": COMPONENT / "keys/freesense-2.0-root.pub", "root.json": COMPONENT / "trust/root.json",
                              "root.json.sig": COMPONENT / "trust/root.json.sig"}, stages.TRUST_ROOT)
            for name, source_file in stages.TRUST_ROOT.items():
                self.assertEqual(source_file.read_bytes(), (folder / name).read_bytes(), name)
            for name in ("root.json", "root.json.sig"):
                broken = dict(stages.TRUST_ROOT)
                broken[name] = Path(tmp) / "missing"
                with unittest.mock.patch.object(stages, "TRUST_ROOT", broken), self.assertRaisesRegex(ValueError, "missing, empty"):
                    stages.trust_directory(Path(tmp) / f"again-{name}")
        for script in ("iso.sh", "cloud.sh"):
            text = (BUILD / "guest" / script).read_text(encoding="utf-8")
            self.assertIn("for name in root.pub root.json root.json.sig; do", text, script)
            self.assertIn('install -m 0644 "$trust/$name"', text, script)
            self.assertIn('[ -s "$trust/$name" ]', text, script)

    def test_clearing_the_root_keeps_the_directories_of_the_packages(self):
        # Without /var/tmp/nginx the WebUI of an image never started.
        script = (BUILD / "guest/cloud.sh").read_text(encoding="utf-8")
        removed = [line for line in script.replace("\\\n", " ").splitlines() if line.startswith("rm -rf")]
        for kept in ('"$root"/var/tmp/*', '"$root/var/db/entropy"'):
            self.assertFalse(any(kept in line for line in removed), kept)
        self.assertIn('find "$root/var/tmp" "$root/var/db/entropy" ! -type d -delete', script)
        self.assertIn("into query '%D'", script)


class SmokeTests(unittest.TestCase):
    def test_the_cases_cover_both_file_systems_firmwares_agent_states_and_one_card(self):
        two = [case for case in smoke_cloud.CASES if case.cards == 2]
        self.assertEqual({("ufs", False), ("ufs", True), ("zfs", False), ("zfs", True)}, {(c.filesystem, c.uefi) for c in two})
        self.assertEqual({"raw", "qcow2", "vmdk"}, {c.format for c in two})
        self.assertEqual({True, False}, {c.agent for c in two})
        self.assertEqual({"virtio", "sata"}, {c.disk for c in two})
        self.assertEqual([1], [c.cards for c in smoke_cloud.CASES if c.cards != 2])
        self.assertTrue(any(c.second_boot for c in two))
        self.assertEqual({True, False}, {c.proxmox for c in two}, "network config version 1 (Proxmox) and 2")
        text = smoke_cloud.proxmox_network_config()
        self.assertTrue(text.startswith("version: 1\nconfig:\n    - type: physical\n"))
        self.assertLess(text.index(smoke_cloud.LAN_MAC), text.index(smoke_cloud.WAN_MAC))
        self.assertNotIn("gateway", text)
        self.assertIn("      - type: dhcp4\n    - type: nameserver\n      address:\n      - '10.0.2.3'\n", text)

    def test_the_guest_reaches_nothing_and_only_the_named_ports_are_forwarded(self):
        case = smoke_cloud.CASES[0]
        ports = smoke_cloud.ports_of(2)
        self.assertEqual(4, len(set(ports.values())))
        command = smoke_cloud.arguments(case, Path("disk"), Path("seed"), ports, None, None, Path("/s/qga.sock"))
        networks = [value for value in command if value.startswith("user,")]
        self.assertEqual(2, len(networks))
        for network in networks:
            self.assertIn("restrict=on", network)
            self.assertEqual(2, network.count("hostfwd=tcp:127.0.0.1:"))
        self.assertIn("-10.0.2.15:22", networks[0])
        self.assertIn("-10.0.3.1:443", networks[1])
        self.assertIn(f"virtserialport,chardev=qga,name={smoke_cloud.CHANNEL}", command)
        one = smoke_cloud.arguments(smoke_cloud.CASES[-1], Path("disk"), Path("seed"), ports, Path("vars"), "code", None)
        self.assertEqual(1, len([value for value in one if value.startswith("user,")]))
        self.assertNotIn("virtio-serial-pci", one)

    def test_the_seed_gives_no_password_and_leaves_the_roles_to_the_default_route(self):
        self.assertNotIn("password", smoke_cloud.user_data("ssh-ed25519 AAAA smoke"))
        self.assertIn("users:\n  - default\npackage_upgrade: true\n", smoke_cloud.user_data("ssh-ed25519 AAAA smoke", True))
        two = smoke_cloud.network_config(2)
        self.assertLess(two.index(smoke_cloud.LAN_MAC), two.index(smoke_cloud.WAN_MAC))
        self.assertEqual(1, two.count("to: default"))
        self.assertNotIn(smoke_cloud.LAN_MAC, smoke_cloud.network_config(1))

    def test_only_a_static_wan_has_a_default_route_to_forward_over(self):
        # QEMU's DHCP server names no router on a restricted network.
        static = smoke_cloud.network_config(2, True)
        self.assertIn("addresses: [10.0.2.15/24]", static)
        self.assertNotIn("dhcp4", static)
        self.assertIn("dhcp4: true", smoke_cloud.network_config(2))
        self.assertEqual({True, False}, {case.static_wan for case in smoke_cloud.CASES if not case.proxmox})
        for case in smoke_cloud.CASES:
            script = smoke_cloud.checks_script(case, "smoke-1")
            self.assertEqual(case.static_wan, "ok forwarding" in script, case.name)
            self.assertEqual(case.static_wan, "ok default-route" in script, case.name)

    def test_the_checks_report_each_failure_and_must_finish(self):
        script = smoke_cloud.checks_script(smoke_cloud.CASES[0], "smoke-1")
        self.assertIn("ok qemu-agent", script)
        self.assertIn("( pgrep -q qemu-ga )", script)
        without = smoke_cloud.checks_script(smoke_cloud.CASES[2], "smoke-1")
        self.assertIn("( ! pgrep -q qemu-ga )", without)
        self.assertIn("zpool list", without)
        # The root passes only when it is larger than the image, so only after it grew.
        self.assertIn(f"-gt $((40 * 1073741824))", without)
        self.assertIn(f"-gt $((24 * 1048576))", script)
        self.assertEqual((32, 48), (smoke_cloud.disk_gib(smoke_cloud.CASES[0]), smoke_cloud.disk_gib(smoke_cloud.CASES[2])))
        self.assertIn("ok administrator-shell", script)
        shell = shutil.which("sh")
        if shell:
            for text in (script, without, smoke_cloud.password_script("Smoke-0"), smoke_cloud.DIAGNOSTICS):
                subprocess.run([shell, "-n"], input=text, text=True, check=True)
        self.assertEqual(["b"], smoke_cloud.failed_checks("ok a\nFAIL b\nEND\n"))
        with self.assertRaisesRegex(ValueError, "did not finish"):
            smoke_cloud.failed_checks("ok a\n")

    def test_one_card_is_checked_as_a_single_interface_appliance(self):
        case = smoke_cloud.CASES[-1]
        alone = smoke_cloud.proxmox_network_config(case.cards)
        self.assertNotIn(smoke_cloud.LAN_MAC, alone)
        self.assertIn(smoke_cloud.WAN_MAC, alone)
        script = smoke_cloud.checks_script(case, "smoke-1")
        for name in ("roles", "webui-off", "management-private-only", "administrator-locked", "packet-filter"):
            self.assertIn(f"ok {name}", script)
        self.assertNotIn("lan-address", script)
        self.assertIn("/freesense/interfaces/wan/single", script)
        shell = shutil.which("sh")
        if shell:
            subprocess.run([shell, "-n"], input=script, text=True, check=True)

    def test_the_administrator_must_sign_in(self):
        sent = {}

        def run(command, **options):
            if command[0] == "sftp":
                sent["bytes"] = Path(options["input"].split()[1]).read_bytes()
            if command[0] == "scp":
                Path(command[-1]).write_bytes(sent["bytes"])
            remote = command[-1]
            status = 7 if remote == "exit 7" else 0
            return SimpleNamespace(returncode=status, stdout="0\nmenu-free\n" if remote.startswith("id -u") else "", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            smoke_cloud.admin_login(Path("key"), 22, Path(tmp), run=run)
            for broken, message in (("ssh", "a command"), ("sftp", "sftp"), ("scp", "scp")):
                def refuse(command, broken=broken, **options):
                    if command[0] == broken:
                        return SimpleNamespace(returncode=255, stdout="", stderr="Permission denied")
                    return run(command, **options)
                with self.assertRaisesRegex(ValueError, message):
                    smoke_cloud.admin_login(Path("key"), 22, Path(tmp), run=refuse)

    def test_the_console_menu_must_open_and_close(self):
        menu = ("import sys\nprint(' 0  Logout', flush=True)\n"
                "key = sys.stdin.buffer.read(2)\n"
                "print('FreeSense / Session closed.' if key == b'0\\r' else 'other')\n")
        smoke_cloud.admin_menu([sys.executable, "-c", menu], timeout=60)
        for script, message in (("print('This account is currently not available.')", "did not open"),
                                ("import sys\nprint('Logout', flush=True)\nsys.exit(3)", "did not|status 3")):
            with self.assertRaisesRegex(ValueError, message):
                smoke_cloud.admin_menu([sys.executable, "-c", script], timeout=60)

    def test_images_are_unpacked_with_holes_and_chosen_exactly(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            content = b"a" * 10 + bytes(3 << 20) + b"z"
            (directory / "FreeSense-x-amd64-ufs.raw.xz").write_bytes(lzma.compress(content, preset=0))
            packed = smoke_cloud.image_file(directory, "ufs", "raw")
            self.assertEqual(content, smoke_cloud.unpack(packed, directory / "disk").read_bytes())
            (directory / "disk2").write_bytes(b"")
            self.assertEqual(bytes(2 << 20), smoke_cloud.unpack(
                write_xz(directory / "zero.xz", bytes(2 << 20)), directory / "disk2").read_bytes())
            with self.assertRaisesRegex(ValueError, "found 0"):
                smoke_cloud.image_file(directory, "zfs", "raw")


def write_xz(path: Path, content: bytes) -> Path:
    path.write_bytes(lzma.compress(content, preset=0))
    return path


if __name__ == "__main__":
    unittest.main()
