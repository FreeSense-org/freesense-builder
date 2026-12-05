"""The weekly job: upstream package digest, comparison with the released one, run lookup, record-layer, and its workflow rules."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

from trust_fixtures import openssl_key, pkg_key_files
import sign_release
import trust
import weekly
import workflow_lint

COMPONENT = Path(__file__).resolve().parents[1]
WORKFLOWS = COMPONENT / ".github/workflows"
NOW = datetime(2026, 12, 6, 22, 0, tzinfo=timezone.utc)
RELEASE = "2.0.0-dev.20261203.1"


def packages(version="1.0", sum_="s1"):
    return {"packages": [{"name": "php86", "version": version, "sum": sum_, "origin": "lang/php86"},
                         {"name": "nginx", "version": "1.28", "sum": "n1", "origin": "www/nginx"}]}


class DigestTests(unittest.TestCase):
    def test_the_digest_follows_version_and_checksum_not_order_or_origin(self):
        base = weekly.deps_digest(packages())
        self.assertEqual(base, weekly.deps_digest({"packages": list(reversed(packages()["packages"]))}))
        self.assertNotEqual(base, weekly.deps_digest(packages(version="1.1")))
        self.assertNotEqual(base, weekly.deps_digest(packages(sum_="s2")))
        with self.assertRaises(trust.TrustError):
            weekly.deps_digest({"packages": []})


class CompareTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.dir = Path(work.name)
        self.root_path, root_public = openssl_key(self.dir, "root")
        private, public = pkg_key_files(b"w" * 32)
        self.signing = trust.PkgKey(private)
        promote_path, promote_public = openssl_key(self.dir, "promote")
        self.document = trust.build_root(1, NOW + timedelta(days=100), [trust.key_entry("signing", self.signing.public),
                                                                         trust.key_entry("promote", promote_public)])
        root = trust.canonical(self.document)
        self.files = {"v2/trust/root.json": root, "v2/trust/root.json.sig": trust.encode_signature(trust.sign_with_pem(self.root_path, root))}
        (self.dir / "root.pub").write_text(trust.pem_public(root_public), encoding="ascii")
        patcher = patch.object(weekly, "COMPONENT", self.dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.dir / "keys").mkdir()
        (self.dir / "keys/freesense-2.0-root.pub").write_text(trust.pem_public(root_public), encoding="ascii")

    def release(self, deps):
        manifest = {"schema": trust.RELEASE_SCHEMA, "id": RELEASE, "created": trust.stamp(NOW), "minimum_updater": "2.0.0",
                    "reboot_required": False, "security": True, "sources": {"deps_digest": deps} if deps else {}}
        for layer in trust.LAYERS:
            manifest[layer] = {"digest": "a" * 64, "url": f"https://pkg2.freesense.org/v2/{layer}/{'a' * 64}/amd64/"}
        data = trust.canonical(manifest)
        channel = trust.canonical(trust.build_channel("test", 1, NOW, RELEASE, trust.sha256_hex(data)))
        self.files.update({f"v2/releases/{RELEASE}.json": data, f"v2/releases/{RELEASE}.json.sig": trust.encode_signature(self.signing.sign(data)),
                           "v2/channels/test.json": channel, "v2/channels/test.json.sig": trust.encode_signature(self.signing.sign(channel))})

    def get(self, key):
        if key not in self.files:
            raise urllib.error.HTTPError(key, 404, "missing", {}, None)
        return self.files[key]

    def test_unchanged_changed_missing_and_forced(self):
        self.release(weekly.deps_digest(packages()))
        self.assertEqual((False, "the upstream package set is unchanged"), weekly.compare(packages(), get=self.get, now=NOW))
        changed, reason = weekly.compare(packages(sum_="s2"), get=self.get, now=NOW)
        self.assertTrue(changed and "changed" in reason)
        self.assertEqual((True, "forced"), weekly.compare(packages(), True, self.get, NOW))
        self.release(None)
        self.assertTrue(weekly.compare(packages(), get=self.get, now=NOW)[0])
        self.files.pop("v2/channels/test.json")
        self.assertTrue(weekly.compare(packages(), get=self.get, now=NOW)[0])

    def test_the_previous_manifest_is_written_only_after_every_check(self):
        (self.dir / "trust").mkdir()
        (self.dir / "trust/root.json").write_bytes(self.files["v2/trust/root.json"])
        (self.dir / "trust/root.json.sig").write_bytes(self.files["v2/trust/root.json.sig"])
        out = self.dir / "previous.json"
        with patch.object(sign_release, "COMPONENT", self.dir):
            self.assertFalse(sign_release.previous_release(out, self.get, NOW))
            self.release(weekly.deps_digest(packages()))
            self.assertTrue(sign_release.previous_release(out, self.get, NOW))
            self.assertEqual(self.files[f"v2/releases/{RELEASE}.json"], out.read_bytes())
            out.unlink()
            self.files[f"v2/releases/{RELEASE}.json.sig"] = trust.encode_signature(bytes(64))
            self.assertFalse(sign_release.previous_release(out, self.get, NOW))
            self.assertFalse(out.exists())

    def test_a_forged_release_is_not_believed(self):
        self.release(weekly.deps_digest(packages()))
        self.files[f"v2/releases/{RELEASE}.json.sig"] = trust.encode_signature(bytes(64))
        with self.assertRaises(trust.TrustError):
            weekly.compare(packages(), get=self.get, now=NOW)

    def test_the_run_started_by_the_weekly_job_is_found(self):
        runs = [{"databaseId": 7, "createdAt": "2026-12-06T21:00:00Z", "event": "workflow_dispatch", "headBranch": weekly.LINE.branch},
                {"databaseId": 9, "createdAt": "2026-12-06T22:01:30Z", "event": "workflow_dispatch", "headBranch": weekly.LINE.branch},
                {"databaseId": 8, "createdAt": "2026-12-06T22:00:50Z", "event": "schedule", "headBranch": weekly.LINE.branch},
                {"databaseId": 10, "createdAt": "2026-12-06T22:02:00Z", "event": "workflow_dispatch", "headBranch": "feature"}]
        self.assertEqual("9", weekly.find_run(runs, "2026-12-06T22:00:00Z"))
        self.assertIsNone(weekly.find_run(runs[:1], "2026-12-06T22:00:00Z"))


class RecordLayerTests(unittest.TestCase):
    def test_a_layer_record_lists_its_packages(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            repository = root / "repo"
            (repository / "All").mkdir(parents=True)
            (repository / "All/a-1.pkg").write_bytes(b"a")
            (repository / "packagesite.pkg").write_bytes(b"c")
            (root / "out").mkdir()
            with self.assertRaisesRegex(ValueError, "archive"):
                sign_release.record_layer("base", repository, root / "out")
            (root / "out/base-repository.tar").write_bytes(b"tar")
            result = sign_release.record_layer("base", repository, root / "out")
            record = json.loads((root / "out/base.json").read_text())
            self.assertEqual(("FreeSense-base", ["a-1.pkg"]), (record["repository"], [p["file"] for p in record["packages"]]))
            self.assertEqual({"repository_sha256", "record_sha256"}, set(result))
            with self.assertRaises(trust.TrustError):
                sign_release.record_layer("optional", repository, root / "out")


class WeeklyWorkflowTests(unittest.TestCase):
    def text(self):
        return (WORKFLOWS / "v2-weekly.yml").read_text(encoding="utf-8")

    def test_the_workflow_and_the_main_stub_pass_the_rules(self):
        self.assertEqual([], workflow_lint.lint(self.text(), weekly=True))
        stub = (COMPONENT / "scripts/ci/stubs/v2-weekly-main.yml").read_text(encoding="utf-8")
        self.assertEqual([], workflow_lint.lint(stub, dispatcher=True))
        # Nothing starts by itself while the variable is unset.
        self.assertIn("if: vars.V2_WEEKLY_ENABLED == 'true'", stub)
        self.assertNotIn("schedule", workflow_lint.code_lines(self.text()).__str__())
        self.assertIn("Sunday 22:00", stub.replace("# ", ""))

    def test_mutations_are_refused(self):
        text = self.text()
        for old, new in (("  workflow_dispatch:\n    inputs:", "  schedule:\n    - cron: '0 22 * * 0'\n  workflow_dispatch:\n    inputs:"),
                         ("-f security=true", "-f security=false"),
                         ("gh workflow run v2-build.yml", "gh workflow run v2-promote.yml"),
                         ("    if: github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main' && needs.check.outputs.changed == 'true'\n",
                          "    if: needs.check.outputs.changed == 'true'\n"),
                         ("  contents: read\n  actions: write", "  contents: write\n  actions: write"),
                         ("jobs:\n", "jobs:\n  other:\n    environment: publish-${{ inputs.line }}\n    runs-on: ubuntu-24.04\n    steps:\n      - run: echo\n"),
                         ("python3 -B repos/freesense-os-base/scripts/ci/weekly.py compare", "echo compare")):
            self.assertIn(old, text)
            self.assertTrue(workflow_lint.lint(text.replace(old, new, 1), weekly=True), new)
        # Only the weekly workflow may write issues or start workflows.
        self.assertTrue(workflow_lint.lint(text))

    def test_the_build_takes_a_security_input_that_defaults_to_false(self):
        build = (WORKFLOWS / "v2-build.yml").read_text(encoding="utf-8")
        self.assertRegex(build, r"      security:\n        description: [^\n]+\n        type: boolean\n        default: false")
        self.assertIn('--security "${SECURITY}"', build)


if __name__ == "__main__":
    unittest.main()
