"""The package farm of a line: every third-party package a build takes, built by us with poudriere from the pinned ports
tree on the pinned FreeBSD base, signed with the farm key and kept in our mirror (build/farm-build, run by v2-pin.yml).

A build reads the farm like any package repository, so the closure logic of packages.py is unchanged; what changes is
where the catalogue comes from. lock.json `packages` is {"farm": "current", "key_sha256": ...}: a build takes the newest
complete farm of the pinned base set, named by sets/<set>/packages/current.json. Every record of a farm (current.json,
latest-run.json, runs/<stamp>.json, <id>/farm.json) carries a detached Ed25519 signature (.sig) made with the farm key; a
build and a resumed farm run accept a record only after that signature verifies against keys/freesense-2.0-farm.pub, and
then each package only with the checksum the signed catalogue gives it. current.json expires (farm.current_valid_days)
and its sequence only grows, so an old farm cannot be put back in place. Building them ourselves means a package is never built for
a newer FreeBSD than the pin, and a security fix in the ports tree reaches the next farm run without waiting for
FreeBSD's package builders.

lines/<line>/farm.json names the ports to build:
  origins   origin[@flavor] -> {"packages": [names it provides that we ask for], "set"/"unset": [options], "why": reason}
`build/farm-build list --write` derives the origins from what the System, the Optional Packages and the build host ask for;
the options and reasons are kept by hand. `build/build check` refuses a farm.json that is out of date.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request

import line as release_line
import packages

LINE = release_line.active()
FARM = LINE.directory / "farm.json"
RECORD_SCHEMA = f"freesense.{LINE.data['r2']['prefix']}-farm/v1"
CURRENT_SCHEMA = f"freesense.{LINE.data['r2']['prefix']}-farm-current/v1"
LATEST_SCHEMA = f"freesense.{LINE.data['r2']['prefix']}-farm-latest/v1"
STATUSES = ("complete", "partial")
TIME = "%Y-%m-%dT%H:%M:%SZ"
MAX_RECORD = 4 << 20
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


def missing(origins, catalogue: dict) -> list[str]:
    """The origins of farm.json with no package in the catalogue. A bare origin is its port's default flavor, which
    poudriere records as an annotation (net-mgmt/lldpd is built as flavor "default"); a flavored one needs that flavor,
    or a port without flavors."""
    flavored, plain = set(), set()
    for row in catalogue.values():
        flavor = row.get("annotations", {}).get("flavor")
        (flavored if flavor else plain).add(f"{row['origin']}@{flavor}" if flavor else row["origin"])
    bare = plain | {origin.split("@")[0] for origin in flavored}
    found = []
    for origin in origins:
        if "@" in origin:
            ok = origin in flavored or origin.split("@")[0] in plain
        else:
            ok = origin in bare
        if not ok:
            found.append(origin)
    return found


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


def record(farm: dict, lock: dict, catalogue: dict, built_at: str, status: str = "complete", failed: list[str] | None = None,
           built: int | None = None) -> dict:
    """What a farm run was built from and holds; scripts/ci/pin_mirror.py adds its signed catalogue's checksum, files and
    sequence and publishes it as farm.json beside the repository and as runs/<time>.json. A partial run (poudriere failed)
    names the ports that failed; the next run continues from its packages."""
    if status not in STATUSES:
        raise ValueError(f"unknown farm status {status}")
    return {"schema": RECORD_SCHEMA, "line": LINE.name, "built_at": built_at, "status": status, "failed": sorted(failed or []),
            "freebsd_base_set": lock["freebsd_base"]["set"], "osversion": lock["freebsd_source"]["osversion"],
            "ports_commit": lock["ports_source"]["commit"],
            "origins": sorted(farm["origins"]), "packages": len(catalogue) if built is None else built,
            "versions": {name: entry["version"] for name, entry in sorted(catalogue.items())}}


def farm_id(catalogue_sha256: str) -> str:
    """The folder of a farm repository below sets/<set>/packages/: the start of its catalogue's checksum."""
    if not re.fullmatch(r"[0-9a-f]{64}", catalogue_sha256):
        raise ValueError(f"not a sha256: {catalogue_sha256!r}")
    return catalogue_sha256[:16]


def repository_url(lock_entry: dict, set_id: str, catalogue_sha256: str) -> str:
    return f"{lock_entry['mirror']}/sets/{set_id}/packages/{farm_id(catalogue_sha256)}"


# --- signed records ------------------------------------------------------------------------------------------------

def _trust():
    folder = str(LINE.root / "scripts/ci")
    if folder not in sys.path:
        sys.path.insert(0, folder)
    import trust
    return trust


def public_key_file() -> Path:
    return LINE.root / LINE.data["farm"]["pub_key_path"]


def key_sha256() -> str:
    return hashlib.sha256(public_key_file().read_bytes()).hexdigest()


def document_bytes(document: dict) -> bytes:
    return (json.dumps(document, indent=1, sort_keys=True) + "\n").encode("utf-8")


def signed(document: dict, signing_key) -> tuple[bytes, bytes]:
    """The record and its detached signature (base64 Ed25519 over exactly those bytes) made with the farm key."""
    data = document_bytes(document)
    return data, _trust().encode_signature(signing_key.sign(data))


def verified(data: bytes, signature: bytes, what: str, public: bytes | None = None) -> dict:
    """The record after its signature verifies against the committed farm key."""
    trust = _trust()
    raw = public or trust.pkg_public_raw(public_key_file().read_bytes())
    try:
        valid = trust.verify(raw, data, trust.decode_signature(signature))
    except trust.TrustError:
        valid = False
    if not valid:
        raise ValueError(f"the signature of {what} does not verify with the farm key")
    return json.loads(data.decode("utf-8"))


def fetch_bytes(url: str) -> bytes | None:
    """A public file of the mirror; None when it does not exist."""
    request = urllib.request.Request(url, headers={"User-Agent": LINE.user_agent, "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            data = response.read(MAX_RECORD + 1)
    except urllib.error.HTTPError as error:
        if error.code in (403, 404):
            return None
        raise
    if len(data) > MAX_RECORD:
        raise ValueError(f"{url} is larger than a farm record may be")
    return data


def packages_url(lock: dict) -> str:
    base = lock["freebsd_base"]
    return f"{base['mirror']}/sets/{base['set']}/packages"


def fetch_signed(url: str, fetch=fetch_bytes, public: bytes | None = None) -> dict | None:
    """A signed record of the mirror, verified; None when the record does not exist. A record without its signature, or
    with a signature that does not verify, is an error, never "no record"."""
    data = fetch(url)
    if data is None:
        return None
    signature = fetch(url + ".sig")
    if signature is None:
        raise ValueError(f"{url} has no signature")
    return verified(data, signature, url.rsplit("/", 1)[-1], public)


def check_pointer(document: dict, lock: dict, schema: str) -> None:
    problems = []
    if document.get("schema") != schema:
        problems.append(f"schema is not {schema}")
    if document.get("set") != lock["freebsd_base"]["set"]:
        problems.append(f"it is for base set {document.get('set')}, the lock pins {lock['freebsd_base']['set']}")
    if not re.fullmatch(r"[0-9a-f]{16}", str(document.get("farm", ""))):
        problems.append("it names no farm id")
    if not re.fullmatch(r"[0-9a-f]{64}", str(document.get("catalogue_sha256", ""))) or \
            farm_id(document.get("catalogue_sha256", "0" * 64)) != document.get("farm"):
        problems.append("its catalogue checksum is not the farm's")
    if not isinstance(document.get("sequence"), int) or document["sequence"] < 1:
        problems.append("it has no sequence number")
    if problems:
        raise ValueError(f"{schema}: " + "; ".join(problems))


def current(lock: dict, now: datetime | None = None, fetch=fetch_bytes, public: bytes | None = None) -> dict:
    """The farm a build takes: the newest complete farm of the pinned base set (current.json, signature verified, not
    expired, signed with the key the lock names)."""
    url = f"{packages_url(lock)}/current.json"
    document = fetch_signed(url, fetch, public)
    if document is None:
        raise ValueError(f"base set {lock['freebsd_base']['set']} has no farm yet ({url}); run v2-pin.yml")
    check_pointer(document, lock, CURRENT_SCHEMA)
    if document.get("status") != "complete":
        raise ValueError("current.json names a farm that is not complete")
    if document.get("key_sha256") != lock["packages"]["key_sha256"]:
        raise ValueError("current.json names a farm signed with another key than lock.json packages.key_sha256")
    expires = datetime.strptime(document["expires"], TIME).replace(tzinfo=timezone.utc)
    if (now or datetime.now(timezone.utc)) >= expires:
        raise ValueError(f"current.json expired at {document['expires']}: the farm was not renewed (run v2-pin.yml)")
    return {"farm": document["farm"], "repository": f"{packages_url(lock)}/{document['farm']}",
            "catalogue_sha256": document["catalogue_sha256"], "key_sha256": document["key_sha256"],
            "sequence": document["sequence"], "built_at": document["built_at"], "ports_commit": document["ports_commit"]}


def latest_run(lock: dict, fetch=fetch_bytes, public: bytes | None = None) -> dict | None:
    """The newest farm run of the pinned base set, complete or partial (latest-run.json): where a new run continues."""
    document = fetch_signed(f"{packages_url(lock)}/latest-run.json", fetch, public)
    if document is not None:
        check_pointer(document, lock, LATEST_SCHEMA)
        if document.get("status") not in STATUSES:
            raise ValueError("latest-run.json has no known status")
    return document


def follows_current(lock: dict) -> bool:
    return lock["packages"].get("farm") == "current"


def effective(lock: dict, recorded: dict | None = None, now: datetime | None = None, fetch=fetch_bytes) -> dict:
    """The package repository a build uses. A lock that follows the farm gets the farm current.json names, or the one an
    earlier stage of this build recorded (so every stage of a build uses the same farm); otherwise the lock's entry."""
    if not follows_current(lock):
        return lock["packages"]
    if recorded:
        if recorded.get("key_sha256") != lock["packages"]["key_sha256"] or "farm" not in recorded:
            raise ValueError("the recorded farm is not one of the farm key lock.json names")
        return recorded
    return current(lock, now, fetch)


def host_repository(lock: dict, now: datetime | None = None, fetch=fetch_bytes, public: bytes | None = None) -> dict:
    """Where a builder VM gets its own tools (pkg, poudriere, git...): the farm of the pinned base set, or, while a new set
    has no farm yet (the pin run that seeds its builder image and builds its farm), the newest valid farm of an older set
    the mirror keeps. Packages built on an older FreeBSD run on a newer one. Never FreeBSD's catalogue once the lock
    follows the farm."""
    if not follows_current(lock):
        return lock["packages"]
    base = lock["freebsd_base"]
    index = fetch(f"{base['mirror']}/index.json")
    kept = json.loads(index.decode("utf-8")).get("sets", []) if index else []
    older = sorted((value for value in kept if re.fullmatch(r"[0-9]{14}", str(value)) and value < base["set"]), reverse=True)
    problems = []
    for identifier in [base["set"], *older]:
        trial = {**lock, "freebsd_base": {**base, "set": identifier}}
        try:
            return current(trial, now, fetch, public)
        except ValueError as error:
            problems.append(str(error))
    raise ValueError("no valid farm for the builder's own tools: " + "; ".join(problems))


def stamp(moment: datetime) -> str:
    return moment.strftime(TIME)


def run_name(moment: datetime) -> str:
    """runs/<UTC time>.json: the record of one farm run."""
    return moment.strftime("runs/%Y%m%dT%H%M%SZ.json")


def expiry(moment: datetime) -> str:
    return stamp(moment + timedelta(days=LINE.data["farm"]["current_valid_days"]))
