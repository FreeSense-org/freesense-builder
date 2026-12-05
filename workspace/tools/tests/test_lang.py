"""tools/lang.py: the catalogue rules (mirrors FreeSense\\Language\\Catalogue), the code-text extraction, the freeze and the shipped files."""
# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.dont_write_bytecode = True
import lang  # noqa: E402
import lang_extract  # noqa: E402

META = {"code": "de_DE", "tag": "de-DE", "name": "German", "native": "Deutsch", "plural": "one_other", "version": 1}


def verdict(entries=None, meta=META):
    text = json.dumps({"_meta": meta, **(entries or {})})
    return lang.validate_text(text)[1]


class RulesTest(unittest.TestCase):
    def test_valid_file(self):
        self.assertEqual([], verdict({"Save": "Speichern", "Hi {name}": "Hallo {name}", "{count} x": {"one": "{count} y", "other": "{count} z"}}))
        # A plural form for one item may say it in words and leave {count} out; "other" must carry it.
        self.assertEqual([], verdict({"Every {count} minutes": {"one": "Every minute", "other": "Every {count} minutes"}}))
        self.assertEqual([], verdict(meta={**META, "status": "machine"}))
        self.assertTrue(verdict(meta={**META, "status": "draft"}))

    def test_meta_rules(self):
        for field, value in [("code", "de"), ("code", "DE_de"), ("tag", "de_DE"), ("name", ""), ("native", 7), ("plural", "many"), ("version", 2), ("version", True)]:
            self.assertTrue(verdict(meta={**META, field: value}), (field, value))
        self.assertTrue(verdict(meta={**META, "extra": 1}))
        self.assertTrue(lang.validate_text('{"Save": "x"}')[1])

    def test_entry_rules(self):
        for entries in [{"": "x"}, {"k" * 2001: "x"}, {"a\u0001": "x"}, {"Save": "a\nb"}, {"Save": ""}, {"Save": 5}, {"Save": None}, {"Save": {}},
                        {"Save": {"one": "x"}}, {"Save": {"other": "x", "several": "y"}}, {"Hi {name}": "Hallo"}, {"Hi": "Hallo {name}"},
                        {"Hi {name}": "Hallo {user}"}, {"{count} x": {"one": "{count} y", "other": "z"}},
                        {"{count} x": {"one": "{n} y", "other": "{count} z"}}]:
            self.assertTrue(verdict(entries), entries)

    def test_file_rules(self):
        self.assertTrue(lang.validate_text('{"_meta":')[1])
        self.assertTrue(lang.validate_text("[]")[1])
        self.assertTrue(lang.validate_text('{"_meta": %s, "a": "x", "a": "y"}' % json.dumps(META))[1])
        self.assertTrue(lang.validate_text(" " * (lang.MAX_BYTES + 1))[1])

    def test_file_name_must_match_code(self):
        with tempfile.TemporaryDirectory() as folder:
            core = Path(folder) / "core"
            core.mkdir()
            (core / "de_DE.json").write_text(json.dumps({"_meta": META}), encoding="utf-8")
            (core / "fr_FR.json").write_text(json.dumps({"_meta": META}), encoding="utf-8")
            self.assertEqual([], lang.validate_file(core / "de_DE.json"))
            self.assertTrue(lang.validate_file(core / "fr_FR.json"))

    def test_owner_clash_is_reported(self):
        with tempfile.TemporaryDirectory() as folder:
            for owner, text in (("core", "Core"), ("fleet", "Fleet")):
                (Path(folder) / owner).mkdir()
                (Path(folder) / owner / "de_DE.json").write_text(json.dumps({"_meta": META, "Save": text}), encoding="utf-8")
            self.assertEqual(1, lang.check([Path(folder)]))


class ShippedFilesTest(unittest.TestCase):
    def test_shipped_core_files_are_valid(self):
        self.assertEqual(0, lang.check([lang.CORE_DIR.parent]))

    def test_shipped_package_files_are_valid_and_cover_their_manifests(self):
        # Core and every Optional Package: valid files, no clash with core, every manifest text has an entry.
        self.assertGreater(len(lang.search_paths()), 15)
        self.assertEqual(0, lang.check(lang.search_paths()))

    def test_package_ids_follow_the_port_name(self):
        for port, expected in [("FreeSense-pkg-Status_Traffic_Totals", "status-traffic-totals"), ("FreeSense-pkg-Fleet", "fleet"),
                               ("FreeSense-pkg-mDNS-Bridge", "mdns-bridge"), ("FreeSense-pkg-node_exporter", "node-exporter")]:
            self.assertEqual(expected, lang.package_id(Path(port)))

    def test_a_package_file_in_the_wrong_directory_or_missing_manifest_text_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            port = Path(folder) / "freesense-packages/net/FreeSense-pkg-Demo_Port"
            (port / lang.MANIFEST_PATH).mkdir(parents=True)
            (port / lang.MANIFEST_PATH / "demo.json").write_text(json.dumps({"id": "demo", "title": "Demo page", "operations": {"save": {"label": "Save demo"}}}), encoding="utf-8")
            self.assertEqual({"Demo page", "Save demo"}, lang.manifest_texts(port))
            original = lang.PACKAGES
            lang.PACKAGES = Path(folder) / "freesense-packages"
            try:
                wrong = port / lang.LANG_PATH / "other"
                wrong.mkdir(parents=True)
                (wrong / "de_DE.json").write_text(json.dumps({"_meta": META, "Demo page": "Demo-Seite"}), encoding="utf-8")
                self.assertTrue(any("belongs in the lang directory demo-port" in problem for problem in lang.validate_file(wrong / "de_DE.json")))
                right = port / lang.LANG_PATH / "demo-port"
                right.mkdir()
                (right / "de_DE.json").write_text(json.dumps({"_meta": META, "Demo page": "Demo-Seite"}), encoding="utf-8")
                self.assertEqual([], lang.validate_file(right / "de_DE.json"))
                self.assertEqual({"Save demo"}, lang.uncovered_manifest_texts(right / "de_DE.json", json.loads((right / "de_DE.json").read_text(encoding="utf-8"))))
            finally:
                lang.PACKAGES = original

    def test_console_texts_are_extracted_and_every_core_language_covers_them(self):
        keys = lang.console_keys()
        self.assertGreater(len(keys), 300)
        self.assertIn("Type {word} to continue. Anything else cancels.", keys)
        self.assertIn("Factory reset", keys)  # a menu name
        self.assertNotIn("Starting the system", keys)  # BootProgress never uses the language code
        for code in ("de_DE", "da_DK"):
            entries = json.loads((lang.CORE_DIR / f"{code}.json").read_text(encoding="utf-8"))
            self.assertEqual([], lang.console_problems(code, entries), code)

    def test_a_console_translation_must_keep_typed_words_and_terms(self):
        keys = lang.console_keys()
        sample = next(key for key in sorted(keys) if " NIC " in key)
        broken = {key: key for key in keys}
        broken[sample] = sample.replace("NIC", "Netzwerkkarten")
        self.assertEqual(1, len([p for p in lang.console_problems("de_DE", broken) if "loses NIC" in p]))
        self.assertEqual(len(keys), len([p for p in lang.console_problems("de_DE", {}) if "has no entry" in p]))
        # A label that is translated on purpose is not a typed word.
        self.assertEqual([], [p for p in lang.console_problems("de_DE", {**broken, sample: sample}) if "WARNING" in p])

    def test_the_shipped_languages_have_every_text_of_the_code(self):
        # The freeze: a user-visible English text of the code without a catalogue entry fails the check.
        self.assertEqual({}, lang.freeze_problems())
        self.assertEqual(["da_DK", "de_DE"], lang.core_codes())


class CodeTextTest(unittest.TestCase):
    def keys(self, source, name="Demo.php"):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            target = root / "freesense/src/usr/local/FreeSense/lib" / name
            target.parent.mkdir(parents=True)
            target.write_text(source, encoding="utf-8")
            assets = root / "freesense/src/usr/local/www/assets/demo"
            assets.mkdir(parents=True)
            (assets / "page.js").write_text("message('Plain text.'); translated('A {name} here', {name: 1}); message('Part ' + x); panel('Settings'); card('status');", encoding="utf-8")
            return lang_extract.code_texts(root)

    def test_php_messages_become_catalogue_keys(self):
        found = self.keys("""<?php
throw new InvalidField('name', 'Enter a name.');
throw new InvalidField('zone', "Zone [$name] already exists.");
throw new InvalidField('count', 'At most ' . self::MAX . ' zones are supported.');
throw new FormError(409, 'conflict', sprintf('Roll number %d exists.', $number));
return ManagementResponse::error(404, 'not_found', 'Nothing here.');
return ['message' => 'Saved the settings.', 'other' => 'x'];
throw new InvalidField('x', $dynamic);
throw new InvalidField('x', $flag ? 'A' : 'B');
throw new RuntimeException('Internal failure.');
""")
        self.assertEqual({"Enter a name.", "Zone [{name}] already exists.", "At most {max} zones are supported.", "Roll number {number} exists.",
                          "Nothing here.", "Saved the settings.", "Plain text.", "A {name} here", "Settings"}, set(found))

    def test_a_missing_text_is_found_and_added_to_the_right_owner(self):
        texts = {"Totally new sentence for the freeze.": {("core", "A.php")}, "Another {name} one.": {("fleet", "B.php")}}
        lacking = lang.missing_texts("de_DE", texts)
        self.assertEqual(set(texts), set(lacking))
        self.assertEqual("core", lang.target_owner(lacking["Totally new sentence for the freeze."]))
        self.assertEqual("fleet", lang.target_owner(lacking["Another {name} one."]))
        self.assertEqual("core", lang.target_owner({("fleet", "a.js"), ("bind", "b.js")}))
        # Names of placeholders do not matter, only the shape of the sentence.
        sample = min(key for key in lang.owner_keys("de_DE")["core"] if "{" in key)
        renamed = lang.PLACEHOLDER.sub("{other_name}", sample)
        self.assertEqual({}, lang.missing_texts("de_DE", {renamed: {("core", "A.php")}}))


if __name__ == "__main__":
    unittest.main()
