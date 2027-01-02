"""What a rule test checks, read out of the test file (SPEC §15.1, ADR-20261011-8013).

A reading aid for the human reviewer: the test's check lines listed above the code, a few facts and
warnings. Model-free (§3) and built from the file alone, never from what the agent said about its
own test. It shows what is asserted, not whether that is enough.

- pytest: `assert` statements, `pytest.raises` / `pytest.warns` blocks, `pytest.fail(…)` calls,
  `raise AssertionError` and `self.assert…(…)` calls, found with Python's `ast`, so a commented-out
  assert or the word in a string doesn't count. A check made through a helper function isn't
  recognised, which is why "no checks found" is worded as a prompt to look, not as a verdict.
- vitest: lines containing `expect(`, found by a plain scan and labeled as such.
- Go: `t.Error`, `t.Fatal` and the like, each with the `if` it stands under (that is the condition), and calls of
  testify's `assert` and `require`. Also a plain scan, with comments and strings told apart.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from .runners import language

LONG_TEST_LINES = 200  # of 121 real rule tests, 18 are longer (76 are over 80): ADR-20270101-7c32
CHECK_TEXT_MAX = 110

# How much attention a test needs from the person who approves it (ADR-20270101-7c32): the worst of its reasons.
RED, YELLOW, GREEN = "RED", "YELLOW", "GREEN"
HEADLINES = {
    RED: "read the test file before you approve it",
    YELLOW: "take a look before you approve",
    # Never "safe": only common signs are looked for, and nothing here says whether the test is any good.
    GREEN: "nothing found: no network use or other programs (common signs only)",
}
# What a module or call is listed for. A behavior test rarely needs any of them: it should exercise the project's code.
NETWORK = "can use the network"
PROGRAMS = "can run other programs"
UNSEEN = "loads code SeamSpec can't see"
_DYNAMIC = "a dynamic import"
PY_OUTSIDE = {
    **dict.fromkeys(("subprocess", "pty", "pexpect", "sh", "plumbum", "invoke"), PROGRAMS),
    **dict.fromkeys(("socket", "socketserver", "ssl", "http", "urllib", "xmlrpc", "webbrowser"), NETWORK),
    **dict.fromkeys(("ftplib", "smtplib", "poplib", "imaplib", "telnetlib", "nntplib"), NETWORK),
    **dict.fromkeys(("requests", "urllib3", "httpx", "aiohttp", "websocket", "websockets", "grpc"), NETWORK),
    **dict.fromkeys(("boto3", "botocore", "paramiko", "fabric", "docker", "google", "azure"), NETWORK),
    **dict.fromkeys(("openai", "anthropic"), NETWORK),
    **dict.fromkeys(("psycopg", "psycopg2", "asyncpg", "pymysql", "pymongo", "redis"), NETWORK),
    "ctypes": UNSEEN,
}
# Parts of them that only hold or read data: `urllib.parse` splits an address and never opens it.
_PY_DATA = {
    "urllib": {"parse", "error"},
    "http": {"HTTPStatus", "HTTPMethod", "cookies", "cookiejar"},
    "requests": {"exceptions", "codes"},
    "httpx": {"codes"},
    "urllib3": {"exceptions"},
    "botocore": {"exceptions"},
    "google": {"protobuf"},
}
_PY_PACKAGES = ("urllib", "http", "google")  # packages of unlike parts, so the card names the part
# Everyday modules of which only some functions reach outside, by how those names start: `os.system(...)`.
_PY_RUNS = {
    "os": ("system", "popen", "exec", "spawn", "posix_spawn", "fork"),
    "asyncio": (
        "create_subprocess",
        "subprocess",
        "streams",
        "open_connection",
        "open_unix_connection",
        "start_server",
        "start_unix_server",
    ),
}
JS_OUTSIDE = {
    **dict.fromkeys(("child_process", "cluster", "execa", "cross-spawn", "shelljs", "zx"), PROGRAMS),
    **dict.fromkeys(("http", "http2", "https", "net", "tls", "dns", "dgram"), NETWORK),
    **dict.fromkeys(("node-fetch", "cross-fetch", "axios", "undici", "got", "ky", "superagent", "ws"), NETWORK),
    **dict.fromkeys(("socket.io-client", "nodemailer", "ssh2", "openai", "puppeteer", "playwright"), NETWORK),
    **dict.fromkeys(("pg", "mysql2", "mongodb", "redis", "ioredis"), NETWORK),
}
_JS_SCOPES = ("@aws-sdk/", "@google-cloud/", "@azure/", "@anthropic-ai/")  # every package of theirs: network
_JS_DATA = {"http": {"STATUS_CODES", "METHODS"}, "net": {"isIP", "isIPv4", "isIPv6"}}
# `from 'x'`, `require('x')`, `import 'x'` and dynamic `import('x')`, with any quote, backticks included.
_JS_IMPORT = re.compile(r"""(?:from\s+|require\s*\(\s*|import\s*\(?\s*)['"`](?:node:)?([\w@/.-]+)['"`]""")
# A dynamic `import(…)` or `require(…)` whose target isn't a plain string (a variable, `${…}`): it can't be
# read, so it counts as reaching outside (Copilot, PR #125).
_JS_DYNAMIC = re.compile(r"""(?<![\w.$])(?:import|require)\s*\((?!\s*['"`](?:node:)?[\w@/.-]+['"`]\s*[,)])""")
# Strings, regex literals and comments, told apart so that `/*` in a string isn't a comment (Gemini, R14-F01).
_JS_TOKEN = re.compile(
    r"""(?P<quoted>'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*")"""
    r"""|(?P<template>`(?:\\.|[^`\\])*`)"""
    r"""|(?P<regex>(?:(?<=[(,=:\[!&|?{;])|(?<==>)|(?<=\breturn))[ \t]*/"""
    r"""(?![*/])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\[\n])+/)"""
    r"""|(?P<comment>//[^\n]*|/\*.*?\*/)""",
    re.DOTALL,
)
# What an import binds: `import x from 'm'`, `import { a as b } from 'm'`, `import * as x from 'm'`,
# `const x = require('m')`, `const { a: b } = await import('m')`.
_JS_BINDS = (
    re.compile(r"""\bimport\s+(?P<b>[^'"`;]+?)\s*\bfrom\s*['"`](?:node:)?(?P<m>[\w@/.-]+)['"`]"""),
    re.compile(
        r"""\b(?:const|let|var)\s+(?P<b>[^=;]+?)\s*=\s*(?:await\s+)?(?:require|import)\s*\(\s*"""
        r"""['"`](?:node:)?(?P<m>[\w@/.-]+)['"`]\s*\)(?!\s*[.(\[])"""
    ),
)
_JS_NAME = re.compile(r"[A-Za-z_$][\w$]*")
# What a callback may be passed to for the calls in it to run right there, once, as written.
_JS_BLOCKS = {
    *("test", "it", "describe", "suite", "expect"),
    *("beforeAll", "beforeEach", "afterAll", "afterEach"),
}
# Calls that are over when they return, so the call itself shows everything they were asked to do. Anything
# else (`Popen`, a session, a socket, an alias) can be used again elsewhere: then the whole test is shown.
# By module, since the same name can mean something else: `webbrowser.get()` returns a browser to use later
# (Copilot, PR #129).
_HTTP = {"get", "post", "put", "patch", "delete", "head", "options", "request"}
_PY_DIRECT = {
    "subprocess": {"run", "call", "check_call", "check_output", "getoutput", "getstatusoutput"},
    "requests": _HTTP,
    "httpx": _HTTP,
    "urllib": {"urlopen", "urlretrieve"},
    "urllib3": {"request"},
}
_PY_IMPORTERS = ("import_module", "__import__")
_PY_OS_DIRECT = ("system", "exec", "spawn", "posix_spawn")
# Not `exec` or `execFile`: like `spawn`, they return a running process.
_JS_DIRECT = {
    "child_process": {"execSync", "execFileSync", "spawnSync"},
    "axios": _HTTP | {""},  # "": the module itself is the call, `axios(…)`
    "node-fetch": {""},
    "undici": {"fetch"},
}
OUTSIDE_LINES_MAX = 40  # past this, the card says how many more lines use it
# Built-in globals that reach the network without an import (Node 18+).
_JS_GLOBALS = {"fetch": re.compile(r"(?<![\w.$])fetch\s*\("), "WebSocket": re.compile(r"\bnew\s+WebSocket\b")}
# `type F = typeof fetch`, `typeof fetch === 'function'`: naming its type uses nothing. `typeof fetch(…)` calls it.
_JS_TYPEOF = re.compile(
    r"(?<![\w.$])typeof\s+(?:(?:globalThis|window|global|self)\s*\.\s*)?(?:fetch|WebSocket)\b(?!\s*\()"
)
# The same globals by name, called or not (`const send = fetch`), but not as a key (`{ fetch: mock }`).
_JS_GLOBAL_NAME = re.compile(
    r"(?<![\w.$])(?:(?:globalThis|window|global|self)\s*\.\s*)?(fetch|WebSocket)(?![\w$])(?!\s*:)"
)


@dataclass
class Check:
    line: int  # 1-based line in the test file
    text: str  # the check, on one line


@dataclass(frozen=True)
class Reason:
    level: str  # RED or YELLOW
    text: str


class _CantList(Exception):
    """A use that isn't a direct call, so a list of lines could leave out the one that matters. `what`: only names,
    never the agent's own text, since it stands in SeamSpec's words."""

    def __init__(self, line: int, what: str = "") -> None:
        super().__init__(what)
        self.line, self.what = line, what


@dataclass
class TestView:
    lines: list[str]
    checks: list[Check] = field(default_factory=list)
    parsed: bool = True  # False: the checks come from a plain text scan, not from a parse
    scanned: bool = True  # False: SeamSpec can't read the language at all
    # The network / other-program modules or calls it uses: what each can do, and the line it is first seen on.
    outside: dict[str, tuple[str, int]] = field(default_factory=dict)
    # Every line that imports or uses them (1-based), shown on the card (ADR-20261208-e4a1). Empty when they can't
    # all be listed, and then a RED reason says so.
    outside_lines: list[int] = field(default_factory=list)
    reasons: list[Reason] = field(default_factory=list)  # why it needs attention: RED ones are added first

    @property
    def level(self) -> str:
        return self.reasons[0].level if self.reasons else GREEN

    @property
    def headline(self) -> str:
        return f"{self.level} · {HEADLINES[self.level]}"

    @property
    def warnings(self) -> list[str]:
        return [r.text for r in self.reasons]

    @property
    def check_lines(self) -> set[int]:
        return {c.line for c in self.checks}

    def facts(self) -> str:
        n, c = len(self.lines), len(self.checks)
        return f"{n} line{'s' if n != 1 else ''} · {c} check{'s' if c != 1 else ''}"


def _lines(code: str) -> list[str]:
    """Only at `\\n`, as compilers count lines. `splitlines` also splits at characters that can be in a string."""
    return code.removesuffix("\n").split("\n") if code else []


def _one_line(text: str, limit: int = CHECK_TEXT_MAX) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _name(func: ast.expr) -> str:
    """The last name of what is called or raised: `pytest.fail` -> `fail`, `raises` -> `raises`."""
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""


def _raises_assertion(exc: ast.expr) -> bool:
    """`raise AssertionError` or `raise AssertionError("...")`."""
    return _name(exc.func if isinstance(exc, ast.Call) else exc) == "AssertionError"


def _is_raises(expr: ast.expr) -> bool:
    """`pytest.raises(...)`, `pytest.warns(...)`, or the bare names after `from pytest import raises`."""
    return isinstance(expr, ast.Call) and _name(expr.func) in ("raises", "warns", "deprecated_call")


def _python(code: str, view: TestView) -> None:
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        view.parsed = False
        text = "the test file couldn't be parsed as Python, so the check list is a plain text scan"
        view.reasons.append(Reason(RED, text))  # its imports weren't read either
        view.checks = [
            Check(i, _one_line(line)) for i, line in enumerate(view.lines, 1) if line.lstrip().startswith("assert ")
        ]
        return
    found: dict[int, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            found[node.lineno] = _one_line(ast.get_source_segment(code, node) or "assert …")
        elif isinstance(node, ast.With | ast.AsyncWith):
            for item in node.items:
                if _is_raises(item.context_expr):
                    found[node.lineno] = _one_line(
                        ast.get_source_segment(code, item.context_expr) or "pytest.raises(…)"
                    )
        elif (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr.startswith("assert")
        ):
            found[node.lineno] = _one_line(ast.get_source_segment(code, node) or node.func.attr)  # unittest style
        elif isinstance(node, ast.Call) and _name(node.func) == "fail":  # pytest.fail(...), self.fail(...)
            found[node.lineno] = _one_line(ast.get_source_segment(code, node) or "fail(…)")
        elif isinstance(node, ast.Raise) and node.exc is not None and _raises_assertion(node.exc):
            found[node.lineno] = _one_line(ast.get_source_segment(code, node) or "raise AssertionError")
    view.checks = [Check(line, text) for line, text in sorted(found.items())]
    _python_outside(tree, view)


def _span(node: ast.AST) -> range:
    end = getattr(node, "end_lineno", None) or node.lineno  # type: ignore[attr-defined]
    return range(node.lineno, end + 1)  # type: ignore[attr-defined]


def _harmless(name: str) -> bool:
    """A constant, exception or result type: naming it runs nothing."""
    return name in ("PIPE", "STDOUT", "DEVNULL", "CompletedProcess") or name.endswith(("Error", "Exception", "Expired"))


def _is_fixture(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any(_name(d.func if isinstance(d, ast.Call) else d) == "fixture" for d in node.decorator_list)


@dataclass(frozen=True)
class _Use:
    """One place where a name that an outside module is bound to is used."""

    node: ast.AST  # all of `subprocess.run`, for `subprocess`
    module: str
    name: str  # the last name: `run`
    label: str  # as the card names it: `urllib.request`, `subprocess`

    @property
    def harmless(self) -> bool:
        return _harmless(self.name)


def _py_label(module: str, part: str) -> str:
    return f"{module}.{part}" if module in _PY_PACKAGES and part else module


def _py_kind(label: str) -> str:
    if label == _DYNAMIC:
        return UNSEEN
    module, _, name = label.partition(".")
    if module in _PY_RUNS:
        return NETWORK if module == "asyncio" and "subprocess" not in name else PROGRAMS
    return PY_OUTSIDE[module]


def _py_imported(importer: str, node: ast.AST, up: ast.AST | None) -> str:
    """What `import_module(…)` or `__import__(…)` loads that reaches outside, or "". `node` is the function's name,
    and `up` what stands around it."""
    if not (isinstance(up, ast.Call) and up.func is node):
        return _DYNAMIC  # `load = importlib.import_module`: called later, with anything
    given = [*up.args[:1], *(k.value for k in up.keywords if k.arg == "name")]
    name = given[0].value if given and isinstance(given[0], ast.Constant) else None
    if not isinstance(name, str) or name.startswith("."):  # a relative one depends on a second argument
        return _DYNAMIC  # as JavaScript's `import(name)`
    module, _, rest = name.partition(".")
    part = rest.partition(".")[0]
    if importer == "__import__":
        part = ""  # it returns `requests` for `requests.exceptions` (Copilot, PR #146)
    if module in _PY_RUNS:
        return "" if name == "os.path" and part else module
    return _py_label(module, part) if module in PY_OUTSIDE and part not in _PY_DATA.get(module, ()) else ""


def _python_outside(tree: ast.Module, view: TestView) -> None:
    """What of `PY_OUTSIDE` and `_PY_RUNS` the test uses, and the lines that do."""
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    seen: list[tuple[int, str]] = []  # the line, and what reaches outside there
    # local name -> its module, its name there ("" for the module), and its label if the import settles it
    bound: dict[str, tuple[str, str, str]] = {}
    runs = {name: name for name in _PY_RUNS}  # names bound to `os`: `import os as x` too (Copilot, PR #125)
    importers = {name: name for name in _PY_IMPORTERS}  # `from importlib import import_module as load`
    plain: dict[str, int] = {}  # `import requests`: whether that matters depends on what is used of it
    imports: list[tuple[str, range]] = []  # the module, and the lines of the import
    cant: _CantList | None = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                module, _, rest = a.name.partition(".")
                part = rest.partition(".")[0]
                if module in _PY_RUNS and a.asname:
                    runs[a.asname] = module  # `import asyncio.subprocess as asp` too (Copilot, PR #146)
                if module not in PY_OUTSIDE or (a.asname and part in _PY_DATA.get(module, ())):
                    continue
                bound[a.asname or module] = (module, "", _py_label(module, part) if a.asname and part else "")
                if not part:
                    plain.setdefault(module, node.lineno)
                elif part not in _PY_DATA.get(module, ()):
                    seen.append((node.lineno, _py_label(module, part)))
                else:
                    continue  # `import urllib.parse`: but `urllib.request` can be reached through it, see below
                imports.append((module, _span(node)))
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            module, _, rest = node.module.partition(".")
            part = rest.partition(".")[0]
            for a in node.names:
                if a.name in _PY_IMPORTERS:
                    importers[a.asname or a.name] = a.name
                if module in _PY_RUNS and (a.name == "*" or a.name.startswith(_PY_RUNS[module])):
                    label = f"{module}.{a.name}"  # `from os import *` brings `system` in too (Copilot, PR #125)
                elif (
                    module in PY_OUTSIDE and not _harmless(a.name) and (part or a.name) not in _PY_DATA.get(module, ())
                ):
                    label = _py_label(module, part or a.name)
                else:
                    continue
                seen.append((node.lineno, label))
                imports.append((module, _span(node)))
                bound[a.asname or a.name] = (module, a.name, label)
                if a.name == "*":
                    cant = cant or _CantList(node.lineno, f"{node.module}.*")  # can't tell which names it brought in

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            importer = importers.get(node.id)
        else:
            importer = node.attr if isinstance(node, ast.Attribute) and node.attr in _PY_IMPORTERS else None
        if importer and (label := _py_imported(importer, node, parents.get(node))):
            seen.append((node.lineno, label))  # type: ignore[attr-defined]
            cant = cant or _CantList(node.lineno, importer)  # type: ignore[attr-defined]  # used under any name

    uses: list[_Use] = []
    data: set[str] = set()  # modules of which something harmless is used
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in bound:
            module, name, label = bound[node.id]
        elif (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.attr.startswith(_PY_RUNS.get(runs.get(node.value.id, ""), ()))
        ):
            module, name = runs[node.value.id], node.attr
            label = f"{module}.{name}"
        else:
            continue
        top: ast.AST = node  # `subprocess` -> `subprocess.run`
        part = name
        while isinstance(up := parents.get(top), ast.Attribute):
            top, name = up, up.attr
            part = part or name
        if not label and part in _PY_DATA.get(module, ()):
            data.add(module)  # `http.HTTPStatus.OK`
            continue
        uses.append(_Use(top, module, name, label or _py_label(module, part)))
    data |= {use.module for use in uses if use.harmless}
    counted = {use.module for use in uses if not use.harmless}
    seen += [(use.node.lineno, use.label) for use in uses if not use.harmless]  # type: ignore[attr-defined]
    for module, line in plain.items():  # unless only its data was used
        if (module in counted and module not in _PY_PACKAGES) or module not in counted | data:
            seen.append((line, module))
    for line, label in sorted(seen):
        view.outside.setdefault(label, (_py_kind(label), line))
    if view.outside:
        if cant:
            raise cant
        used = {label.partition(".")[0] for label in view.outside}
        lines = {n for module, span in imports if module in used for n in span}
        view.outside_lines = _python_outside_lines(tree, parents, uses, set(bound), lines)


def _python_outside_lines(
    tree: ast.Module, parents: dict[ast.AST, ast.AST], uses: list[_Use], bound: set[str], imports: set[int]
) -> list[int]:
    """The lines that import an outside module, call it, or call a function in this file that does,
    each call over all its lines. Only if every use is a direct call (`_PY_DIRECT`): an alias, a
    session, a process object or a `*` import can be used on a line this wouldn't list, and the card
    then says to read the file (Gemini, R14-F02)."""
    lines = set(imports)
    # Functions and methods in this file that reach outside: `_git(root, "clone", …)`, `repo.git("clone")`.
    helpers: set[tuple[str, bool]] = set()  # name, is it a method

    def add(node: ast.AST) -> bool:
        """List `node`, and note the function it is in. False when that can't be called by name."""
        lines.update(_span(node))
        up = parents.get(node)
        while up is not None and not isinstance(up, ast.FunctionDef | ast.AsyncFunctionDef):
            if isinstance(up, ast.Lambda):
                return False
            up = parents.get(up)
        if up is not None and not _is_fixture(up):  # a fixture is asked for by name, not called
            helpers.add((up.name, isinstance(parents.get(up), ast.ClassDef)))
            return not (up.name.startswith("__") or up.name in bound)
        return True

    for use in uses:
        top, module, name = use.node, use.module, use.name
        cant = _CantList(top.lineno, ast.unparse(top))  # type: ignore[attr-defined]
        up = parents.get(top)
        if isinstance(up, ast.Call) and up.func is top:
            direct = name.startswith(_PY_OS_DIRECT) if module == "os" else name in _PY_DIRECT.get(module, ())
            if not (direct or use.harmless):
                raise cant
            top = up
            while (up := parents.get(top)) is not None and (  # `subprocess.run(…).stdout.strip()`
                (isinstance(up, ast.Attribute) and up.value is top) or (isinstance(up, ast.Call) and up.func is top)
            ):
                top = up
        elif not use.harmless:
            raise cant
        if not add(top):
            raise cant

    seen: set[tuple[str, bool]] = set()
    while todo := helpers - seen:  # a helper that calls a helper is one too
        seen |= todo
        for node in ast.walk(tree):
            function = (
                isinstance(node, ast.Name)
                and isinstance(node.ctx, ast.Load)
                and (
                    (node.id, False) in todo or (node.id, True) in todo  # `run = _git` in the class body
                )
            )
            if not function and not (isinstance(node, ast.Attribute) and (node.attr, True) in todo):
                continue
            up = parents.get(node)
            if not (isinstance(up, ast.Call) and up.func is node) or not add(up):
                raise _CantList(node.lineno, _name(node))  # type: ignore[arg-type]  # passed on or renamed
    return sorted(lines)


def _js_blank(m: re.Match[str]) -> str:
    return re.sub(r"[^\n]", " ", m.group())


def _js_close(shape: str, at: int) -> int | None:
    """Where the bracket opened at `at` closes, or None. `shape` has its strings blanked."""
    depth = 0
    for i in range(at, len(shape)):
        depth += (shape[i] in "([{") - (shape[i] in ")]}")
        if depth == 0:
            return i
    return None


def _js_open(shape: str, at: int) -> int:
    """The bracket still open just before `at`, or -1."""
    depth = 0
    for i in range(at - 1, -1, -1):
        depth += (shape[i] in ")]}") - (shape[i] in "([{")
        if depth < 0:
            return i
    return -1


def _js_in_place(shape: str, at: int) -> bool:
    """The code at `at` runs where it stands: at the top level, or in callbacks of `_JS_BLOCKS` and plain
    blocks. Anything else may be a function called from elsewhere. Asked this way round because there
    are too many ways to write a function to recognise them all (Gemini, R14-F05)."""
    while True:
        opening = _js_open(shape, at)
        before = shape[max(opening + 1, shape.rfind(";", 0, at) + 1) : at]
        while (inner := re.sub(r"\([^()\[\]{}]*\)|\[[^()\[\]{}]*\]|\{[^()\[\]{}]*\}", " ", before)) != before:
            before = inner  # only what is at this level
        callback = "=>" in before
        if opening >= 0 and shape[opening] == "{" and not callback:
            head = shape[:opening].rstrip()
            if head.endswith("=>"):
                at, callback = len(head), True
                opening = _js_open(shape, at)
            elif head.endswith(")"):  # `if (…) {` runs here; `function f(…) {` and a method don't
                if not re.search(
                    r"(?<![\w$.])(?:if|for|while|switch|catch)\s*$", shape[: _js_open(shape, len(head) - 1)]
                ):
                    return False
            elif not re.search(r"(?:[=(,:\[;?]|(?<![\w$.])(?:try|else|finally|do|return))$|^$", head):
                return False
        if callback:
            if opening < 0 or shape[opening] != "(":
                return False
            head = shape[:opening].rstrip()
            if head.endswith(")"):  # `test.each(…)("…", () => …)`
                head = shape[: max(_js_open(shape, len(head) - 1), 0)].rstrip()
            name = re.search(r"(?<![\w$.])([A-Za-z_$][\w$]*)(?:\.[\w$]+)*$", head)
            if name is None or name[1] not in _JS_BLOCKS:
                return False
        if opening < 0:
            return True
        at = opening


def _js_module(name: str) -> str:
    return name if name.startswith("@") else name.split("/")[0]


def _js_kind(module: str) -> str:
    return JS_OUTSIDE.get(module, NETWORK if module.startswith(_JS_SCOPES) else "")


def _js_data_only(m: re.Match[str]) -> bool:
    """Does this import bring in only types, or names that hold data (`import { STATUS_CODES } from 'http'`)?"""
    if re.fullmatch(r"type\s+(?:[\w$]+|\*\s+as\s+[\w$]+|\{[^{}]*\})", m["b"]):
        return True
    data = _JS_DATA.get(_js_module(m["m"]), set())
    pieces = [p.strip() for p in m["b"].strip()[1:-1].split(",") if p.strip()]
    return bool(re.fullmatch(r"\{[^{}]*\}", m["b"].strip()) and pieces) and all(
        re.match(r"type\s+(?!as\b)[\w$]", p) or re.split(r"[\s:]", p)[0] in data for p in pieces
    )


def _js_outside_lines(code: str) -> list[int]:
    """The same for vitest, by pattern: the lines that import an outside module, or call it or
    `fetch`, each call up to its closing bracket. `code` has its comments blanked. Not when a use
    isn't a direct call, or may be in a function called from elsewhere (R14-F03)."""

    def cant(at: int, what: str = "") -> _CantList:
        return _CantList(code.count("\n", 0, at) + 1, "".join(what.split()))

    if m := _JS_DYNAMIC.search(code):
        raise cant(m.start(), _DYNAMIC)
    for m in _JS_TOKEN.finditer(code):
        if m["template"] and re.search(r"\$\{[^}]*$", m["template"][:-1]):
            raise cant(m.start())  # a template inside a template: where the outer one ends can't be told
    unquoted = _JS_TOKEN.sub(lambda m: _js_blank(m) if m["quoted"] or m["regex"] else m.group(), code)
    shape = _JS_TOKEN.sub(_js_blank, code)
    if "/" in shape:
        raise cant(shape.index("/"))  # a division, or a regex the scan didn't recognise and so may have misread after
    imports: list[tuple[int, int]] = []
    calls: list[tuple[int, int]] = []
    bound: dict[str, tuple[str, str]] = {}  # local name -> its module, and the export it is ("" for the module)
    for pattern in _JS_BINDS:
        for m in pattern.finditer(code):
            module = _js_module(m["m"])
            if not _js_kind(module):
                continue
            imports.append(m.span())
            known = len(bound)
            braces = re.search(r"\{(.*)\}", m["b"], re.DOTALL)
            for piece in braces[1].split(",") if braces else []:
                if names := [n for n in _JS_NAME.findall(piece) if n not in ("as", "type")]:
                    bound[names[-1]] = (module, names[0])  # `a as b` and `a: b` bind `b`
            for name in _JS_NAME.findall(re.sub(r"\{.*\}", " ", m["b"], flags=re.DOTALL)):
                if name not in ("as", "type"):
                    bound[name] = (module, "")
            if len(bound) == known:
                raise cant(m.start())  # a default import named `type`, or a name imported twice
    for m in _JS_IMPORT.finditer(code):  # `cp = await import('child_process')`, `promisify(require(…).exec)`
        if _js_kind(_js_module(m[1])) and not any(a <= m.start() < b for a, b in imports):
            raise cant(m.start())

    def call(opening: int, start: int) -> bool:
        end = _js_close(shape, opening) if shape[opening] == "(" else None
        if end is not None:
            calls.append((start, end + 1))
        return end is not None

    for m in _JS_GLOBAL_NAME.finditer(unquoted):
        if any(a <= m.start() < b for a, b in imports) or m[1] in bound:
            continue
        opening = m.end() + len(unquoted[m.end() :]) - len(unquoted[m.end() :].lstrip())
        if m[1] != "fetch" or opening >= len(shape) or not call(opening, m.start()):
            raise cant(m.start(), m[1])  # `const send = fetch`, `new WebSocket(…)`
    for name, (module, export) in bound.items():
        for m in re.finditer(rf"(?<![\w$.]){re.escape(name)}(?![\w$])((?:\s*\.\s*[\w$]+)*)\s*(\(?)", unquoted):
            if any(a <= m.start() < b for a, b in imports):
                continue
            used = _JS_NAME.findall(m[1])
            if (
                not m[2]
                or (used[-1] if used else export) not in _JS_DIRECT.get(module, ())
                or not call(m.end() - 1, m.start())
            ):
                raise cant(m.start(), name + m[1])
    for a, _ in calls:
        if not _js_in_place(shape, a):
            raise cant(a)
    spans = [(code.count("\n", 0, a) + 1, code.count("\n", 0, b) + 1) for a, b in imports + calls]
    return sorted({n for a, b in spans for n in range(a, b + 1)})


def _javascript(code: str, view: TestView) -> None:
    view.parsed = False
    view.checks = [Check(i, _one_line(line)) for i, line in enumerate(view.lines, 1) if "expect(" in line]
    # `require/* x */('child_process')` (Copilot, PR #125); blanked in place, so line numbers still match
    raw, code = code, _JS_TOKEN.sub(lambda m: _js_blank(m) if m["comment"] else m.group(), code)
    shape = _JS_TOKEN.sub(_js_blank, code)
    if "/" in shape:  # maybe a regex not recognised as one, so its end may have been read as a comment
        code = f"{raw}\n{code}"  # (Copilot, PR #129): look in the comments too, and show the whole test
    for pattern in _JS_BINDS:
        code = pattern.sub(lambda m: _js_blank(m) if _js_data_only(m) else m.group(), code)
    code = _JS_TYPEOF.sub(_js_blank, code)
    shape = _JS_TOKEN.sub(_js_blank, code)  # without the imports of types (Copilot, PR #146)
    found = []  # where, what it can do, and its name
    for m in _JS_IMPORT.finditer(code):  # `dns/promises` is `dns`; `@scope/x` stays whole
        if kind := _js_kind(module := _js_module(m[1])):
            found.append((m.start(), kind, module))
    found += [(m.start(), UNSEEN, _DYNAMIC) for m in _JS_DYNAMIC.finditer(code)]
    for name, pattern in _JS_GLOBALS.items():
        found += [(m.start(), NETWORK, name) for m in pattern.finditer(code)]
    found += [(m.start(), NETWORK, "fetch") for m in _JS_GLOBAL_NAME.finditer(shape) if m[1] == "fetch"]
    rows = raw.count("\n") + 1  # `code` may hold the test twice, see above
    for at, kind, name in sorted(found):
        view.outside.setdefault(name, (kind, code.count("\n", 0, at) % rows + 1))
    if found:
        view.outside_lines = _js_outside_lines(code)


# Comments, and the three kinds of Go literal that can hold anything.
_GO_TOKEN = re.compile(
    r"""(?P<comment>//[^\n]*|/\*.*?\*/)|(?P<quoted>"(?:\\.|[^"\\\n])*"|`[^`]*`|'(?:\\.|[^'\\\n])+')""", re.DOTALL
)
_GO_T = re.compile(r"\b(\w+)\s+(?:\*testing\.[TBF]|testing\.TB)\b")
_GO_TEST = re.compile(r"\bfunc\s+((?:Test|Fuzz)\w*)\s*\(\s*(?:\w+\s+)?\*\s*(?:\w+\.)?[TF]\s*,?\s*\)")
_GO_EXAMPLE_FUNC = re.compile(r"\bfunc\s+(Example\w*)\s*\(\s*\)\s*\{")
_GO_ASSERT = re.compile(r"(?<![\w.])(?:assert|require)\.[A-Z]\w*\(|(?<![\w.])Expect\(")
# An example fails when what it prints differs from this comment.
_GO_EXAMPLE = re.compile(r"\s*((?:Unordered )?output:)", re.IGNORECASE)
GO_OUTSIDE = {
    **dict.fromkeys(("net", "crypto/tls", "log/syslog"), NETWORK),
    **dict.fromkeys(("os/exec", "syscall"), PROGRAMS),
    **dict.fromkeys(("plugin", "C"), UNSEEN),
}
_GO_TREES = {  # and everything under these
    **dict.fromkeys(("net/", "golang.org/x/net/", "golang.org/x/crypto/ssh", "github.com/gorilla/websocket"), NETWORK),
    **dict.fromkeys(("github.com/aws/", "cloud.google.com/go"), NETWORK),
    "golang.org/x/sys/": PROGRAMS,
}
GO_NET_DATA = {"net/url", "net/netip", "net/mail"}  # only read addresses and messages
# What tests of HTTP handlers use of these, without any connection. Anything else of them may reach the network.
_GO_LOCAL = {
    "net/http": re.compile(
        r"Status\w+|Method\w+|Handler|HandlerFunc|ResponseWriter|Request|Response|Header|Cookie|SetCookie|Error|"
        r"NewRequest|NewRequestWithContext|NewServeMux|ServeMux|NoBody|NotFound|NotFoundHandler|Redirect"
    ),
    "net/http/httptest": re.compile(r"NewRecorder|NewRequest|NewRequestWithContext|ResponseRecorder"),
}


def _go(code: str, view: TestView) -> None:
    view.parsed = False
    blank = _GO_TOKEN.sub(_js_blank, code)  # same length and lines
    bare = _lines(blank)
    names = "|".join(sorted({re.escape(n) for n in _GO_T.findall(blank)} | {"t"}))
    fails = re.compile(rf"(?<![\w.])(?:{names})\.(?:Error|Errorf|Fatal|Fatalf|Fail|FailNow)\(")
    outputs = _go_outputs(code, blank)
    for at, line in enumerate(bare):
        if fails.search(line):
            start, condition = _go_condition(view.lines, bare, at)
            view.checks.append(Check(start + 1, _one_line(f"{condition}{view.lines[at].strip()}")))
        elif _GO_ASSERT.search(line) or at in outputs:
            view.checks.append(Check(at + 1, _one_line(view.lines[at])))
    view.outside = _go_outside(code, blank)
    if view.outside:  # `exec.Command` returns a command to run later, so a list could leave something out
        raise _CantList(0)


def _go_condition(lines: list[str], bare: list[str], at: int) -> tuple[int, str]:
    """The `if` (or `case`, or `else`) that line `at` stands directly under, as (its line, "if … → "). Go code is
    indented by gofmt, so that is the nearest line above that starts further left."""
    indent = lambda ln: len(ln) - len(ln.lstrip())  # noqa: E731
    for up in range(at - 1, -1, -1):
        if bare[up].strip() and indent(bare[up]) < indent(bare[at]):
            if not re.match(r"\s*(?:if\b|\} else\b|case\b|default:)", bare[up]):
                break
            end = next((i for i in range(up, at) if bare[i].rstrip().endswith(("{", ":"))), up)  # over several lines
            head = " ".join(ln.strip() for ln in lines[up : end + 1]).removeprefix("} ").rstrip("{: ")
            return up, f"{head} → "
    return at, ""


def _go_named(name: str, kind: str) -> bool:
    """Go runs `TestX` and `Test_x`, not `Testx`."""
    return not name.removeprefix(kind)[:1].islower()


def _go_outputs(code: str, blank: str) -> dict[int, str]:
    """The line of each example's `// Output:`, with the example's name. Go compares it only when it starts the
    last comment of an `Example` function; anywhere else it is an ordinary comment (Gemini, R23-F03), and in a
    string it is none (R23-F09). `/* Output: 2 */` counts as well (Copilot, #145)."""
    plain = _GO_TOKEN.sub(lambda m: _js_blank(m) if m["comment"] else m.group(), code)
    comments = [m.span() for m in _GO_TOKEN.finditer(code) if m["comment"]]
    found = {}
    for m in _GO_EXAMPLE_FUNC.finditer(blank):
        depth, end = 1, m.end()
        while depth and end < len(blank):
            depth += {"{": 1, "}": -1}.get(blank[end], 0)
            end += 1
        last = [c for c in comments if m.end() <= c[0] and c[1] < end]
        if not last or not _go_named(m[1], "Example"):
            continue
        at = len(last) - 1
        while at and _go_one_comment(plain, last[at - 1], last[at]):
            at -= 1
        start = last[at][0]
        text = re.sub(r"^\s*//|/\*", lambda x: " " * len(x[0]), code[start : last[-1][1]], flags=re.MULTILINE)
        if output := _GO_EXAMPLE.match(text):
            found[code.count("\n", 0, start + output.start(1))] = m[1]
    return found


def _go_one_comment(plain: str, first: tuple[int, int], second: tuple[int, int]) -> bool:
    """Do two neighbours read as one comment? On the same line, or on the next, unless code stands before the
    first. `plain`: the code with its comments blanked."""
    between = plain[first[1] : second[0]]
    after_code = plain[plain.rfind("\n", 0, first[0]) + 1 : first[0]].strip()
    return not between.strip() and between.count("\n") <= (0 if after_code else 1)


def go_tests(code: str) -> set[str]:
    """The tests, fuzz tests and checked examples of a Go file: what `go test` runs when nothing leaves one out."""
    blank = _GO_TOKEN.sub(_js_blank, code)
    return {n for n in _GO_TEST.findall(blank) if _go_named(n, n[:4])} | set(_go_outputs(code, blank).values())


def _go_imports(plain: str, blank: str) -> list[tuple[str, str]]:
    """(the name it is given, or "", and the path) of each import. Go wants imports before everything else, so
    every string above the first declaration is one, however the lines are written."""
    first = re.search(r"\b(?:func|type|var|const)\b", blank)
    head = plain[: first.start() if first else len(plain)]
    found = re.findall(r"""(?:(\.|\w+)\s*)?["`]([^"`]+)["`]""", head)  # `import web"net/http"` is valid (R23-F09)
    return [("" if name == "import" else name, path) for name, path in found]


def _go_kind(path: str) -> str:
    if path in _GO_LOCAL or path in GO_NET_DATA:
        return ""
    if "\\" in path:  # spelled with escapes
        return UNSEEN
    return GO_OUTSIDE.get(path) or next((kind for tree, kind in _GO_TREES.items() if path.startswith(tree)), "")


def _go_outside(code: str, blank: str) -> dict[str, tuple[str, int]]:
    """The imports that reach the network or other programs, and `os.StartProcess`."""
    plain = _GO_TOKEN.sub(lambda m: _js_blank(m) if m["comment"] else m.group(), code)
    line = lambda at: plain.count("\n", 0, at) + 1  # noqa: E731
    used = {}
    for name, path in _go_imports(plain, blank):
        at = next(m.start() for m in re.finditer(rf"""["`]{re.escape(path)}["`]""", plain))
        if kind := _go_kind(path):
            used[path] = (kind, line(at))
        elif path in _GO_LOCAL:
            calls = re.findall(rf"(?<![\w.]){re.escape(name or path.rpartition('/')[2])}\s*\.\s*(\w+)", blank)
            if name == "." or not all(_GO_LOCAL[path].fullmatch(c) for c in calls):
                used[path] = (NETWORK, line(at))
        elif path == "os":
            prefix = "" if name == "." else rf"{re.escape(name or 'os')}\s*\.\s*"
            if m := re.search(rf"(?<![\w.]){prefix}StartProcess\b", blank):
                used["os.StartProcess"] = (PROGRAMS, line(m.start()))
    return used


_READERS = {"python": _python, "javascript": _javascript, "go": _go}


def analyze(code: str, path: str, notes: Iterable[str] = ()) -> TestView:
    """Read a rule test. Its file's ending says how: Python is parsed, JavaScript / TypeScript and Go are
    scanned as text. SeamSpec can't read any other language, so the person has to. `notes`: what else is
    worth a look (§12A.10, formatting)."""
    view = TestView(lines=_lines(code))
    if (reader := _READERS.get(language(path))) is None:
        view.parsed = view.scanned = False
        kind = PurePosixPath(path).suffix or "this kind of"
        view.reasons = [Reason(RED, f"SeamSpec can't read {kind} files, so it can't say what this test checks")]
        return view
    try:
        reader(code, view)
        cant = None
    except _CantList as exc:
        cant = exc
    if not view.checks:
        text = (
            "no checks found in this test: look for checks made another way (a helper, an exception); "
            "if there are none, it passes whatever the code does"
        )
        view.reasons.append(Reason(RED, text))
    for kind in (NETWORK, UNSEEN, PROGRAMS):
        if places := [f"{_shown(name)}, line {line}" for name, (k, line) in view.outside.items() if k == kind]:
            lines = len(view.outside_lines)
            cut = f", on {lines} lines: more than are listed here" if lines > OUTSIDE_LINES_MAX else ""
            listed = kind == PROGRAMS and cant is None and not cut
            view.reasons.append(Reason(YELLOW if listed else RED, f"{kind} ({'; '.join(places)}){cut}"))
    if cant and not any(kind == UNSEEN for kind, _ in view.outside.values()):
        where = ", ".join(filter(None, [_one_line(cant.what, 40), f"line {cant.line}" if cant.line else ""]))
        text = "SeamSpec can't list everything it might run" + (f" ({where})" if where else "")
        view.reasons.append(Reason(RED, text))
    if len(view.lines) > LONG_TEST_LINES:
        text = f"very long test ({len(view.lines)} lines): a rule test should be short enough to read"
        view.reasons.append(Reason(YELLOW, text))
    view.reasons += [Reason(YELLOW, note) for note in notes]
    return view


def _shown(name: str) -> str:
    """A Go import path is the agent's own text, and this stands in SeamSpec's words."""
    return name if re.fullmatch(r"[@\w./\\* -]{1,60}", name) else "an unusual import"
