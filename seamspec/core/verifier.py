"""Runs invariant harnesses with configured runners (SPEC §12.2, §12A, §19.7).

Not a sandbox: harnesses and the project code they import run with the user's permissions.
What this module controls is *what* runs (argv from config, explicit harness paths), *how long*
(per-runner timeout inside one overall deadline, whole process group killed), *what it can see*
(scrubbed environment, no "under verification" flag) and *whether the result can be trusted*
(integrity hashes, runner config fingerprints, empty or all-skipped harnesses fail).
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import time
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from . import reports, testview
from .config import Config, RunnerCfg
from .hashing import sha256_file, sha256_text
from .models import Invariant, InvStatus, utcnow
from .store import Store, atomic_write

FINGERPRINTS_REL = Path(".seamspec") / "fingerprints.json"
LAST_VERIFY_REL = Path(".seamspec") / ".local" / "last_verify.json"
REPORTS_REL = Path(".seamspec") / ".local" / "reports"

# Everything else (AWS_*, GITHUB_TOKEN, *_API_KEY, PYTEST_ADDOPTS, GOFLAGS, ...) is dropped (§12.4.7).
# The last two groups say where Go keeps modules, its build cache and what `go env -w` saved: in a container or
# on Windows, not under HOME.
BASE_ENV_KEYS = frozenset(
    {
        *("PATH", "HOME", "USER", "LANG", "TERM", "TMPDIR", "SHELL", "SYSTEMROOT"),
        *("VIRTUAL_ENV", "PYTHONPATH", "NODE_PATH"),
        *("GOPATH", "GOMODCACHE", "GOCACHE", "XDG_CACHE_HOME", "LOCALAPPDATA"),
        *("GOENV", "XDG_CONFIG_HOME", "APPDATA"),
    }
)
# The project's own tool folders go ahead of PATH, so `pytest` / `npx` resolve to the project's
# copies without activating anything: hooks, the desktop app and GUI git clients start with a bare
# PATH (§12.4.7). An activated virtualenv (VIRTUAL_ENV set) wins over .venv / venv.
LOCAL_BIN_DIRS = (".venv/bin", ".venv/Scripts", "venv/bin", "venv/Scripts", "node_modules/.bin")

NO_REPORT = (
    "\nThe runner ended with exit code 0 but left no complete test report, so no test is known to have passed (counts"
    " as a failure)."
)
TIMED_OUT = "its test timed out"
STOPPED = "no test is known to have passed: the runner stopped without a complete report"


@dataclass
class RunnerResult:
    runner: str
    invariant_ids: list[str]
    passed: bool
    output: str
    duration_s: float
    timed_out: bool = False
    incomplete: bool = False  # not run, or cut off, because the overall deadline was reached
    failed_ids: list[str] | None = None  # None = not attributed; the whole group counts as failing
    could_not_run: bool = False  # missing runner executable or unknown runner: no test ran at all
    no_report: bool = False  # the runner left no complete report though asked for one: which tests ran is unknown
    unfinished: dict[str, str] = field(default_factory=dict)  # rules rerun alone without a result, and why
    # What failed, per invariant, when the runner's report says (the readable summary, ADR-20261013-4e9b).
    checks: dict[str, list[reports.FailedCheck]] = field(default_factory=dict)


@dataclass
class VerifyReport:
    passed: bool
    integrity_failures: list[str] = field(default_factory=list)  # "inv_x: harness modified ..."
    config_failures: list[str] = field(default_factory=list)  # runner config fingerprint mismatches
    results: list[RunnerResult] = field(default_factory=list)
    incomplete: bool = False  # deadline reached: an explicit outcome, never a silent pass

    @property
    def failing_ids(self) -> list[str]:
        ids = [msg.split(":", 1)[0] for msg in self.integrity_failures]
        for r in self.results:
            if not r.passed and not r.incomplete:
                ids.extend(r.failed_ids if r.failed_ids is not None else r.invariant_ids)
        return sorted(set(ids))

    @property
    def checked(self) -> int:
        """How many rules this run reached a result for: not those of a runner that couldn't start, was
        stopped by a timeout or the deadline, or failed without a report."""
        ran = sum(
            len(r.invariant_ids)
            for r in self.results
            if not (r.incomplete or r.timed_out or r.could_not_run or r.no_report or r.unfinished)
        )
        return ran + len(self.integrity_failures)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["failing_ids"] = self.failing_ids
        return data


def _truncate(text: str, limit: int) -> str:
    """Keep the head and the (usually more useful) tail of long output."""
    if len(text) <= limit:
        return text
    head = limit // 4
    tail = limit - head
    return f"{text[:head]}\n... [truncated {len(text) - limit} chars] ...\n{text[-tail:]}"


def _beside(root: Path, inv: Invariant) -> str | None:
    """Anything next to a test that has a folder of its own (Go: one package per rule). Go compiles every file
    there into the test, so one more could decide what runs, and it reads a fuzz test's inputs from a `testdata`
    folder there, which no hash covers (Gemini, R23-F07). Names Go skips (`.` and `_`, like `.DS_Store`) don't
    count, unless the test embeds files: `//go:embed` can name one of those too (Copilot, #145)."""
    harness = root / inv.verification.harness_path
    if inv.id not in harness.parent.name or not harness.parent.is_dir():
        return None
    embeds = harness.is_file() and b"//go:embed" in harness.read_bytes()
    others = sorted(
        f.name for f in harness.parent.iterdir() if f != harness and (embeds or not f.name.startswith((".", "_")))
    )
    if not others:
        return None
    folder = PurePosixPath(inv.verification.harness_path).parent
    return f"{inv.id}: {folder} holds more than the rule's test ({', '.join(others)}); remove what doesn't belong"


def _go_tests(root: Path, invs: Sequence[Invariant]) -> dict[str, set[str]]:
    """The tests each rule's file has, as far as it can be read."""
    found = {}
    for inv in invs:
        with contextlib.suppress(OSError, UnicodeDecodeError):
            found[inv.id] = testview.go_tests((root / inv.verification.harness_path).read_text(encoding="utf-8"))
    return found


def check_integrity(root: Path, inv: Invariant) -> str | None:
    """LOCKED harness and assertion must match the hashes taken at approval, and a test that has a folder of its
    own must be alone in it, whatever the rule's status."""
    if problem := _beside(root, inv):
        return problem
    if inv.status != InvStatus.LOCKED:
        return None
    harness = root / inv.verification.harness_path
    if not harness.is_file():
        return f"{inv.id}: harness missing ({inv.verification.harness_path})"
    if sha256_file(harness) != inv.verification.harness_sha256:
        return f"{inv.id}: harness modified since approval"
    if sha256_text(inv.assertion) != inv.verification.assertion_sha256:
        return f"{inv.id}: assertion modified since approval"
    return None


def parse_fingerprints(text: str) -> dict[str, str]:
    """Raises ValueError when `text` isn't a JSON object."""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return {str(k): str(v) for k, v in data.items()}


def _saved_fingerprints(root: Path) -> tuple[dict[str, str], str | None]:
    """(what a human confirmed, why the file can't be read). An unreadable file, e.g. one with merge
    conflict markers, confirms nothing: checks fail and say so, instead of crashing."""
    path = root / FINGERPRINTS_REL
    if not path.is_file():
        return {}, None
    try:
        return parse_fingerprints(path.read_text(encoding="utf-8")), None
    except (OSError, ValueError) as exc:  # ValueError covers bad JSON and bad UTF-8
        return {}, (
            f"{FINGERPRINTS_REL.as_posix()}: can't be read ({exc}). Resolve the merge conflict or restore the file"
            " from git, or confirm the runner config again with `seamspec review`"
        )


def read_fingerprints(root: Path) -> dict[str, str]:
    """What a human confirmed; empty when the file is missing or can't be read (`fingerprints_problem`)."""
    return _saved_fingerprints(root)[0]


def fingerprints_problem(root: Path) -> str | None:
    """Why the confirmed fingerprints can't be read, or None."""
    return _saved_fingerprints(root)[1]


def current_fingerprints(root: Path, cfg: Config) -> dict[str, str]:
    """Hashes of every runner's config files as they are now. Nothing is written."""
    return {
        rel: sha256_file(root / rel)
        for runner in cfg.runners.values()
        for rel in runner.config_files
        if (root / rel).is_file()
    }


def confirm_fingerprints(store: Store, prints: dict[str, str]) -> None:
    """Record runner config a human has just confirmed (`init`, approval, review)."""
    with store.lock:
        atomic_write(store.root / FINGERPRINTS_REL, json.dumps(prints, indent=2, sort_keys=True) + "\n")


def check_fingerprints(root: Path, cfg: Config, confirmed: dict[str, str] | None = None) -> list[str]:
    """Runner config files must match what a human confirmed (§12.2). `approve` passes the hashes
    the human is confirming right now, so a failed approval writes nothing (§19.8)."""
    unreadable = None
    if confirmed is None:
        confirmed, unreadable = _saved_fingerprints(root)
    problems = [unreadable] if unreadable else []
    for runner in cfg.runners.values():
        for rel in runner.config_files:
            f = root / rel
            actual = sha256_file(f) if f.is_file() else None
            if actual is None:
                problems.append(f"{rel}: runner config file is missing")
            elif not unreadable and actual != confirmed.get(rel):  # unreadable: said once, above
                problems.append(f"{rel}: changed since it was last confirmed in `seamspec review`")
    return problems


def local_bin_dirs(root: Path, environ: Mapping[str, str]) -> list[str]:
    """The project's own tool folders that exist, in `LOCAL_BIN_DIRS` order."""
    skip_venvs = bool(environ.get("VIRTUAL_ENV"))
    return [
        str(root / rel)
        for rel in LOCAL_BIN_DIRS
        if not (skip_venvs and rel.split("/")[0] in (".venv", "venv")) and (root / rel).is_dir()
    ]


def build_env(
    cfg: Config,
    environ: Mapping[str, str] | None = None,
    root: Path | None = None,
    overrides: Mapping[str, str] | None = None,
    first_on_path: Sequence[str] = (),
) -> dict[str, str]:
    """Minimal environment for test runs (§12.4.7). Deliberately NO "under verification" flag:
    code must not be able to tell it is being checked. `overrides` (a runner's `env`) apply
    first; with `root`, the project's own tool folders then go ahead of the resulting PATH.
    `first_on_path` goes ahead of those: red-green uses it for its copy of the runner's start
    script (§11.4). PATH stays the only variable SeamSpec sets itself."""
    source = os.environ if environ is None else environ
    allowed = BASE_ENV_KEYS | set(cfg.execution.env_passthrough)
    env = {k: v for k, v in source.items() if k in allowed or k.startswith("LC_")} | dict(overrides or {})
    local = [*first_on_path, *(local_bin_dirs(root, env) if root is not None else [])]
    if local:
        env["PATH"] = os.pathsep.join([*local, *([env["PATH"]] if env.get("PATH") else [])])
    return env


def expand_argv(runner: RunnerCfg, invs: list[Invariant], report_path: Path) -> list[str]:
    """Build argv from config tokens. The only per-invariant values are harness paths that
    SeamSpec generated itself, never agent-supplied strings (§12.2)."""
    per_harness: list[str] = []
    seen: set[tuple[str, ...]] = set()
    for inv in invs:
        p = PurePosixPath(inv.verification.harness_path)
        values = {"path": str(p), "dir": f"./{p.parent}", "stem": p.stem, "id": inv.id}
        chunk = tuple(t.format_map(values) for t in runner.each)
        if chunk not in seen:
            seen.add(chunk)
            per_harness.extend(chunk)
    argv: list[str] = []
    for token in runner.cmd:
        if token in ("{each}", "{harnesses}"):
            argv.extend(per_harness)
        else:
            argv.append(token.replace("{report}", str(report_path)))
    return argv


def _kill_group(proc: subprocess.Popen[str]) -> None:
    """Kill the runner and everything it spawned (vitest workers, npx children, cargo)."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:  # pragma: no cover - Windows is best effort in v0.1
            proc.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):  # pipes held by an unkillable child
        proc.communicate(timeout=5)


def runner_env(
    root: Path, cfg: Config, runner: RunnerCfg, report_path: Path, first_on_path: Sequence[str] = ()
) -> dict[str, str]:
    """The environment a runner is started with."""
    overrides = {k: v.replace("{report}", str(report_path)) for k, v in runner.env.items()}
    return build_env(cfg, root=root, overrides=overrides, first_on_path=first_on_path)


def _invoke(
    root: Path,
    cfg: Config,
    name: str,
    runner: RunnerCfg,
    invs: list[Invariant],
    deadline: float | None,
    first_on_path: Sequence[str] = (),
) -> RunnerResult:
    ids = [i.id for i in invs]
    budget = float(cfg.verify.timeout_seconds)
    if deadline is not None:
        budget = min(budget, deadline - time.monotonic())
        if budget <= 0:
            return RunnerResult(name, ids, False, "Not run: verification deadline reached.", 0.0, incomplete=True)

    report_path = root / REPORTS_REL / f"{name}.xml"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.unlink(missing_ok=True)  # never read a stale report
    argv = expand_argv(runner, invs, report_path)
    env = runner_env(root, cfg, runner, report_path, first_on_path)
    if "/" not in argv[0] and os.sep not in argv[0]:  # look it up on the run's PATH (Windows ignores env PATH)
        argv[0] = shutil.which(argv[0], path=env.get("PATH", "")) or argv[0]
    go_tests = _go_tests(root, invs) if runner.report == "go-test-json" else {}  # read before any code runs

    start = time.monotonic()
    try:
        proc = subprocess.Popen(
            argv,
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            shell=False,
            env=env,
            start_new_session=True,
        )
    except FileNotFoundError:
        return RunnerResult(
            name,
            ids,
            False,
            f"Runner executable '{argv[0]}' not found on PATH or in the project's .venv, venv or "
            "node_modules/.bin. Install it or fix config.toml.",
            0.0,
            could_not_run=True,
        )
    try:
        stdout, stderr = proc.communicate(timeout=budget)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        cut_by_deadline = deadline is not None and time.monotonic() >= deadline - 0.5
        return RunnerResult(
            name,
            ids,
            False,
            f"Timed out after {budget:.0f}s; the runner and its child processes were stopped.",
            time.monotonic() - start,
            timed_out=True,
            incomplete=cut_by_deadline,
        )
    except BaseException:  # Ctrl-C doesn't reach the runner: it has its own session, so stop it here
        _kill_group(proc)
        raise

    stdout = stdout or ""
    attributed: reports.Attribution | None = None
    checks: dict[str, list[reports.FailedCheck]] = {}
    never_ran: dict[str, list[str]] = {}
    if runner.report == "junit":
        # Both streams: a `cmd` that wraps pytest may send its output to stderr (Copilot on #141)
        cut_short = reports.stopped_early(stdout) or reports.stopped_early(stderr or "")
        attributed = None if cut_short else reports.junit(report_path, ids)
        checks = reports.junit_checks(report_path, ids)
    elif runner.report == "go-test-json":
        checks = reports.go_test_checks(stdout, {i.id: i.verification.harness_path for i in invs})
        never_ran = reports.go_never_ran(stdout, go_tests)
        attributed, stdout = reports.go_test_json(stdout, ids)

    output = stdout + (("\n" + stderr) if stderr else "")
    if attributed is None:
        # Only `report = "none"` may go by the exit code. Without the report a runner was asked for, exit code 0
        # says nothing: tested code that ends the process (`os._exit(0)`) leaves the same (ADR-20261230-a872).
        passed, failed_ids = runner.report == "none" and proc.returncode == 0, None
        if runner.report != "none" and proc.returncode == 0:
            asked = runner.report != "junit" or any("{report}" in t for t in (*runner.cmd, *runner.env.values()))
            output += NO_REPORT + (
                " Usually the code under test ended the run, for example with `os._exit(0)`."
                if asked
                else f" The `cmd` of [runners.{name}] in config.toml doesn't say where to write it: add {{report}}."
            )
    else:
        failed, empty = attributed
        partial = {i: names for i, names in never_ran.items() if i not in failed | empty}
        bad = failed | empty | set(partial)
        passed = proc.returncode == 0 and not bad
        failed_ids = sorted(bad) if bad else None  # nothing attributed on a failure = unknown
        if empty:
            output += "\nRan no tests, or skipped every test (counts as a failure): " + ", ".join(sorted(empty))
            for inv_id in empty:
                checks[inv_id] = [
                    reports.FailedCheck(None, "ran no tests, or skipped every test (counts as a failure)")
                ]
        for inv_id, names in sorted(partial.items()):
            message = f"{', '.join(names)} never ran (counts as a failure)"
            output += f"\n{inv_id}: {message}"
            checks[inv_id] = [reports.FailedCheck(None, message)]
    output = _truncate(output, cfg.verify.max_output_chars)
    return RunnerResult(
        name,
        ids,
        passed,
        output,
        time.monotonic() - start,
        failed_ids=failed_ids,
        no_report=not passed and attributed is None and runner.report != "none",
        checks={} if passed else checks,
    )


def run(
    root: Path,
    cfg: Config,
    invariants: list[Invariant],
    deadline: float | None = None,
    fingerprints: dict[str, str] | None = None,
    first_on_path: Mapping[str, Sequence[str]] | None = None,
) -> VerifyReport:
    """Verify `invariants`. `deadline` is a time.monotonic() value: hooks pass
    now + verify.stop_deadline_seconds; pre-commit and CI pass None (no deadline, always the full set).
    `fingerprints` overrides the committed fingerprints.json (used by approve, §19.8).
    `first_on_path`: for each runner, folders put first on its PATH (red-green and the commit check, §11.4)."""
    report = VerifyReport(passed=True)
    report.config_failures = check_fingerprints(root, cfg, fingerprints)

    runnable: list[Invariant] = []
    for inv in invariants:
        problem = check_integrity(root, inv)
        if problem:
            report.integrity_failures.append(problem)
        else:
            runnable.append(inv)

    by_runner: dict[str, list[Invariant]] = defaultdict(list)
    for inv in runnable:
        by_runner[inv.verification.runner].append(inv)

    for name, invs in by_runner.items():
        runner = cfg.runners.get(name)
        if runner is None:
            report.results.append(
                RunnerResult(
                    name,
                    [i.id for i in invs],
                    False,
                    f"Unknown runner '{name}' in config.toml",
                    0.0,
                    could_not_run=True,
                )
            )
            continue

        first = (first_on_path or {}).get(name, ())
        result = _invoke(root, cfg, name, runner, invs, deadline, first)
        # Fallback attribution (§12A.4): rerun each harness alone, while time remains.
        if (
            not result.passed
            and not result.timed_out
            and result.failed_ids is None
            and 1 < len(invs) <= cfg.verify.isolate_on_failure
        ):
            alone: list[str] = []
            no_report = result.no_report  # stays true when no rule alone explains it (Copilot on #143)
            for inv in invs:
                single = _invoke(root, cfg, name, runner, [inv], deadline, first)
                if single.incomplete:
                    alone = []  # out of time: keep the group result unattributed
                    result.no_report = no_report
                    result.unfinished = {}
                    break
                result.no_report |= single.no_report
                if single.timed_out or single.no_report:
                    result.unfinished[inv.id] = TIMED_OUT if single.timed_out else STOPPED
                if not single.passed:
                    alone.append(inv.id)
                    result.checks.update(single.checks)
            result.failed_ids = alone or None
        report.results.append(result)

    report.incomplete = any(r.incomplete for r in report.results)
    report.passed = (
        not report.integrity_failures
        and not report.config_failures
        and not report.incomplete
        and all(r.passed for r in report.results)
    )
    return report


def save_last(root: Path, report: VerifyReport, locked: int) -> None:
    """Record the latest result for `seamspec status` and the Stop hook (§12.2). `locked`: how many rules
    are locked, so a run of only some of them (`--changed`, a scoped Stop) isn't shown as a full one."""
    at = utcnow().isoformat().replace("+00:00", "Z")
    data = {"at": at, "checked": report.checked, "locked": locked, **report.to_dict()}
    atomic_write(root / LAST_VERIFY_REL, json.dumps(data, indent=2) + "\n")
