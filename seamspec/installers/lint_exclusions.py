"""Keep the project's linters and formatters out of SeamSpec's files (ADR-20261201-7c4e).

A locked rule test is hashed at approval, so a formatter that rewrites it makes SeamSpec refuse the next
commit as tampering, and a linter that flags it fails CI with no honest fix. `seamspec init` therefore
excludes `.seamspec` (and, for prettier, the JavaScript runners' harness folders) in every linter and
formatter the project configures, without asking: it is a condition for SeamSpec to work.

Each edit is one key or one list item, made as text so the person's file keeps its layout, comments and
order. The edited text is then parsed again (TOML, ini) and must equal the old settings plus exactly the
new exclusion; otherwise nothing is written and the item says what to add by hand. Nothing inside a
marked block of another tool (`# <name>:begin` ... `# <name>:end`) is ever edited.

Tools and the file each one actually reads (the first that configures it):
- ruff: `.ruff.toml`, `ruff.toml`, `pyproject.toml` `[tool.ruff]` → `extend-exclude`
- black: `pyproject.toml` `[tool.black]` → `extend-exclude` (a regex)
- isort: `.isort.cfg`, `pyproject.toml` `[tool.isort]`, `setup.cfg`, `tox.ini` → `extend_skip`
- flake8: `setup.cfg`, `tox.ini`, `.flake8` → `extend-exclude`
- pylint: `pylintrc`, `.pylintrc`, `pyproject.toml` `[tool.pylint.*]`, `setup.cfg`, `tox.ini` → `ignore-paths`
- pre-commit: `.pre-commit-config.yaml` → a top-level `exclude:` (only when there is none: hooks get file
  names, and ruff, black, isort and flake8 apply their own excludes only to folders they walk)
- prettier: `.prettierignore` (created when prettier is configured and the file doesn't exist)
- eslint, biome: not edited (their configs are code or JSON); `doctor` reports them.
"""

from __future__ import annotations

import configparser
import fnmatch
import json
import os
import posixpath
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import pathspec

from ..core.runners import JS_SUFFIXES
from ..core.store import atomic_write

SEAMSPEC_DIR = ".seamspec"
BLACK_PATTERN = r"^/\.seamspec/"
PYLINT_PATTERN = "(.*/)?[.]seamspec/.*"  # pylint reads it as POSIX and as Windows paths; no backslash needed
PRECOMMIT_FILES = (".pre-commit-config.yaml", ".pre-commit-config.yml")
PRETTIER_CONFIGS = (
    ".prettierrc", ".prettierrc.json", ".prettierrc.json5", ".prettierrc.yaml", ".prettierrc.yml",
    ".prettierrc.toml", ".prettierrc.js", ".prettierrc.cjs", ".prettierrc.mjs", ".prettierrc.ts",
    "prettier.config.js", "prettier.config.cjs", "prettier.config.mjs", "prettier.config.ts",
)  # fmt: skip
ESLINT_CONFIGS = (
    "eslint.config.js", "eslint.config.mjs", "eslint.config.cjs", "eslint.config.ts", "eslint.config.mts",
    "eslint.config.cts", ".eslintrc", ".eslintrc.js", ".eslintrc.cjs", ".eslintrc.json", ".eslintrc.yaml",
    ".eslintrc.yml", ".eslintignore",
)  # fmt: skip
BIOME_CONFIGS = ("biome.json", "biome.jsonc")
ONLY_IN_BLOCK = "the only place for it is inside {where}'s marked block, which SeamSpec never edits"
COMMENT = "SeamSpec: locked rule tests are hashed; a formatter must never rewrite them"


@dataclass
class Exclusion:
    """One linter or formatter, and what SeamSpec did or would do about it."""

    tool: str
    path: str  # repo-relative config file
    status: str  # added | updated | covered | manual
    line: str = ""  # added/updated: what is written; manual: what to add by hand
    why: str = ""  # manual: why SeamSpec didn't edit it


@dataclass
class Plan:
    items: list[Exclusion] = field(default_factory=list)
    texts: dict[str, str] = field(default_factory=dict)  # rel path -> new text, for added/updated items

    @property
    def changes(self) -> list[Exclusion]:
        return [i for i in self.items if i.status in ("added", "updated")]

    @property
    def problems(self) -> list[Exclusion]:
        return [i for i in self.items if i.status == "manual"]


class _Refused(Exception):
    """The edit can't be made safely; the message says why."""


# --- marked blocks of other tools ------------------------------------------------------------------

_BEGIN = re.compile(r"^[ \t]*#[ \t]*([A-Za-z0-9_.-]+):begin\b", re.MULTILINE)


def _blocks(text: str) -> list[tuple[int, int, str]]:
    """(start, end, name) of each `# <name>:begin` ... `# <name>:end` block, end included."""
    found = []
    for m in _BEGIN.finditer(text):
        end = re.compile(rf"^[ \t]*#[ \t]*{re.escape(m.group(1))}:end\b.*$", re.MULTILINE).search(text, m.end())
        found.append((m.start(), end.end() if end else len(text), m.group(1)))
    return found


def _in_block(text: str, pos: int, end: int | None = None) -> str | None:
    """The block `pos` is in, or (with `end`) one that overlaps `pos`..`end`: a list can start outside a
    block and end inside it (Copilot, PR #130)."""
    return next((name for a, b, name in _blocks(text) if a <= (pos if end is None else end) and pos <= b), None)


# --- a small TOML scanner: headers, keys and value spans, never changing anything ------------------

_BARE = r"[A-Za-z0-9_-]+"
_KEYPART = rf"(?:{_BARE}|\"[^\"\n]*\"|'[^'\n]*')"
_NAME = rf"{_KEYPART}(?:[ \t]*\.[ \t]*{_KEYPART})*"
_HEADER = re.compile(rf"^[ \t]*\[(\[)?[ \t]*({_NAME})[ \t]*\](?(1)\]|)[ \t]*(#.*)?$", re.MULTILINE)


def _dotted(name: str) -> tuple[str, ...]:
    return tuple(p[1:-1] if p[:1] in "\"'" else p for p in re.findall(_KEYPART, name))


@dataclass
class _Toml:
    text: str
    mask: str  # per character: c code, s string, m comment, h header line
    headers: list[tuple[int, int, tuple[str, ...], bool]]  # (line start, line end, name, array table)
    top: list[int]  # starts of lines at nesting depth 0, outside strings


def _scan_toml(text: str) -> _Toml:
    mask: list[str] = []
    headers: list[tuple[int, int, tuple[str, ...], bool]] = []
    top: list[int] = []
    i, n, depth, line_start = 0, len(text), 0, True
    while i < n:
        if line_start:
            line_start = False
            if depth == 0:
                top.append(i)
                j = text.find("\n", i)
                j = n if j < 0 else j
                m = _HEADER.match(text, i, j)
                if m:
                    headers.append((i, j, _dotted(m.group(2)), bool(m.group(1))))
                    mask.extend("h" * (j - i))
                    i = j
                    continue
        ch = text[i]
        if ch == "\n":
            mask.append("c")
            i += 1
            line_start = True
        elif ch == "#":
            j = text.find("\n", i)
            j = n if j < 0 else j
            mask.extend("m" * (j - i))
            i = j
        elif text.startswith(('"""', "'''"), i):
            quote = text[i : i + 3]
            j = i + 3
            while True:
                k = text.find(quote, j)
                if k < 0:
                    raise _Refused("an unterminated multi-line string")
                if quote == '"""' and _escaped(text, k):
                    j = k + 1
                    continue
                while text.startswith(quote[0], k + 3):  # up to two quotes may end the content
                    k += 1
                break
            mask.extend("s" * (k + 3 - i))
            i = k + 3
        elif ch in "\"'":
            j = i + 1
            while j < n and text[j] != "\n" and (text[j] != ch or (ch == '"' and _escaped(text, j))):
                j += 1
            if j >= n or text[j] != ch:
                raise _Refused("an unterminated string")
            mask.extend("s" * (j + 1 - i))
            i = j + 1
        else:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth = max(depth - 1, 0)
            mask.append("c")
            i += 1
    return _Toml(text, "".join(mask), headers, top)


def _escaped(text: str, at: int) -> bool:
    count, j = 0, at - 1
    while j >= 0 and text[j] == "\\":
        count, j = count + 1, j - 1
    return count % 2 == 1


def _table_range(doc: _Toml, table: tuple[str, ...]) -> tuple[int, int, int] | None:
    """(header start, body start, body end) of the table written with this exact header; () = root."""
    if not table:
        first = doc.headers[0][0] if doc.headers else len(doc.text)
        return 0, 0, first
    for at, (start, end, name, array) in enumerate(doc.headers):
        if name == table and not array:
            body_end = doc.headers[at + 1][0] if at + 1 < len(doc.headers) else len(doc.text)
            return start, min(end + 1, len(doc.text)), body_end
    return None


def _find_key(doc: _Toml, body: tuple[int, int], keys: tuple[str, ...]) -> tuple[str, int, int] | None:
    """(key as written, line start, value start) of the first of `keys` set directly in this table body."""
    names = "|".join(re.escape(k) for k in keys)
    pattern = re.compile(rf"[ \t]*(?:\"({names})\"|'({names})'|({names}))[ \t]*=[ \t]*")
    for start in doc.top:
        if body[0] <= start < body[1]:  # `top` leaves out lines inside strings and nested values
            m = pattern.match(doc.text, start)
            if m:
                return next(g for g in m.groups() if g), start, m.end()
    return None


def _value_end(doc: _Toml, start: int) -> int:
    """End (exclusive) of the value that starts at `start`: an array, or a string."""
    if doc.text[start : start + 1] == "[":
        depth = 0
        for i in range(start, len(doc.text)):
            if doc.mask[i] != "c":
                continue
            if doc.text[i] in "[{":
                depth += 1
            elif doc.text[i] in "]}":
                depth -= 1
                if depth == 0:
                    return i + 1
        raise _Refused("an unclosed array")
    if doc.mask[start : start + 1] == "s":
        i = start
        while i < len(doc.mask) and doc.mask[i] == "s":
            i += 1
        return i
    raise _Refused("a value SeamSpec doesn't edit (neither a list nor a string)")


def _toml_array_append(doc: _Toml, start: int, end: int, item: str) -> str:
    """Add `item` (a TOML literal) as the last element of the array at [start, end)."""
    text, close = doc.text, end - 1
    j = close - 1
    while j > start and (text[j].isspace() or doc.mask[j] == "m"):
        j -= 1
    multiline = "\n" in text[j:close]
    if not multiline:
        if j == start:
            return text[:close] + item + text[close:]
        sep = " " if text[j] == "," else ", "
        return text[: j + 1] + sep + item + text[j + 1 :]
    line_of_close = text.rfind("\n", 0, close) + 1
    last_line = text.rfind("\n", 0, j) + 1
    indent = re.match(r"[ \t]*", text[last_line:]).group(0) if j > start else "    "
    comma = "" if text[j] in ",[" else ","
    head = text[: j + 1] + comma + text[j + 1 : line_of_close]
    return head + f"{indent}{item},\n" + text[line_of_close:]


def _toml_string_append(doc: _Toml, start: int, end: int, raw: str) -> str:
    """Append `raw` regex text to the string at [start, end), escaped for its kind of string."""
    token = doc.text[start:end]
    quote = token[:3] if token[:3] in ('"""', "'''") else token[:1]
    literal = quote[0] == "'"
    if literal and "'" in raw:
        raise _Refused("a literal string can't hold this text")
    body = raw if literal else raw.replace("\\", "\\\\")
    content = token[len(quote) : len(token) - len(quote)]
    insert_at = end - len(quote)
    while len(quote) == 3 and doc.text[insert_at - 1] == quote[0] and insert_at - 1 > start + 2:
        insert_at -= 1  # content that ends in one or two quote characters
    verbose = len(quote) == 3 and "\n" in content.lstrip("\n")  # black reads a regex with newlines as verbose
    # Nothing to match yet (empty, or only comments): a leading `|` would add an empty alternative, which
    # matches first, at length 0, and black skips nothing on a zero-length match.
    empty = not (re.sub(r"(?m)#.*$", "", content).strip() if verbose else content)
    if verbose:
        body = ("" if content.endswith("\n") else "\n") + ("" if empty else "| ") + body + "\n"
    else:
        body = ("" if empty else "|") + body
    return doc.text[:insert_at] + body + doc.text[insert_at:]


def _toml_add_key(doc: _Toml, table: tuple[str, ...], line: str) -> tuple[str, int]:
    """Add `line` as a new key in `table`: right after its header, or as a new table at the end.
    Returns the new text and where the added text starts in it."""
    text = doc.text
    found = _table_range(doc, table)
    if found is None:
        head = text + ("" if text.endswith("\n") or not text else "\n") + ("\n" if text else "")
        return head + f"[{'.'.join(table)}]\n{line}\n", len(head)
    _, body_start, body_end = found
    if not table:  # root table: after the root keys, above the first header, its comments, and any block
        insert, moved = body_end, True
        while moved:
            moved = False
            for start, end, _name in _blocks(text):
                if start < insert <= end:
                    insert, moved = start, True
            prev = text.rfind("\n", 0, max(insert - 1, 0)) + 1
            first = prev + len(text[prev:insert]) - len(text[prev:insert].lstrip())
            if insert > 0 and doc.mask[first : first + 1] == "m":  # a comment line, not `#` inside a string
                insert, moved = prev, True
        while insert > 0 and text[:insert].endswith("\n\n"):
            insert -= 1
        if insert and not text[:insert].endswith("\n"):
            return text[:insert] + "\n" + line + "\n" + text[insert:], insert + 1
        return text[:insert] + line + "\n" + text[insert:], insert
    if body_start == len(text) and not text.endswith("\n"):
        return text + "\n" + line + "\n", len(text) + 1
    return text[:body_start] + line + "\n" + text[body_start:], body_start


def _get(data: Any, path: tuple[str, ...]) -> Any:
    for part in path:
        if not isinstance(data, dict) or part not in data:
            return None
        data = data[part]
    return data


def _with(data: dict, path: tuple[str, ...], value: Any) -> dict:
    """A deep copy of `data` with `path` set to `value`."""
    out = json.loads(json.dumps(data, default=str))
    node = out
    for part in path[:-1]:
        node = node.setdefault(part, {})
    node[path[-1]] = value
    return out


def _same(new_text: str, expected: dict) -> None:
    try:
        got = tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as exc:
        raise _Refused(f"the edit wouldn't be valid TOML ({exc})") from None
    if json.loads(json.dumps(got, default=str)) != expected:
        raise _Refused("the edit would change more than the exclusion")


@dataclass
class _TomlSpec:
    """Where one tool keeps an exclusion list (or regex) in a TOML file."""

    tables: tuple[tuple[str, ...], ...]  # the tool's settings tables; the first is used when none exists
    add_key: str  # the key SeamSpec adds
    keys: tuple[str, ...]  # spellings of that key the tool accepts
    item: str  # the list item, or the regex text to append
    regex: bool = False  # True: the value is one regex string (black), not a list


def _toml_edit(text: str, spec: _TomlSpec, root_level: bool = False) -> tuple[str, str, str]:
    """(status, new text, what was written) for adding the exclusion to this TOML text."""
    data = tomllib.loads(text)
    doc = _scan_toml(text)
    candidates = ((),) if root_level else spec.tables
    table = next((t for t in candidates if _table_range(doc, t) is not None), candidates[0])
    path_prefix = table
    found = _table_range(doc, table)
    key = None
    if found is not None:
        key = _find_key(doc, (found[1], found[2]), spec.keys)
        # A root key is checked where it lands (below), unless the block never closes: then all of it is the block's.
        in_block = _in_block(text, found[0] if table else len(text))
        if key is None and (where := in_block):
            raise _Refused(f"its settings are inside {where}'s marked block, which SeamSpec never edits")
    elif table and _get(data, table) is not None:
        # the table exists only through dotted keys or a parent's inline table: don't guess where
        settings = _get(data, table)
        if not isinstance(settings, dict) or not all(isinstance(v, dict) for v in settings.values()):
            raise _Refused(f"[{'.'.join(table)}] isn't written as its own table")
    if key is None:
        value = f"'{spec.item}'" if spec.regex else f'["{spec.item}"]'
        line = f"{spec.add_key} = {value}"
        new, at = _toml_add_key(doc, table, line)
        if where := _in_block(new, at):
            raise _Refused(ONLY_IN_BLOCK.format(where=where))
        expected = _with(data, (*path_prefix, spec.add_key), spec.item if spec.regex else [spec.item])
        _same(new, expected)
        return "added", new, line
    written, line_start, value_start = key
    end = _value_end(doc, value_start)
    if where := _in_block(text, line_start, end):
        raise _Refused(f"its {written} is inside {where}'s marked block, which SeamSpec never edits")
    old = _get(data, (*path_prefix, written))
    if spec.regex:
        if not isinstance(old, str):
            raise _Refused(f"{written} isn't a string")
        new = _toml_string_append(doc, value_start, end, spec.item)
        got = _get(tomllib.loads(new), (*path_prefix, written))
        verbose = "\n" in old  # a line break turns black's verbose mode on, where spaces mean nothing
        if not isinstance(got, str) or not got.startswith(old) or ("\n" in got) != verbose or not _black_covers(got):
            raise _Refused(f"appending to {written} wouldn't give a working pattern")
        expected = _with(data, (*path_prefix, written), got)
        _same(new, expected)
        return "updated", new, f"{written}: added {spec.item!r} to the pattern"
    if not isinstance(old, list):
        raise _Refused(f"{written} isn't a list")
    new = _toml_array_append(doc, value_start, end, f'"{spec.item}"')
    _same(new, _with(data, (*path_prefix, written), [*old, spec.item]))
    return "updated", new, f'{written}: added "{spec.item}"'


# --- ini files (setup.cfg, tox.ini, .flake8, .isort.cfg, pylintrc) -----------------------------------


def _ini_parse(text: str, inline: bool = False) -> configparser.RawConfigParser:
    """`inline`: `#` or `;` after whitespace starts a comment, as pylint reads it (flake8 and isort don't).
    Option names come out in lower case, as all three read them."""
    prefixes = ("#", ";") if inline else None
    parser = configparser.RawConfigParser(interpolation=None, strict=False, inline_comment_prefixes=prefixes)
    parser.read_string(text)
    return parser


def _ini_dump(parser: configparser.RawConfigParser) -> dict[str, dict[str, str]]:
    return {s: dict(parser.items(s, raw=True)) for s in parser.sections()}


_INLINE_COMMENT = re.compile(r"[ \t]+[#;].*$")


def _ini_edit(
    text: str, section: str, add_key: str, keys: tuple[str, ...], item: str, split: Callable[[str], list[str]],
    inline: bool = False,
) -> tuple[str, str, str]:  # fmt: skip
    """(status, new text, what was written): add `item` to `section`'s list in this ini text. An inline
    comment stays at the end of its line; the item goes before it. The list is compared as a set: these
    are exclusions, and where an item sits among the others changes nothing."""
    parse = lambda t: _ini_dump(_ini_parse(t, inline))  # noqa: E731
    old = parse(text)
    lines = text.splitlines(keepends=True)
    header = re.compile(rf"^\[{re.escape(section)}\][ \t]*$")
    any_header = re.compile(r"^\[[^\]]+\]")
    try:
        at = next(i for i, ln in enumerate(lines) if header.match(ln.rstrip("\r\n")))
    except StopIteration:
        raise _Refused(f"no [{section}] section") from None
    offset = sum(len(ln) for ln in lines[: at + 1])
    if where := _in_block(text, offset - 1):
        raise _Refused(f"its [{section}] section is inside {where}'s marked block, which SeamSpec never edits")
    end = next((i for i in range(at + 1, len(lines)) if any_header.match(lines[i])), len(lines))
    key_re = re.compile(rf"^({'|'.join(re.escape(k) for k in keys)})[ \t]*[=:]", re.IGNORECASE)
    key_at = next((i for i in range(at + 1, end) if key_re.match(lines[i])), None)
    if key_at is None:
        if inherited := next((k for k in keys if k in old.get(section, {})), None):  # from [DEFAULT]
            raise _Refused(f"[{section}] takes its {inherited} from another section, which a new one would replace")
        line = f"{add_key} = {item}"
        new_lines = [*lines[: at + 1], line + "\n", *lines[at + 1 :]]
        if not lines[at].endswith("\n"):
            new_lines[at] = lines[at] + "\n"
        new = "".join(new_lines)
        expected = json.loads(json.dumps(old))
        expected[section][add_key] = item
        if parse(new) != expected:
            raise _Refused("the edit would change more than the exclusion")
        return "added", new, line
    key_match = key_re.match(lines[key_at])
    written = key_match.group(1).lower()
    last = key_at
    for i in range(key_at + 1, end):
        if lines[i].strip() and lines[i][:1] in " \t" and not lines[i].lstrip().startswith(("#", ";")):
            last = i
        elif lines[i].strip():
            break
    starts = [sum(len(ln) for ln in lines[:i]) for i in (key_at, last + 1)]
    if where := _in_block(text, starts[0], starts[1] - 1):
        raise _Refused(f"its {written} is inside {where}'s marked block, which SeamSpec never edits")
    full = lines[last].rstrip("\r\n")
    eol = lines[last][len(full) :]
    value_from = key_match.end() if last == key_at else 0
    comment = _INLINE_COMMENT.search(full, value_from)
    body = full[: comment.start()] if comment else full
    tail = comment.group(0) if comment else ""
    value_part = body[value_from:]
    if last == key_at and not value_part.strip():
        new_body = body.rstrip() + " " + item + tail
    elif last == key_at:
        new_body = body.rstrip() + ("" if body.rstrip().endswith(",") else ",") + item + tail
    else:  # one item per line: the new one gets its own line, indented like the others
        indent = re.match(r"[ \t]*", body).group(0)
        sep = "" if body.rstrip().endswith(",") else ","
        new_body = body.rstrip() + sep + tail + (eol or "\n") + indent + item
    new = "".join([*lines[:last], new_body + (eol or "\n"), *lines[last + 1 :]])
    parsed = parse(new)
    expected = json.loads(json.dumps(old))
    if sorted(split(parsed.get(section, {}).get(written, ""))) != sorted([*split(old[section][written]), item]):
        raise _Refused("the edit wouldn't add exactly one item")
    expected[section][written] = parsed[section][written]
    if parsed != expected:
        raise _Refused("the edit would change more than the exclusion")
    return "updated", new, f"{written}: added {item}"


def _split_csv_ws(value: str) -> list[str]:  # flake8: commas and whitespace
    return [p for p in re.split(r"[,\s]+", value) if p]


def _split_csv_lines(value: str) -> list[str]:  # isort: commas and line breaks
    return [p.strip() for p in re.split(r"[,\n]", value) if p.strip()]


def _split_csv(value: str) -> list[str]:  # pylint: commas only
    return [p.strip() for p in value.split(",") if p.strip()]


# --- does an existing setting already cover .seamspec? ----------------------------------------------


# Each tool matches in its own way, so each check follows that tool's source (Gemini, I13-F08). A setting counts
# only if it skips the folder whatever is in it: matching the tests by name (`test_*.py`) isn't enough, so half
# the probes have names no real pattern would aim at (Copilot, PR #130).
_PROBES = [
    folder + name
    for folder in ("", "tests/", "proposed/inv_1a2b3c4d/", "retired/inv_1a2b3c4d/", "invariants/", "adrs/", "~q/")
    for name in ("test_inv_1a2b3c4d.py", "inv_1a2b3c4d.test.ts", "inv_1a2b3c4d.json", "~w.~z")
]


def _skips_all(skips: Callable[[str], bool]) -> bool:
    """The tool skips the folder itself (so never looks inside), or everything in it."""
    return skips(SEAMSPEC_DIR) or all(skips(f"{SEAMSPEC_DIR}/{p}") for p in _PROBES)


def _ruff_covers(patterns: list[str]) -> bool:
    for raw in patterns:
        p = str(raw).strip()
        for prefix in ("./", "**/"):
            p = p.removeprefix(prefix)
        for suffix in ("/**", "/*", "/"):
            p = p.removesuffix(suffix)
        if p and fnmatch.fnmatchcase(SEAMSPEC_DIR, p):
            return True
    return False


def _black_covers(pattern: str) -> bool:
    """As black decides (`_path_is_excluded`): the first match must be non-empty; a zero-length one skips nothing."""
    try:
        regex = re.compile(("(?x)" if "\n" in pattern else "") + pattern)
    except re.error:
        return False
    found = [regex.search(p) for p in ("/.seamspec/", *(f"/{SEAMSPEC_DIR}/{q}" for q in _PROBES))]
    return all(m is not None and m.group(0) for m in found)


def _isort_covers(skip: list[str], globs: list[str]) -> bool:
    """isort's `is_skipped`: `skip` is a folder name or a path; a `skip_glob` is matched as written, against
    the path with and without a leading `/`, so `./.seamspec` and `.seamspec/` match nothing."""
    if any(posixpath.normpath(str(s)) == SEAMSPEC_DIR for s in skip):
        return True
    return _skips_all(lambda path: any(fnmatch.fnmatchcase(p, str(g)) for g in globs for p in (path, f"/{path}")))


def _flake8_covers(patterns: list[str], root: Path) -> bool:
    """flake8's `matches_filename`: a pattern with a `/` is made absolute first, so `**/.seamspec` needs a
    folder in between; one without is matched against the name alone too."""
    base = root.resolve().as_posix()
    full = [(posixpath.abspath(posixpath.join(base, p)) if "/" in p or p == "." else p).rstrip("/") for p in patterns]
    return _skips_all(
        lambda path: any(fnmatch.fnmatchcase(p, g) for g in full for p in (posixpath.basename(path), f"{base}/{path}"))
    )


def _pylint_covers(patterns: list[str]) -> bool:
    """pylint's `_regexp_paths_csv_transfomer`: each pattern goes through `PureWindowsPath`, both ways round
    (which is why `\\.` doesn't work there and `[.]` does)."""
    found = []
    for p in patterns:
        path = PureWindowsPath(p)
        try:
            found.append(re.compile(str(path).replace("\\", "\\\\") + "|" + path.as_posix()))
        except re.error:
            continue
    return _skips_all(lambda path: any(regex.match(path) for regex in found))


# --- one function per tool ---------------------------------------------------------------------------


def _list(value: Any) -> list:
    """A TOML list setting; anything else (e.g. a string where the tool wants a list) counts as unset."""
    return value if isinstance(value, list) else []


class _Unreadable(Exception):
    """A tool's own settings file is there but can't be read."""

    def __init__(self, rel: str, why: str) -> None:
        super().__init__(why)
        self.rel = rel


# Files many tools share: one that can't be read says nothing about which tools the project uses.
_SHARED = ("pyproject.toml", "setup.cfg", "tox.ini")


def _read(root: Path, rel: str, texts: dict[str, str]) -> str | None:
    """The file's text; None when there is no such file."""
    if rel in texts:
        return texts[rel]
    try:
        return (root / rel).read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return None
    except (OSError, UnicodeDecodeError) as exc:
        if rel in _SHARED:
            return None
        why = "it isn't UTF-8 text" if isinstance(exc, UnicodeDecodeError) else f"it can't be read ({exc.strerror})"
        raise _Unreadable(rel, why) from None


def _toml_tool(
    root: Path, texts: dict[str, str], tool: str, files: tuple[tuple[str, tuple[str, ...] | None], ...],
    spec: _TomlSpec, covered: Callable[[dict], bool], hand: str,
) -> Exclusion | None:  # fmt: skip
    """`files`: (path, root table that must exist to count as configured, or None = the file alone counts)."""
    for rel, marker in files:
        text = _read(root, rel, texts)
        if text is None:
            continue
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            if marker is None or f"[{'.'.join(marker)}" in text:
                return Exclusion(tool, rel, "manual", hand, f"the file isn't valid TOML ({exc})")
            continue
        settings = data if marker is None else _get(data, marker)
        if settings is None:
            continue
        if covered(settings if isinstance(settings, dict) else {}):
            return Exclusion(tool, rel, "covered")
        try:
            status, new, line = _toml_edit(text, spec, root_level=marker is None)
        except (_Refused, tomllib.TOMLDecodeError) as exc:
            return Exclusion(tool, rel, "manual", hand, str(exc))
        texts[rel] = new
        return Exclusion(tool, rel, status, line)
    return None


def _ini_tool(
    root: Path, texts: dict[str, str], tool: str, files: tuple[tuple[str, tuple[str, ...]], ...],
    add_key: str, keys: tuple[str, ...], item: str, split: Callable[[str], list[str]],
    covered: Callable[[dict[str, str]], bool], hand: str, always: bool = False, inline: bool = False,
    read: tuple[str, ...] | None = None,
) -> Exclusion | None:  # fmt: skip
    """`files`: (path, sections that configure the tool). `always`: the file configures it even without them.
    `inline`: the tool reads `#`/`;` after whitespace as a comment (pylint). `read`: the sections whose options
    count, in the order the tool applies them (default: the ones that configure it)."""
    for rel, sections in files:
        text = _read(root, rel, texts)
        if text is None:
            continue
        try:
            parser = _ini_parse(text, inline)
        except configparser.Error as exc:
            return Exclusion(tool, rel, "manual", hand, f"the file can't be read as ini ({type(exc).__name__})")
        present = [s for s in sections if parser.has_section(s)]
        if not present and not always:
            continue
        merged: dict[str, str] = {}
        for s in present if read is None else read:
            merged.update(dict(parser.items(s, raw=True)))
        if covered(merged):
            return Exclusion(tool, rel, "covered")
        section = present[0] if present else sections[0]
        try:
            if not present:
                if where := _in_block(text, len(text)):
                    raise _Refused(ONLY_IN_BLOCK.format(where=where))
                text = text + ("" if text.endswith("\n") or not text else "\n") + f"[{section}]\n"
            status, new, line = _ini_edit(text, section, add_key, keys, item, split, inline)
        except (_Refused, configparser.Error) as exc:
            return Exclusion(tool, rel, "manual", hand, str(exc))
        texts[rel] = new
        return Exclusion(tool, rel, "added" if not present else status, line)
    return None


def _declared(root: Path, texts: dict[str, str], package: str) -> bool:
    """Is `package` a dependency in pyproject.toml (project, optional, dependency groups, uv's dev list)?"""
    try:
        data = tomllib.loads(_read(root, "pyproject.toml", texts) or "")
    except tomllib.TOMLDecodeError:
        return False
    project = data.get("project") if isinstance(data.get("project"), dict) else {}
    lists = [project.get("dependencies"), _get(data, ("tool", "uv", "dev-dependencies"))]
    for groups in (project.get("optional-dependencies"), data.get("dependency-groups")):
        lists += list(groups.values()) if isinstance(groups, dict) else []
    names = {m.group(0).lower().replace("_", "-") for req in (x for lst in lists for x in _list(lst))
             if isinstance(req, str) and (m := re.match(r"[A-Za-z0-9._-]+", req.strip()))}  # fmt: skip
    return package in names


def _unconfigured(root: Path, texts: dict[str, str], tool: str, where: str) -> Exclusion | None:
    """A tool the project depends on but hasn't configured still checks `.seamspec/` with its defaults.
    SeamSpec doesn't create its settings (ruff would stop reading a parent folder's or the person's own
    settings, black its user-level ones): it says what to add."""
    if not _declared(root, texts, tool):
        return None
    why = f"{tool} is a dependency with no settings here, so it checks SeamSpec's files"
    return Exclusion(tool, "pyproject.toml", "manual", where, why)


def _ruff(root: Path, texts: dict[str, str]) -> Exclusion | None:
    def covered(s: dict) -> bool:
        return _ruff_covers([*_list(s.get("exclude")), *_list(s.get("extend-exclude"))])

    spec = _TomlSpec((("tool", "ruff"),), "extend-exclude", ("extend-exclude",), SEAMSPEC_DIR)
    hand = 'extend-exclude = [".seamspec"]'
    for rel in (".ruff.toml", "ruff.toml"):
        if (rel in texts) or (root / rel).is_file():
            return _toml_tool(root, texts, "ruff", ((rel, None),), spec, covered, hand)
    found = _toml_tool(root, texts, "ruff", (("pyproject.toml", ("tool", "ruff")),), spec, covered,
                       f"{hand} under [tool.ruff]")  # fmt: skip
    if found is not None:
        return found
    for folder in root.resolve().parents:  # ruff uses the nearest settings above, if any: not ours to judge
        if any((folder / n).is_file() for n in (".ruff.toml", "ruff.toml")) or "[tool.ruff" in (
            _read(folder, "pyproject.toml", {}) or ""
        ):
            return None
    return _unconfigured(root, texts, "ruff", f"[tool.ruff] with {hand} to pyproject.toml")


def _black(root: Path, texts: dict[str, str]) -> Exclusion | None:
    def covered(s: dict) -> bool:
        keys = ("exclude", "extend-exclude", "extend_exclude", "force-exclude", "force_exclude")
        return any(isinstance(s.get(k), str) and _black_covers(s[k]) for k in keys)

    spec = _TomlSpec((("tool", "black"),), "extend-exclude", ("extend-exclude", "extend_exclude"), BLACK_PATTERN, True)
    hand = f"extend-exclude = '{BLACK_PATTERN}'"
    found = _toml_tool(root, texts, "black", (("pyproject.toml", ("tool", "black")),), spec, covered,
                       f"{hand} under [tool.black] (or `|{BLACK_PATTERN}` added to it)")  # fmt: skip
    return found or _unconfigured(root, texts, "black", f"[tool.black] with {hand} to pyproject.toml")


def _isort(root: Path, texts: dict[str, str]) -> Exclusion | None:
    def covered_toml(s: dict) -> bool:
        get = lambda *ks: [v for k in ks for v in _list(s.get(k))]  # noqa: E731
        return _isort_covers(get("skip", "extend_skip", "extend-skip"), get("skip_glob", "extend_skip_glob"))

    def covered_ini(s: dict[str, str]) -> bool:
        get = lambda *ks: [v for k in ks for v in _split_csv_lines(s.get(k, ""))]  # noqa: E731
        return _isort_covers(get("skip", "extend_skip", "extend-skip"), get("skip_glob", "extend_skip_glob"))

    hand = 'extend_skip = .seamspec (or [".seamspec"] in pyproject.toml)'
    order: list[tuple[str, str, tuple[str, ...]]] = [
        (".isort.cfg", "ini", ("settings", "isort")),
        ("pyproject.toml", "toml", ("tool", "isort")),
        ("setup.cfg", "ini", ("isort", "tool:isort")),
        ("tox.ini", "ini", ("isort", "tool:isort")),
    ]
    for rel, kind, where in order:
        text = _read(root, rel, texts)
        if text is None:
            continue
        if kind == "toml":
            spec = _TomlSpec((where,), "extend_skip", ("extend_skip", "extend-skip"), SEAMSPEC_DIR)
            found = _toml_tool(root, texts, "isort", ((rel, where),), spec, covered_toml, hand)
        else:
            keys = ("extend_skip", "extend-skip")
            found = _ini_tool(root, texts, "isort", ((rel, where),), "extend_skip", keys, SEAMSPEC_DIR,
                              _split_csv_lines, covered_ini, hand, always=rel == ".isort.cfg")  # fmt: skip
        if found is not None:
            return found
    return None


def _flake8(root: Path, texts: dict[str, str]) -> Exclusion | None:
    def covered(s: dict[str, str]) -> bool:
        keys = ("exclude", "extend-exclude", "extend_exclude")
        return _flake8_covers([p for k in keys for p in _split_csv_ws(s.get(k, ""))], root)

    files = (("setup.cfg", ("flake8",)), ("tox.ini", ("flake8",)), (".flake8", ("flake8",)))
    return _ini_tool(root, texts, "flake8", files, "extend-exclude", ("extend-exclude", "extend_exclude"),
                     SEAMSPEC_DIR, _split_csv_ws, covered, "extend-exclude = .seamspec under [flake8]")  # fmt: skip


PYLINT_MAIN = ("main", "MAIN", "master", "MASTER")


def _pylint_table(settings: dict) -> tuple[str, ...] | None:
    """Where pylint's ignore-paths belongs in `[tool.pylint]` settings. pylint reads options set straight
    under `[tool.pylint]` and in every section alike, whatever the section's name, and a later one replaces an
    earlier one. So an existing ignore-paths is extended where it is (None: it is set in two places), and a
    new one goes beside the other options: `[tool.pylint.main]` if that exists, else `[tool.pylint]` if
    options sit there."""
    base = ("tool", "pylint")
    places = [base] if "ignore-paths" in settings else []
    places += [(*base, k) for k, v in settings.items() if isinstance(v, dict) and "ignore-paths" in v]
    if len(places) > 1:
        return None
    if places:
        return places[0]
    sub_main = next((k for k in PYLINT_MAIN if isinstance(settings.get(k), dict)), None)
    if sub_main:
        return (*base, sub_main)
    return base if any(not isinstance(v, dict) for v in settings.values()) else (*base, "main")


def _pylint_ini(root: Path, texts: dict[str, str], rel: str, prefix: str, hand: str) -> Exclusion | None:
    """pylint in an ini file: every section (that starts with `prefix`) counts, and the last one to set an
    option wins, so ignore-paths is extended where it takes effect."""
    try:
        parser = _ini_parse(_read(root, rel, texts) or "", inline=True)
    except configparser.Error as exc:
        if prefix:
            return None  # setup.cfg and tox.ini: nothing says pylint is set up there
        return Exclusion("pylint", rel, "manual", hand, f"the file can't be read as ini ({type(exc).__name__})")
    read = tuple(s for s in parser.sections() if s.startswith(prefix))
    if prefix and not read:
        return None
    set_in = [s for s in read if parser.has_option(s, "ignore-paths")]
    mains = [f"{prefix}{name}" for name in ("MAIN", "MASTER", "main", "master")]
    if prefix:
        mains = [f"{prefix}{name}" for name in PYLINT_MAIN]

    def covered(s: dict[str, str]) -> bool:
        return SEAMSPEC_DIR in _split_csv(s.get("ignore", "")) or _pylint_covers(_split_csv(s.get("ignore-paths", "")))

    return _ini_tool(root, texts, "pylint", ((rel, (*set_in[-1:], *mains)),), "ignore-paths", ("ignore-paths",),
                     PYLINT_PATTERN, _split_csv, covered, hand, always=True, inline=True, read=read)  # fmt: skip


def _pylint(root: Path, texts: dict[str, str]) -> Exclusion | None:
    def covered(s: dict) -> bool:
        merged: dict[str, Any] = {}
        for key, value in s.items():  # in the file's order: a later one wins
            merged.update(value if isinstance(value, dict) else {key: value})

        def items(key: str) -> list[str]:  # pylint joins a list with commas, then splits it
            value = merged.get(key) or ""
            return _split_csv(value if isinstance(value, str) else ",".join(str(v) for v in _list(value)))

        return SEAMSPEC_DIR in items("ignore") or _pylint_covers(items("ignore-paths"))

    hand = f"ignore-paths = {PYLINT_PATTERN} in pylint's [MAIN] settings"
    for rel in ("pylintrc", ".pylintrc"):
        if _read(root, rel, texts) is not None:
            return _pylint_ini(root, texts, rel, "", hand)
    text = _read(root, "pyproject.toml", texts)
    try:
        settings = _get(tomllib.loads(text), ("tool", "pylint")) if text is not None else None
    except tomllib.TOMLDecodeError:
        settings = {}  # _toml_tool reports it
    if isinstance(settings, dict):
        table = _pylint_table(settings)
        if table is None:
            return Exclusion("pylint", "pyproject.toml", "manual", f"{hand} (one place)",
                             "ignore-paths is set both in [tool.pylint] and in a section under it")  # fmt: skip
        spec = _TomlSpec((table,), "ignore-paths", ("ignore-paths",), PYLINT_PATTERN)
        found = _toml_tool(root, texts, "pylint", (("pyproject.toml", ("tool", "pylint")),), spec, covered, hand)
        if found is not None:
            return found
    for rel in ("setup.cfg", "tox.ini"):
        if _read(root, rel, texts) is None:
            continue
        found = _pylint_ini(root, texts, rel, "pylint.", hand)
        if found is not None:
            return found
    return None


_YAML_TOP_KEY = re.compile(r"""(['"]?)([A-Za-z_][\w-]*)\1[ \t]*:(?:[ \t]+(.*))?$""")


def _yaml_top(text: str) -> list[tuple[int, str, str | None]] | None:
    """(offset, key, value on its line) of each top-level key; the value is None when it goes on over more
    lines. None when a top-level line isn't a plain or quoted key, a list item or a comment: SeamSpec has no
    YAML parser, so it doesn't guess."""
    found: list[tuple[int, str, str | None]] = []
    at = 0
    for line in text.splitlines(keepends=True):
        start, at, bare = at, at + len(line), line.rstrip()
        if not bare or bare.startswith("#"):
            continue
        if line[0] in " \t":
            if found and not bare.lstrip().startswith("#"):
                found[-1] = (*found[-1][:2], None)
        elif bare == "-" or bare.startswith("- "):
            if not found:
                return None
        elif m := _YAML_TOP_KEY.match(bare):
            found.append((start, m.group(2), m.group(3) or ""))
        elif bare != "---" or found:
            return None
    return found


_YAML_ESCAPES = {
    "0": "\0", "a": "\a", "b": "\b", "t": "\t", "\t": "\t", "n": "\n", "v": "\v", "f": "\f", "r": "\r",
    "e": "\x1b", " ": " ", '"': '"', "/": "/", "\\": "\\", "N": "\x85", "_": "\xa0", "L": " ", "P": " ",
}  # fmt: skip
_YAML_HEX = {"x": 2, "u": 4, "U": 8}
_YAML_COMMENT = r"(?:[ \t]+#.*)?$"


def _yaml_unescape(inner: str) -> str | None:
    """A double-quoted YAML scalar's escapes (YAML 1.1/1.2, as PyYAML reads them); None for any other."""
    out, i = [], 0
    while i < len(inner):
        ch = inner[i]
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        nxt = inner[i + 1 : i + 2]
        if nxt in _YAML_ESCAPES:
            out.append(_YAML_ESCAPES[nxt])
            i += 2
            continue
        digits = inner[i + 2 : i + 2 + _YAML_HEX.get(nxt, 0)]
        if nxt not in _YAML_HEX or len(digits) != _YAML_HEX[nxt] or not re.fullmatch(r"[0-9A-Fa-f]+", digits):
            return None
        if int(digits, 16) > 0x10FFFF:
            return None
        out.append(chr(int(digits, 16)))
        i += 2 + len(digits)
    return "".join(out)


def _yaml_scalar(raw: str) -> str | None:
    """A one-line YAML scalar as pre-commit would read it, or None when it isn't one SeamSpec can read."""
    raw = raw.strip()
    if m := re.match(rf"'((?:[^']|'')*)'{_YAML_COMMENT}", raw):
        return m.group(1).replace("''", "'")
    if m := re.match(rf'"((?:[^"\\]|\\.)*)"{_YAML_COMMENT}', raw):
        return _yaml_unescape(m.group(1))
    if raw and raw[0] not in "|>&*!{['\"%@`#":
        value = re.sub(r"[ \t]+#.*$", "", raw)
        return value if value and not re.search(r":[ \t]|:$", value) else None
    return None


# What to skip, as `plan()` lists it: a folder (`.seamspec/`) or the rule tests in a shared one
# (`tests/{id}.test.ts`). Each tool gets it in its own syntax, with everything but the id taken literally.
_ID = "{id}"
_HEX = "[0-9a-f]"


def _regex(entry: str) -> str:
    return f"inv_{_HEX}{{8}}".join(re.escape(p) for p in entry.split(_ID)) + ("" if entry.endswith("/") else "$")


def _glob(entry: str) -> str:
    return ("inv_" + _HEX * 8).join(re.sub(r"([\\*?\[\]{}])", r"\\\1", p) for p in entry.split(_ID))


def _ignore_line(entry: str) -> str:
    """A `.gitignore`-style line. Without a `/` before the last character it would match at any depth, which is
    right for `.seamspec/` only (another SeamSpec project below this one)."""
    line = re.sub(r"\\([{}])", r"\1", _glob(entry))  # braces mean nothing in this syntax
    anchored = "/" in entry[:-1] and entry[0] not in "#!"  # a comment, or a line that brings files back
    return line if entry == f"{SEAMSPEC_DIR}/" or anchored else f"/{line}"


def _shown(entries: list[str]) -> str:
    return ", ".join(e.replace(_ID, "inv_*") for e in entries)


def _probes(entry: str) -> list[str]:
    if entry.endswith("/"):
        return [entry + p for p in _PROBES]
    return [entry.replace(_ID, x) for x in ("inv_1a2b3c4d", "inv_0f9e8d70")]


def _git_top(root: Path) -> Path:
    """The folder of the git repository `root` is in, or `root`."""
    return next((d for d in (root, *root.parents) if (d / ".git").exists()), root)


ALWAYS_RUN = "`always_run: true` to the step that runs `seamspec verify`"
_SEAMSPEC_COMMAND = re.compile(r"(?<![\w./\\-])seamspec(?![\w/])")


def _gate_can_be_skipped(text: str) -> bool:
    """Is there a SeamSpec step in this pre-commit config without `always_run: true`? pre-commit skips a step
    that is left with no files, so with SeamSpec's files excluded, a commit that changes only a locked rule
    would go unchecked (Copilot, PR #130). `seamspec` and `verify` can be apart (`args:`, a folded `entry:`),
    so a step that has both words is taken for one, and so are both words outside any step SeamSpec can read."""
    lines = [re.sub(r"(^|[ \t])#.*$", "", ln).rstrip() for ln in text.splitlines()]
    indent = lambda ln: len(ln) - len(ln.lstrip())  # noqa: E731
    is_gate = lambda part: _SEAMSPEC_COMMAND.search(part) and re.search(r"\bverify\b", part)  # noqa: E731
    rest = list(lines)
    for at, line in enumerate(lines):
        if not (item := re.match(r"([ \t]*)-[ \t]+", line)):
            continue
        end = next((i for i in range(at + 1, len(lines)) if lines[i] and indent(lines[i]) <= len(item.group(1))),
                   len(lines))  # fmt: skip
        keys = [" " * item.end() + line[item.end() :], *lines[at + 1 : end]]  # the dash is where a space would be
        own = [ln for ln in keys if indent(ln) == item.end()]
        if not any(ln.lstrip().startswith("id:") for ln in own):
            continue  # not a step: a repository, or an item in a step's own list
        if is_gate("\n".join(keys)) and not any(re.match(r"[ \t]*always_run:[ \t]+true$", ln, re.I) for ln in own):
            return True
        rest[at:end] = [""] * (end - at)
    return bool(is_gate("\n".join(rest)))


def _precommit(root: Path, texts: dict[str, str], wanted: list[str]) -> Exclusion | None:
    # pre-commit reads the config at the top of the git repository, and names files from there
    top = _git_top(root)
    prefix = "" if top == root else root.relative_to(top).as_posix() + "/"
    wanted = [prefix + w for w in wanted]
    parts = [_regex(w) for w in wanted]
    if len(parts) > 1 and all(w.endswith("/") for w in wanted):
        pattern = "^(" + "|".join(p.removesuffix("/") for p in parts) + ")/"
    else:
        pattern = "^" + (parts[0] if len(parts) == 1 else "(" + "|".join(parts) + ")")
    line = "exclude: '" + pattern.replace("'", "''") + "'"
    if prefix and (above := next((n for n in PRECOMMIT_FILES if (top / n).is_file()), None)):
        found = _precommit_file(top, above, {}, wanted, line)
        path = Path(os.path.relpath(top / above, root)).as_posix()
        if found.status == "added":  # outside this project: never written
            return Exclusion("pre-commit", path, "manual", f"{line} (a top-level key)", "it is above this project")
        return replace(found, path=path)
    rel = next((n for n in PRECOMMIT_FILES if _read(root, n, texts) is not None), None)
    return _precommit_file(root, rel, texts, wanted, line) if rel else None


def _precommit_file(root: Path, rel: str, texts: dict[str, str], wanted: list[str], line: str) -> Exclusion:
    text = _read(root, rel, texts) or ""
    keys = _yaml_top(text)
    if keys is None:
        why = "it is written in a form SeamSpec doesn't read"
        return Exclusion("pre-commit", rel, "manual", f"{line} (a top-level key)", why)
    found = [value for _, key, value in keys if key == "exclude"]
    ok = False
    if found:
        value = _yaml_scalar(found[0]) if len(found) == 1 and found[0] is not None else None
        try:
            ok = value is not None and all(re.search(value, p) for w in wanted for p in _probes(w))
        except re.error:
            ok = False
        if not ok:
            why = ("its top-level exclude: doesn't cover them" if value is not None
                   else "its top-level exclude: is written in a form SeamSpec doesn't read")  # fmt: skip
            hand = f"to the top-level exclude: a match for {_shown(wanted)}"
            hand += f", and {ALWAYS_RUN}" if _gate_can_be_skipped(text) else ""
            return Exclusion("pre-commit", rel, "manual", hand, why)
    if _gate_can_be_skipped(text):
        why = "once SeamSpec's files are excluded, a commit that changes only them would skip SeamSpec's own check"
        hand = ALWAYS_RUN + ("" if ok else f", then {line} (a top-level key)")
        return Exclusion("pre-commit", rel, "manual", hand, why)
    if ok:
        return Exclusion("pre-commit", rel, "covered")
    if not keys or (where := _in_block(text, keys[0][0])):
        why = "no top-level key to put it next to" if not keys else f"inside {where}'s marked block"
        return Exclusion("pre-commit", rel, "manual", f"{line} (a top-level key)", why)
    at = keys[0][0]
    texts[rel] = text[:at] + line + "\n" + text[at:]
    return Exclusion("pre-commit", rel, "added", line)


def _package_json(root: Path) -> dict:
    try:
        data = json.loads((root / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _uses(root: Path, configs: tuple[str, ...], package: str, key: str | None = None) -> str | None:
    """The config file (or package.json) that shows the project uses this JS tool, if any."""
    for rel in configs:
        if (root / rel).is_file():
            return rel
    data = _package_json(root)
    deps = {name for k in ("dependencies", "devDependencies") if isinstance(data.get(k), dict) for name in data[k]}
    return "package.json" if package in deps or (key and key in data) else None


def _ignored(text: str, wanted: list[str]) -> list[str]:
    """The entries that this gitignore-style text skips whatever is in them. Only the lines after the last
    `!` count: a later `!` can bring part of a folder back (Copilot, PR #130)."""
    lines = text.splitlines()
    last = max((i for i, ln in enumerate(lines) if ln.startswith("!")), default=-1)
    spec = pathspec.GitIgnoreSpec.from_lines(lines[last + 1 :])
    return [w for w in wanted if all(spec.match_file(p) for p in _probes(w))]


def _prettier(root: Path, texts: dict[str, str], wanted: list[str]) -> Exclusion | None:
    rel = ".prettierignore"
    if _uses(root, (*PRETTIER_CONFIGS, rel), "prettier", "prettier") is None:
        return None
    text = _read(root, rel, texts)
    covered = _ignored(text or "", wanted)
    missing = [_ignore_line(w) for w in wanted if w not in covered]
    if not missing:
        return Exclusion("prettier", rel, "covered")
    if text and (where := _in_block(text, len(text))):
        return Exclusion("prettier", rel, "manual", ", ".join(missing), ONLY_IN_BLOCK.format(where=where))
    tail = "" if not text or text.endswith("\n") else "\n"
    texts[rel] = (text or "") + tail + f"# {COMMENT}\n" + "".join(f"{m}\n" for m in missing)
    return Exclusion("prettier", rel, "added" if text is None else "updated", ", ".join(missing))


# eslint and biome are never edited, and their configs can be code. They count as covered only when the setting
# that ignores files is written out as a list of strings SeamSpec can read (Copilot, PR #130).
_JS_STRING = r"""(?:"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*')"""
_JS_COMMENT = re.compile(rf"({_JS_STRING}|`(?:\\.|[^`\\])*`)|//[^\n]*|/\*.*?\*/", re.DOTALL)
_ESLINT_LIST = re.compile(
    rf"""(?:\bglobalIgnores\s*\(\s*|["']?\b(ignores|ignorePatterns)["']?\s*:\s*)"""
    rf"""\[((?:\s|,|{_JS_STRING})*)\]"""
)


def _enclosing(text: str, start: int, end: int) -> str | None:
    """The rest of the `{…}` around `text[start:end]`, strings and nested values included; None if unclosed."""
    depth, a = 0, start - 1
    while a >= 0 and not (text[a] == "{" and depth == 0):
        depth += (text[a] in ")]}") - (text[a] in "([{")
        a -= 1
    depth, b = 0, end
    while b < len(text) and not (text[b] == "}" and depth == 0):
        depth += (text[b] in "([{") - (text[b] in ")]}")
        b += 1
    return text[a + 1 : start] + text[end:b] if a >= 0 and b < len(text) else None


_JS_EXPORT = re.compile(r"\bexport\s+default\s+|\bmodule\.exports\s*=\s*|\bexport\s*=\s*")


def _statement_end(text: str, start: int) -> int:
    """Where the JavaScript statement that `start` is in ends: a `;`, or the next line that starts another one."""
    depth, at = 0, start
    token = re.compile(rf"{_JS_STRING}|[(\[{{]|[)\]}}]|;|\n\s*(?=(?:const|let|var|export|import|function|class)\b)")
    while m := token.search(text, at):
        found, at = m.group(), m.end()
        if found in ("(", "[", "{"):
            depth += 1
        elif found in (")", "]", "}"):
            depth -= 1
        elif depth <= 0 and found[0] in ";\n":
            return m.start()
    return len(text)


def _exported(text: str) -> tuple[int, int]:
    """Start and end of the exported config in a JavaScript file (what follows `export default`, or what the
    name it exports is set to). An ignore list anywhere else may never be used."""
    export = _JS_EXPORT.search(text)
    if export is None:
        return 0, 0
    start = export.end()
    if name := re.compile(r"([A-Za-z_$][\w$]*)\s*(?:;|$)").match(text, start):
        declared = re.search(rf"\b(?:const|let|var)\s+{re.escape(name.group(1))}\b[^=;]*=", text)
        if declared is None:
            return 0, 0
        start = declared.end()
    return start, _statement_end(text, start)


def _eslint_skips(text: str, wanted: list[str], code: bool) -> bool:
    """A flat config's global ignores (an object with nothing but `ignores` and `name`, or
    `globalIgnores([…])`), or an old config's `ignorePatterns`."""
    text = _JS_COMMENT.sub(lambda m: m.group(1) or " ", text)
    skipped: set[str] = set()
    for m in _ESLINT_LIST.finditer(text, *(_exported(text) if code else (0, len(text)))):
        items = [i[1:-1] for i in re.findall(_JS_STRING, m.group(2))]
        if any(i.startswith("!") for i in items):
            return False
        if m.group(1) == "ignores":
            rest = _enclosing(text, m.start(), m.end())
            if rest is None or re.sub(rf"""["']?\bname["']?\s*:\s*{_JS_STRING}|[\s,]""", "", rest):
                continue  # `ignores` beside other keys only narrows that object
        for item in items:
            item = item.removeprefix("**/")
            if m.group(1) == "ignorePatterns":  # gitignore style: a bare name is the folder too
                item = item.removeprefix("/")
                skipped.add(f"{item}/")
            skipped |= {item, item.removesuffix("**/*"), item.removesuffix("**")}
    return all(_shown([w]) in skipped or _glob(w) in skipped for w in wanted)


def _biome_skips(text: str, wanted: list[str]) -> bool:
    """`files.includes` with `!` entries and nothing included after them (biome 2), or `files.ignore` (1)."""
    try:
        data = json.loads(re.sub(r",(\s*[\]}])", r"\1", _JS_COMMENT.sub(lambda m: m.group(1) or " ", text)))
    except ValueError:
        return False
    files = data.get("files") if isinstance(data, dict) else None
    files = files if isinstance(files, dict) else {}
    includes = [str(i) for i in _list(files.get("includes"))]
    last = max((i for i, item in enumerate(includes) if not item.startswith("!")), default=-1)
    items = [i.lstrip("!") for i in includes[last + 1 :]] + [str(i) for i in _list(files.get("ignore"))]
    items = [i.removeprefix("**/") for i in items if not i.startswith("!")]
    forms = [{f + tail for f in (_shown([w]), _glob(w)) for tail in ("", "**")} for w in wanted]
    return all(any(i in f or f"{i}/" in f for i in items) for f in forms)


def _js_notes(root: Path, wanted: list[str]) -> list[Exclusion]:
    """eslint and biome: `covered` when their config clearly skips every entry, else what to add."""
    out = []
    folders = _shown(wanted)
    for tool, configs, package, key in (("eslint", ESLINT_CONFIGS, "eslint", "eslintConfig"),
                                        ("biome", BIOME_CONFIGS, "@biomejs/biome", None)):  # fmt: skip
        rel = _uses(root, configs, package, key)
        if rel is None:
            continue
        hand = f"ignore {folders} in its config" + (
            " (a separate `{ ignores: […] }` in eslint.config.*)" if tool == "eslint" else
            " (`files.includes` with `!` entries last)")  # fmt: skip
        try:
            text = (_read(root, rel, {}) or "") if rel != "package.json" else ""
            if tool == "biome":
                ok = _biome_skips(text, wanted)
            elif rel.startswith("eslint.config."):  # eslint reads nothing else then
                ok = _eslint_skips(text, wanted, code=True)
            else:
                old = json.dumps(_package_json(root).get(key or "", {})) if rel == "package.json" else text
                ignore = _read(root, ".eslintignore", {}) or ""
                ok = len(_ignored(ignore, wanted)) == len(wanted)
                if not ok and rel != ".eslintignore" and not re.search(r"^!", ignore, re.MULTILINE):
                    # a `!` in .eslintignore wins over the config's own patterns
                    ok = _eslint_skips(old, wanted, code=rel.endswith("js"))
        except _Unreadable as exc:
            out.append(Exclusion(tool, exc.rel, "manual", hand, str(exc)))
            continue
        why = "SeamSpec doesn't edit its config, and can't tell from it that they are skipped"
        out.append(Exclusion(tool, rel, "covered") if ok else Exclusion(tool, rel, "manual", hand, why))
    return out


def outside_harnesses(runners: dict[str, Any], suffixes: tuple[str, ...] = ("",)) -> list[str]:
    """Where runners keep rule tests outside `.seamspec/`, of the files with these endings: the folder
    (`tests/seamspec/`) when its name says it is SeamSpec's, else only the files (`tests/{id}.test.ts`), since
    the project's own tests may be beside them (Copilot, PR #130)."""
    out: list[str] = []
    for runner in runners.values():
        folder = PurePosixPath(str(getattr(runner, "harness_dir", "")).strip().strip("/"))
        name = str(getattr(runner, "filename", ""))
        if not name.endswith(suffixes) or folder.parts[:1] == (SEAMSPEC_DIR,):
            continue
        entry = f"{folder.as_posix()}/" if "seamspec" in folder.name else (folder / name).as_posix()
        if entry not in out:
            out.append(entry)
    return out


def _off_limits(root: Path, rel: str, runners: dict[str, Any]) -> str | None:
    """Why SeamSpec leaves this file to the person, however simple the edit."""
    if (root / rel).is_symlink():  # writing would replace the link with a copy
        return "it is a link to another file"
    confirmed = {(root / f).resolve() for r in runners.values() for f in getattr(r, "config_files", None) or []}
    if (root / rel).resolve() in confirmed:  # its fingerprint is confirmed by a person (§12.2)
        return "it is one of your test runner's settings files; confirm the change in `seamspec review`"
    data = (root / rel).read_bytes() if (root / rel).is_file() else b""
    if data.count(b"\r\n") not in (0, data.count(b"\n")):  # writing would change every line of one kind
        return "it mixes Windows and Unix line endings"
    return None


def plan(root: Path, runners: dict[str, Any] | None = None) -> Plan:
    """What `seamspec init` would change, and what `doctor` reports. Reads only."""
    runners = runners or {}
    wanted = [f"{SEAMSPEC_DIR}/", *outside_harnesses(runners, JS_SUFFIXES)]  # for JavaScript tools
    every = [f"{SEAMSPEC_DIR}/", *outside_harnesses(runners)]  # pre-commit runs tools for any language
    out = Plan()
    checks: tuple[tuple[str, Callable[[dict[str, str]], Exclusion | None]], ...] = (
        ("ruff", lambda texts: _ruff(root, texts)),
        ("black", lambda texts: _black(root, texts)),
        ("isort", lambda texts: _isort(root, texts)),
        ("flake8", lambda texts: _flake8(root, texts)),
        ("pylint", lambda texts: _pylint(root, texts)),
        ("pre-commit", lambda texts: _precommit(root, texts, every)),
        ("prettier", lambda texts: _prettier(root, texts, wanted)),
    )
    for tool, check in checks:
        texts = dict(out.texts)
        try:
            found = check(texts)
        except _Unreadable as exc:
            found = Exclusion(
                tool,
                exc.rel,
                "manual",
                f"an exclusion for {_shown(every if tool == 'pre-commit' else wanted)}",
                str(exc),
            )
        if found is None:
            continue
        if found.status in ("added", "updated"):
            if why := _off_limits(root, found.path, runners):
                key, _, item = found.line.partition(": added ")
                found = Exclusion(tool, found.path, "manual", f"{item} to {key}" if item else key, why)
            else:
                out.texts = texts
        out.items.append(found)
    out.items.extend(_js_notes(root, wanted))
    return out


def apply(root: Path, planned: Plan) -> dict[str, OSError]:
    """Write the planned files, each in one step (`atomic_write`), keeping the file's line endings. Each was
    checked when it was planned. Returns the ones that couldn't be written; the others still are."""
    failed: dict[str, OSError] = {}
    for rel, text in planned.texts.items():
        path = root / rel
        try:
            crlf = path.exists() and b"\r\n" in path.read_bytes()
            atomic_write(path, text, newline="\r\n" if crlf else "\n")
        except OSError as exc:
            failed[rel] = exc
    return failed
