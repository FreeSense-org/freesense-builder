"""The build driver's check and source logic (build/build, build/packages.py, build/source.py). No network."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import contextlib
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest

COMPONENT = Path(__file__).resolve().parents[1]
BUILD = COMPONENT / "build"
sys.dont_write_bytecode = True
sys.path.insert(0, str(BUILD))
import line  # noqa: E402
import farm  # noqa: E402
import packages  # noqa: E402
import record_optional  # noqa: E402
import repack  # noqa: E402
import source  # noqa: E402
import stages  # noqa: E402
import vm  # noqa: E402

loader = SourceFileLoader("freesense_build", str(BUILD / "build"))
driver = module_from_spec(spec_from_loader(loader.name, loader))
loader.exec_module(driver)

LOCK = line.active().lock()
BASE = json.loads(line.active().base_provides.read_text(encoding="utf-8"))


def entry(version="1.0", origin="x/y", deps=(), requires=(), provides=(), osversion=1600031):
    return {"version": version, "origin": origin, "abi": "FreeBSD:16:amd64", "deps": {name: {} for name in deps},
            "shlibs_required": list(requires), "shlibs_provided": list(provides), "repopath": "All/p.pkg", "sum": "s",
            "pkgsize": 1, "annotations": {"FreeBSD_version": str(osversion)}}


class LockTests(unittest.TestCase):
    def test_lock_is_consistent_with_the_checked_in_inputs(self):
        self.assertTrue(LOCK["targets"][LOCK["target"]]["enabled"])
        self.assertEqual("amd64", LOCK["target"])
        self.assertFalse(LOCK["targets"]["arm64"]["enabled"])
        self.assertEqual(LOCK["freebsd_source"]["commit"], BASE["freebsd_commit"])
        for local in LOCK["tree_files"]["add"].values():
            self.assertTrue((COMPONENT / local).is_file(), local)
        official = LOCK["freebsd_base"]
        self.assertEqual((official["catalogue_sha256"], official["set"]), (BASE["base_catalogue_sha256"], BASE["set"]))
        self.assertEqual(f"16.snap{official['set']}", official["version"])
        for name, spec in official["replace"].items():
            self.assertIn(name, BASE["packages"])
            self.assertTrue(set(spec) <= {"files", "remove", "wiring", "programs", "unprivileged"}, name)

    def test_patches_carry_no_binary_data_or_vendored_library(self):
        patches = source.patch_files(COMPONENT)
        self.assertEqual([], source.binary_patches(patches))
        for patch in patches:
            self.assertNotIn(b"b/sys/contrib/intel-ipsec-mb/", patch.read_bytes(), patch.name)

    def test_names_the_installer_and_ports_ask_for_have_an_owner(self):
        """Without the catalogue: every FreeSense name must come from our ports or the pinned base."""
        ours, wanted = packages.requirements(COMPONENT.parent, LOCK["php"])
        for name, who, *_ in wanted:
            if name.startswith(("FreeSense", "FreeBSD-")):
                self.assertTrue(name in ours or name in BASE["packages"] or name == LOCK["freebsd_base"]["kernel_package"],
                                f"{name} asked for by {who}")
        self.assertIn("installer", {who for _, who, *_ in wanted})


class ChecksumTests(unittest.TestCase):
    def test_the_catalogue_form_and_the_hex_form(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "p.pkg"
            path.write_bytes(b"freesense")
            catalogue = source.checksum(path, "2$")
            self.assertRegex(catalogue, r"^2\$[ybndrfg8ejkmcpqxot1uwisza345h769]{103}$")
            self.assertEqual(source.checksum(path, catalogue), catalogue)
            self.assertEqual(source.checksum(path, "0" * 64), source.sha256(path))
            path.write_bytes(b"freesensf")
            self.assertNotEqual(source.checksum(path, "2$"), catalogue)


class PlistTests(unittest.TestCase):
    def test_manifest_paths_are_decoded_and_config_files_stay_marked(self):
        files = {"/usr/share/i18n/csmapper/APPLE/ARABIC%25UCS.mps": {"perm": "0444"}, "/etc/a%25b": {"perm": "0644"}}
        lines = repack.plist(files, {"/usr/share/x%25y": {"perm": "0755"}}, ["/etc/a%25b"]).splitlines()
        self.assertEqual(lines, ["@dir(root,wheel,0755) /usr/share/x%y",
                                 "@(root,wheel,0444) /usr/share/i18n/csmapper/APPLE/ARABIC%UCS.mps",
                                 "@config(root,wheel,0644) /etc/a%b"])


class NameTests(unittest.TestCase):
    def test_installer_list_and_makefile_words(self):
        self.assertEqual(["a", "b-c"], packages.installer_packages("const array DEFAULT_PACKAGES = ['a',\n 'b-c'];"))
        text = "RUN_DEPENDS+=\tkea>=3.2:net/kea \\\n\tpkg>0:ports-mgmt/pkg # note\n.if x\nRUN_DEPENDS+= c>=1:a/c\n.endif\n"
        self.assertEqual(["kea>=3.2:net/kea", "pkg>0:ports-mgmt/pkg", "c>=1:a/c"], packages.make_words(text, "RUN_DEPENDS"))
        self.assertEqual(("n", "=", "${T}.0", "sysutils/n"), packages.dependency("n=${T}.0:sysutils/n"))
        with self.assertRaises(ValueError):
            packages.dependency("/usr/local/bin/x:devel/x")

    def test_file_dependencies_resolve_to_the_package_of_their_origin(self):
        word = "${LOCALBASE}/libexec/freesense-daemon-exec:sysutils/FreeSense-native"
        self.assertEqual(("file:sysutils/FreeSense-native", "", "", "sysutils/FreeSense-native"), packages.dependency(word))
        self.assertEqual(("file:net/libmaxminddb", "", "", "net/libmaxminddb"), packages.dependency("libmaxminddb.so:net/libmaxminddb"))
        self.assertEqual("file:security/FreeSense-system", packages.dependency("${LOCALBASE}/FreeSense/lib/a.php:security/FreeSense-system@php86")[0])
        wanted = [packages.dependency(word) and ("file:sysutils/FreeSense-native", "p", "", "", "sysutils/FreeSense-native"),
                  ("file:net/haproxy", "p", "", "", "net/haproxy"), ("file:x/none", "p", "", "", "x/none"), ("kea", "p", ">=", "1", "net/kea")]
        owned = {"FreeSense-native": "sysutils/FreeSense-native"}
        catalogue = {"haproxy": {"origin": "net/haproxy"}, "kea": {"origin": "net/kea"}}
        self.assertEqual([("FreeSense-native", "p", "", "", "sysutils/FreeSense-native"), ("haproxy", "p", "", "", "net/haproxy"),
                          ("file:x/none", "p", "", "", "x/none"), ("kea", "p", ">=", "1", "net/kea")], packages.by_origin(wanted, owned, catalogue))

    def test_optional_plan_builds_the_helper_ports_of_the_listed_ones(self):
        loader = SourceFileLoader("freesense_optional", str(BUILD / "optional"))
        optional = module_from_spec(spec_from_loader(loader.name, loader))
        loader.exec_module(optional)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def port(origin, body):
                (root / "freesense-packages" / origin).mkdir(parents=True)
                (root / "freesense-packages" / origin / "Makefile").write_text(body, encoding="utf-8")

            port("net/FreeSense-pkg-x", "PORTNAME=\tFreeSense-pkg-x\nRUN_DEPENDS=\tfreesense-y>=1:net/freesense-y \\\n\t${LOCALBASE}/bin/z:www/z-bin \\\n"
                 "\t${LOCALBASE}/FreeSense/a.php:security/FreeSense-system@php86\n")
            port("net/freesense-y", "PORTNAME=\ty\nMAINTAINER=\tcoreteam@freesense.org\nPKGNAMEPREFIX=\tfreesense-\nLIB_DEPENDS=\tlibq.so:www/z-bin overlay>=1:net-mgmt/overlay\n")
            port("net-mgmt/overlay", "PORTNAME=\toverlay\n")
            port("www/z-bin", "PORTNAME=\tz-bin\nMAINTAINER=\tcoreteam@freesense.org\n")
            origins = optional.with_helpers(root, ["net/FreeSense-pkg-x"])
            self.assertEqual(["www/z-bin", "net/freesense-y", "net/FreeSense-pkg-x"], origins)
            ours, wanted = optional.requirements(root, origins, {"package": "php86", "core_extensions": []})
            self.assertEqual({"FreeSense-pkg-x": "net/FreeSense-pkg-x", "freesense-y": "net/freesense-y", "z-bin": "www/z-bin"}, ours)
            names = [name for name, *_ in packages.by_origin(wanted, ours, {"FreeSense-system": {"origin": "security/FreeSense-system"}})]
            self.assertEqual(["z-bin", "overlay", "freesense-y", "z-bin", "FreeSense-system"], names)

    def test_optional_support_base_packages_are_asked_for_by_the_system(self):
        support = LOCK["freebsd_base"]["optional_support"]
        self.assertEqual(["FreeBSD-libmilter", "FreeBSD-netmap"], sorted(support))
        self.assertTrue(all(name in BASE["packages"] for name in support))
        wanted = packages.with_optional_support([("kea", "x", "", "", "")], support)
        self.assertEqual([("kea", "x", "", "", ""), ("FreeBSD-libmilter", "optional_support", "", "", ""), ("FreeBSD-netmap", "optional_support", "", "", "")], wanted)

    def test_version_order(self):
        ordered = ["1.0rc1", "1.0", "1.0_1", "1.0.1", "1.2", "1.10", "0.1,1"]
        self.assertEqual(ordered, sorted(ordered, key=packages.version_key))
        self.assertTrue(packages.satisfies("3.2.1_1", ">=", "3.2.1"))
        self.assertFalse(packages.satisfies("1.30.5", ">=", "1.30.6"))
        self.assertTrue(packages.satisfies("2.6.0,1", ">=", "0.1,1"))
        self.assertTrue(packages.satisfies("4.4.3P1_1", ">=", "4.4.3"))
        self.assertTrue(packages.satisfies("1.0.0", "=", "1.0"))


class ResolveTests(unittest.TestCase):
    def resolve(self, wanted, catalogue, built_extensions=None):
        lock = {**LOCK, "php": {**LOCK["php"], "built_extensions": built_extensions or {}}}
        base = {"packages": ["FreeSense-pf"], "shlibs": ["libc.so.7"]}
        return packages.resolve({"FreeSense-system": "security/FreeSense-system"}, wanted, catalogue, lock, base)

    def test_closure_over_dependencies_base_and_our_ports(self):
        catalogue = {"app": entry(deps=["lib"], requires=["libz.so.1", "libc.so.7"]), "lib": entry(provides=["libz.so.1"])}
        wanted = [(name, "installer", "", "", "") for name in ("app", "FreeSense-pf", "FreeSense-system")]
        result = self.resolve(wanted, catalogue)
        self.assertEqual([], result["errors"])
        self.assertEqual({"app", "lib"}, set(result["catalogue"]))
        self.assertEqual(["FreeSense-pf"], result["base"])
        self.assertEqual({"FreeSense-system"}, set(result["built"]))
        self.assertEqual(["app", "lib"], [row["name"] for row in packages.manifest(result["catalogue"])])

    def test_every_problem_is_reported(self):
        catalogue = {"app": entry("1.0", "a/other", deps=["gone"], requires=["libnew.so.9"], osversion=1600099)}
        errors = "\n".join(self.resolve([("app", "port", ">=", "2.0", "a/app"), ("nope", "installer", "", "", "")],
                                        catalogue)["errors"])
        for text in ("package gone", "package nope", "needs app>=2.0", "origin a/app", "libnew.so.9", "1600099"):
            self.assertIn(text, errors)

    def test_an_extension_we_build_is_not_looked_up_in_the_catalogue(self):
        wanted = [("php86-thing", "port", "", "", "")]
        self.assertIn("php86-thing", "".join(self.resolve(wanted, {"php86": entry()})["errors"]))
        result = self.resolve(wanted, {"php86": entry()}, {"thing": "freesense-os-base/extensions/thing"})
        self.assertEqual([], result["errors"])
        self.assertIn("php86-thing", result["built"])
        self.assertIn("php86", result["catalogue"])


class FarmKeepTests(unittest.TestCase):
    def setUp(self):
        loader = SourceFileLoader("freesense_farm_build", str(BUILD / "farm-build"))
        self.tool = module_from_spec(spec_from_loader(loader.name, loader))
        loader.exec_module(self.tool)

    def test_a_run_continues_from_the_packages_kept_for_its_base_set(self):
        lock = {"freebsd_base": {"set": "20261213060314"}}
        with tempfile.TemporaryDirectory() as tmp:
            keep, built = Path(tmp) / "keep", Path(tmp) / "out/All"
            self.assertEqual([], self.tool.kept_packages(keep, lock))
            self.assertEqual(0, self.tool.refresh_keep(keep, lock, built))
            (keep / "20261129000000").mkdir(parents=True)
            (keep / "20261129000000/old-1.pkg").write_bytes(b"old")
            built.mkdir(parents=True)
            (built / "php86-8.6.1.pkg").write_bytes(b"php")
            (built / "libiconv-1.18,1.pkg").write_bytes(b"iconv")
            self.assertEqual(2, self.tool.refresh_keep(keep, lock, built))
            self.assertEqual(["libiconv-1.18,1.pkg", "php86-8.6.1.pkg"], [p.name for p in self.tool.kept_packages(keep, lock)])
            self.assertEqual(["20261213060314"], [p.name for p in keep.iterdir()])
            # A run that returned nothing leaves the kept packages alone.
            self.assertEqual(0, self.tool.refresh_keep(keep, lock, Path(tmp) / "missing"))
            self.assertEqual(2, len(self.tool.kept_packages(keep, lock)))


class FarmTests(unittest.TestCase):
    """The package farm (build/farm.py): what it builds, with which options, and how a build trusts it."""

    def test_the_options_of_the_former_custom_ports_are_kept_and_do_not_contradict(self):
        ports = farm.load()
        self.assertEqual([], farm.shape_problems(ports))
        self.assertNotIn("custom_ports", LOCK)
        # What the appliance uses and the stock packages lack.
        self.assertLessEqual({"EAPRADIUS", "XAUTH"}, set(ports["origins"]["security/strongswan"]["set"]))
        self.assertIn("CHROOT", ports["origins"]["shells/scponly"]["set"])
        self.assertLessEqual({"ASYNC_PUSH", "X509ALTUSERNAME"}, set(ports["origins"]["security/openvpn"]["set"]))
        self.assertIn("CHECK_PORTINUSE", ports["origins"]["net/miniupnpd"]["set"])
        # The farm builds its own tools and pkg itself, which signs and installs its repository.
        self.assertLessEqual({"ports-mgmt/pkg", "ports-mgmt/poudriere", "lang/php86"}, set(ports["origins"]))

    def test_shape_problems(self):
        self.assertEqual(["origins must name the ports to build"], farm.shape_problems({"origins": {}}))
        found = farm.shape_problems({"origins": {"not an origin": {}, "net/a": {"set": ["X"]}, "net/b": {"set": ["X"], "unset": ["X"], "why": "w"},
                                                 "net/c": {"set": ["lower"], "why": "w"}, "net/d": {"other": 1}}})
        self.assertEqual(["not an origin: not a port origin", "net/a: options need a why", "net/b: an option is both set and unset",
                          "net/c: set lists something that is not an option name", "net/d: only packages, set, unset and why are allowed"],
                         found)

    def test_make_conf_builds_with_base_openssl_our_php_and_the_forced_options(self):
        text = farm.make_conf({"origins": {"security/strongswan": {"set": ["XAUTH", "VSTR"], "unset": ["SMP"], "why": "w"},
                                           "net/cloud-init@py312": {}}}, LOCK)
        self.assertIn("DEFAULT_VERSIONS+=\tssl=base php=8.6\n", text)
        self.assertIn("security_strongswan_SET_FORCE=\tXAUTH VSTR\n", text)
        self.assertIn("security_strongswan_UNSET_FORCE=\tSMP\n", text)
        self.assertNotIn("cloud-init", text)
        self.assertEqual("net/a\nnet/b@x\n", farm.bulk_list({"origins": {"net/b@x": {}, "net/a": {}}}))

    def test_derive_maps_names_to_origins_with_their_flavor_and_skips_ours_and_the_base(self):
        catalogue = {"git-lite": {"origin": "devel/git", "annotations": {"flavor": "lite"}}, "kea": {"origin": "net/kea"},
                     "kea-shell": {"origin": "net/kea"}}
        wanted = [("git-lite", "host", ""), ("kea", "system", "net/kea"), ("kea-shell", "system", ""), ("ours", "system", ""),
                  ("FreeBSD-runtime", "system", ""), (packages.FILE_DEPENDENCY + "net/haproxy", "optional", "net/haproxy"),
                  (packages.FILE_DEPENDENCY + "www/helper", "optional", "www/helper"), ("nowhere", "optional", "")]
        derived, unknown = farm.derive({"ours": "sysutils/ours", "helper": "www/helper"}, wanted, [{}, catalogue],
                                       {"packages": ["FreeBSD-runtime"]})
        self.assertEqual({"devel/git@lite": ["git-lite"], "net/haproxy": [], "net/kea": ["kea", "kea-shell"]}, derived)
        self.assertEqual(["nowhere (asked for by optional) is in no catalogue; name its origin in farm.json by hand"], unknown)

    def test_a_stale_farm_json_is_refused_and_an_update_keeps_the_options(self):
        current = {"origins": {"net/kea": {"packages": ["kea"]}, "net/old": {"packages": ["old"]},
                               "security/vpn": {"packages": ["vpn"], "set": ["A"], "why": "w"}}}
        derived = {"net/kea": ["kea", "kea-shell"], "net/new": ["new"], "security/vpn": ["vpn"]}
        problems = farm.stale(current, derived)
        self.assertEqual(3, len(problems))
        self.assertTrue(all(problem.endswith("(run build/farm-build list --write)") for problem in problems))
        new = farm.updated(current, derived)
        self.assertEqual([], farm.stale(new, derived))
        self.assertEqual({"packages": ["vpn"], "set": ["A"], "why": "w"}, new["origins"]["security/vpn"])
        self.assertNotIn("net/old", new["origins"])

    def test_options_and_the_freebsd_version_are_checked_in_the_farm_catalogue(self):
        ports = {"origins": {"security/vpn": {"set": ["A"], "unset": ["B"], "why": "w"}, "net/x@y": {"set": ["C"], "why": "w"},
                             "net/plain": {}}}
        catalogue = {"vpn": {"name": "vpn", "origin": "security/vpn", "options": {"A": "on", "B": "off"}},
                     "x": {"name": "x", "origin": "net/x", "annotations": {"flavor": "y", "FreeBSD_version": "1600034"}, "options": {"C": "off"}}}
        self.assertEqual(["net/x@y: option C is not on in x"], farm.option_problems(ports, catalogue))
        self.assertEqual(["net/x@y: not in the farm catalogue"], farm.option_problems({"origins": {"net/x@y": {"set": ["C"], "why": "w"}}}, {}))
        self.assertEqual(["x: built on __FreeBSD_version 1600034, newer than the pinned 1600033"],
                         farm.osversion_problems(catalogue, 1600033))

    def test_the_farm_folder_and_url_follow_the_signed_catalogue(self):
        digest = "ab" * 32
        self.assertEqual("abababababababab", farm.farm_id(digest))
        self.assertEqual(f"{LOCK['freebsd_base']['mirror']}/sets/20261213060314/packages/abababababababab",
                         farm.repository_url(LOCK["freebsd_base"], "20261213060314", digest))
        with self.assertRaises(ValueError):
            farm.farm_id("not a digest")

    def test_a_farm_is_trusted_by_its_key_and_freebsd_by_its_fingerprints(self):
        upstream = packages.repository_conf({"repository": "https://pkg.freebsd.org/x"})
        self.assertIn('signature_type: "fingerprints", fingerprints: "/usr/share/keys/pkg"', upstream)
        ours = packages.repository_conf({"repository": "https://pkg2.example/f", "key_sha256": "k"}, "/k.pub")
        self.assertIn('url: "https://pkg2.example/f", signature_type: "pubkey", pubkey: "/k.pub"', ours)
        self.assertEqual("", packages.farm_key({"packages": {"repository": "https://pkg.freebsd.org/x"}}))
        with self.assertRaises((ValueError, OSError)):
            packages.farm_key({"packages": {"repository": "r", "key_sha256": "0" * 64}})

    def test_the_guest_writes_the_farm_key_before_it_installs_anything(self):
        script = vm.guest_script("n1", "Locked: {}", ["python3"], True, "true", "-----KEY-----")
        self.assertLess(script.index(packages.GUEST_FARM_KEY), script.index("pkg install"))
        self.assertNotIn(packages.GUEST_FARM_KEY, vm.guest_script("n1", "Locked: {}", ["python3"], True, "true"))


class BaseTests(unittest.TestCase):
    def test_closure_follows_dependencies_and_libraries(self):
        recorded = {"a": {"deps": ["b"], "shlibs_required": ["libc.so"], "shlibs_provided": []},
                    "b": {"deps": [], "shlibs_required": [], "shlibs_provided": []},
                    "c": {"deps": [], "shlibs_required": [], "shlibs_provided": ["libc.so"]},
                    "d": {"deps": [], "shlibs_required": [], "shlibs_provided": ["libx.so"]},
                    "unused": {"deps": [], "shlibs_required": [], "shlibs_provided": []}}
        self.assertEqual(["a", "b", "c", "d"], packages.base_closure(recorded, {"a"}, {"libx.so"}))

    def test_a_patched_file_without_a_package_is_reported(self):
        official = {"replace": {"FreeBSD-x": {"files": {"/etc/rc": "libexec/rc/rc"}, "programs": {"/usr/sbin/p": "usr.sbin/p"}}},
                    "not_shipped": {"release/": "config"}}
        changed = ["sys/net/if.c", "libexec/rc/rc", "usr.sbin/p/main.c", "release/conf/x", "bin/ls/ls.c"]
        self.assertEqual(["bin/ls/ls.c"], packages.unaccounted(changed, official))

    def test_every_installer_base_name_is_official_or_our_kernel(self):
        names = [name for name, who, *_ in packages.requirements(COMPONENT.parent, LOCK["php"])[1] if who == "installer"]
        self.assertFalse([name for name in names if name.startswith("FreeSense-") and name != "FreeSense-system"])

    def test_repacked_versions_and_privileges(self):
        self.assertEqual("16.snap2.202611281200,1", repack.our_version("16.snap2", "202611281200"))
        self.assertGreater(packages.version_key(repack.our_version("16.snap2", "202611281200")), packages.version_key("16.snap999"))
        original = {"name": "x", "files": {"/bin/s": {"perm": "04555", "uname": "root", "sum": "1", "mtime": 1}, "/etc/a": {"perm": "0644"}}}
        files, differ = repack.changed(original, {"unprivileged": ["/bin/s"], "files": {"/etc/new": "n"}, "remove": ["/etc/a"]})
        self.assertEqual({"/bin/s": {"perm": "0555", "uname": "root"}, "/etc/new": {"uname": "root", "gname": "wheel", "perm": "0444"}}, files)
        self.assertEqual(["/etc/a", "/etc/new", "/bin/s"], differ)
        with self.assertRaisesRegex(ValueError, "not a set-id file"):
            repack.changed(original, {"unprivileged": ["/etc/a"]})


class NamingTests(unittest.TestCase):
    def test_build_id_names_packages_and_image(self):
        self.assertIsNone(stages.package_version(None))
        self.assertEqual("2.0.0.a.20261128.7", stages.package_version("2.0.0-dev.20261128.7"))
        with self.assertRaises(ValueError):
            stages.package_version("2.0.0")
        self.assertEqual("FreeSense-2.0.0.a.1-amd64.iso", stages.iso_name("FreeSense-system-2.0.0.a.1.pkg", "amd64", None))
        self.assertEqual("FreeSense-2.0.0.a.1-amd64.iso", stages.iso_name("FreeSense-system-php86-2.0.0.a.1.pkg", "amd64", None))
        self.assertEqual("FreeSense-B-amd64.iso", stages.iso_name("FreeSense-system-2.0.pkg", "amd64", "B"))


class VmTests(unittest.TestCase):
    def test_guest_script_switches_the_upgrade_off_first_and_reports_the_status(self):
        script = vm.guest_script("n1", "Locked: {}", ["python3"], True, "return 3")
        self.assertLess(script.index("firstboot_pkg_upgrade_enable=NO"), script.index("pkg install"))
        self.assertIn("echo END-n1 $status", script)
        self.assertNotIn("pkg install", vm.guest_script("n1", "", [], False, "true"))
        self.assertNotIn("zpool", vm.guest_script("n1", "", [], False, "true"))

    def test_results_replace_the_old_ones_only_when_the_vm_wrote_some(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work, sent, run = root / "work", root / "guest", root / "run"
            for path, text in ((work / "out/old", "old"), (sent / "out/new", "new"), (sent / "state/base.json", "{}")):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
            run.mkdir()
            (run / "out.raw").write_bytes(bytes(4096))
            vm.collect(run / "out.raw", work)
            self.assertTrue((work / "out/old").is_file())
            subprocess.run(["tar", "-cf", "out.raw", "-C", "../guest", "out", "state"], cwd=run, check=True)
            vm.collect(run / "out.raw", work)
            self.assertEqual(["new"], [path.name for path in (work / "out").iterdir()])
            self.assertTrue((work / "state/base.json").is_file())

    def test_a_linux_build_boots_the_vm_only_for_stale_stages(self):
        calls = []
        saved = driver.run_stages, driver.stale, driver.vm.run_stages
        try:
            driver.run_stages = lambda context, last, forced, **options: calls.append(("host", last, forced))
            driver.vm.run_stages = lambda context, last, forced, base: calls.append(("vm", last, forced, base))
            for stale_stages, expected in (
                    (set(), [("host", "check", None), ("host", "smoke", None)]),
                    ({"iso"}, [("host", "check", None), ("vm", "iso", None, False), ("host", "smoke", None)])):
                driver.stale = lambda context, names: bool(stale_stages & set(names))
                calls.clear()
                with contextlib.redirect_stdout(io.StringIO()):
                    driver.run_on_linux(None, "smoke", None)
                self.assertEqual(expected, calls)
            driver.stale = lambda context, names: True
            calls.clear()
            with contextlib.redirect_stdout(io.StringIO()):
                driver.run_on_linux(None, "base", "check")
            self.assertEqual([("host", "check", "check"), ("vm", "base", "source", True)], calls)
        finally:
            driver.run_stages, driver.stale, driver.vm.run_stages = saved


class LiveLogTests(unittest.TestCase):
    def test_the_live_log_gets_every_line_and_outlives_the_vm(self):
        with tempfile.TemporaryDirectory() as tmp:
            live = Path(tmp) / "live"
            os.environ["FREESENSE_LIVE_LOG"] = str(live)
            try:
                with contextlib.redirect_stdout(io.StringIO()) as shown:
                    stages.run_logged([sys.executable, "-c", "print('quiet'); print('>>> step')"], Path(tmp) / "a.log", "work", r"^>>>")
            finally:
                del os.environ["FREESENSE_LIVE_LOG"]
            self.assertIn("quiet\n>>> step\n", live.read_text())
            self.assertNotIn("quiet", shown.getvalue())
            scratch = Path(tmp) / "vm"
            with vm.Scratch(scratch):
                (scratch / "live.log").write_text("kept")
                (scratch / "disk").write_text("gone")
            self.assertEqual(["live.log"], [path.name for path in scratch.iterdir()])


class PatchTests(unittest.TestCase):
    def test_series_applies_to_the_pinned_commit_and_failures_name_the_patch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tree, component = root / "tree", root / "component"
            tree.mkdir()
            (component / "patches").mkdir(parents=True)
            (tree / "a.txt").write_bytes(b"one\n")
            (tree / "old.png").write_bytes(b"old")
            (component / "new.png").write_bytes(b"new\0")
            identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.autocrlf=false"]
            for command in (["init", "-q"], ["add", "."], ["commit", "-qm", "base"]):
                subprocess.run(["git", *identity, *command], cwd=tree, check=True, capture_output=True)
            repository = tree / ".git"
            commit = source.git(repository, "rev-parse", "HEAD").strip()
            patch = component / "patches/0001.patch"
            patch.write_bytes(b"diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-one\n+two\n")
            files = {"add": {"new.png": "new.png"}, "remove": ["old.png"]}
            result = source.patched_index(repository, commit, [patch], files, component, root / "tmp/index")
            self.assertEqual({"a.txt", "new.png"},
                             set(source.git(repository, "ls-tree", "--name-only", result).split()))
            self.assertEqual("two\n", source.git(repository, "cat-file", "blob", f"{result}:a.txt"))
            patch.write_bytes(patch.read_bytes().replace(b"-one", b"-other"))
            with self.assertRaisesRegex(ValueError, "0001.patch does not apply"):
                source.patched_index(repository, commit, [patch], files, component, root / "tmp/index")

    def test_a_download_with_another_checksum_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            mirror, cache = Path(tmp) / "mirror", Path(tmp) / "cache"
            mirror.mkdir()
            (mirror / "x.tar").write_bytes(b"x")
            with self.assertRaisesRegex(ValueError, "the lock says"):
                source.fetch_file(cache / "x.tar", [], "0" * 64, mirror)
            self.assertFalse((cache / "x.tar").exists())
            digest = source.sha256(mirror / "x.tar")
            self.assertTrue(source.fetch_file(cache / "x.tar", [], digest, mirror).is_file())
            (cache / "x.tar").write_bytes(b"y")
            with self.assertRaisesRegex(ValueError, "does not match"):
                source.fetch_file(cache / "x.tar", [], digest, mirror)


class StageTests(unittest.TestCase):
    def test_optional_qualification_identifies_the_tested_bytes_and_refuses_a_mismatched_inventory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            system, optional, output = root / "system", root / "optional", root / "snapshot"
            system.mkdir()
            (optional / "All").mkdir(parents=True)
            output.mkdir()
            package = optional / "All/service-1.pkg"
            package.write_bytes(b"service")
            optional.with_suffix(".json").write_text(json.dumps({"packages": stages.listing(optional / "All")}))
            (system / "packagesite.pkg").write_bytes(b"catalogue")
            (output / "optional-repository.tar").write_bytes(b"archive")
            key = root / "key.pub"
            key.write_bytes(b"verification fixture")
            arguments = (system, optional, key, LOCK, "a" * 64, output)
            result = record_optional.receipt(*arguments)
            self.assertEqual(source.sha256(key), result["public_key_sha256"])
            self.assertEqual(source.sha256(system / "packagesite.pkg"), result["system_catalogue_sha256"])
            self.assertEqual(source.sha256(output / "optional.json"), result["optional_record_sha256"])
            self.assertEqual(source.sha256(output / "optional-repository.tar"), result["optional_repository_sha256"])
            self.assertEqual(("a" * 64, LOCK["freebsd_source"]["osversion"], LOCK["targets"][LOCK["target"]]["abi"]),
                             (result["optional_stage_key"], result["osversion"], result["abi"]))
            package.write_bytes(b"different package")
            with self.assertRaisesRegex(ValueError, "differ"):
                record_optional.receipt(*arguments)

    def test_unchanged_stages_are_kept_and_from_runs_them_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            context = SimpleNamespace(work=Path(tmp), state=Path(tmp) / "state")
            versions = {"check": 1, "source": 1}
            failing = set()

            def action(name):
                def run(_):
                    if name in failing:
                        raise ValueError("broken")
                    (context.work / name).write_text("out")
                return run, (name,)

            def go(last="source", forced=None):
                with contextlib.redirect_stdout(io.StringIO()):
                    return driver.run_stages(context, last, forced, actions={n: action(n) for n in versions},
                                             inputs=lambda _, name: versions[name])

            self.assertEqual(["check"], go("check"))
            self.assertEqual(["source"], go())
            self.assertEqual([], go())
            self.assertEqual(["source"], go(forced="source"))
            self.assertEqual(["check", "source"], go(forced="check"))
            versions["check"] = 2
            self.assertEqual(["check"], go())
            (context.work / "source").unlink()
            self.assertEqual(["source"], go())
            failing.add("source")
            versions["source"] = 2
            with self.assertRaisesRegex(ValueError, "stage source: broken"):
                go()
            self.assertFalse((context.state / "source.json").exists())


if __name__ == "__main__":
    unittest.main()
