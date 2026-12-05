"""The repository layers of a build: which package belongs to Base or System, the Base ABI check, and the keys that let a
layer be reused when only the other one changed.

The rule table is layers.json; planning/update-formats.md ("Repository layers") is the contract. Everything here is pure
(no FreeBSD tools) so it runs and is tested anywhere; build/stages.py calls it from the repo stage.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

from fnmatch import fnmatchcase
import hashlib
import json
from pathlib import Path
import re

RULES_FILE = Path(__file__).with_name("layers.json")
RECORD_SCHEMA = "freesense.repo-layer/v1"
# Bump when the way a layer is assembled changes, so kept layers are made again.
GENERATOR = 1
BASE_SET_VERSION = re.compile(r"[1-9][0-9]*\.[0-9]{12}")


def load(path: Path = RULES_FILE) -> dict:
    rules = json.loads(path.read_text(encoding="utf-8"))
    if rules.get("schema") != "freesense.build-layers/v1" or not rules.get("layers") or not rules.get("rules"):
        raise ValueError(f"{path} is not a layer rule table")
    for rule in rules["rules"]:
        if rule["layer"] not in rules["layers"] or ("name" in rule) == ("stage" in rule):
            raise ValueError(f"{path}: a rule needs a known layer and exactly one of name or stage: {rule}")
    return rules


def rules_digest(rules: dict) -> str:
    return hashlib.sha256(json.dumps(rules, sort_keys=True).encode()).hexdigest()


def layers_of(name: str, stage: str, rules: dict) -> set[str]:
    return {rule["layer"] for rule in rules["rules"]
            if ("name" in rule and fnmatchcase(name, rule["name"])) or rule.get("stage") == stage}


def layer_of(name: str, stage: str, rules: dict) -> str:
    found = layers_of(name, stage, rules)
    if not found:
        raise ValueError(f"{name} (stage {stage}) has no layer: add a rule to build/layers.json")
    if len(found) > 1:
        raise ValueError(f"{name} (stage {stage}) matches rules of the layers {', '.join(sorted(found))}")
    return next(iter(found))


def assign(members: list[dict], rules: dict) -> dict[str, list[dict]]:
    """Every member ({name, version, stage, ...}) into exactly one layer. All problems are reported together."""
    result: dict[str, list[dict]] = {layer: [] for layer in rules["layers"]}
    problems, seen = [], {}
    for member in sorted(members, key=lambda m: (m["name"], m["version"])):
        name = member["name"]
        if name in seen:
            problems.append(f"{name} is made twice ({seen[name]['stage']} and {member['stage']}); a package name lives once")
            continue
        seen[name] = member
        try:
            result[layer_of(name, member["stage"], rules)].append(member)
        except ValueError as error:
            problems.append(str(error))
    if problems:
        raise ValueError("\n".join(problems))
    return result


def port_problems(names: list[str], rules: dict, stage: str = "freesense") -> list[str]:
    """Our own ports are built by the freesense stage: each must have a layer."""
    problems = []
    for name in sorted(names):
        try:
            layer_of(name, stage, rules)
        except ValueError as error:
            problems.append(str(error))
    return problems


def layer_key(layer: str, members: list[dict], abi: int, rules: dict, volatile: tuple = (), extra: dict | None = None) -> str:
    """What a layer is made of. A `volatile` package (the ABI marker, built again by every System build) counts by name and
    version only, so a System-only change leaves the Base key as it was."""
    entries = sorted([m["name"], m["version"], None if m["name"] in volatile else m["sha256"]] for m in members)
    value = {"layer": layer, "base_abi": abi, "rules": rules_digest(rules), "generator": GENERATOR, "members": entries,
             "extra": extra or {}}
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def dependency_names(check_record: dict, lock: dict) -> list[str]:
    """The third-party packages the build takes or makes: their names only, not their versions."""
    return sorted({entry["name"] for entry in check_record["packages"]} | {p["package"] for p in lock["custom_ports"].values()})


def freesense_inputs(check_record: dict, lock: dict) -> dict:
    """What decides whether the FreeSense (System) packages are built again beside their own sources: a different set of
    dependencies, a new ports pin or a moved Base ABI. A new version of a dependency alone does not: it is a Base layer
    change, and compiled System code is tied to the Base only through base_abi."""
    return {"dependency_names": dependency_names(check_record, lock), "base_abi": lock["base_abi"],
            "ports": lock["ports_source"]}


def base_set_version(base_abi: int, stamp: str) -> str:
    version = f"{base_abi}.{stamp}"
    if not BASE_SET_VERSION.fullmatch(version):
        raise ValueError(f"unexpected base ABI {base_abi} or stamp {stamp}")
    return version


def base_set_manifest(version: str, abi: str, members: list[dict], package: str = "FreeSense-base-set") -> dict:
    """The manifest `pkg create -M` takes: no files but a marker, and exact dependencies on every other Base package."""
    if not BASE_SET_VERSION.fullmatch(version):
        raise ValueError(f"unexpected version {version}")
    deps = {member["name"]: {"origin": member["origin"], "version": member["version"]}
            for member in members if member["name"] != package}
    return {"name": package, "origin": f"sysutils/{package}", "version": version, "comment": "Pins the FreeSense Base layer",
            "maintainer": "dev@freesense.org", "www": "https://freesense.org/", "abi": abi, "prefix": "/usr/local",
            "licenselogic": "single", "licenses": ["APACHE20"], "flatsize": 0,
            "desc": "Meta package of the FreeSense Base layer. It requires the exact versions of every Base package of one build.",
            "deps": dict(sorted(deps.items()))}


def base_set_listing(version: str, members: list[dict], package: str = "FreeSense-base-set") -> str:
    """The marker file inside the package: who is pinned."""
    return "".join(f"{m['name']} {m['version']}\n" for m in sorted(members, key=lambda m: m["name"]) if m["name"] != package) \
        + f"version {version}\n"


def abi_problems(abi: int, rules: dict, base: dict, system: dict) -> list[str]:
    """The gate: every compiled System package was built against the base_abi the Base layer provides.

    `base` is the Base layer record (abi_package: {name, version}), `system` the System record (abi_requires: package ->
    the version of the ABI package it depends on, or null)."""
    marker = rules["base_abi_package"]
    problems = []
    provided = (base.get("abi_package") or {}).get("version")
    if provided is None:
        problems.append(f"the Base layer has no {marker} package")
    elif provided != str(abi):
        problems.append(f"the Base layer provides {marker}={provided}, lock.json base_abi is {abi}")
    required = system.get("abi_requires", {})
    for name in rules["base_abi_required"]:
        if name not in required:
            problems.append(f"{name} is not in the System layer, but must depend on {marker}")
    for name, version in sorted(required.items()):
        if version is None:
            problems.append(f"{name} does not depend on {marker}")
        elif version != str(abi):
            problems.append(f"{name} was built against base_abi {version}, the Base layer provides {provided} (lock.json {abi})")
    return problems


def os_sha256(inventory: list[dict]) -> str:
    """The reboot-relevant part of a Base layer: the FreeBSD packages (world, kernel, libraries), by name and version. The
    prebuilt dependencies of the catalogue (php, nginx) are not: updating them restarts services, not the machine."""
    pairs = sorted((entry["name"], entry["version"]) for entry in inventory if entry["stage"] == "base")
    return hashlib.sha256(json.dumps(pairs).encode()).hexdigest()
