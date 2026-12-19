"""The 2.0 automation helpers: workflow rules, layout mapping, change list, stages. No network."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

from datetime import datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
import unittest.mock

COMPONENT = Path(__file__).resolve().parents[1]
CI = COMPONENT / "scripts/ci"
sys.dont_write_bytecode = True
sys.path.insert(0, str(CI))
import change_list  # noqa: E402
import commit_messages  # noqa: E402
import driver_stages  # noqa: E402
import pin_report  # noqa: E402
import runner  # noqa: E402
import workflow_lint  # noqa: E402

spec = spec_from_file_location("assemble_workspace", COMPONENT / "scripts/assemble-workspace.py")
assemble = module_from_spec(spec)
spec.loader.exec_module(assemble)

WORKFLOWS = COMPONENT / ".github/workflows"
CLEAN = """on:
  workflow_dispatch:
permissions:
  contents: read
jobs:
  build:
    runs-on: ubuntu-24.04
    steps:
      - run: echo ok
"""


class WorkflowRules(unittest.TestCase):
    def assertRefused(self, text: str, build: bool = False):
        self.assertTrue(workflow_lint.lint(text, build=build), text)

    def test_the_committed_workflows_pass(self):
        for path in sorted(WORKFLOWS.glob("*.yml")):
            self.assertEqual([], workflow_lint.lint(path.read_text(encoding="utf-8"), build=path.name == "v2-build.yml",
                                                    publish=path.name in workflow_lint.PUBLISH_WORKFLOWS,
                                                    promote=path.name == workflow_lint.PROMOTE_WORKFLOW,
                                                    weekly=path.name == workflow_lint.WEEKLY_WORKFLOW,
                                                    pin=path.name == workflow_lint.PIN_WORKFLOW,
                                                    nightly=path.name == workflow_lint.NIGHTLY_WORKFLOW,
                                                    pin_renew=path.name == workflow_lint.PIN_RENEW_WORKFLOW), path.name)

    def test_publication_and_credentials_are_refused(self):
        self.assertEqual([], workflow_lint.lint(CLEAN))
        for line in ("      - run: echo ${{ secrets.TOKEN }}", "    environment: production", "      - run: rclone copy a b",
                     "      - run: gh release create v2", "      - run: git push origin 2.0",
                     "      - uses: actions/checkout@v4", "      - run: echo ${{ inputs.ref }}"):
            self.assertRefused(CLEAN + line + "\n")
        self.assertRefused(CLEAN.replace("contents: read", "contents: write"))
        self.assertRefused(CLEAN.replace("contents: read", "id-token: write"))
        self.assertRefused(CLEAN.replace("ubuntu-24.04", "[self-hosted, build-runner]"))
        self.assertRefused(CLEAN.replace("ubuntu-24.04", "my-runner"))

    def test_an_image_artifact_needs_the_request(self):
        step = ("      - uses: actions/upload-artifact@" + "a" * 40 + "\n        with:\n          path: out/*.iso\n")
        self.assertRefused(CLEAN + step)
        self.assertEqual([], workflow_lint.lint(CLEAN + step + "        if: inputs.upload_iso\n"))
        for path in ("out/a.vmdk.xz", "${{ env.HOME }}/work/out/cloud", "${{ env.HOME }}/work/out/iso/*"):
            self.assertRefused(CLEAN + step.replace("out/*.iso", path))
        self.assertEqual([], workflow_lint.lint(CLEAN + step.replace("out/*.iso", "x/work/out/cloud/manifest.json")))

    def test_only_the_signing_job_names_the_key(self):
        build = (WORKFLOWS / "v2-build.yml").read_text(encoding="utf-8")
        self.assertEqual(1, build.count("secrets."))
        self.assertEqual(1, build.count("environment: signing-${{ inputs.line }}"))
        # The same text in another file, another job, with another secret or environment, or without its limits.
        self.assertRefused(build)
        for old, new in (("\n  sign:\n", "\n  other:\n"), ("FREESENSE_2_PKG_SIGNING_KEY_B64 }}", "OTHER }}"),
                         ("environment: signing-${{ inputs.line }}", "environment: production"),
                         ("if: github.ref == 'refs/heads/main' && github.event_name", "if: github.event_name"),
                         ("  workflow_dispatch:\n", "  pull_request:\n  workflow_dispatch:\n")):
            self.assertIn(old, build)
            self.assertRefused(build.replace(old, new), build=True)
        self.assertRefused(build + "      - run: echo ${{ secrets.FREESENSE_2_PKG_SIGNING_KEY_B64 }}\n", build=True)

    def test_the_self_hosted_runner_is_only_for_the_gated_build_jobs(self):
        build = (WORKFLOWS / "v2-build.yml").read_text(encoding="utf-8")
        self.assertEqual(4, build.count("runs-on: [self-hosted, build-runner]"))
        self.assertEqual([], workflow_lint.lint(build, build=True))
        for old, new in (
                ("  workflow_dispatch:\n", "  push:\n  workflow_dispatch:\n"),
                ("  workflow_dispatch:\n", "  schedule:\n  workflow_dispatch:\n"),
                ("  workflow_dispatch:\n", "  pull_request:\n  workflow_dispatch:\n"),
                ("needs: [check, gate-base]", "needs: [check]"),
                ("needs: [check, sign, gate-image]", "needs: [check, sign]"),
                ("needs: [check, image, gate-cloud]", "needs: [check, image]"),
                ("  gate-cloud:\n", "  other-gate:\n"),
                ("scripts/ci/runner.py gate\n\n  base:", "scripts/ci/runner.py gate || true\n\n  base:"),
                ("  gate-packages:\n", "  other:\n"),
                ("    timeout-minutes: 240\n", ""),
                ("      - name: Throw away the kept results\n", "      - run: sudo true\n      - name: Throw away the kept results\n"),
                ("      - name: Throw away the kept results\n", "      - run: mkdir /tmp/x\n      - name: Throw away the kept results\n"),
                ("runner.py clean", "runner.py other"),
                ("  sign:\n    needs: [check, packages]\n    if: github.ref == 'refs/heads/main' && github.event_name == "
                 "'workflow_dispatch'\n    runs-on: ubuntu-24.04\n",
                 "  sign:\n    needs: [check, packages]\n    if: github.ref == 'refs/heads/main' && github.event_name == "
                 "'workflow_dispatch'\n    runs-on: [self-hosted, build-runner]\n"),
                ("  check:\n    if: github.ref == 'refs/heads/main'\n    runs-on: ubuntu-24.04\n",
                 "  check:\n    if: github.ref == 'refs/heads/main'\n    runs-on: [self-hosted, build-runner]\n")):
            self.assertIn(old, build)
            self.assertRefused(build.replace(old, new), build=True)
        # In any other file the runner is refused outright.
        self.assertRefused(build)

    def test_only_the_publisher_gets_the_oidc_token(self):
        publisher = (WORKFLOWS / "v2-publish.yml").read_text(encoding="utf-8")
        self.assertEqual([], workflow_lint.lint(publisher, publish=True))
        # The same text under another name.
        self.assertRefused(publisher)
        for old, new in (
                ("  workflow_call:\n", "  workflow_dispatch:\n  workflow_call:\n"),
                ("environment: publish-${{ inputs.line }}", "environment: production"),
                ("    runs-on: ubuntu-24.04\n", "    runs-on: [self-hosted, build-runner]\n"),
                ("    if: github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'\n", ""),
                ("      id-token: write\n", "      id-token: write\n      actions: write\n"),
                ("actions/download-artifact@", "actions/upload-artifact@"),
                ("jobs:\n", "jobs:\n  other:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: echo\n"),
                ("run: >-", "run: echo ${{ secrets.KEY }} >-")):
            self.assertIn(old, publisher)
            self.assertTrue(workflow_lint.lint(publisher.replace(old, new, 1), publish=True), new)

    def test_the_repository_publishers_keep_the_publisher_shape(self):
        for name in ("v2-publish-optional.yml", "v2-publish-system.yml"):
            publisher = (WORKFLOWS / name).read_text(encoding="utf-8")
            self.assertEqual([], workflow_lint.lint(publisher, publish=True), name)
            self.assertRefused(publisher)
            for old, new in (("environment: publish-${{ inputs.line }}", "environment: production"),
                             ("      id-token: write\n", "      id-token: write\n      actions: write\n"),
                             ("actions/download-artifact@", "actions/upload-artifact@"),
                             ("    runs-on: ubuntu-24.04\n", "    runs-on: [self-hosted, build-runner]\n")):
                self.assertIn(old, publisher)
                self.assertTrue(workflow_lint.lint(publisher.replace(old, new, 1), publish=True), (name, new))

    def test_only_the_promote_workflow_moves_the_devel_channel(self):
        promote = (WORKFLOWS / "v2-promote.yml").read_text(encoding="utf-8")
        self.assertEqual([], workflow_lint.lint(promote, promote=True))
        # The same text under another name names the devel-only options.
        self.assertTrue(any("devel channel" in problem for problem in workflow_lint.lint(promote, publish=True)))
        for old, new in (("  workflow_dispatch:\n", "  workflow_dispatch:\n  workflow_call:\n"),
                         ("environment: publish-${{ inputs.line }}", "environment: production"),
                         ("    runs-on: ubuntu-24.04\n", "    runs-on: [self-hosted, build-runner]\n"),
                         ("    if: github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'\n", ""),
                         ("      id-token: write\n", "      id-token: write\n      actions: write\n"),
                         ("actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1", "actions/upload-artifact@3d3c42e5aac5ba805825da76410c181273ba90b1"),
                         ("< 3 ))", "< 0 ))"),
                         ("(( ${#SOAK_NOTE} < 20 ))", "(( ${#SOAK_NOTE} < 0 ))"),
                         ("publish_system.py --promote", "publish_system.py --promote --build-id x"),
                         ("PROMOTE_SIGNATURE_B64: ${{ inputs.promote_signature }}", "PROMOTE_SIGNATURE_B64: abc"),
                         ("PROMOTE_DOCUMENT_B64: ${{ inputs.promote_document }}", "PROMOTE_DOCUMENT_B64: ${{ vars.X }}"),
                         ("jobs:\n", "jobs:\n  other:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: echo\n")):
            self.assertIn(old, promote)
            self.assertTrue(workflow_lint.lint(promote.replace(old, new, 1), promote=True), new)
        # No other workflow may name the promotion, the devel channel or the promote role.
        for name in ("v2-build.yml", "v2-publish-system.yml", "v2-publish-optional.yml", "v2-publish.yml"):
            text = (WORKFLOWS / name).read_text(encoding="utf-8")
            for extra in ("      - run: python3 scripts/ci/publish_system.py --promote\n",
                          "      - run: python3 scripts/ci/publish_system.py --channel devel\n",
                          "      - run: echo v2/channels/devel.json\n",
                          "      - run: echo v2-promote-writer\n"):
                self.assertTrue(any("devel channel" in problem for problem in
                                    workflow_lint.lint(text + extra, build=name == "v2-build.yml", publish=name != "v2-build.yml")), (name, extra))
        # The build publishes to the test channel only: the publisher is called without a channel argument.
        self.assertNotIn("channel", (WORKFLOWS / "v2-publish-system.yml").read_text(encoding="utf-8").split("python3 -B scripts")[1])

    def test_publication_is_asked_for_and_follows_the_smoke_tests(self):
        build = (WORKFLOWS / "v2-build.yml").read_text(encoding="utf-8")
        call = workflow_lint.CALL_CONDITION + "\n"
        every = "[check, gate-base, base, gate-packages, packages, sign, gate-image, image, gate-cloud, cloud]"
        optional = workflow_lint.ALL_PASSED + " && inputs.publish_optional\n    needs: " + every
        self.assertEqual(1, build.count(call))
        self.assertEqual(1, build.count(optional))
        self.assertEqual(3, build.count("id-token"))
        mutations = [(call, call.replace("&& inputs.publish", "&& inputs.upload_iso")),
                     # The downloads wait for both package publishers.
                     (call, call.replace(" && " + workflow_lint.passed("publish-system"), "")),
                     ("needs: [check, image, cloud, publish-optional, publish-system]", "needs: [check, image, cloud]"),
                     ("    uses: ./.github/workflows/v2-publish-optional.yml\n", "    uses: ./.github/workflows/other.yml\n"),
                     ("    uses: ./.github/workflows/v2-publish-system.yml\n", "    uses: ./.github/workflows/other.yml\n"),
                     ("needs: " + every[:-1] + ", publish-optional]", "needs: [check, sign, publish-optional]"),
                     ("    uses: ./.github/workflows/v2-publish.yml\n", "    uses: ./.github/workflows/other.yml\n"),
                     ("  gate-cloud:\n", "  gate-cloud:\n    permissions:\n      id-token: write\n")]
        # All or nothing: dropping a job from the package publishers, its result test or its success rule is refused.
        for job in workflow_lint.EVERY_JOB:
            mutations.append((optional, optional.replace(f" && {workflow_lint.passed(job)}", "", 1)))
            mutations.append((optional, optional.replace(f"{job}, ", "", 1)))
        mutations += [(optional, optional.replace("&& needs.sign.result == 'success'", "")),
                      (optional, optional.replace("&& !cancelled()", "")),
                      (optional, optional.replace(" && inputs.publish_optional", " && inputs.publish_optional && !inputs.nightly")),
                      (workflow_lint.ALL_PASSED + " && inputs.publish_system",
                       workflow_lint.ALL_PASSED.replace(" && needs.check.result == 'success'", "") + " && inputs.publish_system")]
        for old, new in mutations:
            self.assertIn(old, build)
            self.assertTrue(workflow_lint.lint(build.replace(old, new, 1), build=True), new)
        # The image no longer waits for the publication: the smoke tests never need pkg2.
        self.assertIn("    needs: sign\n    if: github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main' && !cancelled() && !inputs.optional_only", build)
        inputs = build.split("\npermissions:")[0]
        # The package repositories are published by every run, images and downloads only on request.
        self.assertEqual([], workflow_lint.input_defaults(build.splitlines()))
        for name, wrong in (("publish_optional", "false"), ("publish_system", "false"), ("publish", "true"),
                            ("upload_iso", "true"), ("cloud_images", "true")):
            right = "true" if wrong == "false" else "false"
            found = re.search(rf"      {name}:\n        description: [^\n]+\n        type: boolean\n        default: {right}", build)
            self.assertTrue(found, name)
            changed = build.replace(found[0], found[0][:-len(right)] + wrong, 1)
            self.assertTrue(any(name in problem for problem in workflow_lint.lint(changed, build=True)), name)
        removed = re.sub(r"(      publish_system:\n(?:        [^\n]+\n)*?)        default: true\n", r"\1", build, count=1)
        self.assertNotEqual(build, removed)
        self.assertTrue(any("publish_system" in problem for problem in workflow_lint.lint(removed, build=True)))
        # Nightly runs publish their images too (v2-nightly.yml sets publish=true).
        self.assertNotIn("!inputs.nightly", build)
        self.assertRegex(inputs, r"publish:\n        description: [^\n]+\n        type: boolean\n        default: false")
        # GitHub workflow_dispatch accepts up to 25 inputs.
        self.assertLessEqual(len(re.findall(r"^      [a-z_]+:$", inputs, re.M)), 25)

    def test_the_nightly_start_only_builds_and_publishes_after_a_change(self):
        nightly = (WORKFLOWS / "v2-nightly.yml").read_text(encoding="utf-8")
        self.assertEqual([], workflow_lint.lint(nightly, nightly=True))
        self.assertTrue(workflow_lint.lint(nightly), "actions and issues need the nightly rules")
        for old, new in (("  schedule:\n", "  workflow_dispatch:\n  schedule:\n"),
                         (" && vars.V2_NIGHTLY_ENABLED == 'true'", ""),
                         (" && needs.check.outputs.changed == 'true'", ""),
                         ("-f nightly=true -f cloud_images=true -f publish=true", "-f nightly=true"),
                         ("-f publish=true -f line", "-f publish=true -f security=true -f line"),
                         ("nightly.py compare", "nightly.py digest"),
                         ("  issues: write\n", "  issues: write\n  contents: write\n"),
                         ("      - name: Open an issue\n", "      - run: git push origin HEAD\n      - name: Open an issue\n")):
            self.assertIn(old, nightly)
            self.assertTrue(workflow_lint.lint(nightly.replace(old, new, 1), nightly=True), new)

    def test_the_dispatcher_may_only_start_runs(self):
        text = CLEAN.replace("contents: read", "contents: read\n  actions: write")
        self.assertRefused(text)
        self.assertEqual([], workflow_lint.lint(text, dispatcher=True))


class Layout(unittest.TestCase):
    def test_repository_and_workspace_paths_are_the_inverse_of_each_other(self):
        for path in ("freesense/src/etc/rc", "freesense-native/sysinfo/a.c", "freesense-os-base/build/build",
                     "tools/check.py", "planning/ledger.md", "AGENTS.md", ".gitattributes",
                     "freesense-system-ports/security/x/Makefile", "freesense-packages/Mk/a.mk", "freesense.org/lib/a.js",
                     "freesense.org/.github/workflows/v2-ci.yml", "freesense-docs/.github/workflows/v2-ci.yml"):
            repository, inner = assemble.to_repository(path)
            self.assertEqual(path, assemble.to_workspace(repository, inner), path)

    def test_split_repositories(self):
        self.assertEqual(("freesense", "native/sysinfo/a.c"), assemble.to_repository("freesense-native/sysinfo/a.c"))
        self.assertEqual(("freesense-os-base", "workspace/tools/check.py"), assemble.to_repository("tools/check.py"))
        self.assertEqual(("freesense.org", "v2/lib/a.js"), assemble.to_repository("freesense.org/lib/a.js"))
        # A website repository's own pages stay out of the workspace.
        self.assertIsNone(assemble.to_workspace("freesense.org", "src/pages/index.astro"))


def job(name: str, label: str = "ubuntu-24.04", status: str = "completed") -> dict:
    return {"name": name, "labels": [label], "status": status}


def run_of(workflow: str, *jobs: dict, status: str = "in_progress") -> dict:
    return {"path": f".github/workflows/{workflow}", "status": status, "run_number": 1, "id": 1, "jobs": list(jobs)}


def on_runner(status: str = "queued", workflow: str = "stable.yml") -> dict:
    return run_of(workflow, job("system / multiarch / parts (full, 0) / build", "build-runner", status))


class SharedRunner(unittest.TestCase):
    def assertBlocks(self, expected: bool, run: dict, upcoming: bool = True):
        self.assertEqual(expected, bool(runner.blocking([run], upcoming)), run)

    def test_a_job_for_the_runner_blocks_whatever_its_workflow(self):
        for workflow in ("development-multiarch.yml", "stable.yml", "release.yml", "pin.yml", "something-new.yml"):
            for status in ("queued", "in_progress", "waiting"):
                self.assertBlocks(True, on_runner(status, workflow))
                self.assertBlocks(True, on_runner(status, workflow), upcoming=False)

    def test_hosted_1x_workflows_never_block(self):
        # Every job of these runs on GitHub's runners (the workflow files of main).
        for workflow in ("pin.yml", "pin-mirrors.yml", "retention.yml", "stable-refresh.yml", "mirror.yml", "observe.yml",
                         "ci.yml", "broker.yml", "testing.yml", "development-multiarch-publish.yml", "something-new.yml"):
            for status in ("queued", "in_progress"):
                run = run_of(workflow, job("evaluate", "ubuntu-24.04", status), job("arm", "ubuntu-24.04-arm", status))
                self.assertBlocks(False, run)
                self.assertBlocks(False, run_of(workflow, status=status))

    def test_builds_not_yet_started_block_the_start_but_do_not_stop_a_build(self):
        planning = run_of("development-multiarch.yml", job("readiness"), job("prepare", status="in_progress"))
        between_parts = run_of("development-multiarch.yml",
                               job("system_amd64 / multiarch / parts (full, 0) / build", "build-runner"))
        awaiting_approval = run_of("stable.yml", job("approve", status="waiting"), status="waiting")
        just_queued = run_of("release.yml", status="queued")
        for run in (planning, between_parts, awaiting_approval, just_queued):
            self.assertBlocks(True, run)
            self.assertBlocks(False, run, upcoming=False)

    def test_the_hosted_end_of_a_build_run_does_not_block(self):
        built = job("system_amd64 / multiarch / parts (full, 0) / build", "build-runner")
        for workflow, tail in (("development-multiarch.yml", "verify_pair"),
                               ("development-multiarch.yml", "publish_images_amd64 / publish"),
                               ("stable.yml", "queue-development"), ("release.yml", "publish-download")):
            self.assertBlocks(False, run_of(workflow, built, job(tail, status="in_progress")))

    def test_2_0_runs_and_finished_runs_are_ignored(self):
        self.assertBlocks(False, on_runner("in_progress", "v2-build.yml"))
        self.assertBlocks(False, run_of("stable.yml", status="completed"))

    def test_the_jobs_of_every_unfinished_run_are_read(self):
        def fetch(path: str) -> dict:
            if "/jobs?" in path:
                page = int(path.rsplit("=", 1)[1])
                return {"jobs": [job("a")] * 100 if page == 1 else [job("b", "build-runner", "queued")]}
            if "status=queued" in path:
                return {"workflow_runs": [{"id": 7, "path": ".github/workflows/pin.yml", "status": "queued"},
                                          {"id": 8, "path": ".github/workflows/v2-build.yml", "status": "queued"}]}
            return {"workflow_runs": []}

        runs = runner.read_runs(fetch)
        self.assertEqual([7], [run["id"] for run in runs])
        self.assertEqual(101, len(runs[0]["jobs"]))
        self.assertBlocks(True, runs[0])

    def test_the_runs_of_the_repository_with_priority_are_read_too(self):
        asked = []

        def fetch(path: str, repository: str | None = None) -> dict:
            asked.append(repository)
            if "/jobs?" in path:
                return {"jobs": [job("build", "build-runner", "queued")]}
            if "status=queued" in path:
                return {"workflow_runs": [{"id": 5 if repository else 6, "path": ".github/workflows/stable.yml", "status": "queued"}]}
            return {"workflow_runs": []}

        priority = runner.LINE.data["runner"]["priority_repositories"]
        self.assertEqual(["FreeSense-org/freesense-os-base"], priority)
        with unittest.mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "FreeSense-org/freesense-builder"}):
            runs = runner.read_all_runs(fetch)
        self.assertEqual({5, 6}, {run["id"] for run in runs})
        self.assertIn(priority[0], asked)
        # The repository itself is not read twice.
        asked.clear()
        with unittest.mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": priority[0]}):
            self.assertEqual({6}, {run["id"] for run in runner.read_all_runs(fetch)})
        self.assertNotIn(priority[0], asked)

    def test_the_gate_fails_closed_and_keeps_the_window(self):
        night, day = datetime(2026, 12, 1, 21, tzinfo=timezone.utc), datetime(2026, 12, 1, 9, tzinfo=timezone.utc)

        def broken():
            raise OSError("down")

        with unittest.mock.patch.dict(os.environ, {"IGNORE_WINDOW": "false"}):
            self.assertEqual([], runner.gate(night, lambda: []))
            self.assertTrue(runner.gate(day, lambda: []))
            self.assertTrue(runner.gate(night, broken))
            self.assertTrue(runner.gate(night, lambda: [on_runner()]))
        with unittest.mock.patch.dict(os.environ, {"IGNORE_WINDOW": "true"}):
            self.assertEqual([], runner.gate(day, lambda: []))
            self.assertTrue(runner.gate(day, lambda: [on_runner()]))
        self.assertEqual(datetime(2026, 12, 2, 6, tzinfo=timezone.utc), runner.deadline(night))

    @unittest.skipIf(os.name == "nt", "process groups")
    def test_a_running_build_is_stopped_for_1x_and_gets_no_token(self):
        command = [sys.executable, "-c", "import os,sys,time; sys.exit(9) if 'GH_TOKEN' in os.environ else time.sleep(60)"]
        with unittest.mock.patch.dict(os.environ, {"GH_TOKEN": "x", "IGNORE_WINDOW": "true"}):
            self.assertEqual(runner.YIELDED, runner.watch(command, lambda: [on_runner()], poll=0.5))
            self.assertEqual(3, runner.watch([sys.executable, "-c", "raise SystemExit(3)"], lambda: [], poll=0.1))

    def test_kept_data_stays_inside_the_quota(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "freesense2"
            for number in range(5):
                folder = home / "results" / f"build{number}"
                folder.mkdir(parents=True)
                os.utime(folder, (number, number))
            (home / "work/cache/distfiles").mkdir(parents=True)
            (home / "disk").mkdir()
            (home / "disk/work.qcow2").write_bytes(b"x")
            sizes = lambda path: 100 if path == home and (home / "work/cache/distfiles").exists() else 1
            removed = runner.hold_quota(home, quota=10, disk_limit=10, size=sizes)
            self.assertEqual(["results/build1", "results/build0", "work/cache/distfiles"], removed)
            self.assertTrue((home / "disk/work.qcow2").exists())
            self.assertIn("disk/work.qcow2", runner.hold_quota(home, quota=10**9, disk_limit=0, size=lambda path: 1))

    def test_only_machines_under_the_2_0_folder_are_seen(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, home = Path(tmp) / "proc", Path("/home/runner/freesense2")
            for number, disk in ((10, f"{home}/work/vm/system.qcow2"), (11, "/home/runner/_work/_temp/other-build.x/w.qcow2")):
                (proc / str(number)).mkdir(parents=True)
                (proc / str(number) / "cmdline").write_bytes(f"qemu-system-x86_64\0-drive\0file={disk}\0".encode())
            self.assertEqual([10], runner.virtual_machines(home, proc))


class Changes(unittest.TestCase):
    def test_notes_and_rules(self):
        self.assertEqual("WebUI: a new page for something", commit_messages.note_line("WebUI: a new page for something"))
        self.assertIsNone(commit_messages.note_line("Build: internal work on scripts"))
        self.assertIsNone(commit_messages.note_line("WebUI: internal rework\n\nRelease-Note: skip"))
        self.assertEqual([], commit_messages.problems("Firewall: keep the rule order"))
        self.assertTrue(commit_messages.problems("fixed stuff"))

    def test_change_list_between_two_builds(self):
        with tempfile.TemporaryDirectory() as tmp:
            repository = Path(tmp) / "freesense"
            repository.mkdir()

            def git(*arguments: str) -> str:
                return subprocess.run(["git", "-C", str(repository), "-c", "user.name=Test", "-c", "user.email=test@example.test",
                                       "-c", "commit.gpgsign=false", *arguments], check=True, capture_output=True,
                                      text=True).stdout.strip()

            git("init", "-q")
            git("commit", "-q", "--allow-empty", "-m", "WebUI: the first thing here")
            before = git("rev-parse", "HEAD")
            git("commit", "-q", "--allow-empty", "-m", "Firewall: the second thing here")
            current = change_list.record({"freesense": repository}, "2.0.0-dev.2")
            text = change_list.change_list(Path(tmp), current, {"build_id": "2.0.0-dev.1", "repositories": {"freesense": before}})
            self.assertIn("- Firewall: the second thing here", text)
            self.assertNotIn("the first thing", text)


class Stages(unittest.TestCase):
    def test_jobs_follow_the_driver(self):
        self.assertEqual({"base_stage": "source", "repo_stage": "", "complete": "false"}, driver_stages.plan(("check", "source")))
        full = ("check", "source", "base", "deps", "freesense", "repo", "iso", "smoke")
        self.assertEqual({"base_stage": "base", "repo_stage": "repo", "complete": "true"}, driver_stages.plan(full))

    def test_the_driver_in_the_tree_can_be_read(self):
        self.assertIn("check", driver_stages.stages_of(COMPONENT / "build/build"))

    def test_pin_report_changes_nothing(self):
        lock = {"freebsd_source": {"url": "u", "commit": "a" * 40}, "builder_image": {"url": "https://example.test/image"},
                "freebsd_base": {"repository": "https://example.test/base_weekly"}}
        lines = pin_report.report(lock, head=lambda url: "b" * 40, available=lambda url: url.endswith("/image"))
        self.assertIn("newer", "\n".join(lines))
        self.assertIn("| builder image | image | reachable |", lines)
        self.assertIn("| FreeBSD base package catalogue | packagesite.pkg | unreachable: check the upstream or the local mirror |", lines)


if __name__ == "__main__":
    unittest.main()
