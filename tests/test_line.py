"""The release line loader (build/line.py) and the workflow rules that choose a line."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

COMPONENT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(COMPONENT / "build"))
sys.path.insert(0, str(COMPONENT / "scripts/ci"))
import line  # noqa: E402
import workflow_lint  # noqa: E402

WORKFLOWS = COMPONENT / ".github/workflows"


def copy_of(root: Path, name: str = "2.0", new: str = "9.9") -> dict:
    """lines/<new> in `root`: a copy of line `name` that the test may change; returns its line.json as a dict."""
    shutil.copytree(COMPONENT / "lines" / name, root / "lines" / new)
    path = root / "lines" / new / "line.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["line"] = new
    return data


def write(root: Path, data: dict, name: str = "9.9") -> None:
    (root / "lines" / name / "line.json").write_text(json.dumps(data, indent=1), encoding="utf-8", newline="\n")


class Loader(unittest.TestCase):
    def test_the_shipped_line_carries_the_values_the_code_used_to_hold(self):
        shipped = line.load("2.0")
        self.assertEqual(("2.0", "main", "2.0", "amd64"), (shipped.name, shipped.branch, shipped.train, shipped.arch))
        self.assertEqual(["amd64", "arm64"], [arch.name for arch in shipped.archs])
        self.assertEqual([True, False], [arch.enabled for arch in shipped.archs])
        self.assertEqual(("base", "system"), shipped.layer_names)
        self.assertEqual("FreeSense-optional", shipped.optional.repository)
        self.assertEqual("v2/channels/test.json", shipped.key("channels", "test.json"))
        self.assertEqual("v2/optional", shipped.optional_root)
        self.assertEqual("https://pkg2.freesense.org/v2", shipped.public_url)
        self.assertEqual("freesense-v2-publish", shipped.user_agent)
        self.assertEqual("pin/freebsd-16-amd64", shipped.data["r2"]["pin_prefix"])
        self.assertEqual("v2-system-writer", shipped.role("system"))
        self.assertEqual(COMPONENT / "keys/freesense-2.0-pkg.pub", shipped.path("pub_key_path"))
        self.assertTrue(shipped.build_id_pattern.fullmatch("2.0.0-dev.20261203.36"))
        self.assertFalse(shipped.build_id_pattern.fullmatch("1.2.0-dev.20261203.36"))
        self.assertEqual("freesense-os-base", shipped.workspace.build_checkout)
        self.assertIn(shipped.workspace.build_checkout, shipped.workspace.tree)
        self.assertEqual(["2.0"], line.names())

    def test_the_lock_and_the_architectures_agree(self):
        shipped = line.load("2.0")
        lock = shipped.lock()
        self.assertEqual({"amd64": {"enabled": True, "abi": "FreeBSD:16:amd64"}, "arm64": {"enabled": False, "abi": "FreeBSD:16:aarch64"}},
                         lock["targets"])
        self.assertEqual(shipped.arch, lock["target"])
        self.assertTrue(shipped.base_provides.is_file())

    def test_a_line_may_have_any_number_of_layers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = copy_of(root)
            data["layers"].append({"name": "extra", "repository": "FreeSense-extra", "schema": "freesense.v2-extra/v1"})
            write(root, data)
            found = line.load("9.9", root)
            self.assertEqual(("base", "system", "extra"), found.layer_names)
            self.assertEqual("v2/extra", found.layer_root("extra"))
            data["layers"] = data["layers"][:1]
            write(root, data)
            self.assertEqual(("base",), line.load("9.9", root).layer_names)

    def test_a_broken_line_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = copy_of(root)
            for label, change in (("no layers", lambda d: d.update(layers=[])),
                                  ("two enabled architectures", lambda d: d["archs"][1].update(enabled=True)),
                                  ("a channel that does not exist", lambda d: d["channels"].update(build="nightly")),
                                  ("a missing section", lambda d: d.pop("r2")),
                                  ("another architecture than the lock", lambda d: d["archs"][0].update(abi="FreeBSD:17:amd64")),
                                  ("a build checkout outside the tree", lambda d: d["workspace"].update(build_checkout="elsewhere")),
                                  ("another name", lambda d: d.update(line="9.8")),
                                  ("no pin age", lambda d: d["farm"].pop("pin_days")),
                                  ("a pin that outlives its farm", lambda d: d["farm"].update(pin_days=40)),
                                  ("a pin renewed too often", lambda d: d["farm"].update(pin_days=3))):
                broken = json.loads(json.dumps(data))
                change(broken)
                write(root, broken)
                with self.assertRaises(ValueError, msg=label):
                    line.load("9.9", root)
        for name in ("", "2", "../2.0", "2.0/x", "two.zero"):
            with self.assertRaises(ValueError, msg=name):
                line.load(name)
        with self.assertRaises(ValueError):
            line.load("8.8")


class Selection(unittest.TestCase):
    def active(self, argv=None, environment=None):
        line._cache.clear()
        with mock.patch.object(sys, "argv", ["tool", *(argv or [])]), mock.patch.dict(os.environ, environment or {}, clear=False):
            if environment is None:
                os.environ.pop(line.ENVIRONMENT, None)
            found = line.active()
            return found.name, list(sys.argv), os.environ.get(line.ENVIRONMENT)

    def test_the_default_is_2_0_and_the_choice_is_remembered(self):
        self.assertEqual(("2.0", ["tool"], "2.0"), self.active())

    def test_the_option_is_taken_out_of_the_arguments(self):
        for argv in (["--line", "2.0", "check"], ["check", "--line=2.0"]):
            name, rest, remembered = self.active(argv)
            self.assertEqual(("2.0", ["tool", "check"], "2.0"), (name, rest, remembered))

    def test_the_environment_chooses_when_there_is_no_option(self):
        self.assertEqual("2.0", self.active(environment={line.ENVIRONMENT: "2.0"})[0])
        with self.assertRaises(ValueError):
            self.active(environment={line.ENVIRONMENT: "7.7"})

    def test_the_command_line_tool(self):
        def run(*arguments):
            return subprocess.run([sys.executable, "-B", str(COMPONENT / "build/line.py"), *arguments], capture_output=True, text=True,
                                  env={**os.environ, line.ENVIRONMENT: ""})
        found = run("get", "build_id.prefix")
        self.assertEqual(("2.0.0-dev\n", 0), (found.stdout, found.returncode))
        self.assertEqual("signing-2.0\n", run("--line", "2.0", "get", "signing.environment").stdout)
        self.assertEqual("2.0\n", run("list").stdout)
        self.assertNotEqual(0, run("--line", "7.7", "get", "branch").returncode)
        self.assertNotEqual(0, run("get", "no.such.key").returncode)


class WorkflowLines(unittest.TestCase):
    def text(self, name: str) -> str:
        return (WORKFLOWS / name).read_text(encoding="utf-8")

    def test_the_committed_workflows_and_lines_agree(self):
        self.assertEqual([], workflow_lint.lines_problems())
        for path in sorted(WORKFLOWS.glob("*.yml")):
            self.assertEqual([], workflow_lint.line_problems(path.read_text(encoding="utf-8"), path.name), path.name)

    def test_every_dispatched_or_called_workflow_has_a_line_input(self):
        for path in sorted(WORKFLOWS.glob("*.yml")):
            lines = workflow_lint.code_lines(path.read_text(encoding="utf-8"))
            if {"workflow_dispatch", "workflow_call"} & set(workflow_lint.triggers(lines)):
                self.assertIsNotNone(workflow_lint.input_block(lines, "line"), path.name)

    def test_a_workflow_that_ignores_the_line_is_refused(self):
        build = self.text("v2-build.yml")
        for label, old, new in (
                ("no line input", "      line:\n        description: Release line (lines/<line>/line.json)\n        type: choice\n", "      line_:\n        type: choice\n"),
                ("an unknown default", "        options: ['2.0']\n        default: '2.0'\n", "        options: ['2.0']\n        default: '1.9'\n"),
                ("other options", "options: ['2.0']", "options: ['2.0', '3.0']"),
                ("no env", "env:\n  FREESENSE_LINE: ${{ inputs.line }}\n", ""),
                ("a literal env in a dispatched workflow", "FREESENSE_LINE: ${{ inputs.line }}", "FREESENSE_LINE: '2.0'"),
                ("another source branch", "        description: freesense branch or commit\n        default: '2.0'", "        description: freesense branch or commit\n        default: 'main'"),
                ("another checkout name", "repos/freesense-os-base/scripts/assemble-workspace.py", "repos/freesense-builder/scripts/assemble-workspace.py")):
            self.assertIn(old, build, label)
            self.assertTrue(workflow_lint.line_problems(build.replace(old, new, 1)), label)

    def test_the_lines_must_agree_where_the_workflows_are_shared(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = copy_of(root)
            write(root, data)
            with mock.patch.object(workflow_lint, "LINES", [line.load("2.0"), line.load("9.9", root)]), \
                    mock.patch.object(workflow_lint.release_line, "names", lambda _root=None: ["2.0", "9.9"]):
                problems = workflow_lint.lines_problems()
            self.assertTrue(any("signing.environment" in problem for problem in problems), problems)


if __name__ == "__main__":
    unittest.main()
