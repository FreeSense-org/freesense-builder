"""Replace the files of an official FreeBSD base package that FreeSense changes, keeping everything else as it is.

The official package is unpacked, the changed files are put in, and `pkg create` packs it again with its own manifest:
same name, dependencies, scripts, owners, modes and file flags, a version with epoch 1 so no official package ever
replaces it. A replaced file must be exactly the unpatched source (for data files), so the official package is known to
be built from the source we patch. Runs as root on the pinned FreeBSD host.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import json
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import unquote

SETID = 0o6000


def manifest(package: Path) -> dict:
    text = subprocess.run(["tar", "-xOf", str(package), "+MANIFEST"], check=True, capture_output=True).stdout
    return json.loads(text)


def unpack(package: Path, root: Path) -> None:
    root.mkdir(parents=True)
    subprocess.run(["tar", "-xpf", str(package), "-C", str(root), "--exclude", "+MANIFEST", "--exclude", "+COMPACT_MANIFEST"],
                   check=True, capture_output=True)


def our_version(official: str, stamp: str) -> str:
    """16.snap20261116230050 -> 16.snap20261116230050.<stamp>,1: above every official version, and above our earlier builds."""
    if not re.fullmatch(r"[0-9]{12,14}", stamp) or "," in official:
        raise ValueError(f"unexpected version {official} or stamp {stamp}")
    return f"{official}.{stamp},1"


def without_setid(mode: str) -> str:
    return f"{int(mode, 8) & ~SETID:04o}"


def attributes(entry: dict) -> str:
    fields = [entry.get("uname", "root"), entry.get("gname", "wheel"), entry.get("perm", "0644")]
    return ",".join(fields + ([entry["fflags"]] if entry.get("fflags") else []))


def plist(files: dict, directories: dict, config: list) -> str:
    """The keys are paths as a pkg manifest writes them, percent-encoded (`%` is `%25`); a plist names the file itself."""
    lines = [f"@dir({attributes(entry)}) {unquote(path)}" for path, entry in directories.items()]
    for path, entry in files.items():
        keyword = "@config" if path in config else "@"
        lines.append(f"{keyword}({attributes(entry)}) {unquote(path)}")
    return "\n".join(lines) + "\n"


def changed(original: dict, spec: dict) -> tuple[dict, list]:
    """The new file table from the official manifest and what the spec does to it; and the paths that may differ."""
    files = {path: {k: v for k, v in entry.items() if k not in ("sum", "mtime")} for path, entry in original["files"].items()}
    differ = []
    for path in spec.get("remove", []):
        if files.pop(path, None) is None:
            raise ValueError(f"{original['name']}: {path} to remove is not in the official package")
        differ.append(path)
    for path in [*spec.get("files", {}), *spec.get("programs", {})]:
        if path not in files:
            if path in spec.get("programs", {}):
                raise ValueError(f"{original['name']}: {path} is not in the official package")
            files[path] = {"uname": "root", "gname": "wheel", "perm": "0444"}
        differ.append(path)
    for path in spec.get("unprivileged", []):
        if path not in files or not int(files[path]["perm"], 8) & SETID:
            raise ValueError(f"{original['name']}: {path} is not a set-id file of the official package")
        files[path]["perm"] = without_setid(files[path]["perm"])
        differ.append(path)
    return files, differ


def needed(program: Path) -> set:
    text = subprocess.run(["readelf", "-d", str(program)], check=True, capture_output=True, text=True).stdout
    return set(re.findall(r"\(NEEDED\)\s+Shared library: \[([^\]]+)\]", text))


def place(root: Path, path: str, content: bytes | None, source: Path | None = None) -> None:
    target = root / path.lstrip("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        subprocess.run(["chflags", "noschg", str(target)], check=True)
        target.unlink()
    if source is not None:
        shutil.copyfile(source, target)
    else:
        target.write_bytes(content)


def repack(official: Path, spec: dict, patched: Path, pristine, programs: Path, version: str, work: Path, out: Path) -> Path:
    """`pristine(path)` is a file of the unpatched source, or None. `programs` holds the compiled programs by name."""
    original = manifest(official)
    name = original["name"]
    root = work / name
    unpack(official, root)
    files, differ = changed(original, spec)
    for target, origin in spec.get("files", {}).items():
        current = root / target.lstrip("/")
        if target in original["files"]:
            if current.read_bytes() != pristine(origin):
                raise ValueError(f"{name}: {target} of the official package is not the unpatched {origin}")
        place(root, target, (patched / origin).read_bytes())
    for target in spec.get("programs", {}):
        built = programs / Path(target).name
        if needed(built) != needed(root / target.lstrip("/")):
            raise ValueError(f"{name}: {target} built here needs {sorted(needed(built))}, the official one "
                             f"{sorted(needed(root / target.lstrip('/')))}")
        place(root, target, None, source=built)
    for target in spec.get("remove", []):
        (root / target.lstrip("/")).unlink()
    new = {key: value for key, value in original.items() if key not in ("files", "directories", "config", "flatsize")}
    new["version"] = version
    metadata = work / f"{name}.manifest"
    metadata.write_text(json.dumps(new), encoding="utf-8")
    listing = work / f"{name}.plist"
    listing.write_text(plist(files, original.get("directories", {}), original.get("config", [])), encoding="utf-8")
    out.mkdir(parents=True, exist_ok=True)
    subprocess.run(["pkg", "-o", "ABI=" + original["abi"], "-o", "ALLOW_BASE_SHLIBS=yes", "create", "-M", str(metadata),
                    "-p", str(listing), "-r", str(root), "-o", str(out)], check=True)
    created = out / f"{name}-{version}.pkg"
    verify(original, manifest(created), differ, version)
    return created


def verify(original: dict, new: dict, differ: list, version: str) -> None:
    """Only the declared differences: everything else of the manifest and of every file is the official one."""
    problems = []
    for key in ("name", "origin", "abi", "deps", "scripts", "shlibs_required", "shlibs_provided", "annotations", "vital"):
        if original.get(key) != new.get(key):
            problems.append(f"{key} differs")
    if new.get("version") != version:
        problems.append(f"version is {new.get('version')}")
    if sorted(original.get("config", [])) != sorted(new.get("config", [])):
        problems.append("the list of configuration files differs")
    before, after = original["files"], new.get("files", {})
    for path in sorted(set(before) | set(after)):
        old, now = before.get(path), after.get(path)
        keep = lambda e: None if e is None else {k: v for k, v in e.items() if k != "mtime"}
        if path not in differ and keep(old) != keep(now):
            problems.append(f"{path} differs: {keep(old)} -> {keep(now)}")
    if problems:
        raise ValueError(f"{original['name']}: the repacked package is not the official one plus our changes:\n  "
                         + "\n  ".join(problems[:20]))
