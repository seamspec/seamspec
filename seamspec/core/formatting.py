"""Is a proposed test formatted the way its language's own formatter writes it? (SPEC §12A.10)

A locked test is checked by hash, so a formatter that rewrites it later makes it look tampered with. Python and
JavaScript formatters can be told to skip SeamSpec's files (`installers/lint_exclusions.py`); `gofmt` can't. So
a Go test has to be formatted before a person locks it. SeamSpec never formats it itself: what is locked is
exactly what was proposed and shown.
"""

from __future__ import annotations

import difflib
import os
import subprocess
from pathlib import Path

from .models import Invariant, InvStatus
from .runners import language

DIFF_LINES_MAX = 40


def _gofmt(root: Path) -> str | None:
    """`gofmt` on PATH, never one from the repository itself: a card is shown before the clone is trusted, and
    Windows would look in the current folder first (Copilot, #145)."""
    root = root.resolve()
    repo = next((p for p in (root, *root.parents) if (p / ".git").exists()), root)
    inside = os.path.normcase(os.path.realpath(repo)) + os.sep
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        found = os.path.join(folder, "gofmt.exe" if os.name == "nt" else "gofmt")
        places = (os.path.join(os.path.realpath(folder), ""), os.path.realpath(found))
        if (
            os.path.isabs(folder)
            and os.path.isfile(found)
            and os.access(found, os.X_OK)
            and not any(os.path.normcase(p).startswith(inside) for p in places)
        ):
            return found
    return None


def unformatted(path: str, code: bytes, root: Path) -> str | None:
    """What `gofmt` would change in the test at `path`, as a diff. None when nothing, when the language has no
    such formatter, when `gofmt` isn't installed, or when the code doesn't parse (running it says so)."""
    if language(path) != "go" or (gofmt := _gofmt(root)) is None:
        return None
    try:  # from stdin: these very bytes, whatever is in the file by now
        done = subprocess.run([gofmt], input=code, capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0 or done.stdout == code:
        return None
    old, new = (text.decode("utf-8", "replace").splitlines() for text in (code, done.stdout))
    diff = list(difflib.unified_diff(old, new, path, "gofmt", lineterm=""))
    more = [f"... {len(diff) - DIFF_LINES_MAX} more line(s)"] if len(diff) > DIFF_LINES_MAX else []
    return "\n".join([*diff[:DIFF_LINES_MAX], *more]) or "only its line endings"


def warnings(inv: Invariant, code: bytes, root: Path) -> list[str]:
    """What every card says about a proposed test that isn't formatted (terminal, chat, the reviewer's brief)."""
    if inv.status != InvStatus.PROPOSED or not unformatted(inv.verification.harness_path, code, root):
        return []
    return [
        "not formatted with gofmt: once locked, formatting it counts as tampering. Ask the agent to format it before "
        "you approve it"
    ]
