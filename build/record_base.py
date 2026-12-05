"""Write lines/<line>/base-provides.json from the pinned base package set: record_base.py CATALOGUE

CATALOGUE is the packagesite.pkg of the set the line's lock.json freebsd_base names (a build fetches it by itself; this takes a local
copy, for instance from the mirror or from pkg.freebsd.org/FreeBSD:16:amd64/base_weekly). Run it when the pin moves: it
checks the catalogue's checksum, signature and key against the lock and records, for every package an appliance could take,
its dependencies and the shared libraries it needs and provides. `check` resolves from this file, so it needs no download
of the repository itself.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
BUILD = Path(__file__).resolve().parent
sys.path.insert(0, str(BUILD))
import line  # noqa: E402
import pinset  # noqa: E402


def record(entries: list[dict]) -> dict:
    packages = {}
    for entry in pinset.appliance(entries):
        # The repository also carries pkg itself; ours comes from the package catalogue.
        packages[entry["name"]] = {key: sorted(entry.get(key) or []) for key in ("deps", "shlibs_required", "shlibs_provided")}
    return dict(sorted(packages.items()))


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    lock = line.active().lock()
    entry = lock["freebsd_base"]
    entries = pinset.read(Path(sys.argv[1]), entry)
    if pinset.set_id(entries) != entry["set"]:
        sys.exit(f"FAIL: the catalogue is set {pinset.set_id(entries)}, the lock says {entry['set']}")
    value = {"comment": "Written by record_base.py from the pinned base package set (lock.json freebsd_base).",
             "freebsd_commit": lock["freebsd_source"]["commit"], "base_catalogue_sha256": entry["catalogue_sha256"],
             "set": entry["set"], "packages": record(entries)}
    line.active().base_provides.write_text(json.dumps(value, indent=1) + chr(10), encoding="utf-8", newline=chr(10))
    print(f"{len(value['packages'])} packages recorded")


if __name__ == "__main__":
    main()
