# Copyright (c) 2026 The FreeSense Project. SPDX-License-Identifier: Apache-2.0
"""The English texts an operator reads that the code produces: the freeze check of tools/lang.py works from this list.

What counts as user-visible text (the rules are in docs/webui/translatable-text.md):

- browser pages: the first string literal of `message(...)`, `translated(...)` and `serverMessage(...)` (a literal that
  continues with `+` is a fragment and is skipped);
- server sentences that reach a response: the message of `new InvalidField(field, message)`, `new FormError(status, code,
  message)`, `ManagementResponse::error(status, code, message)` and the `'message' => ...` field of a receipt.

The message is read as written: a string literal, a double-quoted string with `$variables`, or literals joined with `.` and
variables, or a `sprintf` call. Every variable part becomes a `{placeholder}` (snake_case), which is exactly what the
catalogue key of such a sentence looks like (Translator::message() matches a sentence with the keys that have placeholders).
A message that is built any other way (a ternary, an `implode`) cannot have a key and is not listed.

Exceptions thrown inside the domain code (RuntimeException, DomainException and the like) are not listed: most of them are
log text or reach the operator only after a form wrapped them in an InvalidField or FormError.
"""

from collections import defaultdict
from pathlib import Path
import re

BS = chr(92)
PHP_FIELD = {"InvalidField": 1, "FormError": 2, "InvalidArgumentException": 0, "PackageRefused": 0}
JS_QUOTED = r"'((?:[^'" + BS + BS + r"]|" + BS + BS + r".)*)'\s*([,)+]?)"
# message(), its aliases, and the shared components that translate their title themselves (shared/ui.js: panel, card).
JS_CALL = re.compile(r"(?<![\w.$])(?:message|translated|translatedText|serverMessage|panel|card)\(\s*" + JS_QUOTED)
PHP_CALL = re.compile(r"new " + BS + BS + r"?(InvalidField|FormError)\(|ManagementResponse::error\(|'message' => |'(?:label|title|description|help|hint|summary|detail|confirmation|placeholder|empty)' => ")
# In an Optional Package the provider's InvalidArgumentException and PackageRefused messages are shown to the operator as they are
# (ManagementRouter wraps them in a FormError); in the System they are mostly internal, so only the packages are listed.
PACKAGE_CALL = re.compile(r"new " + BS + BS + r"?(InvalidArgumentException|PackageRefused)\(")
HAS_LETTERS = re.compile(r"[A-Za-z]{2}")
PLACEHOLDER = re.compile(r"\{\w+\}")


def skip_string(source: str, index: int) -> int:
    quote = source[index]
    position = index + 1
    while source[position] != quote:
        position += 2 if source[position] == BS else 1
    return position + 1


def split_arguments(source: str, index: int) -> list[str]:
    """The top-level arguments of the call whose opening parenthesis is just before `index` (comments skipped)."""
    depth = 0
    arguments: list[str] = []
    current: list[str] = []
    size = len(source)
    while index < size:
        char = source[index]
        if char in "'\"":
            end = skip_string(source, index)
            current.append(source[index:end])
            index = end
            continue
        if source.startswith("//", index):
            index = source.find("\n", index)
            continue
        if source.startswith("/*", index):
            index = source.find("*/", index) + 2
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            if depth == 0:
                arguments.append("".join(current).strip())
                return arguments
            depth -= 1
        elif char == "," and depth == 0:
            arguments.append("".join(current).strip())
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    return arguments


def split_concatenation(expression: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    index = 0
    while index < len(expression):
        char = expression[index]
        if char in "'\"":
            end = skip_string(expression, index)
            current.append(expression[index:end])
            index = end
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        if char == "." and depth == 0 and not (expression[index - 1:index].isdigit() and expression[index + 1:index + 2].isdigit()):
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(char)
        index += 1
    parts.append("".join(current).strip())
    return parts


def placeholder_name(piece: str) -> str:
    """snake_case name for a variable part: the last identifier of the expression (`$this->label` -> label)."""
    words = [word for word in re.findall(r"[A-Za-z_]\w*", re.sub(r"'[^']*'", "", piece)) if word not in ("int", "string", "float", "strlen", "count", "this", "self", "static")]
    if not words:
        return "value"
    name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", words[-1]).lower()
    return name


def interpolate(body: str) -> str:
    return re.sub(r"\{\$[^}]*\}|\$\w+(?:->\w+|\[[^\]]*\])*", lambda found: "{" + placeholder_name(found.group(0)) + "}", body)


def unquote_single(body: str) -> str:
    return body.replace(BS + "'", "'").replace(BS + BS, BS)


def unquote_double(body: str) -> str:
    for escape, plain in ((BS + '"', '"'), (BS + "$", "$"), (BS + "n", "\n"), (BS + BS, BS)):
        body = body.replace(escape, plain)
    return body


def sprintf_key(expression: str) -> str | None:
    match = re.fullmatch(r"sprintf\((.*)\)", expression, re.S)
    if not match:
        return None
    arguments = split_arguments(match.group(1) + ")", 0)
    if not arguments or arguments[0][:1] not in "'\"":
        return None
    values = iter(arguments[1:])
    names: list[str] = []

    def fill(found):
        names.append(placeholder_name(next(values, "value")))
        return "{" + names[-1] + "}"

    return re.sub(r"%(?:\d+\$)?[sdfu]", fill, key_of(arguments[0]) or "")


def key_of(expression: str) -> str | None:
    """The catalogue key of a PHP message expression, or None when it is not a fixed sentence with variable parts."""
    expression = expression.strip()
    formatted = sprintf_key(expression)
    if formatted:
        return formatted if HAS_LETTERS.search(PLACEHOLDER.sub("", formatted)) else None
    out: list[str] = []
    fixed = False
    for piece in split_concatenation(expression):
        if len(piece) >= 2 and piece[0] == "'" and piece[-1] == "'":
            out.append(unquote_single(piece[1:-1]))
            fixed = True
        elif len(piece) >= 2 and piece[0] == '"' and piece[-1] == '"':
            out.append(interpolate(unquote_double(piece[1:-1])))
            fixed = True
        elif piece.startswith("(") and piece.endswith(")") and "?" not in piece:
            inner = key_of(piece[1:-1])
            out.append(inner if inner else "{" + placeholder_name(piece) + "}")
            fixed = fixed or bool(inner)
        else:
            out.append("{" + placeholder_name(piece) + "}")
    text = "".join(out)
    if not fixed or not HAS_LETTERS.search(PLACEHOLDER.sub("", text)):
        return None
    return text


def owner_of(path: Path, packages: Path) -> str:
    """`core`, or the package id of the Optional Package port the file belongs to."""
    if path.is_relative_to(packages):
        port = path.relative_to(packages).parts[1]
        return port.removeprefix("FreeSense-pkg-").lower().replace("_", "-")
    return "core"


def code_texts(root: Path) -> dict[str, set[tuple[str, str]]]:
    """key -> {(owner, file name)} for every user-visible English text in the code of the workspace."""
    found: dict[str, set[tuple[str, str]]] = defaultdict(set)
    packages = root / "freesense-packages"
    assets = [root / "freesense/src/usr/local/www/assets", *packages.glob("*/*/files/usr/local/www/assets")]
    for base in assets:
        for file in sorted(base.rglob("*.js")):
            if "third-party" in file.as_posix():
                continue
            for match in JS_CALL.finditer(file.read_text(encoding="utf-8")):
                if match.group(2) == "+":
                    continue
                text = unquote_single(match.group(1))
                if HAS_LETTERS.search(PLACEHOLDER.sub("", text)) and (not match.group(0).startswith(("panel", "card")) or text[:1].isupper()):
                    found[text].add((owner_of(file, packages), file.name))
    sources = [root / "freesense/src/usr/local/FreeSense", *packages.glob("*/*/files/usr/local/FreeSense")]
    for base in sources:
        for file in sorted(base.rglob("*.php")):
            source = file.read_text(encoding="utf-8")
            calls = [*PHP_CALL.finditer(source), *(PACKAGE_CALL.finditer(source) if base != sources[0] else [])]
            for match in calls:
                text = match.group(0)
                if text.startswith("'") and match.group(1) is None:
                    arguments = split_arguments(source + ")", match.end())
                    index = 0
                else:
                    arguments = split_arguments(source, match.end())
                    index = PHP_FIELD.get(match.group(1) or "", 2)
                if len(arguments) > index:
                    key = key_of(arguments[index])
                    sentence_only = text.startswith("'") and match.group(1) is None
                    if key and (not sentence_only or (not key.startswith("{") and (" " in key.strip() or re.fullmatch(r"[A-Z][a-z]+", key)))):
                        found[key].add((owner_of(file, packages), file.name))
    return found
