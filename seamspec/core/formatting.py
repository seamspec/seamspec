"""Is a proposed test formatted the way its language's own formatter writes it? (SPEC §12A.10)

A locked test is checked by hash, so a formatter that rewrites it later makes it look tampered with. Python and
JavaScript formatters can be told to skip SeamSpec's files (`installers/lint_exclusions.py`); `gofmt` can't. So
a Go test has to be formatted before a person locks it. SeamSpec never formats it itself: what is locked is
exactly what was proposed and shown.
"""

from __future__ import annotations

import difflib
import shutil
import subprocess

from .runners import language

DIFF_LINES_MAX = 40


def unformatted(path: str, code: bytes) -> str | None:
    """What `gofmt` would change in the test at `path`, as a diff. None when nothing, when the language has no
    such formatter, when `gofmt` isn't installed, or when the code doesn't parse (running it says so)."""
    if language(path) != "go" or (gofmt := shutil.which("gofmt")) is None:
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
