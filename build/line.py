"""The release line a build belongs to: lines/<line>/line.json (names, buckets, keys, layers) and lines/<line>/lock.json (pins).

Every build and publication tool reads its line from here instead of carrying constants. The line is chosen with
`--line NAME` (consumed from sys.argv by the first call of active()), else the environment FREESENSE_LINE, else DEFAULT.
active() writes the choice back to FREESENSE_LINE, so child processes and the build VM use the same line.

usage: line.py [--line NAME] get KEY     print one value of line.json (dotted key, for example r2.bucket_pkg)
       line.py [--line NAME] list        print the lines this repository holds
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
DEFAULT = "2.0"
ENVIRONMENT = "FREESENSE_LINE"
SCHEMA = "freesense.line/v1"
NAME = re.compile(r"[0-9]+\.[0-9]+")


@dataclass(frozen=True)
class Arch:
    name: str
    enabled: bool
    abi: str


@dataclass(frozen=True)
class Layer:
    """A package repository layer; its objects live below <r2.prefix>/<name>/."""
    name: str
    repository: str
    schema: str


@dataclass(frozen=True)
class Workspace:
    """The checkouts a build expects as siblings below one folder (the workspace): the build repository itself under
    `build_checkout`, and the source repositories by role. Paths in the build code are `<workspace>/<name>/...`."""
    org: str
    build_checkout: str
    product: str
    packages: str
    system_ports: str
    native: str
    tree: tuple[str, ...]


@dataclass(frozen=True)
class Line:
    name: str
    root: Path
    data: dict

    @property
    def directory(self) -> Path:
        return self.root / "lines" / self.name

    def lock(self) -> dict:
        """A fresh copy of lines/<line>/lock.json."""
        return json.loads((self.directory / "lock.json").read_text(encoding="utf-8"))

    @property
    def base_provides(self) -> Path:
        """lines/<line>/base-provides.json: what the pinned FreeBSD base packages provide (build/record_base.py)."""
        return self.directory / "base-provides.json"

    @property
    def branch(self) -> str:
        return self.data["branch"]

    @property
    def source_branch(self) -> str:
        return self.data["source_branch"]

    @property
    def train(self) -> str:
        return self.data["train"]

    @property
    def archs(self) -> tuple[Arch, ...]:
        return tuple(Arch(**entry) for entry in self.data["archs"])

    @property
    def arch(self) -> str:
        """The architecture this line builds and publishes: the one enabled entry."""
        return next(entry.name for entry in self.archs if entry.enabled)

    @property
    def workspace(self) -> Workspace:
        data = self.data["workspace"]
        return Workspace(org=data["org"], build_checkout=data["build_checkout"], tree=tuple(data["tree"]), **data["sources"])

    @property
    def layers(self) -> tuple[Layer, ...]:
        return tuple(Layer(**entry) for entry in self.data["layers"])

    def layer(self, name: str) -> Layer:
        return next(entry for entry in self.layers if entry.name == name)

    @property
    def layer_names(self) -> tuple[str, ...]:
        return tuple(entry.name for entry in self.layers)

    @property
    def optional(self) -> Layer:
        return Layer(name="optional", repository=self.data["optional"]["repository"], schema=self.data["optional"]["schema"])

    @property
    def channels(self) -> tuple[str, ...]:
        return tuple(self.data["channels"]["all"])

    @property
    def build_channel(self) -> str:
        return self.data["channels"]["build"]

    @property
    def promote_channel(self) -> str:
        return self.data["channels"]["promote"]

    @property
    def prefix(self) -> str:
        return self.data["r2"]["prefix"]

    @property
    def public_url(self) -> str:
        """The public base URL of the package bucket, and below it of one line: https://pkg2.freesense.org/v2."""
        return f"{self.data['r2']['host_pkg']}/{self.prefix}"

    def schema(self, name: str) -> str:
        return self.data["schemas"][name]

    def key(self, *parts: str) -> str:
        """An object key below the line's prefix in the package bucket: key("channels", "test.json") -> v2/channels/test.json."""
        return "/".join([self.prefix, *parts])

    @property
    def optional_root(self) -> str:
        return self.key(self.data["optional"]["root"])

    def layer_root(self, name: str) -> str:
        return self.key(self.layer(name).name)

    @property
    def build_id_pattern(self) -> re.Pattern:
        return re.compile(self.data["build_id"]["pattern"])

    @property
    def user_agent(self) -> str:
        return f"freesense-{self.prefix}-publish"

    def role(self, name: str) -> str:
        return self.data["broker"]["roles"][name]

    def path(self, key: str) -> Path:
        """A file of the repository named by a value of the signing section (pub_key_path and the like)."""
        return self.root / self.data["signing"][key]

    def get(self, dotted: str):
        value = self.data
        for part in dotted.split("."):
            value = value[part]
        return value


def validate(data: dict, name: str) -> None:
    if data.get("schema") != SCHEMA or data.get("line") != name:
        raise ValueError(f"lines/{name}/line.json is not a {SCHEMA} file of line {name}")
    for section in ("branch", "source_branch", "train", "build_id", "archs", "channels", "r2", "broker", "signing", "farm", "publish",
                    "schemas", "layers", "optional", "workspace", "workflows", "runner"):
        if section not in data:
            raise ValueError(f"lines/{name}/line.json has no {section}")
    farm = data["farm"]
    if not (isinstance(farm.get("keep"), int) and farm["keep"] >= 1 and isinstance(farm.get("current_valid_days"), int)
            and 7 <= farm["current_valid_days"] <= 60):
        raise ValueError(f"lines/{name}/line.json farm needs keep >= 1 and current_valid_days between 7 and 60")
    # The scheduled renewal moves the pin after pin_days; the farm a build takes must outlive that by a week at least, for
    # the renewal run and the pull request of its lock proposal.
    if not (isinstance(farm.get("pin_days"), int) and 7 <= farm["pin_days"] <= farm["current_valid_days"] - 7):
        raise ValueError(f"lines/{name}/line.json farm needs pin_days of at least 7 and at most current_valid_days - 7")
    if not data["layers"] or len({layer["name"] for layer in data["layers"]}) != len(data["layers"]):
        raise ValueError(f"lines/{name}/line.json needs one or more layers with different names")
    if sum(1 for entry in data["archs"] if entry["enabled"]) != 1:
        raise ValueError(f"lines/{name}/line.json enables exactly one architecture")
    if data["channels"]["build"] not in data["channels"]["all"] or data["channels"]["promote"] not in data["channels"]["all"]:
        raise ValueError(f"lines/{name}/line.json: the build and promote channels are among its channels")
    if data["workspace"]["build_checkout"] not in data["workspace"]["tree"]:
        raise ValueError(f"lines/{name}/line.json: the build checkout is part of the workspace tree")


def load(name: str, root: Path = ROOT) -> Line:
    if not NAME.fullmatch(name):
        raise ValueError(f"not a line name: {name!r}")
    path = root / "lines" / name / "line.json"
    if not path.is_file():
        raise ValueError(f"no line {name}: {path} does not exist")
    data = json.loads(path.read_text(encoding="utf-8"))
    validate(data, name)
    found = Line(name, root, data)
    lock = found.lock()
    wanted = {entry.name: {"enabled": entry.enabled, "abi": entry.abi} for entry in found.archs}
    if lock.get("targets") != wanted or lock.get("target") != found.arch:
        raise ValueError(f"lines/{name}: the architectures of line.json and lock.json differ")
    return found


def names(root: Path = ROOT) -> list[str]:
    return sorted(path.parent.name for path in (root / "lines").glob("*/line.json"))


def requested(argv: list[str]) -> str | None:
    """The --line value; the option is removed from argv."""
    for position, value in enumerate(argv):
        if value == "--line" and position + 1 < len(argv):
            found = argv[position + 1]
            del argv[position:position + 2]
            return found
        if value.startswith("--line="):
            del argv[position]
            return value.split("=", 1)[1]
    return None


_cache: dict[tuple[str, Path], Line] = {}


def active(root: Path = ROOT) -> Line:
    """The line of this process (see the module text). The choice is remembered in FREESENSE_LINE."""
    chosen = requested(sys.argv)
    if chosen:
        os.environ[ENVIRONMENT] = chosen
    name = os.environ.get(ENVIRONMENT) or DEFAULT
    os.environ[ENVIRONMENT] = name
    if (name, root) not in _cache:
        _cache[(name, root)] = load(name, root)
    return _cache[(name, root)]


def main(argv: list[str]) -> int:
    chosen = requested(argv)
    if chosen:
        os.environ[ENVIRONMENT] = chosen
    if argv[:1] == ["list"]:
        print("\n".join(names()))
        return 0
    if len(argv) == 2 and argv[0] == "get":
        value = active().get(argv[1])
        print(value if isinstance(value, str) else json.dumps(value))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except (ValueError, KeyError) as error:
        raise SystemExit(f"FAIL: {error}")
