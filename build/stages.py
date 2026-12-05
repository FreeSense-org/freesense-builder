"""The FreeBSD stages: base (world, kernel, pkgbase), deps, freesense, repo (the Base and System layers and the installer
medium), iso and cloud, with the Optional Package repository the cloud images need and the two smoke tests.

Each writes its results under out/<stage>/ and out/<stage>.json, the record with checksums that later stages read and are
keyed by. They run as root on the pinned FreeBSD host; on Linux build/vm.py provides that host.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import hashlib
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time

import layers
import packages
import pinset
import repack
import source

BUILD = Path(__file__).resolve().parent
GUEST = BUILD / "guest"
PUBLIC_KEY = BUILD.parent / "keys/freesense-2.0-pkg.pub"
# The trust root of the update channels, under the names a device reads from /usr/share/keys/freesense (TrustStore).
TRUST_ROOT = {"root.pub": BUILD.parent / "keys/freesense-2.0-root.pub", "root.json": BUILD.parent / "trust/root.json",
              "root.json.sig": BUILD.parent / "trust/root.json.sig"}
LABEL = "FREESENSE_INSTALL"
# Beside the installer's list: first boot from a datasource and both guest agents (each starts only on its own host).
CLOUD_PACKAGES = ("FreeSense-cloud-init", "FreeSense-pkg-Qemu-Guest-Agent", "FreeSense-pkg-Open-VM-Tools")
# The virtual disk of each image, sparse, as 1.2 (build-policy virtual_size_gib); the root grows on the first boot.
CLOUD_SIZE_GIB = {"ufs": 16, "zfs": 32}
CLOUD_FILESYSTEMS = ("ufs", "zfs")
CLOUD_FORMATS = ("raw", "qcow2", "vmdk")
HEARTBEAT = 300
MARKER = {"check": "packages"}


class Sink:
    """The whole output, as it is written, for someone following along. A failing sink never fails the build."""

    def __init__(self, path: str | None):
        self.stream = None
        if path:
            try:
                self.stream = open(path, "w", encoding="utf-8", errors="replace", buffering=1)
            except OSError as error:
                print(f"    no live log: {error}", flush=True)

    def write(self, text: str) -> None:
        if self.stream:
            try:
                self.stream.write(text)
            except OSError:
                self.close()

    def close(self) -> None:
        stream, self.stream = self.stream, None
        if stream:
            try:
                stream.close()
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *_) -> None:
        self.close()


def live_log() -> Sink:
    return Sink(os.environ.get("FREESENSE_LIVE_LOG"))


def run_logged(argv: list, log: Path, what: str, show: str, environment: dict | None = None) -> None:
    """Run with the whole output in `log`. Print the lines matching `show`, a heartbeat, and on failure the real cause."""
    log.parent.mkdir(parents=True, exist_ok=True)
    print(f"  {what} (log: {log})", flush=True)
    pattern, started, last = re.compile(show), time.monotonic(), ""
    lines: queue.Queue = queue.Queue()
    with log.open("w", encoding="utf-8", errors="replace") as stream, live_log() as live:
        live.write(f"\n===== {what} ({log.name}) {time.strftime('%H:%M:%S')} UTC =====\n")
        process = subprocess.Popen([str(a) for a in argv], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, errors="replace", env={**os.environ, **(environment or {})})

        def read() -> None:
            for line in process.stdout:
                lines.put(line)
            lines.put(None)

        threading.Thread(target=read, daemon=True).start()
        quiet = time.monotonic()
        while True:
            try:
                line = lines.get(timeout=10)
            except queue.Empty:
                line = ""
            if line is None:
                break
            if line:
                stream.write(line)
                live.write(line)
                last = line.rstrip()
                if pattern.search(line):
                    print(f"    {line.rstrip()[:200]}", flush=True)
                    quiet = time.monotonic()
            if time.monotonic() - quiet >= HEARTBEAT:
                stream.flush()
                print(f"    ... {what}: {(time.monotonic() - started) / 60:.0f} min, now: ...{last[-150:]}", flush=True)
                quiet = time.monotonic()
        status = process.wait()
        process.stdout.close()
    if status:
        text = log.read_text(encoding="utf-8", errors="replace").splitlines()
        errors = [line for line in text if re.search(r"(^|\s)(error:|ERROR:|\*\*\* (Error|\[))|^FAIL|Stop in ", line)]
        print(f"---- {what}: exit code {status}. First error lines:", flush=True)
        print("\n".join(errors[:30]), flush=True)
        print(f"---- last 80 lines of {log}:", flush=True)
        print("\n".join(text[-80:]), flush=True)
        print("----", flush=True)
        raise ValueError(f"{what} failed with exit code {status} (log: {log})")


def require_builder(context) -> None:
    if not sys.platform.startswith("freebsd") or os.geteuid() != 0:
        raise ValueError("this stage runs as root on the pinned FreeBSD host; run build/build on Linux with KVM to get one")
    release = int(subprocess.run(["sysctl", "-n", "kern.osreldate"], capture_output=True, text=True, check=True).stdout)
    want = context.lock["freebsd_source"]["osversion"]
    if release != want:
        raise ValueError(f"the build host is __FreeBSD_version {release}, the lock pins {want}: use the pinned image, not upgraded")


def jobs() -> int:
    """One job per CPU, but at least 1.5 GiB of memory each: the heavy C++ files need it."""
    configured = os.environ.get("FREESENSE_JOBS")
    if configured:
        return max(1, int(configured))
    cpus = os.cpu_count() or 1
    memory = int(subprocess.run(["sysctl", "-n", "hw.physmem"], capture_output=True, text=True, check=True).stdout)
    return max(1, min(cpus, int(memory / (1.5 * 1024 ** 3))))


def record(context, stage: str) -> dict:
    path = context.out / f"{MARKER.get(stage, stage)}.json"
    if not path.is_file():
        raise ValueError(f"the {stage} stage has no result ({path}); run it first")
    return json.loads(path.read_text(encoding="utf-8"))


def write_record(context, stage: str, value: dict) -> None:
    (context.out / f"{stage}.json").write_text(json.dumps(value, indent=1) + "\n", encoding="utf-8", newline="\n")


def remove_tree(directory: Path) -> None:
    # Installed roots hold files with the system immutable flag.
    if sys.platform.startswith("freebsd"):
        subprocess.run(["chflags", "-R", "noschg", str(directory)], check=False)
    shutil.rmtree(directory)


def fresh(directory: Path) -> Path:
    if directory.exists():
        remove_tree(directory)
    directory.mkdir(parents=True)
    return directory


def listing(directory: Path) -> list[dict]:
    return [{"file": path.name, "sha256": source.sha256(path), "size": path.stat().st_size} for path in sorted(directory.glob("*.pkg"))]


def verified(directory: Path, files: list[dict]) -> list[Path]:
    """The files of an earlier stage, as that stage recorded them."""
    paths = []
    for entry in files:
        path = directory / entry["file"]
        if not path.is_file() or source.sha256(path) != entry["sha256"]:
            raise ValueError(f"{path} is missing or differs from the stage record; run the stage that made it again")
        paths.append(path)
    return paths


def link(path: Path, target: Path) -> None:
    try:
        os.link(path, target)
    except OSError:
        shutil.copyfile(path, target)


def query(package: Path, form: str, pkg: str = "pkg") -> str:
    return subprocess.run([pkg, "query", "-F", str(package), form], check=True, capture_output=True, text=True).stdout.strip()


def pristine_file(context, path: str) -> bytes:
    """A file of the unpatched pinned source."""
    result = subprocess.run(["git", "--git-dir", str(context.freebsd), "cat-file", "blob",
                             f"{context.lock['freebsd_source']['commit']}:{path}"], capture_output=True)
    if result.returncode:
        raise ValueError(f"{path} is not in the pinned source")
    return result.stdout


def base_catalogue(context) -> list[dict]:
    """The catalogue of the pinned base set: our mirror's copy first, then FreeBSD's, whichever has the pinned checksum."""
    entry = context.lock["freebsd_base"]
    path = source.fetch_file(context.cache / "pkgbase" / entry["set"] / "packagesite.pkg",
                             pinset.urls(entry, "packagesite.pkg"), entry["catalogue_sha256"], None)
    return pinset.read(path, entry)


def official_packages(context, directory: Path) -> dict[str, Path]:
    """The official base packages this build takes: each file from the pinned set (our mirror, then FreeBSD), checked against
    the checksum in the pinned catalogue."""
    entry = context.lock["freebsd_base"]
    wanted = {row["name"]: row for row in base_catalogue(context)}
    names = record(context, "check")["base_packages"]
    fresh(directory)
    found = {}
    for name in names:
        if name not in wanted:
            raise ValueError(f"{name} is not in the pinned base set {entry['set']}")
        row = wanted[name]
        path = pinset.package_path(row)
        # Not in cache/distfiles: that travels with the results.
        cached = cached_package(context.cache / "pkgbase" / entry["set"], path.rsplit("/", 1)[1], row["sum"])
        source.fetch_file(cached, pinset.urls(entry, path), row["sum"], context.mirror)
        found[name] = link(cached, directory / cached.name) or directory / cached.name
    return found


def base(context) -> None:
    require_builder(context)
    entry = context.lock["freebsd_base"]
    print(f"  official base: {len(record(context, 'check')['base_packages'])} packages of set {entry['set']}", flush=True)
    official = official_packages(context, context.work / "pkgbase")
    context.ensure_source()
    source.fetch_commit(context.freebsd, context.lock["freebsd_source"]["url"], context.lock["freebsd_source"]["commit"], context.mirror)
    replace = {name: spec for name, spec in entry["replace"].items() if name in official}
    programs = sorted({directory for spec in replace.values() for directory in spec.get("programs", {}).values()})
    version = repack.our_version(entry["version"], time.strftime("%Y%m%d%H%M", time.gmtime()))
    repository, compiled = fresh(context.work / "base-repo"), fresh(context.work / "base-programs")
    run_logged(["sh", GUEST / "base.sh", context.work / "src", context.work / "obj", repository, jobs(), entry["kernel_config"],
                BUILD / "nasm.sh", version, compiled, *programs], context.logs / "base.log", "kernel and our base programs",
               r"^(>>> |build/base:)")
    kernel = sorted(repository.glob(f"*/*/{entry['kernel_package']}-{version}.pkg"))
    kernel = [path for path in kernel if not path.parent.is_symlink()]
    if len(kernel) != 1:
        raise ValueError(f"expected one {entry['kernel_package']} package under {repository}, found {len(kernel)}")
    target = fresh(context.out / "base")
    link(kernel[0], target / kernel[0].name)
    work = fresh(context.work / "repack")
    for name, package in official.items():
        if name not in replace:
            link(package, target / package.name)
            continue
        print(f"  repacking {name}", flush=True)
        repack.repack(package, replace[name], context.work / "src", lambda path: pristine_file(context, path), compiled,
                      version, work, target)
    remove_tree(work)
    write_record(context, "base", {"version": version, "official": entry["version"], "base_catalogue_sha256": entry["catalogue_sha256"],
                                   "replaced": sorted(replace), "kernel": kernel[0].name, "packages": listing(target)})
    print(f"    {len(official)} official packages ({len(replace)} repacked), kernel {kernel[0].name}", flush=True)


def cached_package(cache: Path, name: str, digest: str) -> Path:
    """Keyed by the checksum: upstream may rebuild a package under the same version, and a cached copy of the older
    build must not be mistaken for the one this lock names."""
    return cache / hashlib.sha256(digest.encode()).hexdigest()[:16] / name


def catalogue_files(context) -> list[tuple[str, Path]]:
    """Download exactly what check resolved. The catalogue's sum names its own type."""
    resolved = record(context, "check")
    cache = context.cache / "packages"
    files = []
    for entry in resolved["packages"]:
        name = f"{entry['name']}-{entry['version']}.pkg"
        url = f"{resolved['repository']}/{entry['repopath']}"
        files.append((name, source.fetch_file(cached_package(cache, name, entry["sum"]), [url], entry["sum"], context.mirror)))
    return files


def ports_make_conf(custom: dict) -> str:
    lines = ["# Written by build/stages.py from lock.json.", "ALLOW_UNSUPPORTED_SYSTEM=yes", "IGNORE_OSVERSION=yes",
             "DEFAULT_VERSIONS=\tssl=base", "OPTIONS_UNSET+=\tDOCS EXAMPLES"]
    for origin, port in sorted(custom.items()):
        name = origin.replace("/", "_")
        for key, variable in (("set", "SET_FORCE"), ("unset", "UNSET_FORCE")):
            if port.get(key):
                lines.append(f"{name}_{variable}=\t{' '.join(port[key])}")
    return "\n".join(lines) + "\n"


def option_problems(origin: str, port: dict, built: dict) -> list[str]:
    """`built` is what the package says it was built with; every wanted option must be there."""
    wrong = [f"{origin}: option {name} is not on" for name in port.get("set", []) if built.get(name) != "on"]
    return wrong + [f"{origin}: option {name} is on" for name in port.get("unset", []) if built.get(name) == "on"]


def deps(context) -> None:
    require_builder(context)
    target = fresh(context.out / "deps")
    print(f"  downloading {len(record(context, 'check')['packages'])} packages", flush=True)
    for name, path in catalogue_files(context):
        link(path, target / name)
    custom = context.lock["custom_ports"]
    built = []
    if custom:
        ports = context.ensure_ports()
        work = fresh(context.work / "custom-ports")
        (work / "make.conf").write_text(ports_make_conf(custom), encoding="utf-8", newline="\n")
        output = fresh(work / "out")
        run_logged(["sh", GUEST / "ports.sh", ports, work / "make.conf", work, output, context.cache / "distfiles", *sorted(custom)],
                   context.logs / "custom-ports.log", "our own builds of third-party ports",
                   r"^(build/ports:|===>  (Building|Installing|Registering) |\*\*\*)", context.pkg_environment())
        known = {entry["name"] for entry in record(context, "check")["packages"]} | {port["package"] for port in custom.values()}
        problems = []
        for origin, port in sorted(custom.items()):
            found = [p for p in output.glob("*.pkg") if query(p, "%n") == port["package"]]
            if len(found) != 1:
                raise ValueError(f"{origin}: expected one package {port['package']}, found {len(found)}")
            options = dict(line.split(" ", 1) for line in query(found[0], "%Ok %Ov").splitlines())
            problems += option_problems(origin, port, options)
            needs = {line for line in query(found[0], "%dn").splitlines() if line}
            problems += [f"{origin}: runs with {name}, which is not in the set (add it to its runtime list in lock.json)"
                         for name in sorted(needs - known)]
            shutil.copyfile(found[0], target / found[0].name)
            built.append({"origin": origin, "file": found[0].name, "options_on": sorted(k for k, v in options.items() if v == "on")})
        if problems:
            raise ValueError("\n".join(problems))
    write_record(context, "deps", {"packages": listing(target), "built_from_ports": built,
                                   "ports_commit": context.lock["ports_source"]["commit"]})


def package_version(build_id: str | None) -> str | None:
    """2.0.0-dev.20261128.7 -> 2.0.0.a.20261128.7, which pkg orders below the 2.0.0 release."""
    if not build_id:
        return None
    found = re.fullmatch(r"(\d+\.\d+\.\d+)-dev\.(\d{8})\.(\d+)", build_id)
    if not found:
        raise ValueError(f"FREESENSE_BUILD_ID is not X.Y.Z-dev.YYYYMMDD.N: {build_id}")
    return f"{found[1]}.a.{found[2]}.{found[3]}"


def freesense(context) -> None:
    require_builder(context)
    dependencies = context.out / "deps"
    verified(dependencies, record(context, "deps")["packages"])
    ports = context.ensure_ports()
    target = fresh(context.out / "freesense")
    version = package_version(os.environ.get("FREESENSE_BUILD_ID"))
    command = ["sh", context.workspace / packages.PORTS / "build-packages.sh", "-p", ports, "-d", dependencies, "-o", target,
               "-a", str(context.lock["base_abi"]), "-w", context.work / "ports-work", "-s", context.workspace]
    if version:
        command += ["-v", version]
    run_logged(command, context.logs / "freesense.log", "FreeSense packages", r"^(build-packages:|PACKAGES-READY|\*\*\*)")
    write_record(context, "freesense", {"packages": listing(target)})


def pkg_static(context, directory: Path) -> Path:
    """pkg-static of the package set itself, not whatever the host has."""
    found = sorted((context.out / "deps").glob("pkg-[0-9]*.pkg"))
    if len(found) != 1:
        raise ValueError("the package set must hold exactly one pkg package")
    return extract_pkg_static(found[0], directory)


def extract_pkg_static(package: Path, directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    subprocess.run(["tar", "-xf", str(package), "-C", str(directory), "-s", ",.*/,,", "/usr/local/sbin/pkg-static"], check=True)
    return directory / "pkg-static"


def installer_list(context) -> list[str]:
    return packages.installer_packages((context.workspace / packages.INSTALLER).read_text(encoding="utf-8"))


def abi_name(context) -> str:
    return context.lock["targets"][context.lock["target"]]["abi"]



def package_facts(pkg: Path, path: Path) -> dict:
    """Name, version and origin of a package file."""
    name, version, origin = query(path, "%n %v %o", str(pkg)).split()
    return {"name": name, "version": version, "origin": origin, "file": path.name, "path": path, "sha256": source.sha256(path)}


def base_abi_dependencies(pkg: Path, path: Path, marker: str) -> str | None:
    """The version of the Base ABI package that a package depends on, or None."""
    for line in query(path, "%dn %dv", str(pkg)).splitlines():
        name, _, version = line.partition(" ")
        if name == marker:
            return version
    return None


def inventory(members: list[dict]) -> list[dict]:
    return [{"name": m["name"], "version": m["version"], "stage": m["stage"], "file": m["file"]}
            for m in sorted(members, key=lambda m: m["name"])]


def make_base_set(pkg: Path, members: list[dict], version: str, abi_string: str, directory: Path, scratch: Path) -> dict:
    """FreeSense-base-set, generated from the Base members: exact dependencies, one marker file, a fixed timestamp."""
    root = fresh(scratch / "base-set-root")
    marker = root / "usr/local/share/FreeSense/base-set"
    marker.parent.mkdir(parents=True)
    marker.write_text(layers.base_set_listing(version, members), encoding="utf-8", newline="\n")
    manifest = scratch / "base-set.manifest"
    manifest.write_text(json.dumps(layers.base_set_manifest(version, abi_string, members), indent=1), encoding="utf-8", newline="\n")
    plist = scratch / "base-set.plist"
    plist.write_text("share/FreeSense/base-set\n", encoding="utf-8", newline="\n")
    output = fresh(scratch / "base-set-out")
    subprocess.run([str(pkg), "create", "-M", str(manifest), "-p", str(plist), "-r", str(root), "-o", str(output)], check=True)
    made = sorted(output.glob("*.pkg"))
    if len(made) != 1:
        raise ValueError("pkg create made no FreeSense-base-set package")
    target = directory / made[0].name
    shutil.copyfile(made[0], target)
    return {"name": "FreeSense-base-set", "version": version, "stage": "repo", "file": target.name, "origin": "sysutils/FreeSense-base-set",
            "path": target, "sha256": source.sha256(target)}


def reusable(context, layer: str, key: str) -> dict | None:
    """The record of a layer made from exactly these inputs, if its files are still there."""
    path = context.out / f"repo-{layer}.json"
    if not path.is_file():
        return None
    found = json.loads(path.read_text(encoding="utf-8"))
    try:
        verified(context.out / f"repo-{layer}" / "All", found["packages"])
    except ValueError:
        return None
    return found if found.get("key") == key and (context.out / f"repo-{layer}/packagesite.pkg").is_file() else None


def layer_record(layer: str, key: str, members: list[dict], directory: Path, context, extra: dict) -> dict:
    return {"schema": layers.RECORD_SCHEMA, "layer": layer, "repository": f"FreeSense-{layer}", "key": key,
            "base_abi": context.lock["base_abi"], "packages": listing(directory / "All"), "inventory": inventory(members),
            "sources": {"freebsd_commit": context.lock["freebsd_source"]["commit"], "freebsd_version": context.lock["freebsd_base"]["version"],
                        "ports_commit": context.lock["ports_source"]["commit"]}, **extra}


def repo(context) -> None:
    """The Base and System layers (each its own repository and record, reused when only the other changed), then the
    installer medium: the closure of the installer's list over both, as before."""
    require_builder(context)
    rules = layers.load()
    abi = context.lock["base_abi"]
    scratch = fresh(context.work / "repo-work")
    tool = pkg_static(context, scratch / "tool")
    members = []
    for stage in ("base", "deps", "freesense"):
        for path in verified(context.out / stage, record(context, stage)["packages"]):
            members.append({**package_facts(tool, path), "stage": stage})
    assigned = layers.assign(members, rules)
    marker, base_set = rules["base_abi_package"], rules["base_set_package"]
    ports = {name: source.sha256(path) for name, path in
             ((f"{path.parent.name}/{path.name}", path) for path in sorted((context.workspace / packages.PORTS / "sysutils/FreeSense-base-abi").glob("*")))}
    base_key = layers.layer_key("base", assigned["base"], abi, rules, volatile=(marker,), extra={"abi_port": ports})
    system_key = layers.layer_key("system", assigned["system"], abi, rules)

    base_record = reusable(context, "base", base_key)
    if base_record:
        print(f"  Base layer: unchanged, kept ({base_key[:12]})", flush=True)
    else:
        print(f"  Base layer: {len(assigned['base'])} packages ({base_key[:12]})", flush=True)
        abi_package = next((m for m in assigned["base"] if m["name"] == marker), None)
        if abi_package is None or abi_package["version"] != str(abi):
            raise ValueError(f"the Base layer needs {marker} version {abi} (lock.json base_abi); the freesense stage made "
                             f"{abi_package['version'] if abi_package else 'none'}: run it again")
        version = layers.base_set_version(abi, time.strftime("%Y%m%d%H%M", time.gmtime()))
        directory = fresh(context.out / "repo-base")
        (directory / "All").mkdir()
        for member in assigned["base"]:
            link(member["path"], directory / "All" / member["file"])
        pinned = make_base_set(tool, assigned["base"], version, context.lock["targets"][context.lock["target"]]["abi"],
                               directory / "All", scratch)
        subprocess.run([str(tool), "repo", "-q", str(directory)], check=True)
        base_record = layer_record("base", base_key, [*assigned["base"], pinned], directory, context,
                                   {"abi_package": {"name": marker, "version": abi_package["version"]},
                                    "set_package": {"name": base_set, "version": version},
                                    "os_sha256": layers.os_sha256(inventory(assigned["base"]))})
        write_record(context, "repo-base", base_record)

    system_record = reusable(context, "system", system_key)
    if system_record:
        print(f"  System layer: unchanged, kept ({system_key[:12]})", flush=True)
    else:
        print(f"  System layer: {len(assigned['system'])} packages ({system_key[:12]})", flush=True)
        directory = fresh(context.out / "repo-system")
        (directory / "All").mkdir()
        for member in assigned["system"]:
            link(member["path"], directory / "All" / member["file"])
        subprocess.run([str(tool), "repo", "-q", str(directory)], check=True)
        requires = {m["name"]: base_abi_dependencies(tool, m["path"], marker) for m in assigned["system"]
                    if m["name"] in rules["base_abi_required"] or base_abi_dependencies(tool, m["path"], marker)}
        system_record = layer_record("system", system_key, assigned["system"], directory, context,
                                     {"abi_requires": dict(sorted(requires.items())),
                                      "platform_abi": f"{os.environ.get('FREESENSE_PACKAGE_TRAIN', '2.0')}"})
        write_record(context, "repo-system", system_record)
    # The gate, also for kept layers: a System package built for another Base ABI than the Base layer provides.
    if problems := layers.abi_problems(abi, rules, base_record, system_record):
        raise ValueError("Base ABI mismatch:\n" + "\n".join(problems))

    names = [e["name"] for e in base_record["inventory"]] + [e["name"] for e in system_record["inventory"]]
    if duplicated := sorted({name for name in names if names.count(name) > 1}):
        raise ValueError(f"package names in both layers: {', '.join(duplicated)}")
    run_logged(["sh", GUEST / "layers.sh", tool, context.out / "repo-base", context.out / "repo-system", scratch / "layers", abi_name(context),
                base_record["set_package"]["name"], "FreeSense-system-set", *installer_list(context)],
               context.logs / "layers.log", "layer closure check", r"^(build/layers:|LAYERS-READY)")

    everything = fresh(scratch / "all" / "All")
    for layer in ("base", "system"):
        for path in verified(context.out / f"repo-{layer}" / "All", record(context, f"repo-{layer}")["packages"]):
            link(path, everything / path.name)
    media = fresh(context.out / "repo")
    run_logged(["sh", GUEST / "repo.sh", tool, everything.parent, media, scratch / "resolve", abi_name(context), *installer_list(context)],
               context.logs / "repo.log", "installer medium and closure check", r"^(build/repo:|REPOSITORY-READY)")
    write_record(context, "repo", {"packages": listing(media / "All"), "available": len(list(everything.glob("*.pkg"))),
                                   "layers": {layer: {"key": record(context, f"repo-{layer}")["key"],
                                                      "record_sha256": source.sha256(context.out / f"repo-{layer}.json")}
                                              for layer in ("base", "system")}})
    remove_tree(scratch)


def signed(repository: Path) -> bool:
    """pkg puts the signature next to the catalogue, inside packagesite.pkg."""
    archive = repository / "packagesite.pkg"
    listed = subprocess.run(["tar", "-tf", str(archive)], check=True, capture_output=True, text=True).stdout.split()
    return any(name.endswith((".sig", ".pub")) or name in ("signature", "pubkey") for name in listed)


def optional_snapshot(context, is_signed: bool) -> str | None:
    """The publish job supplies a verified immutable digest. Unsigned and ordinary builds have no remote profile."""
    digest = os.environ.get("FREESENSE_PKG2_SNAPSHOT")
    if not digest:
        return None
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("invalid pkg2 Optional Package snapshot digest")
    if not is_signed or context.lock["target"] != "amd64" or context.public_key.read_bytes() != PUBLIC_KEY.read_bytes():
        raise ValueError("a pkg2 snapshot requires signed amd64 media with the pinned FreeSense repository key")
    return digest


def trust_directory(target: Path) -> Path:
    """The three trust root files under the names the device reads, for an image to carry; a missing or empty one is an error."""
    target.mkdir(parents=True)
    for name, path in TRUST_ROOT.items():
        data = path.read_bytes() if path.is_file() else b""
        if not data or bytes([13]) in data:
            raise ValueError(f"the trust root file {path.parent.name}/{path.name} is missing, empty or has CRLF line endings")
        (target / name).write_bytes(data)
    return target


def system_packages(context) -> list[str]:
    """The FreeSense-system package files; the FreeSense-system-set meta package is not one of them."""
    pattern = re.compile(r"FreeSense-system-(?:php\d+-)?[0-9][0-9a-z._]*\.pkg")
    return [e["file"] for e in record(context, "freesense")["packages"] if pattern.fullmatch(e["file"])]


def iso_name(system_package: str, target: str, build_id: str | None) -> str:
    found = re.fullmatch(r"FreeSense-system-(?:php\d+-)?([0-9][0-9a-z._]*)\.pkg", system_package)
    if not found:
        raise ValueError(f"cannot read the System version from {system_package}")
    return f"FreeSense-{build_id or found[1]}-{target}.iso"


def iso(context) -> None:
    require_builder(context)
    repository = context.out / "repo"
    verified(repository / "All", record(context, "repo")["packages"])
    system = system_packages(context)
    if len(system) != 1:
        raise ValueError("expected exactly one FreeSense-system package")
    is_signed = signed(repository)
    if not is_signed:
        if os.environ.get("FREESENSE_REQUIRE_SIGNED"):
            raise ValueError("the repository is not signed; sign it (build/sign-repo) before the iso stage")
        print("    WARNING: the repository is not signed; this ISO installs without verifying it (test builds only)", flush=True)
    build_id = os.environ.get("FREESENSE_BUILD_ID")
    snapshot = optional_snapshot(context, is_signed)
    name = iso_name(system[0], context.lock["target"], build_id)
    target = fresh(context.out / "iso")
    scratch = fresh(context.work / "iso-work")
    tool = pkg_static(context, scratch / "tool")
    run_logged(["sh", GUEST / "iso.sh", repository, target / name, scratch, tool, abi_name(context), LABEL,
                context.public_key if is_signed else "-", trust_directory(scratch / "trust"), *installer_list(context)],
               context.logs / "iso.log", "installer ISO", r"^(build/iso:|ISO-READY|ERROR)")
    remove_tree(scratch)
    digest = source.sha256(target / name)
    (target / "SHA256SUMS").write_text(f"{digest}  {name}\n", encoding="utf-8", newline="\n")
    manifest = {"schema": "freesense.build-manifest/v1", "build_id": build_id, "iso": name, "sha256": digest,
                "size": (target / name).stat().st_size, "label": LABEL, "repository_signed": is_signed, "pkg2_optional_snapshot": snapshot,
                "repository_key_sha256": source.sha256(context.public_key) if is_signed else None,
                "inputs": {"freebsd_commit": context.lock["freebsd_source"]["commit"],
                           "ports_commit": context.lock["ports_source"]["commit"],
                           "base_catalogue_sha256": context.lock["freebsd_base"]["catalogue_sha256"],
                           "builder_image_sha256": context.lock["builder_image"]["sha256"]},
                "source": record(context, "source"), "base": {k: record(context, "base")[k] for k in
                                                                ("version", "official", "replaced", "kernel")},
                "third_party": record(context, "check")["packages"], "built_from_ports": record(context, "deps")["built_from_ports"],
                "freesense": record(context, "freesense")["packages"], "media_packages": record(context, "repo")["packages"],
                "layers": record(context, "repo")["layers"],
                "builder_packages": context.builder_packages()}
    (target / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8", newline="\n")
    write_record(context, "iso", {"iso": name, "sha256": digest, "size": manifest["size"], "repository_signed": is_signed})
    print(f"    {name}: {manifest['size'] / 1024 ** 2:.0f} MiB, sha256 {digest}", flush=True)


def smoke(context) -> None:
    entry = record(context, "iso")
    image = context.out / "iso" / entry["iso"]
    if source.sha256(image) != entry["sha256"]:
        raise ValueError(f"{image} differs from the iso record")
    command = [sys.executable, str(BUILD / "smoke.py"), str(image), "--logs", str(context.logs), "--install"]
    if entry["repository_signed"]:
        command.append("--signed")
    status = subprocess.run(command).returncode
    if status:
        raise ValueError(f"smoke test failed with exit code {status} (serial logs in {context.logs})")
    write_record(context, "smoke", {"iso": entry["iso"], "sha256": entry["sha256"], "result": "passed"})


def optional_module():
    """build/optional, which also runs on its own."""
    loader = SourceFileLoader("freesense_optional", str(BUILD / "optional"))
    module = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def optional(context) -> None:
    """The Optional Package repository, through build/optional: its own VM on Linux, directly on FreeBSD."""
    module = optional_module()
    (context.out / "optional.json").unlink(missing_ok=True)
    if sys.platform.startswith("linux"):
        module.in_vm(context, context.mirror)
    else:
        module.inside(context, context.workspace)
    record(context, "optional")


def cloud_repository(context, target: Path) -> None:
    """Everything an image installs from, as the layered repositories a device is configured with: base/, system/ and
    optional/ below `target`, each from its stage record (the layers from the repo stage, Optional from its own). The
    installer medium's repository has neither cloud-init nor the guest agents."""
    optional_record = record(context, "optional")
    sources = [("base", context.out / "repo-base/All", record(context, "repo-base")["packages"]),
               ("system", context.out / "repo-system/All", record(context, "repo-system")["packages"]),
               ("optional", context.out / "optional/All", optional_record["packages"])]
    names = []
    for layer, directory, files in sources:
        (target / layer).mkdir(parents=True)
        (target / layer / "All").mkdir()
        for path in verified(directory, files):
            if any(path.name == existing for existing in names):
                raise ValueError(f"{path.name} is in two layers; a package name lives in exactly one repository")
            names.append(path.name)
            link(path, target / layer / "All" / path.name)
    for name in CLOUD_PACKAGES:
        if not any(re.fullmatch(rf"{re.escape(name)}-[0-9][0-9a-z._,]*\.pkg", file) for file in names):
            raise ValueError(f"the cloud images need {name}, which no stage made (is it in freesense-packages/publish.list?)")


def cloud_files(prefix: str) -> list[dict]:
    return [{"file": f"{prefix}-{filesystem}.{form}.xz", "filesystem": filesystem, "format": form, "compression": "xz",
             "virtual_size_gib": CLOUD_SIZE_GIB[filesystem]}
            for filesystem in CLOUD_FILESYSTEMS for form in CLOUD_FORMATS]


def cloud(context) -> None:
    require_builder(context)
    if not shutil.which("qemu-img"):
        raise ValueError("qemu-img is missing on the build host (package qemu-tools; lock.json build_host.cloud_packages)")
    system = system_packages(context)
    if len(system) != 1:
        raise ValueError("expected exactly one FreeSense-system package")
    is_signed = signed(context.out / "repo")
    if not is_signed and os.environ.get("FREESENSE_REQUIRE_SIGNED"):
        raise ValueError("the repository is not signed; sign it (build/sign-repo) before the cloud stage")
    build_id = os.environ.get("FREESENSE_BUILD_ID")
    snapshot = optional_snapshot(context, is_signed)
    prefix = iso_name(system[0], context.lock["target"], build_id)[:-len(".iso")]
    scratch = fresh(context.work / "cloud-work")
    repository = fresh(scratch / "repo")
    cloud_repository(context, repository)
    target = fresh(context.out / "cloud")
    tool = pkg_static(context, scratch / "tool")
    run_logged(["sh", GUEST / "cloud.sh", repository, target, scratch, tool, abi_name(context), prefix,
                context.public_key if is_signed else "-", trust_directory(scratch / "trust"), *(CLOUD_SIZE_GIB[name] for name in CLOUD_FILESYSTEMS),
                *installer_list(context), *CLOUD_PACKAGES],
               context.logs / "cloud.log", "cloud images", r"^(build/cloud:|CLOUD-READY|ERROR)")
    packages_installed = (target / "packages.txt").read_text(encoding="utf-8").splitlines()
    (target / "packages.txt").unlink()
    files = []
    for entry in cloud_files(prefix):
        path = target / entry["file"]
        if not path.is_file():
            raise ValueError(f"the cloud stage made no {entry['file']}")
        files.append({**entry, "sha256": source.sha256(path), "size": path.stat().st_size})
    (target / "SHA256SUMS").write_text("".join(f"{e['sha256']}  {e['file']}\n" for e in files), encoding="utf-8",
                                       newline="\n")
    manifest = {"schema": "freesense.cloud-image/v1", "build_id": build_id, "architecture": context.lock["target"],
                "firmware": ["bios", "uefi"], "virtual_size_gib": CLOUD_SIZE_GIB, "files": files,
                "repository_signed": is_signed, "pkg2_optional_snapshot": snapshot, "installed_packages": packages_installed,
                "inputs": {"freebsd_commit": context.lock["freebsd_source"]["commit"],
                           "ports_commit": context.lock["ports_source"]["commit"],
                           "base_catalogue_sha256": context.lock["freebsd_base"]["catalogue_sha256"],
                           "builder_image_sha256": context.lock["builder_image"]["sha256"]},
                "freesense": record(context, "freesense")["packages"], "layers": record(context, "repo")["layers"],
                "optional": record(context, "optional")["built"], "builder_packages": context.builder_packages()}
    (target / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8", newline="\n")
    write_record(context, "cloud", {"files": files, "virtual_size_gib": CLOUD_SIZE_GIB, "repository_signed": is_signed})
    remove_tree(scratch)
    for entry in files:
        print(f"    {entry['file']}: {entry['size'] / 1024 ** 2:.0f} MiB", flush=True)


def cloud_smoke(context) -> None:
    entry = record(context, "cloud")
    verified(context.out / "cloud", entry["files"])
    status = subprocess.run([sys.executable, str(BUILD / "smoke_cloud.py"), str(context.out / "cloud"),
                             "--logs", str(context.logs)]).returncode
    if status:
        raise ValueError(f"cloud smoke test failed with exit code {status} (serial logs in {context.logs})")
    write_record(context, "cloud-smoke", {"images": [{k: e[k] for k in ("file", "sha256")} for e in entry["files"]],
                                          "result": "passed"})
