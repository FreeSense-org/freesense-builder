"""scripts/assemble-workspace.py: the workspace layout and the temporary legacy lock path for the sibling repositories."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest

COMPONENT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("assemble_workspace", COMPONENT / "scripts/assemble-workspace.py")
workspace = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(workspace)


def repository(root: Path, name: str, files: dict[str, str]) -> None:
    checkout = root / name
    for path, text in files.items():
        (checkout / path).parent.mkdir(parents=True, exist_ok=True)
        (checkout / path).write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=checkout, check=True)
    subprocess.run(["git", "add", "-A"], cwd=checkout, check=True)


class WorkspaceTests(unittest.TestCase):
    def test_the_lock_is_also_placed_at_the_legacy_path_of_the_copy_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            repos, destination = Path(tmp, "repos"), Path(tmp, "ws")
            names = workspace.WORKSPACE
            repository(repos, names.build_checkout, {"build/build": "x\n"})
            for name in (names.product, names.system_ports, names.packages):
                repository(repos, name, {"README.md": name})
            workspace.assemble(repos, destination, {"freesense-native"})
            legacy = destination / names.build_checkout / "build/lock.json"
            self.assertEqual((workspace.LINE.directory / "lock.json").read_bytes(), legacy.read_bytes())
            self.assertFalse((repos / names.build_checkout / "build/lock.json").exists())

    def test_a_checkout_that_already_has_the_legacy_file_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            repos, destination = Path(tmp, "repos"), Path(tmp, "ws")
            names = workspace.WORKSPACE
            repository(repos, names.build_checkout, {"build/lock.json": "{}"})
            for name in (names.product, names.system_ports, names.packages):
                repository(repos, name, {"README.md": name})
            with self.assertRaisesRegex(ValueError, "two repositories"):
                workspace.assemble(repos, destination, {"freesense-native"})


if __name__ == "__main__":
    unittest.main()
