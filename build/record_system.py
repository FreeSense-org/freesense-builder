#!/usr/bin/env python3
"""Record a signed layer repository (stage repo, signed by build/sign-repo) in the publication handoff.

usage: record_system.py [--layer base|system] REPOSITORY OUTPUT
       (OUTPUT already holds <layer>-repository.tar, made from REPOSITORY; the layer is system unless given)

Writes OUTPUT/<layer>.json, the inventory of REPOSITORY/All, and prints the two checksums the publisher is given.
"""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import argparse
import json
from pathlib import Path

import source
import stages


LAYERS = ("base", "system")


def record(repository: Path, output: Path, layer: str = "system") -> dict:
    if layer not in LAYERS:
        raise ValueError(f"unknown layer {layer}")
    packages = stages.listing(repository / "All")
    if not packages or not (repository / "packagesite.pkg").is_file():
        raise ValueError(f"{repository} is not a {layer} package repository with a catalogue")
    archive = output / f"{layer}-repository.tar"
    if not archive.is_file():
        raise ValueError("the repository archive is missing")
    path = output / f"{layer}.json"
    path.write_text(json.dumps({"repository": f"FreeSense-{layer}", "packages": packages}, indent=1) + "\n",
                    encoding="utf-8", newline="\n")
    return {"repository_sha256": source.sha256(archive), "record_sha256": source.sha256(path)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--layer", choices=LAYERS, default="system")
    parser.add_argument("repository", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    for name, value in record(args.repository, args.output, args.layer).items():
        print(f"{name}={value}")
