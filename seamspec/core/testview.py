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
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from .runners import language

LONG_TEST_LINES = 80
CHECK_TEXT_MAX = 110

# Modules a behavior test rarely needs: it should exercise the project's code, not the network or other programs.
PY_OUTSIDE = {
    "subprocess",
    "socket",
    "requests",
    "urllib",
    "urllib3",
    "http",
    "httpx",
    "aiohttp",
    "ftplib",
    "smtplib",
    "pty",
    "webbrowser",
    "ctypes",
}
# `os` functions that run another program (`os.system(...)`, `from os import popen`).
_PY_OS_RUN = ("system", "popen", "exec", "spawn", "posix_spawn", "fork")
JS_OUTSIDE = {"child_process", "http", "http2", "https", "net", "tls", "dns", "dgram", "node-fetch", "axios", "undici"}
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
# The same globals by name, called or not (`const send = fetch`), but not as a key (`{ fetch: mock }`).
_JS_GLOBAL_NAME = re.compile(
    r"(?<![\w.$])(?:(?:globalThis|window|global|self)\s*\.\s*)?(fetch|WebSocket)(?![\w$])(?!\s*:)"
)


@dataclass
class Check:
    line: int  # 1-based line in the test file
    text: str  # the check, on one line


@dataclass
class TestView:
    lines: list[str]
    checks: list[Check] = field(default_factory=list)
    parsed: bool = True  # False: the checks come from a plain text scan, not from a parse
    scanned: bool = True  # False: SeamSpec can't read the language at all
    warnings: list[str] = field(default_factory=list)
    outside: set[str] = field(default_factory=set)  # network / other-program modules or calls it uses
    # The lines that import or use them (1-based), shown on the card instead of the whole test
    # (ADR-20261208-e4a1). Empty when `outside` is: or when they couldn't be found, and then `whole` says so.
    outside_lines: list[int] = field(default_factory=list)
    whole: str = ""  # why the card isn't enough and the whole test should be shown; "" when it is enough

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
        view.warnings.append("the test file couldn't be parsed as Python, so the check list is a plain text scan")
        view.whole = "the file couldn't be parsed"  # its imports weren't read either
        view.checks = [
            Check(i, _one_line(line)) for i, line in enumerate(view.lines, 1) if line.lstrip().startswith("assert ")
        ]
        return
    found: dict[int, str] = {}
    outside: set[str] = set()
    os_names = {"os"}  # names bound to the os module: `import os as x` too (Copilot, PR #125)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            os_names |= {a.asname for a in node.names if a.name == "os" and a.asname}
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
        elif isinstance(node, ast.Import):
            outside |= {alias.name.split(".")[0] for alias in node.names} & PY_OUTSIDE
        elif isinstance(node, ast.ImportFrom) and node.module:
            outside |= {node.module.split(".")[0]} & PY_OUTSIDE
            if node.module == "os":  # `from os import *` brings `system` in too (Copilot, PR #125)
                outside |= {f"os.{a.name}" for a in node.names if a.name == "*" or a.name.startswith(_PY_OS_RUN)}
        if (  # `os.system(…)`, or `run = os.popen` used later
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in os_names
            and node.attr.startswith(_PY_OS_RUN)
        ):
            outside.add(f"os.{node.attr}")
    view.checks = [Check(line, text) for line, text in sorted(found.items())]
    _outside_warning(view, outside)
    if outside:
        view.outside_lines = _python_outside_lines(tree, os_names) or []


def _span(node: ast.AST) -> range:
    end = getattr(node, "end_lineno", None) or node.lineno  # type: ignore[attr-defined]
    return range(node.lineno, end + 1)  # type: ignore[attr-defined]


def _harmless(name: str) -> bool:
    """A constant, exception or result type: naming it runs nothing."""
    return name in ("PIPE", "STDOUT", "DEVNULL", "CompletedProcess") or name.endswith(("Error", "Exception", "Expired"))


def _is_fixture(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any(_name(d.func if isinstance(d, ast.Call) else d) == "fixture" for d in node.decorator_list)


def _python_outside_lines(tree: ast.Module, os_names: set[str]) -> list[int] | None:
    """The lines that import an outside module, call it, or call a function in this file that does,
    each call over all its lines. None unless every use is a direct call (`_PY_DIRECT`): an alias, a
    session, a process object or a `*` import can be used on a line this wouldn't list, so the whole
    test is shown instead (Gemini, R14-F02)."""
    bound: dict[str, tuple[str, str]] = {}  # local name -> its module, and its name there ("" for the module)
    lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            hits = [a for a in node.names if a.name.split(".")[0] in PY_OUTSIDE]
            bound |= {a.asname or a.name.split(".")[0]: (a.name.split(".")[0], "") for a in hits}
        elif isinstance(node, ast.ImportFrom) and node.module:
            module = node.module.split(".")[0]
            hits = [
                a
                for a in node.names
                if module in PY_OUTSIDE or (node.module == "os" and (a.name == "*" or a.name.startswith(_PY_OS_RUN)))
            ]
            if any(a.name == "*" for a in hits):
                return None  # can't tell which names it brought in
            bound |= {a.asname or a.name: (module, a.name) for a in hits}
        else:
            continue
        if hits:
            lines |= set(_span(node))

    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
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

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in bound:
            module, name = bound[node.id]
        elif (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in os_names
            and node.attr.startswith(_PY_OS_RUN)
        ):
            module, name = "os", node.attr
        else:
            continue
        top: ast.AST = node  # `subprocess` -> `subprocess.run`
        while isinstance(up := parents.get(top), ast.Attribute):
            top, name = up, up.attr
        if isinstance(up, ast.Call) and up.func is top:
            direct = name.startswith(_PY_OS_DIRECT) if module == "os" else name in _PY_DIRECT.get(module, ())
            if not (direct or _harmless(name)):
                return None
            top = up
            while (up := parents.get(top)) is not None and (  # `subprocess.run(…).stdout.strip()`
                (isinstance(up, ast.Attribute) and up.value is top) or (isinstance(up, ast.Call) and up.func is top)
            ):
                top = up
        elif not _harmless(name):
            return None
        if not add(top):
            return None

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
                return None  # passed on or renamed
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


def _js_outside_lines(code: str) -> list[int] | None:
    """The same for vitest, by pattern: the lines that import an outside module, or call it or
    `fetch`, each call up to its closing bracket. `code` has its comments blanked. None when a use
    isn't a direct call, or may be in a function called from elsewhere (R14-F03)."""
    if _JS_DYNAMIC.search(code):
        return None
    if any(m["template"] and re.search(r"\$\{[^}]*$", m["template"][:-1]) for m in _JS_TOKEN.finditer(code)):
        return None  # a template inside a template: where the outer one ends can't be told
    unquoted = _JS_TOKEN.sub(lambda m: _js_blank(m) if m["quoted"] or m["regex"] else m.group(), code)
    shape = _JS_TOKEN.sub(_js_blank, code)
    if "/" in shape:
        return None  # a division, or a regex the scan didn't recognise and so may have misread after
    imports: list[tuple[int, int]] = []
    calls: list[tuple[int, int]] = []
    bound: dict[str, tuple[str, str]] = {}  # local name -> its module, and the export it is ("" for the module)
    for pattern in _JS_BINDS:
        for m in pattern.finditer(code):
            module = _js_module(m["m"])
            if module not in JS_OUTSIDE:
                continue
            imports.append(m.span())
            braces = re.search(r"\{(.*)\}", m["b"], re.DOTALL)
            for piece in braces[1].split(",") if braces else []:
                if names := [n for n in _JS_NAME.findall(piece) if n not in ("as", "type")]:
                    bound[names[-1]] = (module, names[0])  # `a as b` and `a: b` bind `b`
            for name in _JS_NAME.findall(re.sub(r"\{.*\}", " ", m["b"], flags=re.DOTALL)):
                if name not in ("as", "type"):
                    bound[name] = (module, "")
    for m in _JS_IMPORT.finditer(code):  # `cp = await import('child_process')`, `promisify(require(…).exec)`
        if _js_module(m[1]) in JS_OUTSIDE and not any(a <= m.start() < b for a, b in imports):
            return None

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
            return None  # `const send = fetch`, `new WebSocket(…)`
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
                return None
    if not all(_js_in_place(shape, a) for a, _ in calls):
        return None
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
    names = (m.group(1) for m in _JS_IMPORT.finditer(code))  # `dns/promises` is `dns`; `@scope/x` stays whole
    used = {_js_module(n) for n in names} & JS_OUTSIDE
    if _JS_DYNAMIC.search(code):
        used.add("a dynamic import")
    used |= {name for name, pattern in _JS_GLOBALS.items() if pattern.search(code)}
    if any(m[1] == "fetch" for m in _JS_GLOBAL_NAME.finditer(shape)):
        used.add("fetch")
    _outside_warning(view, used)
    if used:
        view.outside_lines = _js_outside_lines(code) or []


def _outside_warning(view: TestView, modules: set[str]) -> None:
    view.outside = set(modules)
    if modules:
        names = ", ".join(sorted(modules))
        view.warnings.append(f"it uses {names}: a behavior test rarely needs the network or other programs")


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
# These, and everything under `net/` except what only reads addresses and messages.
GO_OUTSIDE = {"net", "crypto/tls", "log/syslog", "os/exec", "syscall", "plugin", "C"}
GO_NET_DATA = {"net/url", "net/netip", "net/mail"}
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
    _outside_warning(view, _go_outside(code, blank))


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


def _go_reaches_out(path: str) -> bool:
    if path in _GO_LOCAL or path in GO_NET_DATA:
        return False
    return path in GO_OUTSIDE or path.startswith(("net/", "golang.org/x/net/", "golang.org/x/sys/")) or "\\" in path


def _go_outside(code: str, blank: str) -> set[str]:
    """The imports that reach the network or other programs, and `os.StartProcess`."""
    plain = _GO_TOKEN.sub(lambda m: _js_blank(m) if m["comment"] else m.group(), code)
    imports = _go_imports(plain, blank)
    used = {path for _, path in imports if _go_reaches_out(path)}
    for name, path in imports:
        if path in _GO_LOCAL:
            calls = re.findall(rf"(?<![\w.]){re.escape(name or path.rpartition('/')[2])}\s*\.\s*(\w+)", blank)
            if name == "." or not all(_GO_LOCAL[path].fullmatch(c) for c in calls):
                used.add(path)
        elif path == "os":
            prefix = "" if name == "." else rf"{re.escape(name or 'os')}\s*\.\s*"
            if re.search(rf"(?<![\w.]){prefix}StartProcess\b", blank):
                used.add("os.StartProcess")
    return used


_READERS = {"python": _python, "javascript": _javascript, "go": _go}


def analyze(code: str, path: str) -> TestView:
    """Read a rule test. Its file's ending says how: Python is parsed, JavaScript / TypeScript and Go are
    scanned as text. SeamSpec can't read any other language, so the whole test is shown."""
    view = TestView(lines=_lines(code))
    if (reader := _READERS.get(language(path))) is None:
        view.parsed = False
        view.scanned = False
        view.whole = f"SeamSpec can't read {PurePosixPath(path).suffix or 'this kind of'} files"
        view.warnings.append(f"{view.whole}, so it can't say what this test checks: read the whole test")
        return view
    reader(code, view)
    if view.outside and not view.outside_lines:  # its lines couldn't be pinned down: show it all
        view.whole = view.whole or f"it uses {', '.join(sorted(view.outside))}"
    if not view.checks:
        view.warnings.insert(
            0,
            "no recognized assert / expect checks found: look for checks made another way (a helper, an "
            "exception); if there are none, this test passes whatever the code does",
        )
        view.whole = view.whole or "no checks were recognized"
    if len(view.lines) > LONG_TEST_LINES:
        view.warnings.append(f"long test ({len(view.lines)} lines): a rule test should be short enough to read")
    return view
