"""Red-green check: does a proposed test fail *without* the change? (SPEC §11.4)

Information for the human reviewer, never a gate. A test that already passes on `HEAD` either
protects behavior that existed before (fine for characterization tests) or checks nothing (a
strong hint on a brand-new feature).

How: run the proposed test on the working tree, then in a temporary detached `git worktree` of
`HEAD`. The worktree gets SeamSpec's *current* settings (config.toml and each runner's config
files, so both runs use the same runner) and links to the project's `.venv` / `node_modules`,
which a fresh worktree doesn't have. The worktree is always removed afterwards.

The HEAD run must import HEAD's code. A project installed in editable mode (`uv sync`,
`pip install -e`) has its virtualenv point at the *working tree*, so the linked `.venv` would hand
the HEAD run today's code and the answer would be a false "no" (dogfooding finding,
ADR-20261011-3c7e). So the worktree gets a stand-in for the virtualenv (`venvcopy`) whose Python points
every import path inside the repository at the worktree when it starts, in the runner and in every
Python it starts (ADR-20261225-9e41); the runner's own start script does the same again and leaves a
file as proof. Only PATH is used for that, never a new environment variable (§12.4.7). Where that
can't be done and an editable install is present, the answer is "n/a", never a guess.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from . import venvcopy, verifier
from .config import Config
from .hashing import sha256_bytes
from .lifecycle import LifecycleError, harness_in_place
from .models import Invariant
from .reports import FailedCheck
from .root import CONFIG_REL
from .store import Store

Verdict = Literal["yes", "no", "n/a"]
LINKED = (".venv", "venv", "node_modules")


# What a HEAD failure looks like when the code under test simply isn't there yet (dogfooding #9,
# ADR-20261013-a5d3): the test can't import or find what it tests. Matched against the first line
# of each failure in the runner's report, never against terminal output. A test that didn't compile there
# (`FailedCheck.not_built`) is the same: it compiles with the change, and nothing ran without it.
MISSING_CODE = re.compile(
    r"^(ModuleNotFoundError|ImportError|FileNotFoundError|NameError)\b"
    r"|^AttributeError: (partially initialized )?(module|type object) .*\bhas no attribute\b"
    r"|Cannot find module|Failed to resolve import|does not provide an export named"
    r"|\bis not a function\b|\bis not defined\b|\bis not a constructor\b"
)
ON_HEAD_MAX = 120


@dataclass
class RedGreen:
    verdict: Verdict  # "yes" = fails without the change (good), "no" = passes on HEAD too
    detail: str  # one line for the reviewer
    # "yes", but only because HEAD doesn't have the code the test needs. True for any test of new
    # code, so it says nothing about whether the test would catch a wrong change.
    new_code: bool = False
    proposal_id: str | None = None

    def line(self) -> str:
        """The one line the reviewer reads: the verdict in capitals, then why."""
        verdict = {"yes": "YES", "no": "NO", "n/a": "COULDN'T TELL"}[self.verdict]
        if self.new_code:
            verdict = "YES, BUT ONLY BECAUSE THE CODE IS NEW"
        return f"Fails without your change: {verdict} ({self.detail})"

    def hint(self) -> str | None:
        """What the reviewer can do when the verdict proves little."""
        if not self.new_code:
            return None
        target = f" --proposed {self.proposal_id}" if self.proposal_id else ""
        return (
            "To see this test catch something: break the new code on purpose, run "
            f"`seamspec verify{target}`, and check that it fails."
        )


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _ran_tests(report: verifier.VerifyReport) -> bool:
    """False when the run couldn't really happen (deadline, missing runner, config mismatch)."""
    if report.config_failures or report.integrity_failures or report.incomplete:
        return False
    return not any(r.could_not_run for r in report.results)


def check(store: Store, cfg: Config, inv: Invariant, harness_sha256: str | None = None) -> RedGreen:
    """`harness_sha256`: of the test the person was shown; another one isn't run. The file is read once, so both
    runs are of the same test."""
    root = store.root
    prints = verifier.current_fingerprints(root, cfg)
    try:
        code = (root / inv.verification.harness_path).read_bytes()
    except OSError as exc:
        return RedGreen("n/a", f"couldn't run it here: {exc}")
    if harness_sha256 is not None and sha256_bytes(code) != harness_sha256:
        return RedGreen("n/a", "the test changed after it was shown to you, so it wasn't run")

    # 1. Working tree: the proposal should pass here.
    try:
        with harness_in_place(store, cfg, inv, code) as staged:
            now = verifier.run(root, cfg, [staged], fingerprints=prints)
    except (LifecycleError, OSError) as exc:
        return RedGreen("n/a", f"couldn't run it here: {exc}")
    if not _ran_tests(now):
        return RedGreen("n/a", "the test couldn't run on your working tree")
    if not now.passed:
        return RedGreen("n/a", "it fails on your working tree too, so approval would be refused")

    # 2. HEAD, in a throwaway worktree.
    prefix = _git(root, "rev-parse", "--show-prefix")
    head = _git(root, "rev-parse", "--verify", "-q", "HEAD")
    if prefix is None or prefix.returncode != 0:
        return RedGreen("n/a", "not a git repository, so there's no HEAD to compare with")
    if head is None or head.returncode != 0:
        return RedGreen("n/a", "no commits yet, so there's no HEAD to compare with")

    tmp = Path(tempfile.mkdtemp(prefix="seamspec-redgreen-"))
    wt = tmp / "head"
    added = _git(root, "worktree", "add", "--detach", "-q", str(wt), "HEAD")
    try:
        if added is None or added.returncode != 0:
            return RedGreen("n/a", "couldn't create a temporary worktree of HEAD")
        wt_root = wt / prefix.stdout.strip()
        top = _git(root, "rev-parse", "--show-toplevel")
        top_dir = Path(top.stdout.strip()) if top is not None and top.returncode == 0 else root
        shims = tmp / "bin"
        try:
            wt_root.mkdir(parents=True, exist_ok=True)
            _prepare(root, wt_root, cfg, inv, code, shims, top_dir, wt)
        except OSError as exc:  # e.g. symlinks not allowed (Windows), permissions
            return RedGreen("n/a", f"couldn't prepare the HEAD copy: {exc}")
        runner = cfg.runners[inv.verification.runner]
        staged_head = inv.model_copy(
            update={"verification": inv.verification.model_copy(update={"harness_path": runner.harness_path(inv.id)})}
        )
        try:
            shim = shim_runner(cfg, inv.verification.runner, wt_root, shims, top_dir, wt)
            path, complete = python_on_path(cfg, inv.verification.runner, wt_root, shims, top_dir, wt)
            first = {inv.verification.runner: shim.first_on_path if shim else path}
            before = verifier.run(wt_root, cfg, [staged_head], fingerprints=prints, first_on_path=first)
        except OSError as exc:
            return RedGreen("n/a", f"couldn't run the test against HEAD: {exc}")
        if shim and not (shims / APPLIED).exists():
            # The copied start script didn't get through its first lines, so a failure here says
            # nothing about the test. Never read that as "fails without your change".
            return RedGreen("n/a", "the test runner couldn't be started for the last commit's code")
        if shim:
            proved = shim.covered and (shims / applied_marker(shim.script)).exists()
        else:  # Go or Node: not a Python that could import today's code (Gemini, R23-F02)
            proved = complete and starts_without_python(cfg, inv.verification.runner, wt_root, top_dir, root, wt)
        if editable_install(root, top_dir, os.environ) and not proved:
            return RedGreen("n/a", "this project is installed in editable mode, and the test couldn't be pointed at "
                            "the last commit's code")  # fmt: skip
    finally:
        _git(root, "worktree", "remove", "--force", str(wt))
        shutil.rmtree(tmp, ignore_errors=True)
        _git(root, "worktree", "prune")

    if not _ran_tests(before) or any(r.no_report for r in before.results):  # stopped before any test, say
        return RedGreen("n/a", "the test couldn't run against HEAD")
    if before.passed:
        return RedGreen("no", "it passes on HEAD too: fine if it protects behavior that already existed")
    failures = _head_failures(before, inv.id)
    said = [check.message for check in failures]
    if said and all(check.not_built or MISSING_CODE.search(check.message) for check in failures):
        return RedGreen(
            "yes",
            f"the last commit doesn't have what this test needs: {_cut(said[0])}. Expected for new code, but it "
            "doesn't show the test would catch a wrong change",
            new_code=True,
            proposal_id=inv.id,
        )
    on_head = f"; on HEAD: {_cut(said[0])}" if said else ""
    return RedGreen("yes", f"it fails on HEAD and passes with your change{on_head}")


def _head_failures(report: verifier.VerifyReport, inv_id: str) -> list[FailedCheck]:
    """Each failure of this test on HEAD, when the runner's report gives them."""
    return [check for result in report.results for check in result.checks.get(inv_id, [])]


def _cut(text: str) -> str:
    return text if len(text) <= ON_HEAD_MAX else text[: ON_HEAD_MAX - 1].rstrip() + "…"


def _prepare(
    root: Path, wt_root: Path, cfg: Config, inv: Invariant, code: bytes, shims: Path, top: Path, wt: Path
) -> None:
    """Give the HEAD worktree today's SeamSpec settings, the proposed test and the project's envs."""
    files = [CONFIG_REL.as_posix(), *(rel for r in cfg.runners.values() for rel in r.config_files)]
    for rel in files:
        src = root / rel
        if src.is_file():
            dst = wt_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
    runner = cfg.runners[inv.verification.runner]
    dst = wt_root / runner.harness_path(inv.id)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(code)
    venvcopy.link_or_copy(root, wt_root, LINKED, shims, top, wt)


# --- the HEAD run imports HEAD's code ---------------------------------------------------------------

APPLIED = "applied"  # written by the redirect when it has run


def applied_marker(script: str) -> str:
    """The file the redirect in start-script copy `script` writes as well, so the commit check can
    tell which runners were redirected, not only that one was (ADR-20261026-5b8e)."""
    return f"{APPLIED}.{script}"


# A start script that runs the tests in its own process. Another one (poetry, a wrapper that starts the real
# pytest) may hand them to a Python nobody redirected, so its run proves nothing.
RUNS_TESTS = re.compile(
    r"^\s*(?:from|import)\s+(?:_?pytest|coverage)\b|load_entry_point\(\s*['\"](?:pytest|coverage)\b", re.MULTILINE
)


@dataclass(frozen=True)
class Shim:
    """How a runner is started so that it imports the copy's code."""

    script: str  # the file name of the start-script copy
    first_on_path: tuple[str, ...]
    covered: bool  # every Python process of the run is redirected, not only the first


def _start_script(cfg: Config, name: str, wt_root: Path) -> Path | None:
    """The file runner `name` starts: its command found on the runner's PATH, or a path to it."""
    runner = cfg.runners[name]
    command = runner.cmd[0]
    if "/" in command or os.sep in command:
        path = Path(command) if Path(command).is_absolute() else wt_root / command
        return path if path.is_file() else None
    # The same environment the verifier starts this runner with, so a runner's own PATH counts. The
    # runner starts in `wt_root`, so a relative PATH entry is relative to it, not to this process (#101).
    env = verifier.runner_env(wt_root, cfg, runner, wt_root / verifier.REPORTS_REL / f"{name}.xml")
    entries = [e if os.path.isabs(e) else str(wt_root / e) for e in env.get("PATH", "").split(os.pathsep)]
    found = shutil.which(command, path=os.pathsep.join(entries))
    return Path(found) if found is not None else None


def shim_runner(cfg: Config, name: str, wt_root: Path, shims: Path, top: Path, wt: Path) -> Shim | None:
    """Write a copy of runner `name`'s start script that redirects imports first, started by the stand-in for its
    virtualenv, so that every Python it starts is redirected too (`venvcopy`). None when the runner isn't started
    from a Python script SeamSpec can copy (a path, a binary, a Windows launcher)."""
    command = cfg.runners[name].cmd[0]
    if "/" in command or os.sep in command:
        return None  # started by its path, so a copy first on PATH wouldn't be used
    script = _start_script(cfg, name, wt_root)
    if script is None:
        return None
    if (venv := venvcopy.for_command(script, shims, top, wt)) is None:
        return Shim(script.name, (str(shims),), False) if write_shim(script, shims, top, wt) else None
    real, stand_in = venv
    source = stand_in / "bin" / Path(os.path.realpath(script)).name  # a link may have another name
    if not write_shim(source, shims, top, wt, real, stand_in, script.name):
        return None
    path, complete = python_on_path(cfg, name, wt_root, shims, top, wt)
    runs_tests = RUNS_TESTS.search(source.read_text(encoding="utf-8")) is not None
    covered = runs_tests and complete and not venvcopy.linked_without_stand_in(wt_root)
    return Shim(script.name, (str(shims), *path), covered)


def python_on_path(cfg: Config, name: str, wt_root: Path, shims: Path, top: Path, wt: Path) -> tuple[list[str], bool]:
    """What goes first on runner `name`'s PATH so that a Python its tests start, whatever language they are in,
    imports the copy's code too; and False when a virtualenv there has no stand-in (Copilot, #145)."""
    env = verifier.runner_env(wt_root, cfg, cfg.runners[name], wt_root / verifier.REPORTS_REL / f"{name}.xml")
    return venvcopy.on_path(env.get("PATH", ""), wt_root, shims, top, wt)


def starts_without_python(
    cfg: Config, name: str, wt_root: Path, top: Path, root: Path | None = None, wt: Path | None = None
) -> bool:
    """True only when runner `name` itself is known not to be Python (`python_on_path` is for one that its tests
    start): its start script runs Node (npx, vitest, jest) or it is the go command (the program or a version
    manager's shell script, never the runner's name in config.toml), so an editable Python install can't hand it
    the working tree's code. Anything else, another binary, `python -m`, `uv run`, may import the project's Python
    code. A start script inside the repository `top` itself (not the `node_modules` or virtualenv of `top` or of
    the SeamSpec project `root` inside it) gets no exemption: started by that path, it would run the working
    tree's copy and import beside it (#101). Nor does one in the copy `wt` (`./go`): it can start the real
    virtualenv by its full path (Copilot, #145)."""
    script = _start_script(cfg, name, wt_root)
    if script is None:
        return False
    real, trees = os.path.realpath(script), [top, wt or wt_root]
    deps = [os.path.realpath(base / d) for base in dict.fromkeys([*trees, root or top, wt_root]) for d in LINKED]
    inside = any(real.startswith(os.path.realpath(t) + os.sep) for t in trees)
    if inside and not any(real.startswith(d + os.sep) for d in deps):
        return False
    try:
        with script.open("rb") as f:
            first = f.readline(256)
    except OSError:
        return False
    go = script.name in ("go", "go.exe")
    if not first.startswith(b"#!"):
        return go
    if any(c in first for c in (b"'", b'"', b"\\")):  # quoting we don't parse: no exemption (#101)
        return False
    return _interpreter(first) in (("sh", "bash", "dash", "zsh") if go else ("node", "nodejs", "bun", "deno"))


def _interpreter(first: bytes) -> str:
    """The program a `#!` line runs: its own name, or the one `env` starts. After `env`, only `-S`
    and `NAME=value` are understood; any other option (`-u NAME`, `-i`) gives "" so the runner gets
    no exemption, since its operand could be taken for the program (#101)."""
    words = first[2:].decode("utf-8", "replace").split()
    name = os.path.basename(words[0]) if words else ""
    if name != "env":
        return name
    for word in words[1:]:
        if word in ("-S", "--split-string") or ("=" in word and not word.startswith("-")):
            continue
        return "" if word.startswith("-") else os.path.basename(word)
    return ""


def write_shim(
    script: Path,
    shims: Path,
    top: Path,
    wt: Path,
    real: Path | None = None,
    stand_in: Path | None = None,
    name: str | None = None,
) -> bool:
    """Copy `script` into `shims` with the redirect inserted: again after Python's own start-up, for what that
    leaves (a project without a virtualenv) and to prove which process ran. With a `stand_in` for the virtualenv
    `real`, the script's own proof is only written by a process that really runs in it. `name`: what the command
    is called, if not as the script. False if it isn't a Python start script, or if the copy wouldn't compile: a
    copy that can't start would look like a failing test."""
    try:
        lines = script.read_text(encoding="utf-8").splitlines(keepends=True)
    except (OSError, UnicodeDecodeError):
        return False
    at = _insert_at(lines)
    if at is None:
        return False
    name = name or script.name
    markers = [(APPLIED, ""), (applied_marker(name), os.path.realpath(stand_in) if stand_in else "")]
    redirect = venvcopy.redirect(top, wt, shims, markers, keep=[real] if real else [])
    text = "".join(lines[:at]) + redirect + "".join(lines[at:])
    if "python" in lines[0].lower():  # a pure Python script: check the copy before trusting it
        try:
            compile(text, str(script), "exec")
        except (SyntaxError, ValueError):
            return False
    shims.mkdir(parents=True, exist_ok=True)
    target = shims / name
    target.write_text(text, encoding="utf-8")
    target.chmod(0o755)
    return True


def _insert_at(lines: list[str]) -> int | None:
    """Where the redirect goes in a Python start script: after the `#!` line, or after the three-line
    `#!/bin/sh` + `'''exec'` header that installers write when the interpreter path is long."""
    if not lines or not lines[0].startswith("#!"):
        return None
    if any(line.lstrip().startswith("from __future__") for line in lines):
        return None  # must stay the first statement, wherever the comments and docstring end
    if "python" in lines[0].lower():
        return 1
    if len(lines) >= 3 and lines[1].startswith("'''exec'") and "python" in lines[1].lower():
        return 3
    return None


def _site_packages(roots: list[Path], environ: Mapping[str, str]) -> Iterator[Path]:
    venvs = [r / name for r in roots for name in (".venv", "venv")]
    if environ.get("VIRTUAL_ENV"):
        venvs.append(Path(environ["VIRTUAL_ENV"]))
    for venv in dict.fromkeys(venvs):
        yield from venv.glob("lib/python*/site-packages")
        yield from venv.glob("Lib/site-packages")


def _inside(path: str, top: Path, site: Path) -> bool:
    """An absolute path inside the repository, but not inside the virtualenv itself."""
    candidate = Path(path)
    if not candidate.is_absolute():
        return False
    real, top_real = os.path.realpath(candidate), os.path.realpath(top)
    venv = os.path.realpath(site.parents[2] if site.parent.name.startswith("python") else site.parents[1])
    under = real == top_real or real.startswith(top_real + os.sep)
    return under and not (real == venv or real.startswith(venv + os.sep))


def editable_install(root: Path, top: Path, environ: Mapping[str, str]) -> bool:
    """Does a virtualenv this project uses import code from inside the repository? True for an
    editable install: a `.pth` line, an `__editable__` import hook, or `direct_url.json` saying so."""
    for site in _site_packages(list(dict.fromkeys([root, top])), environ):
        for pth in site.glob("*.pth"):
            try:
                lines = pth.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in (ln.strip() for ln in lines):
                if line and not line.startswith(("#", "import ", "import\t")) and _inside(line, top, site):
                    return True
        for hook in site.glob("__editable__*.py"):
            try:
                if os.path.realpath(top) in hook.read_text(encoding="utf-8", errors="replace"):
                    return True
            except OSError:
                continue
        for record in site.glob("*.dist-info/direct_url.json"):
            try:
                data = json.loads(record.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            url = data.get("url", "") if isinstance(data, dict) else ""
            editable = (
                isinstance(data, dict) and isinstance(data.get("dir_info"), dict) and data["dir_info"].get("editable")
            )
            if editable and url.startswith("file://") and _inside(url[len("file://") :], top, site):
                return True
    return False
