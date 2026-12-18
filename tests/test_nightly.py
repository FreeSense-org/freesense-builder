"""The nightly start's source comparison (scripts/ci/nightly.py) against a fake download host. No network."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0

import io
import json
from pathlib import Path
import sys
import unittest
import urllib.error

CI = Path(__file__).resolve().parents[1] / "scripts/ci"
sys.dont_write_bytecode = True
sys.path.insert(0, str(CI))
import nightly  # noqa: E402

HEADS = {name: str(number) * 40 for number, name in enumerate(nightly.REPOSITORIES, 1)}


def host(document=None, status=200):
    def get():
        if status != 200:
            raise urllib.error.HTTPError(nightly.LATEST, status, "error", {}, io.BytesIO(b""))
        return json.dumps(document).encode()
    return get


class CompareTests(unittest.TestCase):
    def test_unchanged_sources_skip_the_build(self):
        changed, reason = nightly.compare(HEADS, get=host({"build_id": "2.0.0-dev.20261218.20", "sources": dict(HEADS)}))
        self.assertFalse(changed)
        self.assertIn("2.0.0-dev.20261218.20", reason)

    def test_a_new_commit_in_any_repository_builds(self):
        for name in nightly.REPOSITORIES:
            published = {**HEADS, name: "f" * 40}
            changed, reason = nightly.compare(HEADS, get=host({"build_id": "2.0.0-dev.20261218.20", "sources": published}))
            self.assertTrue(changed, name)
            self.assertIn(name, reason)

    def test_no_pointer_or_no_sources_builds_and_force_always_builds(self):
        self.assertTrue(nightly.compare(HEADS, get=host(status=404))[0])
        self.assertTrue(nightly.compare(HEADS, get=host({"build_id": "2.0.0-dev.20261206.14"}))[0])
        self.assertEqual((True, "forced"), nightly.compare(HEADS, force=True, get=host(status=500)))

    def test_other_failures_and_missing_heads_stop_the_check(self):
        with self.assertRaises(urllib.error.HTTPError):
            nightly.compare(HEADS, get=host(status=503))
        with self.assertRaisesRegex(ValueError, "freesense-builder"):
            nightly.compare({**HEADS, "freesense-builder": ""}, get=host(status=404))


if __name__ == "__main__":
    unittest.main()
