"""Files that workflows or the build run directly must be 0755 in git (a CRLF/Windows import loses the bit)."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

from pathlib import Path
import re
import shutil
import subprocess
import unittest

COMPONENT = Path(__file__).resolve().parents[1]
# A command that starts with a path: "run: ws/x/build/build ...", "  build/sign-repo ...", "./build/optional".
DIRECT = re.compile(r"^\s*(?:run:\s*|-\s*run:\s*)?(?:\./)?((?:ws/[\w.-]+/)?(?:build|scripts)/[\w./-]+)(?:\s|$)")
ALWAYS = ("build/build", "build/optional", "build/sign-repo", "build/qualify-optional", "build/record_base.py")


@unittest.skipUnless(shutil.which("git") and (COMPONENT / ".git").exists(), "needs a git checkout")
class ModeTests(unittest.TestCase):
    def modes(self) -> dict[str, str]:
        out = subprocess.run(["git", "ls-files", "-s"], cwd=COMPONENT, capture_output=True, text=True, check=True).stdout
        return {line.split("\t", 1)[1]: line.split()[0] for line in out.splitlines()}

    def test_what_workflows_execute_directly_is_executable(self):
        modes, wanted = self.modes(), set(ALWAYS)
        for workflow in (COMPONENT / ".github/workflows").glob("*.yml"):
            for text in workflow.read_text(encoding="utf-8").splitlines():
                found = DIRECT.match(text)
                if found and not text.lstrip().startswith(("python", "#")):
                    wanted.add(re.sub(r"^ws/[\w.-]+/", "", found.group(1)))
        for path in sorted(wanted):
            if path in modes:
                with self.subTest(path):
                    self.assertEqual("100755", modes[path], f"{path} must be mode 0755 in git (git update-index --chmod=+x)")


if __name__ == "__main__":
    unittest.main()
