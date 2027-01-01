"""Per-invariant attribution from test reports (SPEC §12A.4).

Every harness path contains its invariant id, so a test case belongs to an invariant when that id
appears in the case's file / classname / name (JUnit) or package path (`go test -json`).

Each parser returns `(failed, empty)` or None when the report is unusable:
- `failed`: invariants with at least one failing or erroring case;
- `empty`: invariants that passed no test at all (nothing collected, or every test skipped).
  A harness passes only if it ran >= 1 test and passed >= 1 (§12.2).
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any
from xml.etree import ElementTree as ET

Attribution = tuple[set[str], set[str]]

MESSAGE_MAX = 200


@dataclass
class FailedCheck:
    """One way a rule's test failed, for the summary a human reads first (ADR-20261013-4e9b)."""

    line: int | None  # line in the rule's test file, when the report names one
    message: str  # the failure's first line, as the runner reported it
    cases: int = 1  # test cases that failed this way (a parametrized test fails once per case)
    # The runner reported an error, not a failed check: the test stopped while importing, setting up or
    # tearing down (pytest's <error>). Often the environment, sometimes renamed code (SessionWalk dogfooding).
    errored: bool = False
    not_built: bool = False  # the test or the code it imports didn't compile, so nothing ran at all


def junit(report_path: Path, ids: list[str]) -> Attribution | None:
    if not report_path.is_file():
        return None
    try:
        tree = ET.parse(report_path)  # local file written by the runner SeamSpec just started
    except ET.ParseError:
        return None
    failed: set[str] = set()
    passed: dict[str, int] = defaultdict(int)
    if any(case.get("name") is None for case in tree.iter("testcase")):
        return None  # pytest was stopped inside this test and left the rest out (`stopped_early`)
    for case in tree.iter("testcase"):
        where = " ".join(case.get(k, "") for k in ("file", "classname", "name"))
        owners = {i for i in ids if i in where}
        if case.find("failure") is not None or case.find("error") is not None:
            failed |= owners
        elif case.find("skipped") is None:
            for o in owners:
                passed[o] += 1
    empty = {i for i in ids if passed[i] == 0} - failed
    return failed, empty


_PYTEST_EXIT = re.compile(r"^(?:\x1b\[[\d;]*m)*!+ _pytest\.outcomes\.Exit\b", re.MULTILINE)


def stopped_early(output: str) -> bool:
    """Did `pytest.exit()` end the run? It can do so with exit code 0 and a report of only the tests that ran
    before it; stopped while a test is torn down, nothing in that report shows it (Gemini, R22-F01)."""
    return _PYTEST_EXIT.search(output) is not None


_STACK_LINE = re.compile(r"^\s*(❯|at)\s", re.MULTILINE)  # vitest / node stacks list the deepest frame first


def _line_in_harness(body: str, inv_id: str) -> int | None:
    """The line of the rule's own test file where the failure happened. Its path contains the rule's
    id (§12A.4). A pytest traceback ends at the failing line; a JavaScript stack starts with it."""
    found = re.findall(rf"[^\s:()]*{re.escape(inv_id)}[^\s:()]*:(\d+)", body)
    if not found:
        return None
    return int(found[0] if _STACK_LINE.search(body) else found[-1])


def _message(node: ET.Element) -> str:
    """The failure's first line. pytest reports a collection error as the bare words "collection
    failure" and keeps the reason (an ImportError, say) in the body's `E   ` lines."""
    first = next((ln.strip() for ln in (node.get("message") or "").splitlines() if ln.strip()), "")
    body = node.text or ""
    if not first or first == "collection failure":
        reasons = [ln[1:].strip() for ln in body.splitlines() if ln.startswith("E ") and ln[1:].strip()]
        first = (reasons[-1] if reasons else first) or next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
    first = first or "failed (the runner's report gives no message)"
    return first if len(first) <= MESSAGE_MAX else first[: MESSAGE_MAX - 1].rstrip() + "…"


def junit_checks(report_path: Path, ids: list[str]) -> dict[str, list[FailedCheck]]:
    """What failed, per invariant, read from the same JUnit report as `junit()`. Identical failures
    (same line, same message) are counted, not repeated. Empty when the report is unusable: the
    caller then falls back to the runner's raw output."""
    try:
        tree = ET.parse(report_path)  # local file written by the runner SeamSpec just started
    except (OSError, ET.ParseError):
        return {}
    found: dict[str, dict[tuple[int | None, str, bool], int]] = defaultdict(dict)
    for case in tree.iter("testcase"):
        where = " ".join(case.get(k, "") for k in ("file", "classname", "name"))
        nodes = [(n, False) for n in case.findall("failure")] + [(n, True) for n in case.findall("error")]
        for node, errored in nodes:
            for owner in (i for i in ids if i in where):
                key = (_line_in_harness(node.text or "", owner), _message(node), errored)
                found[owner][key] = found[owner].get(key, 0) + 1
    return {
        owner: [FailedCheck(line, message, cases, errored) for (line, message, errored), cases in checks.items()]
        for owner, checks in found.items()
    }


def _go_events(stdout: str) -> Iterator[dict[str, Any] | str]:
    """The events of `go test -json`, and as text every line that isn't one."""
    for line in stdout.removesuffix("\n").split("\n"):  # not `splitlines`: a message may have a U+0085 in it
        try:
            event = json.loads(line)
        except ValueError:
            event = line
        yield event if isinstance(event, dict) else line


@dataclass
class _GoTests:
    """The tests of one package: which are running now, and which others each of them started. Go doesn't say who
    started a test, so that is every running one whose name its own begins with. For parallel tests called `a`
    and `a/b` that can be one too many; a pass is then not counted, never one counted that isn't there."""

    running: dict[str, bool] = field(default_factory=dict)  # name -> it waits, as a parallel test does first
    started: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))

    def see(self, action: object, test: str) -> None:
        if action == "run":
            for other, waits in self.running.items():
                if not waits and test.startswith(f"{other}/"):  # `a/b` after `a` ended is no part of it (R23-F10)
                    self.started[other].add(test)
            self.running[test] = False
        elif action in ("pause", "cont") and test in self.running:
            self.running[test] = action == "pause"
        elif action in ("pass", "fail", "skip"):
            self.running.pop(test, None)


def go_test_json(stdout: str, ids: list[str]) -> tuple[Attribution | None, str]:
    """Parse `go test -json`. Also returns plain-text output for the agent, compiler messages included.
    A package with "no test files" or only skipped tests passes no test, so it lands in `empty`. Go reports a
    test whose subtests were all skipped as passed, so only tests without subtests count (Gemini, R21-F02); and
    a fuzz test without a single input, which never calls its check, so of those only the inputs count (R23-F01).
    A stream cut short attributes nothing: a rule's package has no result of its own (each time it ran), or one
    that isn't a failure while one of its tests has none (Copilot on #141 and #143), or an event is cut off in
    the middle of its line. Every other line that isn't an event is the go command's own text."""
    failed: set[str] = set()
    passed: dict[str, set[str]] = defaultdict(set)  # package -> tests that passed
    tests: dict[str, _GoTests] = defaultdict(_GoTests)
    text: list[str] = []
    cut_short = False
    running: set[str] = set()  # packages without a result yet
    ended: set[str] = set()
    for ev in _go_events(stdout):
        if isinstance(ev, str):
            cut_short |= ev.lstrip().startswith("{")
            text.append(ev)
            continue
        owners = {i for i in ids if str(ev.get("Package", "")).endswith(i)}
        action = ev.get("Action")
        package, test = str(ev.get("Package", "")), str(ev.get("Test") or "")
        if owners and not test and action in ("pass", "fail", "skip"):
            cut_short |= action != "fail" and bool(tests[package].running)
            tests[package].running.clear()
            running.discard(package)
            ended.add(package)
        elif owners:
            cut_short |= action == "start" and package in running  # the run before this one never ended
            running.add(package)
            tests[package].see(action, test)
        if action == "fail":
            failed |= owners
        elif action == "pass" and test:
            passed[package].add(test)
        elif action in ("output", "build-output"):
            text.append(str(ev.get("Output", "")).rstrip("\n"))
    if cut_short or running or not all(any(p.endswith(i) for p in ended) for i in ids):
        return None, "\n".join(text)
    # A test that started others only holds them. A fuzz test itself never counts either, even without inputs
    ran = [
        p
        for p, done in passed.items()
        if any("/" in t or not t.startswith("Fuzz") for t in done if not tests[p].started.get(t))
    ]
    empty = {i for i in ids if not any(p.endswith(i) for p in ran)}
    return (failed, empty - failed), "\n".join(text)


def go_never_ran(stdout: str, tests: dict[str, set[str]]) -> dict[str, list[str]]:
    """Of the tests each rule's file has (`testview.go_tests`), those that never started. Code under test runs in
    the same program and can set Go's `-test.run` to leave one out; Go then says nothing about it (R23-F08)."""
    started = defaultdict(set)
    for ev in _go_events(stdout):
        if isinstance(ev, dict) and ev.get("Action") == "run":
            started[str(ev.get("Package", ""))].add(str(ev.get("Test")))
    missing = {}
    for inv_id, names in tests.items():
        ran = {t for package, done in started.items() if package.endswith(inv_id) for t in done}
        if names - ran:
            missing[inv_id] = sorted(names - ran)
    return missing


_GO_LOG = re.compile(r"^\s+(?:\S*/)?([^\s/:]+\.go):(\d+): ?(.*)$")  # `    seamspec_test.go:11: message`
_GO_BUILD = re.compile(r"^(\S+\.go):(\d+)(?::\d+)?: (.+)$")  # `calc/calc.go:3:23: message`
_GO_PANIC = re.compile(r"^(panic: .*?|fatal error: .*?)(?: \[recovered.*)?$")
_TESTIFY = re.compile(r"(?:^|\s)Error:\s+(.*?)(?=\s+(?:Test|Messages):\s|$)")
GO_BUILD_ERRORS_MAX = 3  # per rule; the full list is in the runner's output


def go_test_checks(stdout: str, harnesses: dict[str, str]) -> dict[str, list[FailedCheck]]:
    """What failed, per invariant, read from the same stream as `go_test_json`. `harnesses`: invariant id -> the
    path of its test file. A rule whose failure has no message (a bare `t.Fail()`) is left out: the caller then
    shows the runner's output."""
    printed: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)  # (package, test) -> (line, its type)
    builds: dict[str, list[str]] = defaultdict(list)
    failures: list[tuple[str, str, str]] = []  # package, test ("" for the package), the build that failed
    tests: dict[str, _GoTests] = defaultdict(_GoTests)
    for ev in _go_events(stdout):
        if isinstance(ev, str):
            continue
        action, output = ev.get("Action"), str(ev.get("Output", "")).rstrip("\n")
        package, test = str(ev.get("Package", "")), str(ev.get("Test") or "")
        if action == "build-output":
            builds[str(ev.get("ImportPath", ""))].append(output)
        elif action == "output":
            printed[package, test].append((output, str(ev.get("OutputType") or "")))
        else:
            tests[package].see(action, test)
            if action == "fail" and not test:  # a panic or `log.Fatal` ends the run before these have a result
                failures += [(package, t, "") for t in tests[package].running]
                tests[package].running.clear()
            if action == "fail":
                failures.append((package, test, str(ev.get("FailedBuild") or "")))
    found: dict[str, dict[tuple[int | None, str, bool, bool], int]] = defaultdict(dict)
    failed: dict[str, set[str]] = defaultdict(set)
    for package, test, _ in failures:
        failed[package].add(test)
    for package, test, build in failures:
        for owner in (i for i in harnesses if package.endswith(i)):
            harness = harnesses[owner]
            if build:
                checks = _go_build_errors(builds[build], harness)
            else:
                checks = _go_failures(printed[package, test], harness, setup=not test)
                if test and not checks and not tests[package].started.get(test, set()) & failed[package]:
                    checks = _go_last_words(printed[package, test], harness)
            for check in checks:
                key = (check.line, check.message, check.errored, check.not_built)
                found[owner][key] = found[owner].get(key, 0) + 1
    return {
        owner: [FailedCheck(line, message, cases, *flags) for (line, message, *flags), cases in checks.items()]
        for owner, checks in found.items()
    }


def _short(message: str) -> str:
    return message if len(message) <= MESSAGE_MAX else message[: MESSAGE_MAX - 1].rstrip() + "…"


def _go_check(file: str, line: str, message: str, harness: str) -> FailedCheck:
    """A message with its place: the line when it is in the rule's own test file, else written out."""
    here = PurePosixPath(harness)
    if file in (here.name, here.as_posix()):
        return FailedCheck(int(line), _short(message))
    return FailedCheck(None, _short(f"{file}:{line}: {message}"))


def _go_build_errors(lines: list[str], harness: str) -> list[FailedCheck]:
    """The compiler's first messages. Nothing ran, so none of them is a failed check."""
    found = [_go_check(m[1].removeprefix("./"), m[2], m[3], harness) for ln in lines if (m := _GO_BUILD.match(ln))]
    if not found:  # an error without a place, e.g. from go.mod
        found = [FailedCheck(None, _short(ln.strip())) for ln in lines if ln.strip() and not ln.startswith("#")][:1]
    return [replace(check, errored=True, not_built=True) for check in found[:GO_BUILD_ERRORS_MAX]]


def _go_failures(printed: list[tuple[str, str]], harness: str, setup: bool) -> list[FailedCheck]:
    """The panic, or else every `t.Error` / `t.Fatal` (Go marks those lines). `setup`: outside every test."""
    for at, (text, _) in enumerate(printed):
        if not (m := _GO_PANIC.match(text)):
            continue
        stack = "\n".join(ln for ln, _ in printed[at:])
        if re.search(r"^goroutine \d+ ", stack, re.MULTILINE):  # a real one, not code that prints the word
            place = re.search(rf"{re.escape('/'.join(PurePosixPath(harness).parts[-2:]))}:(\d+)", stack)
            return [FailedCheck(int(place[1]) if place else None, _short(m[1]), errored=setup)]
    found = []
    for at, (text, kind) in enumerate(printed):
        if kind == "error" and (m := _GO_LOG.match(text)):
            rest = []
            for ln, more in printed[at + 1 :]:
                if more != "error-continue":
                    break
                rest.append(ln)
            found.append(_go_check(m[1], m[2], _go_message(m[3], rest), harness))
    return found


def _go_message(first: str, rest: list[str]) -> str:
    """The first line of a message. testify starts with an empty one and puts the reason under `Error:`."""
    if first.strip():
        return first.strip()
    joined = " ".join(" ".join(rest).split())
    reason = _TESTIFY.search(joined)
    return (reason[1] if reason else joined) or "failed (the test gives no message)"


def _go_last_words(printed: list[tuple[str, str]], harness: str) -> list[FailedCheck]:
    """For a failed test without a marked error: a Go that doesn't mark them, `t.Log` then `t.Fail()`, an example
    with the wrong output, or code that ended the run (`log.Fatal`). The last thing it said."""
    lines = [ln for ln, kind in printed if ln.strip() and kind != "frame" and not ln.startswith(("=== ", "--- "))]
    if logged := [(at, m) for at, ln in enumerate(lines) if (m := _GO_LOG.match(ln))]:
        at, last = logged[-1]
        rest = [ln for ln in lines[at + 1 :] if ln.startswith(" " * 8)]  # how Go indents a message's other lines
        return [_go_check(last[1], last[2], _go_message(last[3], rest), harness)]
    if lines and lines[0] == "got:":  # an example: `got:`, its output, `want:`, the expected one
        return [FailedCheck(None, _short(" ".join(" ".join(lines).split())))]
    return [FailedCheck(None, _short(lines[-1].strip()))] if lines else []
