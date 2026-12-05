#!/usr/bin/env python3
"""Assemble the builder image from the pinned base package set: assemble_builder.py --work DIR --output IMAGE.qcow2 [--smoke]

FreeBSD no longer publishes the VM image the 2.0 build used as its build host, so the image is made here from the same
set that the base layer is made from (build/pinset.py): every appliance package of the pinned set (and the kernel
GENERIC) is unpacked into a directory tree on a Linux host, a few configuration files are written, and the tree becomes a
GPT disk (EFI system partition with the set's loader, UFS root made by makefs). pkg(8) comes from the package repository of
lock.json packages.repository, because the base set only has its bootstrap stub. What a package's install script would do
(the password database, the capability database, /firstboot) is done by /etc/rc on the first boot, before the real rc.

Needs root (file ownership), makefs, sgdisk, mkfs.vfat, mtools, qemu-img; with --smoke also QEMU with KVM, OVMF, xorriso:
the image is booted the way build/vm.py boots the build host, installs the build host packages from the locked repository
and runs them. Every download is checked against the pinned catalogue. Nothing is signed or uploaded here.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import argparse
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import urllib.request

sys.dont_write_bytecode = True
BUILD = Path(__file__).resolve().parent
sys.path.insert(0, str(BUILD))
import line as release_line  # noqa: E402
import pinset  # noqa: E402
import source  # noqa: E402

ROOT_GIB = 6
ESP_MIB = 100
# Besides the appliance packages, the one kernel the builder boots.
KERNEL = "FreeBSD-kernel-generic"
MARKER = "FSASM-OK"

FSTAB = "/dev/gpt/rootfs\t/\tufs\trw\t1\t1\n"
LOADER_CONF = """autoboot_delay="1"
boot_serial="YES"
boot_multicons="YES"
console="comconsole,efi"
comconsole_speed="115200"
vfs.root.mountfrom="ufs:/dev/gpt/rootfs"
kern.cam.boot_delay="1000"
"""
RC_CONF = """hostname="freesense-builder"
ifconfig_DEFAULT="DHCP"
nuageinit_enable="YES"
sendmail_enable="NONE"
sshd_enable="NO"
"""
REAL_RC = "/etc/rc.freesense-real"
# What the packages' install scripts would do; run once by the first boot, before the real rc.
FIRST_BOOT = """#!/bin/sh
if [ ! -e /var/db/freesense-prepared ]; then
	mount -u -o rw /
	pwd_mkdb -p -d /etc /etc/master.passwd
	cap_mkdb /etc/login.conf
	services_mkdb -q -o /var/db/services.db /etc/services 2>/dev/null || :
	ldconfig -elf /lib /usr/lib /usr/lib/compat 2>/dev/null || :
	[ -e /etc/rc.conf.d ] || mkdir -p /etc/rc.conf.d
	: > /firstboot
	mkdir -p /var/db
	: > /var/db/freesense-prepared
fi
exec /bin/sh %s "$@"
""" % REAL_RC
DIRECTORIES = {"dev": 0o755, "proc": 0o755, "tmp": 0o1777, "var/tmp": 0o1777, "var/run": 0o755, "var/db": 0o755, "mnt": 0o755,
               "media": 0o755, "root": 0o700, "home": 0o755, "usr/local": 0o755, "var/log": 0o755, "var/db/pkg": 0o755}


def packages_of(entries: list[dict]) -> list[dict]:
    """The appliance packages of the set plus the GENERIC kernel, without the other kernels, in a fixed order."""
    chosen = [entry for entry in pinset.appliance(entries)
              if not entry["name"].startswith("FreeBSD-kernel-") or entry["name"] == KERNEL]
    if KERNEL not in {entry["name"] for entry in chosen}:
        raise ValueError(f"{KERNEL} is not in the set")
    return sorted(chosen, key=lambda entry: entry["name"])


def with_dependencies(entries: list[dict], names: list[str]) -> list[dict]:
    """The named packages of a (third-party) catalogue and what they depend on, dependencies first. A dependency on a
    FreeBSD- package is the base set's business and not followed."""
    by_name = {entry["name"]: entry for entry in entries}
    order, seen = [], set()

    def visit(name: str) -> None:
        if name in seen or name.startswith("FreeBSD-"):
            return
        seen.add(name)
        if name not in by_name:
            raise ValueError(f"{name} is not in the package catalogue")
        for dependency in sorted(by_name[name].get("deps") or {}):
            visit(dependency)
        order.append(by_name[name])

    for name in names:
        visit(name)
    return order


def configuration(root: Path) -> None:
    """The files the first boot needs, written into the unpacked tree."""
    for name, mode in DIRECTORIES.items():
        (root / name).mkdir(parents=True, exist_ok=True)
        os.chmod(root / name, mode)
    for name, text in (("etc/fstab", FSTAB), ("boot/loader.conf", LOADER_CONF), ("etc/rc.conf", RC_CONF)):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8", newline="\n")
    real = root / "etc/rc"
    if not real.is_file():
        raise ValueError("the base set has no /etc/rc")
    shutil.move(real, root / REAL_RC.lstrip("/"))
    (root / "etc/rc").write_text(FIRST_BOOT, encoding="utf-8", newline="\n")
    os.chmod(root / "etc/rc", 0o555)


def unpack(package: Path, root: Path) -> None:
    """The files of one package, without its +MANIFEST and the other metadata. Everything is root:wheel: the archives carry the
    owner of the build user and pkg would apply the manifest owner at install time, which this minimal image does not need."""
    subprocess.run(["tar", "--zstd", "-xpf", str(package), "-C", str(root), "--numeric-owner", "--owner=0", "--group=0", "--exclude=+*"], check=True)


def run(command: list, **options) -> subprocess.CompletedProcess:
    return subprocess.run([str(part) for part in command], check=True, **options)


def partition_layout(total_mib: int) -> list[str]:
    """sgdisk arguments: an EFI system partition and the UFS root, named for /etc/fstab and the loader."""
    return ["-n", f"1:2048:+{ESP_MIB}M", "-t", "1:ef00", "-c", "1:efiesp", "-n", "2:0:0", "-t", "2:a503", "-c", "2:rootfs"]


def partition(image: Path, number: int) -> tuple[int, int]:
    """(first sector, sectors) of a partition, from sgdisk."""
    text = subprocess.run(["sgdisk", "-i", str(number), str(image)], check=True, capture_output=True, text=True).stdout
    first = last = None
    for line in text.splitlines():
        if line.startswith("First sector:"):
            first = int(line.split()[2])
        elif line.startswith("Last sector:"):
            last = int(line.split()[2])
    if first is None or last is None:
        raise ValueError(f"no partition {number} in {image}")
    return first, last - first + 1


# Ubuntu's makefs writes the superblock at the UFS1 offset even for version=2, which FreeBSD's loader rejects, so the root is UFS1.
# It also overflows a 32-bit offset on images over 2 GiB, so it sizes the image to the content (plus 15% free)
# and the first boot grows the filesystem to the partition (growfs_enable).


def disk(root: Path, work: Path, output: Path) -> Path:
    """GPT disk with the ESP (loader.efi as the removable-media boot file) and the makefs root; returned as a qcow2."""
    loader = root / "boot/loader.efi"
    if not loader.is_file():
        raise ValueError("the base set has no /boot/loader.efi")
    raw = work / "builder.raw"
    total = ESP_MIB + ROOT_GIB * 1024 + 4
    with raw.open("wb") as stream:
        stream.truncate(total * 1024 * 1024)
    run(["sgdisk", "-o", *partition_layout(total), raw])
    esp, root_sectors = work / "esp.img", work / "root.img"
    first_esp, sectors_esp = partition(raw, 1)
    first_root, sectors_root = partition(raw, 2)
    with esp.open("wb") as stream:
        stream.truncate(sectors_esp * 512)
    run(["mkfs.vfat", "-F", "32", "-n", "EFISYS", esp])
    run(["mmd", "-i", esp, "::EFI", "::EFI/BOOT"])
    run(["mcopy", "-i", esp, loader, "::EFI/BOOT/BOOTX64.EFI"])
    run(["makefs", "-t", "ffs", "-B", "little", "-o", "version=1", "-b", "15%", "-f", "15%", root_sectors, root])
    if root_sectors.stat().st_size > sectors_root * 512:
        raise ValueError(f"the root image ({root_sectors.stat().st_size} bytes) does not fit its partition")
    for image, first in ((esp, first_esp), (root_sectors, first_root)):
        run(["dd", f"if={image}", f"of={raw}", "bs=512", f"seek={first}", "conv=notrunc", "status=none"])
    output.parent.mkdir(parents=True, exist_ok=True)
    run(["qemu-img", "convert", "-O", "qcow2", "-c", raw, output])
    for image in (raw, esp, root_sectors):
        image.unlink()
    return output


def fetch(lock: dict, entry: dict, directory: Path, urls: list[str]) -> Path:
    return source.fetch_file(directory / entry["repopath"].rsplit("/", 1)[1], urls, entry["sum"], None)


def build_tree(lock: dict, work: Path, root: Path) -> list[str]:
    """Unpack the pinned base set and pkg into `root`; returns the package names."""
    base = lock["freebsd_base"]
    catalogue = source.fetch_file(work / "download/packagesite.pkg", pinset.urls(base, "packagesite.pkg"), base["catalogue_sha256"], None)
    entries = pinset.read(catalogue, base)
    names = []
    for entry in packages_of(entries):
        path = pinset.package_path(entry)
        unpack(fetch(lock, entry, work / "download", pinset.urls(base, path)), root)
        names.append(entry["name"])
    latest = lock["packages"]["repository"]
    archive = work / "download/latest-packagesite.pkg"
    archive.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(urllib.request.Request(f"{latest}/packagesite.pkg", headers={"User-Agent": "freesense-build"}), timeout=120) as response:
        archive.write_bytes(response.read())
    text = subprocess.run(["tar", "-xOf", str(archive), "packagesite.yaml"], check=True, capture_output=True).stdout
    for entry in with_dependencies(pinset.rows(text), ["pkg"]):
        fetch(lock, entry, work / "download", [f"{latest}/{entry['repopath'].removeprefix('./')}"])
        unpack(work / "download" / entry["repopath"].rsplit("/", 1)[1], root)
        names.append(entry["name"])
    return names


def smoke(lock: dict, image: Path, work: Path) -> None:
    """Boot the image the way the build boots its host and run what the build needs from it."""
    import vm
    repository = (f'Locked: {{ url: "{lock["packages"]["repository"]}", signature_type: "fingerprints", '
                  'fingerprints: "/usr/share/keys/pkg", enabled: yes }')
    body = "\n".join(["echo FSASM-uname $(uname -srm)", "pkg --version", "python3 --version", "git --version",
                      "cc --version | head -1", f"echo {MARKER}"])
    directory = work / "smoke"
    directory.mkdir(parents=True, exist_ok=True)
    vm.boot(directory, image, {}, lambda nonce: vm.guest_script(nonce, repository, lock["build_host"]["packages"], False, body),
            0, 1200)
    print(f"{MARKER}: the assembled image booted, installed {', '.join(lock['build_host']['packages'])} and ran them", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    if os.geteuid() != 0:
        sys.exit("FAIL: run as root (file ownership of the unpacked tree)")
    lock = release_line.active().lock()
    root = args.work / "root"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    names = build_tree(lock, args.work, root)
    print(f"unpacked {len(names)} packages", flush=True)
    configuration(root)
    disk(root, args.work, args.output)
    shutil.rmtree(root)
    print(f"image {args.output} {args.output.stat().st_size // (1 << 20)} MiB, sha256 {source.sha256(args.output)}", flush=True)
    if args.smoke:
        smoke(lock, args.output, args.work)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(f"FAIL: {error}")
