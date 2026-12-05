"""Assembling the builder image from the pinned base package set: build/assemble_builder.py (the parts that need no FreeBSD)."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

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
import assemble_builder as assemble  # noqa: E402


def entry(name, deps=()):
    return {"name": name, "version": "16.snap20261129114322", "deps": {dep: {} for dep in deps}}


class AssembleTests(unittest.TestCase):
    def test_the_builder_takes_the_appliance_packages_and_only_the_generic_kernel(self):
        entries = [entry("FreeBSD-runtime"), entry("FreeBSD-kernel-generic"), entry("FreeBSD-kernel-generic-mmccam"),
                   entry("FreeBSD-kernel-freesense"), entry("FreeBSD-runtime-dbg"), entry("FreeBSD-clang"), entry("pkg")]
        self.assertEqual(["FreeBSD-clang", "FreeBSD-kernel-generic", "FreeBSD-runtime"], [e["name"] for e in assemble.packages_of(entries)])
        with self.assertRaisesRegex(ValueError, "not in the set"):
            assemble.packages_of([entry("FreeBSD-runtime")])

    def test_dependencies_come_first_and_base_packages_are_not_followed(self):
        catalogue = [entry("pkg", ["libx", "FreeBSD-runtime"]), entry("libx", ["liby"]), entry("liby")]
        self.assertEqual(["liby", "libx", "pkg"], [e["name"] for e in assemble.with_dependencies(catalogue, ["pkg"])])
        with self.assertRaisesRegex(ValueError, "not in the package catalogue"):
            assemble.with_dependencies([entry("pkg", ["missing"])], ["pkg"])

    def test_the_disk_is_made_by_freebsd_with_an_efi_partition_and_a_root_named_for_fstab(self):
        for wanted in ("gpart create -s gpt", "-l efiesp", "-l rootfs", "newfs -U -L rootfs", "BOOTX64.EFI",
                       "tar -xpf", "--numeric-owner"):
            self.assertIn(wanted, assemble.INSTALL)
        self.assertNotIn("makefs", assemble.INSTALL)
        self.assertIn("/dev/gpt/rootfs", assemble.FSTAB)
        self.assertIn("ufs:/dev/gpt/rootfs", assemble.LOADER_CONF)

    def test_the_bootstrap_image_is_an_official_release_pinned_by_sha256(self):
        entry = json.loads((COMPONENT / "lines/2.0/bootstrap.json").read_text(encoding="utf-8"))
        self.assertRegex(entry["sha256"], r"^[0-9a-f]{64}$")
        self.assertTrue(entry["url"].startswith("https://download.freebsd.org/releases/VM-IMAGES/"))
        self.assertTrue(entry["url"].endswith("/" + entry["file"]))
        self.assertIn("RELEASE", entry["file"])

    def test_the_first_boot_prepares_the_databases_then_runs_the_real_rc(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "etc").mkdir()
            (root / "etc/rc").write_text("#!/bin/sh\n# the real rc\n", encoding="utf-8")
            assemble.configuration(root)
            self.assertIn("the real rc", (root / "etc/rc.freesense-real").read_text(encoding="utf-8"))
            wrapper = (root / "etc/rc").read_text(encoding="utf-8")
            for wanted in ("pwd_mkdb -p -d /etc /etc/master.passwd", "cap_mkdb /etc/login.conf", ": > /firstboot",
                           "exec /bin/sh /etc/rc.freesense-real"):
                self.assertIn(wanted, wrapper)
            self.assertIn('nuageinit_enable="YES"', (root / "etc/rc.conf").read_text(encoding="utf-8"))
            self.assertTrue((root / "tmp").is_dir())
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "no /etc/rc"):
                assemble.configuration(Path(tmp))

    @unittest.skipUnless(shutil.which("tar") and shutil.which("zstd"), "needs tar and zstd")
    def test_a_package_is_unpacked_without_its_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg/etc").mkdir(parents=True)
            (root / "pkg/etc/file").write_text("x", encoding="utf-8")
            (root / "pkg/+MANIFEST").write_text("{}", encoding="utf-8")
            package = root / "p.pkg"
            subprocess.run(["tar", "--zstd", "-cf", str(package), "-C", str(root / "pkg"), "+MANIFEST", "etc"], check=True)
            target = root / "target"
            target.mkdir()
            assemble.unpack(package, target)
            self.assertTrue((target / "etc/file").is_file())
            self.assertFalse((target / "+MANIFEST").exists())


if __name__ == "__main__":
    unittest.main()
