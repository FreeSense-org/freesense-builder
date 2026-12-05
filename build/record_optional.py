#!/usr/bin/env python3
"""Record the inputs of a successful native Optional Package install/remove test in the signing handoff."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import argparse
import json
from pathlib import Path
import re
import shutil

import source
import stages


def receipt(system: Path, optional: Path, public_key: Path, lock: dict, stage_key: str, output: Path) -> dict:
    if not re.fullmatch(r"[a-f0-9]{64}", stage_key):
        raise ValueError("the Optional build has no valid stage key")
    record = optional.with_suffix(".json")
    inventory = json.loads(record.read_text(encoding="utf-8"))
    if not inventory.get("packages") or inventory["packages"] != stages.listing(optional / "All"):
        raise ValueError("the qualified packages differ from the Optional build record")
    shutil.copyfile(record, output / "optional.json")
    return {
        "schema": "freesense.optional-qualification/v1",
        "abi": lock["targets"][lock["target"]]["abi"], "osversion": lock["freebsd_source"]["osversion"],
        "optional_stage_key": stage_key, "system_catalogue_sha256": source.sha256(system / "packagesite.pkg"),
        "public_key_sha256": source.sha256(public_key), "optional_record_sha256": source.sha256(record),
        "optional_repository_sha256": source.sha256(output / "optional-repository.tar"),
        "tested_package": "FreeSense-pkg-Status_Traffic_Totals",
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("system", "optional", "public_key", "output"):
        parser.add_argument(argument, type=Path)
    parser.add_argument("--stage-key", required=True)
    args = parser.parse_args()
    result = receipt(args.system, args.optional, args.public_key, json.loads(Path(__file__).with_name("lock.json").read_text()),
                     args.stage_key, args.output)
    (args.output / "qualification.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"repository_sha256={result['optional_repository_sha256']}")
    print(f"record_sha256={result['optional_record_sha256']}")
