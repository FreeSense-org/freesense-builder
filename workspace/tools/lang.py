# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0
"""Language catalogues: check every catalogue file and the freeze, list and add missing texts, report coverage.

    python tools/lang.py check [PATH..]  validate catalogue files (default: core and every Optional Package's lang directory);
                                         the default run also demands every console text and every user-visible English text of
                                         the code (the freeze, see lang_extract.py) in each core language
    python tools/lang.py missing [FILE]  list the code texts without a catalogue entry (key, target owner); with FILE, write
                                         them as JSON {owner: {english: {"de_DE": "", "da_DK": ""}}} for a translator to fill
    python tools/lang.py add FILE        merge a filled JSON of that shape into the catalogue files (never replaces an entry)
    python tools/lang.py stats           entries per language and how many are still the English text

The rules are those of FreeSense\\Language\\Catalogue (lib/Language/Catalogue.php); change both together.
A catalogue is `lang/<owner>/<code>.json`: `_meta` first, then English text -> string or plural object.

Owners. `core` is the System package. An Optional Package ships `lang/<package-id>/<code>.json` in its own port
(`freesense-packages/<category>/FreeSense-pkg-<Name>/files/usr/local/share/FreeSense/lang/<package-id>/`), where the
package id is the port name without `FreeSense-pkg-`, lower case, `_` as `-` (`Status_Traffic_Totals` ->
`status-traffic-totals`). The package files are the source of truth for the package's text. Text that several packages
share, and any text a core file also uses, belongs to core (the merged catalogue lets core win, so a clash is a mistake
the check names). `check` also demands that every title, label, description and confirmation of a package's
`web-packages/*.json` has an entry in the package's own file or in core when the package ships that language.

The English text is the key and there is no complete English file: `en_US.json` only overrides wording and plural forms.
The reference for "every text is there" is therefore the set of keys of a core language (German and Danish carry all of
them); a text of the code that is in no catalogue of a language fails the check for that language.
"""

import argparse
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import lang_extract  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
CORE_DIR = ROOT / "freesense/src/usr/local/share/FreeSense/lang/core"
PACKAGES = ROOT / "freesense-packages"
LANG_PATH = "files/usr/local/share/FreeSense/lang"
MANIFEST_PATH = "files/usr/local/share/FreeSense/web-packages"
# Keys of a package manifest that hold text an operator reads.
MANIFEST_TEXT = {"title", "menuTitle", "serviceLabel", "label", "description", "confirmation"}

MAX_BYTES = 2 * 1024 * 1024
MAX_ENTRIES = 20000
MAX_KEY = 2000
MAX_VALUE = 8000
META_KEYS = ["code", "tag", "name", "native", "plural", "version"]
STATUSES = ["machine", "reviewed"]
PLURAL_RULES = ["one_other", "other", "french", "slavic"]
PLURAL_FORMS = ["zero", "one", "two", "few", "many", "other"]
CODE = re.compile(r"[a-z]{2,3}_[A-Z]{2}")
TAG = re.compile(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,3}")
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
PLACEHOLDER = re.compile(r"\{(\w+)\}", re.ASCII)
OWNER = re.compile(r"[a-z][a-z0-9-]{0,47}")


def package_id(port: Path) -> str:
    """The language owner id of an Optional Package port (FreeSense-pkg-Status_Traffic_Totals -> status-traffic-totals)."""
    name = port.name.removeprefix("FreeSense-pkg-")
    return name.lower().replace("_", "-")


def package_ports() -> list[Path]:
    return sorted(PACKAGES.glob("*/FreeSense-pkg-*"))


def search_paths() -> list[Path]:
    """The lang directories of the workspace: core, then every Optional Package that ships language files."""
    return [ROOT / "freesense/src/usr/local/share/FreeSense/lang", *(port / LANG_PATH for port in package_ports() if (port / LANG_PATH).is_dir())]


def manifest_texts(port: Path) -> set[str]:
    """The operator-readable text of the package's web-packages manifests."""
    found: set[str] = set()

    def walk(node, key=None):
        if isinstance(node, dict):
            for name, value in node.items():
                walk(value, name)
        elif isinstance(node, list):
            for value in node:
                walk(value, key)
        elif isinstance(node, str) and key in MANIFEST_TEXT and re.search(r"[A-Za-z]{2}", node):
            found.add(node)

    for file in sorted((port / MANIFEST_PATH).glob("*.json")):
        walk(json.loads(file.read_text(encoding="utf-8")))
    return found


LIB = ROOT / "freesense/src/usr/local/FreeSense/lib"
CONSOLE_SOURCES = [*sorted(p for p in (LIB / "Console").glob("*.php") if p.name != "BootProgress.php"),
                   ROOT / "freesense/src/usr/local/sbin/freesense-console"]
# Words of the interface list that the console translates through a variable: the menu names and the link states.
CONSOLE_LINK_STATES = ["active", "no carrier", "up", "down", "missing"]
PHP_STRING = r"'((?:[^'\\]|\\.)*)'"
# Words the operator types, and technical terms, must stay in every translation: ALL CAPS tokens of the English text.
TYPED_WORD = re.compile(r"\b[A-Z][A-Z0-9]+\b")
CONSOLE_LABELS = {"WARNING"}  # a label that is translated


def console_keys() -> set[str]:
    """The English texts of the PHP console: first string argument of ->t(...) and ->plural(...) in Console/* (except
    BootProgress, which never loads the language code) and the console script, the menu names and the link states."""
    found: set[str] = set()
    for source in CONSOLE_SOURCES:
        text = source.read_text(encoding="utf-8")
        found |= {re.sub(r"\\(['\\])", r"\1", m.group(1)) for m in re.finditer(r"->(?:t|plural)\(\s*" + PHP_STRING, text)}
    options = re.search(r"OPTIONS = \[(.*?)\];", (LIB / "Console/ConsoleDashboard.php").read_text(encoding="utf-8"), re.S)
    found |= {m.group(1) for m in re.finditer(PHP_STRING, options.group(1))} | set(CONSOLE_LINK_STATES)
    return found


def console_problems(code: str, entries: dict) -> list[str]:
    """What a core language file lacks for the console: missing texts, and typed words or terms that a translation changed."""
    problems = []
    for key in sorted(console_keys()):
        if key not in entries:
            problems.append(f"console text has no entry: {key[:70]!r}")
            continue
        value = entries[key]
        for form in value.values() if isinstance(value, dict) else [value]:
            lost = [word for word in TYPED_WORD.findall(key) if word not in form and word not in CONSOLE_LABELS]
            if lost:
                problems.append(f"console text loses {', '.join(lost)}: {key[:60]!r}")
    return problems


def placeholders(text: str) -> set[str]:
    return set(PLACEHOLDER.findall(text))


def pairs_without_duplicates(pairs):
    names = [name for name, _ in pairs]
    if len(set(names)) != len(names):
        raise ValueError("duplicate field names")
    return dict(pairs)


def validate_text(text: str) -> tuple[dict | None, list[str]]:
    """Return the parsed file and the list of problems (empty when the file is valid)."""
    if len(text.encode("utf-8")) > MAX_BYTES:
        return None, [f"file is larger than {MAX_BYTES} bytes"]
    try:
        data = json.loads(text, object_pairs_hook=pairs_without_duplicates)
    except ValueError as error:
        return None, [f"not valid JSON with unique names: {error}"]
    if not isinstance(data, dict):
        return None, ["the top level must be an object"]
    problems = []
    meta = data.get("_meta")
    if isinstance(meta, dict) and "status" in meta:
        meta = dict(meta)
        if meta.pop("status") not in STATUSES:
            problems.append("_meta.status must be one of " + ", ".join(STATUSES))
    if not isinstance(meta, dict) or sorted(meta) != sorted(META_KEYS):
        problems.append("_meta must hold exactly " + ", ".join(META_KEYS))
    else:
        if not isinstance(meta["code"], str) or not CODE.fullmatch(meta["code"]):
            problems.append("_meta.code must look like de_DE")
        if not isinstance(meta["tag"], str) or not TAG.fullmatch(meta["tag"]):
            problems.append("_meta.tag must be a language tag such as de-DE")
        for name in ("name", "native"):
            value = meta[name]
            if not isinstance(value, str) or not 1 <= len(value) <= 64 or CONTROL.search(value):
                problems.append(f"_meta.{name} must be 1 to 64 characters of plain text")
        if meta["plural"] not in PLURAL_RULES:
            problems.append("_meta.plural must be one of " + ", ".join(PLURAL_RULES))
        if isinstance(meta["version"], bool) or not isinstance(meta["version"], int) or meta["version"] != 1:
            problems.append("_meta.version must be 1")
    entries = [(key, value) for key, value in data.items() if key != "_meta"]
    if len(entries) > MAX_ENTRIES:
        problems.append(f"more than {MAX_ENTRIES} entries")
        return data, problems
    for key, value in entries:
        shown = key[:60]
        if not key or len(key) > MAX_KEY or CONTROL.search(key):
            problems.append(f"bad key: {shown!r}")
            continue
        if isinstance(value, dict) and (not value or "other" not in value or not set(value) <= set(PLURAL_FORMS)):
            problems.append(f"bad plural object: {shown!r}")
            continue
        for form, text in value.items() if isinstance(value, dict) else [(None, value)]:
            if not isinstance(text, str) or not text or len(text) > MAX_VALUE or CONTROL.search(text):
                problems.append(f"bad value: {shown!r}")
            elif placeholders(text) != placeholders(key) and not (
                    form not in (None, "other") and placeholders(text) == placeholders(key) - {"count"}):
                # A plural form for one item may leave {count} out ("Every minute").
                problems.append(f"placeholders differ: {shown!r}")
    return data, problems


def validate_file(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        return [f"unreadable: {error}"]
    data, problems = validate_text(text)
    if data is not None and isinstance(data.get("_meta"), dict) and data["_meta"].get("code") != path.stem:
        problems.append("the file name must be <_meta.code>.json")
    if path.parent.name != "core" and not OWNER.fullmatch(path.parent.name):
        problems.append("the owner directory name is not valid")
    port = next((parent for parent in path.parents if parent.name.startswith("FreeSense-pkg-") and parent.parent.parent == PACKAGES), None)
    if port is not None and path.parent.name != package_id(port):
        problems.append(f"a file of {port.name} belongs in the lang directory {package_id(port)}")
    return problems


def catalogue_files(paths: list[Path]) -> list[Path]:
    files = []
    for path in paths:
        files += [path] if path.is_file() else sorted(path.glob("*/*.json"))
    return files


def uncovered_manifest_texts(file: Path, data: dict) -> set[str]:
    """Manifest texts of the package that owns `file` with no entry in the file or in core of the same language."""
    port = next((parent for parent in file.parents if parent.name.startswith("FreeSense-pkg-") and parent.parent.parent == PACKAGES), None)
    if port is None:
        return set()
    core = CORE_DIR / file.name
    known = set(data) | (set(json.loads(core.read_text(encoding="utf-8"))) if core.is_file() else set())
    return manifest_texts(port) - known


def shape(key: str) -> str:
    """A key with its placeholder names removed: a sentence of the code matches a key whatever the names are called."""
    return PLACEHOLDER.sub("{}", key)


def core_codes() -> list[str]:
    return sorted(file.stem for file in CORE_DIR.glob("*.json") if file.stem != "en_US")


def owner_keys(code: str) -> dict[str, set[str]]:
    """The keys of the language per owner directory (core and each Optional Package)."""
    keys: dict[str, set[str]] = {}
    for file in catalogue_files(search_paths()):
        if file.stem == code:
            keys.setdefault(file.parent.name, set()).update(set(json.loads(file.read_text(encoding="utf-8"))) - {"_meta"})
    return keys


def language_keys(code: str) -> set[str]:
    """Every key of the language over all owners (core and the Optional Packages)."""
    return set().union(*owner_keys(code).values())


def missing_texts(code: str, texts: dict | None = None) -> dict[str, set]:
    """The user-visible English texts of the code that a catalogue of `code` lacks for a place that uses them: an entry
    must be in core, or in the file of the one package that uses the text (a text of two owners belongs in core)."""
    texts = lang_extract.code_texts(ROOT) if texts is None else texts
    owners = owner_keys(code)
    core = owners.get("core", set())
    core_shapes = {shape(key) for key in core}
    shapes = {owner: {shape(key) for key in keys} for owner, keys in owners.items()}
    lacking = {}
    for key, where in texts.items():
        for owner in {owner for owner, _ in where}:
            if key in core or shape(key) in core_shapes:
                continue
            if owner != "core" and (key in owners.get(owner, set()) or shape(key) in shapes.get(owner, set())):
                continue
            lacking[key] = where
            break
    return lacking


def freeze_problems() -> dict[str, list[str]]:
    """Per core language: the code texts it lacks. A new English text must come with its catalogue entries."""
    texts = lang_extract.code_texts(ROOT)
    problems = {}
    for code in core_codes():
        lacking = missing_texts(code, texts)
        if lacking:
            problems[code] = [f"{sorted(where)[0][1]}: {key[:80]!r}" for key, where in sorted(lacking.items())]
    return problems


def target_owner(where: set) -> str:
    """Where the entry of a text belongs: the package that alone uses it (if it ships language files), else core."""
    owners = {owner for owner, _ in where}
    if len(owners) == 1:
        owner = next(iter(owners))
        if owner != "core" and any(port_language_dir(port, owner) for port in package_ports()):
            return owner
    return "core"


def port_language_dir(port: Path, owner: str) -> Path | None:
    directory = port / LANG_PATH / owner
    return directory if package_id(port) == owner and directory.is_dir() else None


def owner_dir(owner: str) -> Path:
    if owner == "core":
        return CORE_DIR
    for port in package_ports():
        directory = port_language_dir(port, owner)
        if directory:
            return directory
    raise SystemExit(f"no language directory for owner {owner}")


def list_missing(output: Path | None) -> int:
    texts = lang_extract.code_texts(ROOT)
    codes = core_codes()
    lacking: dict[str, set] = {}
    for code in codes:
        lacking.update(missing_texts(code, texts))
    plan: dict[str, dict[str, dict[str, str]]] = {}
    for key in sorted(lacking):
        plan.setdefault(target_owner(lacking[key]), {})[key] = {code: "" for code in codes}
    for owner, entries in sorted(plan.items()):
        print(f"{owner}: {len(entries)} texts")
    if output:
        output.write_text(json.dumps(plan, ensure_ascii=False, indent="\t") + "\n", encoding="utf-8", newline="\n")
        print(f"written to {output}")
    return 0


def add_entries(source: Path) -> int:
    """Merge {owner: {english: {code: translation}}}: an empty translation or one that fails the rules is refused."""
    plan = json.loads(source.read_text(encoding="utf-8"))
    problems = 0
    for owner, entries in plan.items():
        directory = owner_dir(owner)
        for code in sorted({code for translations in entries.values() for code in translations}):
            file = directory / f"{code}.json"
            if not file.is_file():
                print(f"{owner}: no {code}.json, skipped")
                continue
            data = json.loads(file.read_text(encoding="utf-8"))
            added = 0
            for key, translations in entries.items():
                value = translations.get(code)
                if key in data or not isinstance(value, str) or not value.strip() or placeholders(value) != placeholders(key) or CONTROL.search(value):
                    if key not in data:
                        problems += 1
                        print(f"{owner}/{code}: refused {key[:70]!r}")
                    continue
                data[key] = value
                added += 1
            text = json.dumps(data, ensure_ascii=False, indent="\t") + "\n"
            _, found = validate_text(text)
            if found:
                print(f"{owner}/{code}: not written, {found[:3]}")
                return 1
            file.write_text(text, encoding="utf-8", newline="\n")
            print(f"{owner}/{code}: {added} added")
    return 1 if problems else 0


def statistics() -> int:
    texts = lang_extract.code_texts(ROOT)
    print(f"{len(texts)} user-visible texts in the code")
    for code in core_codes():
        entries: dict = {}
        for file in catalogue_files(search_paths()):
            if file.stem == code:
                entries |= {key: value for key, value in json.loads(file.read_text(encoding="utf-8")).items() if key != "_meta"}
        same = [key for key, value in entries.items() if value == key]
        lacking = missing_texts(code, texts)
        print(f"{code}: {len(entries)} entries, {len(same)} equal to the English text, {len(lacking)} code texts without an entry")
    return 0


def check(paths: list[Path], console: bool = False) -> int:
    files = catalogue_files(paths)
    failed = 0
    keys: dict[str, dict[str, set[str]]] = {}
    for file in files:
        problems = validate_file(file)
        shown = file.relative_to(ROOT) if file.is_relative_to(ROOT) else file
        if problems:
            failed += 1
            print(f"{shown}: {len(problems)} problems")
            for problem in problems[:20]:
                print("  ", problem)
        else:
            data = json.loads(file.read_text(encoding="utf-8"))
            print(f"{shown}: ok, {len(data) - 1} entries")
            keys.setdefault(file.stem, {})[file.parent.name] = set(data) - {"_meta"}
            if console and file.parent.name == "core" and file.stem != "en_US":
                missing = console_problems(file.stem, data)
                if missing:
                    failed += 1
                    print(f"{shown}: {len(missing)} console problems")
                    for problem in missing[:20]:
                        print("  ", problem)
            uncovered = uncovered_manifest_texts(file, data)
            if uncovered:
                failed += 1
                print(f"{shown}: {len(uncovered)} manifest texts have no entry, e.g. {sorted(uncovered)[0][:60]!r}")
    for code, owners in keys.items():
        names = sorted(owners)
        for index, first in enumerate(names):
            for second in names[index + 1:]:
                clash = owners[first] & owners[second]
                if clash:
                    failed += 1
                    print(f"{code}: {first} and {second} both translate {len(clash)} texts, e.g. {sorted(clash)[0][:60]!r}")
    if console:
        for code, lacking in freeze_problems().items():
            failed += 1
            print(f"{code}: {len(lacking)} user-visible texts of the code have no entry (python tools/lang.py missing), e.g.")
            for problem in lacking[:10]:
                print("  ", problem)
    print(f"{len(files)} files, {failed} with problems")
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    lister = commands.add_parser("missing", help="list the code texts without a catalogue entry")
    lister.add_argument("output", nargs="?", type=Path)
    adder = commands.add_parser("add", help="merge filled translations into the catalogue files")
    adder.add_argument("source", type=Path)
    commands.add_parser("stats", help="entries per language and untranslated counts")
    checker = commands.add_parser("check", help="validate catalogue files")
    checker.add_argument("paths", nargs="*", type=Path)
    arguments = parser.parse_args()
    if arguments.command == "missing":
        return list_missing(arguments.output)
    if arguments.command == "add":
        return add_entries(arguments.source)
    if arguments.command == "stats":
        return statistics()
    return check(arguments.paths or search_paths(), console=not arguments.paths)


if __name__ == "__main__":
    sys.exit(main())
