"""The commit check tests what the commit records (SPEC §16.4, ADR-20261014-3b1e).

`git commit` records the index (what `git add` staged), not the files on disk. Run against the
working tree, the gate passed a commit whose staged code was broken, because the file on disk had
been fixed after `git add` (found testing on Antigravity). So when the index and the working tree
differ, the gate copies the index into a temporary folder (`git checkout-index`) and runs the locked
tests there.

- **Code** comes from the index: it is what the commit records.
- **SeamSpec's ledger** (rules, their tests, config) comes from disk, the ledger the CLI keeps and a
  human approved, the same one the Stop hook and `seamspec verify` use. So do rule tests kept outside
  `.seamspec/` (vitest's `tests/seamspec/`). Tracked files of either whose staged copy differs from
  disk are refused before anything runs, so a commit can't record a ledger the gate didn't check.
  Untracked ones (a rule approved but not staged yet) still apply.
- **Environments**: the copy links the project's `node_modules` and gets a stand-in for its `.venv` /
  `venv` (`venvcopy`, §11.4), whose Python points imports inside the repository at the copy, in the
  runner and in every Python it starts, so an editable install can't hand the run the working tree's
  code (ADR-20261225-9e41). With an
  editable install, every runner that runs needs its own proof that its redirect ran, unless it is
  known not to start Python (Node). Where that can't be had, the gate can't tell what the commit
  contains: it fails closed and says how to commit anyway. A commit that runs no rules needs none
  (ADR-20261026-5b8e).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath

from . import venvcopy
from .config import Config
from .models import Invariant
from .redgreen import LINKED, applied_marker, editable_install, python_on_path, shim_runner, starts_without_python

LEDGER = ".seamspec"
LOCAL = ".local"
DECISIONS = "adrs"


class SnapshotError(Exception):
    """The staged files couldn't be checked; the message says what to do."""


@dataclass
class Snapshot:
    root: Path  # the SeamSpec root inside the copy
    shims: Path
    redirected: bool  # a start-script copy is first on the runners' PATH
    must_redirect: bool  # an editable install: a runner's run only counts if its redirect ran
    first_on_path: list[str] = field(default_factory=list)
    evidence: dict[str, str] = field(default_factory=dict)  # runner -> the file its redirect writes
    no_python: set[str] = field(default_factory=set)  # runners that aren't Python; one their tests start has a stand-in

    def unredirected(self, runners: Collection[str]) -> list[str]:
        """Of `runners`, the ones that may import Python code and have no redirect."""
        return sorted(n for n in runners if n not in self.evidence and n not in self.no_python)

    def trustworthy(self, ran: Collection[str]) -> bool:
        """False when a runner in `ran` may have imported the working tree's code instead of the
        commit's. Each one needs its own proof: one redirected runner says nothing about another."""
        if not self.must_redirect:
            return True
        return not self.unredirected(ran) and all(
            (self.shims / self.evidence[n]).exists() for n in ran if n in self.evidence
        )


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _top_and_prefix(root: Path) -> tuple[Path, str] | None:
    top = _git(root, "rev-parse", "--show-toplevel")
    prefix = _git(root, "rev-parse", "--show-prefix")
    if top is None or top.returncode != 0 or prefix is None or prefix.returncode != 0:
        return None
    return Path(top.stdout.strip()), prefix.stdout.strip()


def differs(root: Path) -> bool:
    """Does the commit record something other than what's on disk? True for unstaged changes to
    tracked files or for untracked, non-ignored files anywhere in the repository. False outside git."""
    found = _top_and_prefix(root)
    if found is None:
        return False
    top, _ = found
    diff = _git(top, "diff", "--quiet")
    if diff is None or diff.returncode not in (0, 1):
        return True  # can't tell: check the staged copy rather than guess
    if diff.returncode == 1:
        return True
    untracked = _git(top, "ls-files", "--others", "--exclude-standard")
    return untracked is None or untracked.returncode != 0 or bool(untracked.stdout.strip())


def _outside(rules: Collection[Invariant]) -> list[str]:
    """The rules' tests kept outside `.seamspec/` (vitest's `tests/seamspec/`): part of the ledger here."""
    paths = {i.verification.harness_path for i in rules}
    return sorted(p for p in paths if p != LEDGER and not p.startswith(f"{LEDGER}/"))


def ledger_differs(root: Path, harnesses: Collection[str] = ()) -> bool:
    """Tracked SeamSpec files, and the rule tests `harnesses` kept outside `.seamspec/`, whose staged
    copy differs from the one on disk."""
    found = _top_and_prefix(root)
    if found is None:
        return False
    top, prefix = found
    diff = _git(top, "diff", "--quiet", "--", *(f"{prefix}{p}" for p in (LEDGER, *harnesses)))
    return diff is None or diff.returncode != 0


@contextmanager
def staged(root: Path, cfg: Config, rules: Collection[Invariant]) -> Iterator[Snapshot]:
    """A temporary copy of what the commit records, with today's ledger, removed afterwards.
    `rules`: the ones the commit check runs; the runners they use are checked before anything runs."""
    found = _top_and_prefix(root)
    if found is None:
        raise SnapshotError("SeamSpec couldn't ask git what this commit contains.")
    harnesses = _outside(rules)
    if ledger_differs(root, harnesses):
        stage = " ".join(f"`git add {p}`" for p in (LEDGER, *harnesses))
        raise SnapshotError(
            "SeamSpec's files staged for this commit differ from the ones on disk, so the commit would record "
            f"rules the check didn't run. Stage them again ({stage}) and commit."
        )
    tmp = Path(tempfile.mkdtemp(prefix="seamspec-commit-"))
    try:
        try:
            snap = _prepare(root, cfg, *found, tmp, harnesses)
        except OSError as exc:  # e.g. symlinks not allowed (Windows), permissions
            raise SnapshotError(f"SeamSpec couldn't prepare a copy of the staged files: {exc}") from None
        if snap.must_redirect and snap.unredirected({i.verification.runner for i in rules}):
            raise SnapshotError(EDITABLE)
        yield snap
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _place(src: Path, snap_root: Path, rel: str) -> None:
    """Put `src` from disk at `rel` in the copy: a file is copied, a link pointing inside the copy is
    copied as a link (one pointing outside it, at the working tree, as its content), a folder is
    made. Whatever the copy has there is replaced, never written through, and a linked folder on the
    way is refused, so the ledger can't overwrite the staged code (ADR-20261026-5b8e)."""
    if any(p.anchor or ".." in p.parts for p in (PurePosixPath(rel), PureWindowsPath(rel))):  # `\\x`, `C:x` too
        raise SnapshotError(f"`{rel}` isn't a path inside the project, so SeamSpec won't place a rule test there.")
    target = snap_root / rel
    expected = os.path.join(os.path.realpath(snap_root), *Path(rel).parent.parts)
    if os.path.realpath(target.parent) != expected:
        raise SnapshotError(
            f"`{Path(rel).parent.as_posix()}` is a link in the staged files, so SeamSpec can't place its rule "
            "tests there without writing through it. Make it a real folder, or commit without the link."
        )
    if target.is_symlink() or target.is_file():
        target.unlink()
    if src.is_dir() and not src.is_symlink():
        target.mkdir(parents=True, exist_ok=True)
        return
    if target.is_dir():
        shutil.rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if src.is_symlink() and not _stays_inside(os.readlink(src), expected, os.path.realpath(snap_root)):
        if src.is_dir():
            raise SnapshotError(
                f"`{rel}` links to a folder outside the project's copy, so its rule tests would run against the "
                "files on disk. Make it a real folder, or commit without the link."
            )
        shutil.copy2(src, target)  # a link pointing outside the copy: its content, never the link (#101)
        return
    shutil.copy2(src, target, follow_symlinks=False)


def _stays_inside(link: str, folder: str, top: str) -> bool:
    """Does a link written in `folder` point at something inside `top`? Absolute links never do."""
    return not os.path.isabs(link) and os.path.normpath(os.path.join(folder, link)).startswith(top + os.sep)


def _overlay_ledger(root: Path, snap_root: Path) -> None:
    """`.seamspec/` from disk, without `.local/`, `__pycache__` and the decisions, links kept as links. No test
    run reads a decision, so one that can't be copied blocks no commit (ADR-20261226-5d07)."""
    ledger = root / LEDGER
    _place(ledger, snap_root, LEDGER)
    for dirpath, dirnames, filenames in os.walk(ledger):  # links to folders are listed, not followed
        here = Path(dirpath)
        left_out = ("__pycache__", LOCAL, DECISIONS) if here == ledger else ("__pycache__",)
        dirnames[:] = [d for d in dirnames if d not in left_out]
        filenames = [f for f in filenames if f not in left_out]  # a link to nothing is listed as a file
        for name in [*dirnames, *filenames]:
            _place(here / name, snap_root, (here / name).relative_to(root).as_posix())
        dirnames[:] = [d for d in dirnames if not (here / d).is_symlink()]


def _prepare(root: Path, cfg: Config, top: Path, prefix: str, tmp: Path, harnesses: Collection[str]) -> Snapshot:
    copy = tmp / "commit"
    out = _git(top, "checkout-index", "--all", "--force", f"--prefix={copy}/")
    if out is None or out.returncode != 0:
        raise SnapshotError("SeamSpec couldn't copy the staged files to check them.")
    snap_root = copy / prefix
    snap_root.mkdir(parents=True, exist_ok=True)
    _overlay_ledger(root, snap_root)
    for rel in harnesses:  # a rule's test approved but not staged yet applies here too
        if (root / rel).is_file() or (root / rel).is_symlink():
            _place(root / rel, snap_root, rel)
    shims = tmp / "bin"
    venvcopy.link_or_copy(root, snap_root, LINKED, shims, top, copy)
    evidence: dict[str, str] = {}
    first_on_path: list[str] = []
    no_python: set[str] = set()
    for name in cfg.runners:
        if shim := shim_runner(cfg, name, snap_root, shims, top, copy):
            first_on_path += [p for p in shim.first_on_path if p not in first_on_path]
            if shim.covered:
                evidence[name] = applied_marker(shim.script)
        elif starts_without_python(cfg, name, snap_root, top, root):
            path, complete = python_on_path(cfg, name, snap_root, shims, top, copy)
            first_on_path += [p for p in path if p not in first_on_path]
            if complete:
                no_python.add(name)
    must_redirect = editable_install(root, top, os.environ)
    redirected = bool(first_on_path)
    return Snapshot(snap_root, shims, redirected, must_redirect, first_on_path, evidence, no_python)


EDITABLE = (
    "Files on disk differ from what this commit records, and this project is installed in editable mode, "
    "so SeamSpec can't run the tests against the staged code alone. Stage your changes (`git add`) or set "
    "them aside (`git stash --keep-index --include-untracked`), then commit."
)
