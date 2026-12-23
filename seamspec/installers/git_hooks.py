"""git pre-commit installer (SPEC §16.4).

Writes `pre-commit` into the repo's hooks directory (respecting `core.hooksPath` and worktrees).
Never overwrites a hook it didn't write: with an existing hook, or a hook manager (pre-commit,
Husky, Lefthook), it prints the line to add instead. A repository has one pre-commit hook, so it also
never replaces or removes SeamSpec's own hook when that hook runs SeamSpec for another folder of the
repository (ADR-20261208-8c3d): that would quietly stop the other folder's rules being checked.
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ..core.config import load_config

MARKER = "# Installed by seamspec init."
GATE = "seamspec verify --all --gate"


@dataclass
class HookResult:
    status: str  # created | updated | unchanged | manual | skipped | removed | absent
    path: str | None = None
    message: str = ""


def _git(root: Path, *args: str) -> str | None:
    try:
        out = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def render_hook(prefix: str) -> str:
    """The hook runs from the top of the worktree; `prefix` is where .seamspec/ lives inside it."""
    cd = f'cd "$(git rev-parse --show-toplevel)/{prefix}" || exit 1\n' if prefix else ""
    return (
        "#!/bin/sh\n"
        f"{MARKER} Remove this file to uninstall.\n"
        "# Runs every LOCKED SeamSpec invariant before each commit (SPEC §16.4).\n"
        "# GUI git clients often lack ~/.local/bin, where `uv tool` installs.\n"
        'PATH="${PATH:+$PATH:}$HOME/.local/bin"  # never an empty entry (= current folder)\n'
        f"{cd}"
        "# A branch where SeamSpec was never set up (no config here or in HEAD) has nothing to check.\n"
        "# A config that exists in HEAD but is missing here still runs the gate, and fails.\n"
        "# If git can't answer, fail closed: never guess that a branch is ungoverned.\n"
        "if [ ! -f .seamspec/config.toml ]; then\n"
        "  if ! command -v git >/dev/null 2>&1; then\n"
        '    echo "SeamSpec: git not found on PATH, so this branch can\'t be checked. Not committing." >&2\n'
        "    exit 1\n"
        "  fi\n"
        '  in_head=""\n'
        "  if git rev-parse --verify -q HEAD >/dev/null; then\n"
        "    in_head=$(git ls-tree --name-only HEAD -- ./.seamspec/config.toml) || {\n"
        '      echo "SeamSpec: git failed to read HEAD, so this branch can\'t be checked. Not committing." >&2\n'
        "      exit 1\n"
        "    }\n"
        "  fi\n"
        '  if [ -z "$in_head" ]; then\n'
        '    echo "SeamSpec: not set up on this branch; nothing to check." >&2\n'
        "    exit 0\n"
        "  fi\n"
        "fi\n"
        "if ! command -v seamspec >/dev/null 2>&1; then\n"
        '  echo "SeamSpec: the seamspec CLI is not installed (uv tool install seamspec)." >&2\n'
        '  echo "SeamSpec: install it, or delete this hook to stop checking." >&2\n'
        "  exit 1\n"
        "fi\n"
        f"exec {GATE}\n"
    )


# DOTALL: a folder name may hold a line break, and render_hook writes it as it is (Copilot, PR #126).
_CD = re.compile(r'^cd "\$\(git rev-parse --show-toplevel\)/(.*?)" \|\| exit 1$', re.MULTILINE | re.DOTALL)


def hook_folder(text: str) -> str | None:
    """The folder (relative to the repository's top, "" for the top) a SeamSpec hook runs SeamSpec
    in; None when SeamSpec didn't write the hook."""
    if MARKER not in text:
        return None
    found = _CD.search(text)
    return found.group(1) if found else ""


def where(folder: str) -> str:
    return f"`{folder}`" if folder else "the repository root"


def _other_folder(path: Path, prefix: str) -> str | None:
    """The other folder a SeamSpec hook at `path` runs SeamSpec for, or None (no hook, not ours, this one)."""
    if not path.is_file():
        return None
    folder = hook_folder(path.read_text(encoding="utf-8", errors="replace"))
    return folder if folder is not None and folder != prefix else None


def _absolute(root: Path, path: str) -> Path:
    return (Path(path) if os.path.isabs(path) else root / path).resolve()


def _relies_on_it(worktree: Path, prefix: str) -> bool:
    """Whether the SeamSpec project in `prefix` of another worktree needs the commit check: set up and
    not advisory. Whatever can't be read counts as needing it, so a broken file never costs another
    worktree its check. A config deleted on disk but still in that worktree's HEAD counts too: the hook
    blocks committing that deletion (§16.4; Copilot, PR #126)."""
    if not worktree.is_dir():  # a worktree git still lists but whose folder is gone can't commit
        return False
    folder = worktree / prefix
    if not (folder / ".seamspec" / "config.toml").is_file():
        if _git(worktree, "rev-parse", "--verify", "-q", "HEAD") is None:
            return False  # nothing committed yet, so nothing for the hook to protect
        rel = f"{prefix}/.seamspec/config.toml" if prefix else ".seamspec/config.toml"
        in_head = _git(worktree, "ls-tree", "--name-only", "HEAD", "--", rel)
        return in_head is None or bool(in_head)
    try:
        return load_config(folder).mode != "advisory"
    except Exception:  # noqa: BLE001 - any unreadable config: keep the hook
        return True


def _worktrees(root: Path) -> list[Path] | None:
    """Every worktree of the repository, or None if git can't list them. Read as bytes with `-z`, so a
    path keeps every character, a line break or carriage return included (Copilot, PR #126)."""
    try:
        out = subprocess.run(
            ["git", "worktree", "list", "--porcelain", "-z"], cwd=root, capture_output=True, timeout=10
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    prefix = b"worktree "
    return [Path(os.fsdecode(f.removeprefix(prefix))) for f in out.stdout.split(b"\0") if f.startswith(prefix)]


def shared_with(root: Path, prefix: str) -> str | None:
    """Why another checkout may rely on this repository's pre-commit hook for the same folder, or None
    (ADR-20261208-8c3d, Gemini review R13-F03): every worktree of a repository shares one hooks folder,
    and a `core.hooksPath` outside the repository can be shared by other repositories."""
    top = _git(root, "rev-parse", "--show-toplevel")
    common = _git(root, "rev-parse", "--git-common-dir")
    hooks = _git(root, "rev-parse", "--git-path", "hooks")
    if top is None or common is None or hooks is None:
        return "git couldn't say where this repository's hooks are"
    here, hooks_dir = Path(top).resolve(), _absolute(root, hooks)
    if not (hooks_dir.is_relative_to(_absolute(root, common)) or hooks_dir.is_relative_to(here)):
        return f"its hooks folder ({hooks_dir}) is outside this repository (core.hooksPath); others may use it"
    worktrees = _worktrees(root)
    if worktrees is None:
        return "git couldn't list this repository's worktrees"
    for other in (w.resolve() for w in worktrees):
        if other != here and _relies_on_it(other, prefix):
            return f"the worktree at {other} still relies on it"
    return None


ONE_PER_REPO = (
    "A repository has one commit check, and SeamSpec supports one SeamSpec project per repository for now: "
    "put one .seamspec/ at the repository root and scope each rule to its folder (e.g. `services/web/**`)."
)


def _manager(top: Path) -> str | None:
    if (top / ".pre-commit-config.yaml").is_file():
        return "pre-commit"
    if (top / ".husky").is_dir():
        return "Husky"
    if any((top / n).is_file() for n in ("lefthook.yml", "lefthook.yaml", ".lefthook.yml")):
        return "Lefthook"
    return None


def install_pre_commit(root: Path) -> HookResult:
    top = _git(root, "rev-parse", "--show-toplevel")
    hooks = _git(root, "rev-parse", "--git-path", "hooks")
    prefix = _git(root, "rev-parse", "--show-prefix")
    if top is None or hooks is None or prefix is None:
        return HookResult("skipped", message="not a git repository; no pre-commit hook installed")
    manager = _manager(Path(top))
    if manager:
        return HookResult(
            "manual",
            message=f"{manager} manages your git hooks: add a pre-commit step that runs `{GATE}` "
            f"from {prefix.rstrip('/') or 'the repo root'}."
            # it is left with no files when a commit changes only `.seamspec/`, which init excludes (ADR-20261201-7c4e)
            + (" Give it `always_run: true` and `pass_filenames: false`." if manager == "pre-commit" else ""),
        )
    hooks_dir = (root / hooks) if not os.path.isabs(hooks) else Path(hooks)
    path = hooks_dir / "pre-commit"
    text = render_hook(prefix.rstrip("/"))
    other = _other_folder(path, prefix.rstrip("/"))
    if other is not None:
        return HookResult(
            "manual",
            str(path),
            f"this repository's commit check already runs SeamSpec for {where(other)}, so it was left as is: "
            f"the rules here are not checked at commit. {ONE_PER_REPO}",
        )
    if path.exists():
        old = path.read_text(encoding="utf-8", errors="replace")
        if MARKER not in old:
            return HookResult(
                "manual", str(path), f"{path} already exists and wasn't written by SeamSpec: add `{GATE}` to it."
            )
        if old == text:
            return HookResult("unchanged", str(path))
    status = "updated" if path.exists() else "created"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return HookResult(status, str(path))


def uninstall_pre_commit(root: Path) -> HookResult:
    """Remove the pre-commit hook only if SeamSpec wrote it: removed | absent | manual."""
    hooks = _git(root, "rev-parse", "--git-path", "hooks")
    if hooks is None:
        return HookResult("absent")
    path = ((root / hooks) if not os.path.isabs(hooks) else Path(hooks)) / "pre-commit"
    if not path.is_file():
        return HookResult("absent")
    prefix = _git(root, "rev-parse", "--show-prefix")
    if prefix is None:
        return HookResult("manual", str(path), f"{path} was left as is: git couldn't say which folder this is.")
    other = _other_folder(path, prefix.rstrip("/"))
    if other is not None:
        return HookResult("manual", str(path), f"{path} runs SeamSpec for {where(other)}, not this folder; left as is.")
    if MARKER not in path.read_text(encoding="utf-8", errors="replace"):
        return HookResult("manual", str(path), f"{path} wasn't written by SeamSpec; left as is.")
    shared = shared_with(root, prefix.rstrip("/"))
    if shared is not None:
        return HookResult("manual", str(path), f"{path} was left as is: {shared}.")
    path.unlink()
    return HookResult("removed", str(path))
