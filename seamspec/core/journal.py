"""Approval journal and the unjournaled-change check (SPEC §11.1).

Every status change made through the CLI appends a line to `.seamspec/.local/journal.jsonl`.
At Stop and pre-commit, each invariant's status is compared with git `HEAD`; a change that the
journal can't explain is flagged. Not tamper-proof (an agent with a shell could write the journal
too), but it turns a silent retirement into a visible warning.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
from collections import defaultdict, deque
from pathlib import Path

from .models import utcnow
from .store import Store

JOURNAL = "journal.jsonl"
# Fields of a LOCKED record that only a supersede may change (forward-only, §16.5).
FROZEN = ("title", "assertion", "scope", "verification", "approved_at", "approved_by")
BASELINE_ABSENT = "PROPOSED"  # a record new since HEAD starts from PROPOSED: proposing needs no entry


def append(
    store: Store, record_id: str, old: str, new: str, actor: str, via: str = "terminal", client: str | None = None
) -> None:
    """`via`: where the human decided (terminal or chat); `client`: the chat host, e.g. "claude-code 2.1.292"."""
    line = {"id": record_id, "from": old, "to": new, "actor": actor, "at": utcnow().isoformat().replace("+00:00", "Z")}
    line["via"] = via
    if client:
        line["client"] = client
    _write(store, line)


def note(store: Store, event: str, **fields: object) -> None:
    """An event that isn't a status change (e.g. a refused chat review). `entries()` skips these lines."""
    line = {"event": event, **{k: v for k, v in fields.items() if v is not None}}
    line["at"] = utcnow().isoformat().replace("+00:00", "Z")
    _write(store, line)


def _write(store: Store, line: dict) -> None:
    """Append one whole line, or nothing: half a line would swallow the entry written after it."""
    path = store.local / JOURNAL
    with store.lock:
        before = size(store)
        try:
            with open(path, "ab+") as f:
                if before:  # a process killed while writing may have left half a line
                    f.seek(-1, os.SEEK_END)
                    if f.read(1) != b"\n":
                        f.write(b"\n")
                f.write(json.dumps(line).encode("utf-8") + b"\n")
        except BaseException:
            with contextlib.suppress(OSError):
                cut_back(store, before)
            raise


def size(store: Store) -> int:
    path = store.local / JOURNAL
    return path.stat().st_size if path.is_file() else 0


def cut_back(store: Store, to: int) -> None:
    """Drop what was written after `size()` returned `to`. Only while holding `store.lock` since then."""
    if size(store) > to:
        os.truncate(store.local / JOURNAL, to)


def entries(store: Store) -> list[dict]:
    path = store.local / JOURNAL
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and {"id", "from", "to"} <= item.keys():
            out.append(item)
    return out


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None


def head_records(root: Path) -> dict[str, dict]:
    """Invariant records as committed at HEAD, as raw JSON. Empty if there is no git repo or no commit yet."""
    prefix = _git(root, "rev-parse", "--show-prefix")
    if prefix is None or prefix.returncode != 0:
        return {}
    folder = f"{prefix.stdout.strip()}.seamspec/invariants/"
    listing = _git(root, "ls-tree", "-r", "--name-only", "--full-tree", "HEAD", "--", folder)
    if listing is None or listing.returncode != 0:
        return {}
    out: dict[str, dict] = {}
    for name in listing.stdout.splitlines():
        if not name.endswith(".json"):
            continue
        shown = _git(root, "show", f"HEAD:{name}")
        if shown is None or shown.returncode != 0:
            continue
        try:
            data = json.loads(shown.stdout)
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("id"), str):
            out[data["id"]] = data
    return out


def head_statuses(root: Path) -> dict[str, str]:
    """Invariant statuses as committed at HEAD. Empty if there is no git repo or no commit yet."""
    return {inv_id: str(data.get("status")) for inv_id, data in head_records(root).items()}


def _records_now(store: Store) -> dict[str, dict]:
    """Invariant records on disk, as raw JSON (unreadable ones are left to the schema checks)."""
    out: dict[str, dict] = {}
    folder = store._folder("inv")
    for path in sorted(folder.glob("inv_*.json")) if folder.is_dir() else []:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and isinstance(data.get("id"), str):
            out[data["id"]] = data
    return out


def _explained(edges: set[tuple[str, str]], start: str, goal: str) -> bool:
    """True if journaled transitions lead from `start` to `goal` (e.g. PROPOSED → LOCKED → SUPERSEDED)."""
    graph: dict[str, set[str]] = defaultdict(set)
    for a, b in edges:
        graph[a].add(b)
    seen, queue = {start}, deque([start])
    while queue:
        node = queue.popleft()
        if node == goal:
            return True
        for nxt in graph[node] - seen:
            seen.add(nxt)
            queue.append(nxt)
    return False


def unjournaled_changes(store: Store) -> list[str]:
    """Human-readable problems; empty when every status change since HEAD went through the CLI."""
    head_full = head_records(store.root)
    head = {inv_id: str(data.get("status")) for inv_id, data in head_full.items()}
    now = {inv.id: inv.status.value for inv in store.load_all("inv")}
    edges: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for e in entries(store):
        edges[e["id"]].add((e["from"], e["to"]))

    problems: list[str] = []
    for inv_id, status in sorted(now.items()):
        before = head.get(inv_id, BASELINE_ABSENT)
        if status == before:
            continue
        # Moving *back* to PROPOSED (e.g. LOCKED → PROPOSED) would drop a rule from verification;
        # the CLI never does it, so the journal can't explain it and it is flagged below.
        if not _explained(edges[inv_id], before, status):
            where = "is new and already" if inv_id not in head else f"was changed from {before} to"
            problems.append(
                f"{inv_id} {where} {status} outside the SeamSpec CLI. "
                "Revert it, or ask the user to run `seamspec review`."
            )
    for inv_id, status in sorted(head.items()):
        if inv_id not in now and status == "LOCKED":
            problems.append(f"{inv_id} was LOCKED at HEAD and its record was deleted. The CLI never deletes records.")
    # A locked rule's details never change in place: the CLI only supersedes it (ADR-20261105-a7d2).
    # The same comparison `doctor --ci` makes with the base branch, made here with HEAD.
    raw = _records_now(store)
    for inv_id, before in sorted(head_full.items()):
        after = raw.get(inv_id)
        if before.get("status") != "LOCKED" or after is None or after.get("status") != "LOCKED":
            continue
        changed = [f for f in FROZEN if before.get(f) != after.get(f)]
        if changed:
            rel = store.path_for(inv_id).relative_to(store.root).as_posix()
            problems.append(
                f"{inv_id} is LOCKED and its {', '.join(changed)} changed since HEAD. Only a supersede may change "
                f"a locked rule: revert the edit (`git checkout HEAD -- {rel}`)."
            )
    return problems
