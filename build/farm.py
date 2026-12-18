"""The package farm of a line: every third-party package a build takes, built by us with poudriere from the pinned ports
tree on the pinned FreeBSD base, signed with the farm key and kept in our mirror (build/farm-build, run by v2-pin.yml).

A build reads the farm like any package repository (lock.json `packages`), so the closure logic of packages.py is
unchanged; what changes is where the catalogue comes from. Building them ourselves means a package is never built for
a newer FreeBSD than the pin, and a security fix in the ports tree reaches the next farm run without waiting for
FreeBSD's package builders.

lines/<line>/farm.json names the ports to build:
  origins   origin[@flavor] -> {"packages": [names it provides that we ask for], "set"/"unset": [options], "why": reason}
`build/farm-build list --write` derives the origins from what the System, the Optional Packages and the build host ask for;
the options and reasons are kept by hand. `build/build check` refuses a farm.json that is out of date.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import json
from pathlib import Path
import re

import line as release_line
import packages

LINE = release_line.active()
FARM = LINE.directory / "farm.json"
RECORD_SCHEMA = f"freesense.{LINE.data['r2']['prefix']}-farm/v1"
ORIGIN = re.compile(r"[a-z0-9][a-z0-9_+.-]*/[A-Za-z0-9][A-Za-z0-9_+.-]*(@[A-Za-z0-9_]+)?")
OPTION = re.compile(r"[A-Z0-9_]+")
HAND_KEPT = ("set", "unset", "why")
# Ports a farm run itself needs in its VM besides the build host packages.
FARM_HOST = ("poudriere",)


def load(path: Path = FARM) -> dict:
    farm = json.loads(path.read_text(encoding="utf-8"))
    if problems := shape_problems(farm):
        raise ValueError(f"{path.name}: " + "; ".join(problems))
    return farm


def shape_problems(farm: dict) -> list[str]:
    problems = []
    origins = farm.get("origins")
    if not isinstance(origins, dict) or not origins:
        return ["origins must name the ports to build"]
    for origin, port in origins.items():
        if not ORIGIN.fullmatch(origin):
            problems.append(f"{origin}: not a port origin")
            continue
        if not isinstance(port, dict) or set(port) - {"packages", *HAND_KEPT}:
            problems.append(f"{origin}: only packages, set, unset and why are allowed")
            continue
        for key in ("set", "unset"):
            if any(not isinstance(name, str) or not OPTION.fullmatch(name) for name in port.get(key, [])):
                problems.append(f"{origin}: {key} lists something that is not an option name")
        if (port.get("set") or port.get("unset")) and not port.get("why"):
            problems.append(f"{origin}: options need a why")
        if set(port.get("set", [])) & set(port.get("unset", [])):
            problems.append(f"{origin}: an option is both set and unset")
    return problems


def php_default(lock: dict) -> str:
    """php86 -> 8.6: the PHP every port of the farm is built against."""
    found = re.fullmatch(r"php([0-9])([0-9]+)", lock["php"]["package"])
    if not found:
        raise ValueError(f"php.package {lock['php']['package']} is not phpNN")
    return f"{found[1]}.{found[2]}"


def make_conf(farm: dict, lock: dict) -> str:
    """The make.conf of the farm's jail: OpenSSL from base, our PHP, no docs or examples, and the options farm.json sets."""
    lines = ["# Written by build/farm.py from farm.json and lock.json.",
             f"DEFAULT_VERSIONS+=\tssl=base php={php_default(lock)}",
             "OPTIONS_UNSET+=\tDOCS EXAMPLES"]
    for origin, port in sorted(farm["origins"].items()):
        name = origin.split("@")[0].replace("/", "_")
        for key, variable in (("set", "SET_FORCE"), ("unset", "UNSET_FORCE")):
            if port.get(key):
                lines.append(f"{name}_{variable}=\t{' '.join(port[key])}")
    return "\n".join(lines) + "\n"


def bulk_list(farm: dict) -> str:
    return "".join(f"{origin}\n" for origin in sorted(farm["origins"]))


def asked(workspace: Path, lock: dict, optional_origins: list[str], optional_requirements) -> tuple[dict, list]:
    """Everything a build asks for and does not build itself: (our package names, [(name, who, origin)])."""
    ours, wanted = packages.requirements(workspace, lock["php"])
    ours = {**ours, lock["freebsd_base"]["kernel_package"]: "stage base"}
    wanted = packages.with_optional_support(wanted, lock["freebsd_base"]["optional_support"])
    optional_ours, optional_wanted = optional_requirements(workspace, optional_origins, lock["php"])
    ours.update(optional_ours)
    host = [*lock["build_host"]["packages"], *lock["build_host"].get("cloud_packages", []), *FARM_HOST]
    wanted = [*wanted, *optional_wanted, *[(name, "build host", "", "", "") for name in host]]
    return ours, [(name, who, origin) for name, who, _operator, _version, origin in wanted]


def derive(ours: dict, wanted: list, catalogues: list[dict], base: dict) -> tuple[dict, list[str]]:
    """origin[@flavor] -> sorted package names, for every asked-for package that is neither ours nor in the base. The
    catalogues are tried in order (the farm's, then FreeBSD's for a package the farm does not have yet)."""
    origins: dict[str, set] = {}
    errors = []
    owned = set(ours.values())
    for name, who, origin in wanted:
        if name in ours or name in base["packages"]:
            continue
        if name.startswith(packages.FILE_DEPENDENCY):
            if origin.split("@")[0] in owned:
                continue
            origins.setdefault(origin, set())
            continue
        entry = next((catalogue[name] for catalogue in catalogues if name in catalogue), None)
        if entry is None:
            errors.append(f"{name} (asked for by {who}) is in no catalogue; name its origin in farm.json by hand")
            continue
        flavor = entry.get("annotations", {}).get("flavor")
        origins.setdefault(entry["origin"] + (f"@{flavor}" if flavor else ""), set()).add(name)
    # A file dependency names the bare origin; when a flavored entry of it exists, that one is built.
    for origin in [origin for origin in origins if "@" not in origin]:
        if not origins[origin] and any(other.split("@")[0] == origin for other in origins if other != origin):
            del origins[origin]
    return {origin: sorted(names) for origin, names in sorted(origins.items())}, sorted(set(errors))


def updated(farm: dict, derived: dict) -> dict:
    """farm.json with the derived origins; options and reasons of an origin that stays are kept."""
    origins = {}
    for origin, names in derived.items():
        kept = {key: farm["origins"][origin][key] for key in HAND_KEPT if key in farm["origins"].get(origin, {})}
        origins[origin] = {"packages": names, **kept}
    return {**farm, "origins": origins}


def stale(farm: dict, derived: dict) -> list[str]:
    """Why farm.json no longer names exactly the ports a build asks for."""
    problems = [f"farm.json lacks {origin} ({', '.join(names) or 'a file dependency'})"
                for origin, names in derived.items() if origin not in farm["origins"]]
    problems += [f"farm.json names {origin}, which nothing asks for" for origin in farm["origins"] if origin not in derived]
    problems += [f"farm.json: {origin} provides {', '.join(names)}, not {', '.join(farm['origins'][origin].get('packages', []))}"
                 for origin, names in derived.items()
                 if origin in farm["origins"] and names != farm["origins"][origin].get("packages", [])]
    return [f"{problem} (run build/farm-build list --write)" for problem in problems]


def option_problems(farm: dict, catalogue: dict) -> list[str]:
    """Each port with options in farm.json: every package of it in the catalogue was built with them."""
    problems = []
    by_origin: dict[str, list[dict]] = {}
    for entry in catalogue.values():
        flavor = entry.get("annotations", {}).get("flavor")
        by_origin.setdefault(entry["origin"] + (f"@{flavor}" if flavor else ""), []).append(entry)
    for origin, port in sorted(farm["origins"].items()):
        if not (port.get("set") or port.get("unset")):
            continue
        entries = by_origin.get(origin) or by_origin.get(origin.split("@")[0]) or []
        if not entries:
            problems.append(f"{origin}: not in the farm catalogue")
        for entry in entries:
            built = entry.get("options", {})
            problems += [f"{origin}: option {name} is not on in {entry['name']}" for name in port.get("set", []) if built.get(name) != "on"]
            problems += [f"{origin}: option {name} is on in {entry['name']}" for name in port.get("unset", []) if built.get(name) == "on"]
    return problems


def osversion_problems(catalogue: dict, osversion: int) -> list[str]:
    """A farm package is built on the pinned base or an earlier one, never a newer one."""
    return [f"{name}: built on __FreeBSD_version {found}, newer than the pinned {osversion}"
            for name, entry in sorted(catalogue.items())
            if (found := int(entry.get("annotations", {}).get("FreeBSD_version", 0))) > osversion]


def record(farm: dict, lock: dict, catalogue: dict, built_at: str) -> dict:
    """What a built farm repository was built from and holds; scripts/ci/pin_mirror.py adds its signed catalogue's checksum
    and files and publishes it as farm.json beside the repository."""
    return {"schema": RECORD_SCHEMA, "line": LINE.name, "built_at": built_at,
            "freebsd_base_set": lock["freebsd_base"]["set"], "osversion": lock["freebsd_source"]["osversion"],
            "ports_commit": lock["ports_source"]["commit"],
            "origins": sorted(farm["origins"]), "packages": len(catalogue),
            "versions": {name: entry["version"] for name, entry in sorted(catalogue.items())}}


def farm_id(catalogue_sha256: str) -> str:
    """The folder of a farm repository below sets/<set>/packages/: the start of its catalogue's checksum."""
    if not re.fullmatch(r"[0-9a-f]{64}", catalogue_sha256):
        raise ValueError(f"not a sha256: {catalogue_sha256!r}")
    return catalogue_sha256[:16]


def repository_url(lock_entry: dict, set_id: str, catalogue_sha256: str) -> str:
    return f"{lock_entry['mirror']}/sets/{set_id}/packages/{farm_id(catalogue_sha256)}"
