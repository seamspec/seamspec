"""Claude Code hook adapter (SPEC §7.2, §16.1).

Entry point: `seamspec hook claude <event>` with the hook payload on stdin. Decisions travel in the
JSON printed to stdout; the exit code is always 0, so a crash in SeamSpec can't be mistaken for a
"block" (exit code 2) by the host.

- `pre-tool-use` (Edit / Write / MultiEdit / NotebookEdit): blocks direct edits to the ledger, rule
  tests and runner config, and shows the agent the rules and dead ends for a governed file the first
  time it edits it (as `additionalContext`, no permission decision, so the user's own permission
  settings still apply). A brand-new file in a governed path is denied once instead.
- `stop`: runs the LOCKED rules (within one deadline) and the journal check, and blocks finishing
  while something fails, at most `verify.max_stop_retries` times per user prompt.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from ..core import braindump, catches, failtext, hookguard, journal, verifier
from ..core.area import area as _area
from ..core.config import MAX_STOP_DEADLINE, Config, load_config
from ..core.context import constraints_for
from ..core.models import DeadEnd, Invariant, InvStatus
from ..core.requests import declined_lines, pending_supersede_ids
from ..core.root import find_root, project_at, to_rel
from ..core.scope import effective_protected_paths, matches
from ..core.session import SessionState
from ..core.store import Store, atomic_write
from ..core.tree import changed_files, tree_fingerprint
from ..core.trust import execution_permitted

EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
PROTECTED_MESSAGE = (
    "SeamSpec: direct edits to SeamSpec records, rule tests, runner config and SeamSpec's own command and "
    "reviewer files are blocked. Use the SeamSpec tools (propose_invariant, log_dead_end, request_supersede) "
    "or the seamspec CLI; `seamspec init` rewrites SeamSpec's command and reviewer files."
)
SUPERSEDE_HINT = (
    "Fix the regression. If this behavior change is intentional, call "
    "request_supersede(invariant_id, reason, replacement_id) and tell the user."
)
DECLINED_HINT = "Fix the regression: a person already decided to keep these rules."
NOT_STARTED_HINT = (
    "No check failed: these tests stopped with an error (while compiling, importing, setting up or tearing down), "
    "couldn't be started, or left no complete report, so this may not be a behavior change. Fix the error shown "
    "above. If it comes from your change to code the test imports (a rename, a removed function, code that ends the "
    "whole run), treat it as a regression. Don't call request_supersede for a setup problem."
)
DECLINED_HEADING = "SeamSpec: changes a person declined; the rules stay in force:"


def _pre_tool(**fields: str) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", **fields}}


def _deny(reason: str) -> dict[str, Any]:
    return _pre_tool(permissionDecision="deny", permissionDecisionReason=reason)


def _context(text: str) -> dict[str, Any]:
    # No permissionDecision at all: never "allow", which would skip the user's permission prompts (§7.2).
    return _pre_tool(additionalContext=text)


def _edited_path(payload: dict[str, Any]) -> str | None:
    tool_input = payload.get("tool_input") or {}
    value = tool_input.get("file_path") or tool_input.get("notebook_path")
    if not isinstance(value, str) or not value:
        return None
    if not Path(value).is_absolute() and payload.get("cwd"):
        value = str(Path(payload["cwd"]) / value)
    return value


def pre_tool_use(payload: dict[str, Any], store: Store, cfg: Config) -> dict[str, Any] | None:
    if cfg.mode == "advisory" or payload.get("tool_name") not in EDIT_TOOLS:
        return None
    file_path = _edited_path(payload)
    if file_path is None:
        return None
    rel = to_rel(store.root, file_path)
    if rel is None:
        return None
    # Ledger protection (§7.1 layer 3) holds in every gate mode.
    if matches(effective_protected_paths(cfg), rel):
        return _deny(PROTECTED_MESSAGE)
    if cfg.hooks.gate_mode == "off":
        return None

    cs = constraints_for(store, [rel])
    note = moved_note(store)
    state = SessionState.load(store, str(payload.get("session_id") or "unknown"))
    if cs.empty:
        # No rule covers this file, e.g. in a project with an empty ledger. A session moved here from
        # another SeamSpec project still has to hear, once, whose rules its tools serve (Copilot, #49).
        if note is None or MOVED_KEY in state.acknowledged:
            return None
        state.acknowledged.append(MOVED_KEY)
        state.save(store)
        return _context(note)
    key = f"{rel}:{store.revision()}"
    if key in state.acknowledged:
        return None
    state.acknowledged += [key] + ([MOVED_KEY] if note and MOVED_KEY not in state.acknowledged else [])
    state.save(store)
    text = f"SeamSpec: {rel} is governed by:\n{cs.render()}"
    if note:
        text += "\n" + note
    if cfg.hooks.gate_mode == "deny_once" or not (store.root / rel).exists():  # brand-new file
        return _deny(text + "\nRe-attempt the edit once your change respects these constraints.")
    return _context(text + "\nMake sure this edit respects the locked rules.")


MOVED_KEY = "moved-note"  # in SessionState.acknowledged once the note below was shown


def moved_note(store: Store) -> str | None:
    """A session that was launched in one SeamSpec project and moved to another (ADR-20261011-d4a1).
    Hooks follow the move: they get the current folder with every event. The MCP server is started
    with the launch folder (`CLAUDE_PROJECT_DIR` never changes), so its tools still answer for the
    project the session came from, and it has no way to notice. Hooks see both folders, so they say so."""
    launched = os.environ.get("CLAUDE_PROJECT_DIR")
    origin = project_at(Path(launched)) if launched else None
    if origin is None or origin == store.root.resolve():
        return None
    return (
        f"SeamSpec: this session started in another SeamSpec project ({origin}). The rules shown here are for "
        f"this project ({store.root}), but SeamSpec's tools (get_constraints, propose_invariant, verify, ...) "
        "still answer for the other one. Tell the user, and use the `seamspec` command in this folder "
        "(`seamspec context <files>`, `seamspec propose`) until a new session is started here."
    )


def _retry_key(payload: dict[str, Any]) -> str:
    """One retry budget per user prompt. Older Claude Code versions send `stop_hook_active` instead
    of `prompt_id`; there, a fresh stop (not caused by our own block) starts a new budget."""
    return str(payload.get("prompt_id") or "session")


def _block(
    state: SessionState, store: Store, cfg: Config, key: str, details: str, ids: list[str] | None = None
) -> dict[str, Any]:
    """Block finishing, capped by max_stop_retries so the agent can never be trapped in a Stop loop."""
    used = state.stop_retries.get(key, 0)
    if used >= cfg.verify.max_stop_retries:
        state.save(store)
        return {
            "systemMessage": f"SeamSpec: still failing after {used} attempts. "
            "Pre-commit and CI will block this change.\n" + details[:500]
        }
    state.stop_retries[key] = used + 1
    state.save(store)
    if ids is not None:  # a real finding (not a hook error): count it as a catch
        catches.record(store, "stop", ids)
    return {"decision": "block", "reason": f"{details}\nAttempt {used + 1} of {cfg.verify.max_stop_retries}."}


def _start_retries(payload: dict[str, Any], state: SessionState) -> str:
    key = _retry_key(payload)
    if "prompt_id" not in payload and payload.get("stop_hook_active") is False:
        state.stop_retries.pop(key, None)
    return key


def stop(payload: dict[str, Any], store: Store, cfg: Config) -> dict[str, Any] | None:
    if cfg.mode == "advisory":
        return None
    budget = min(cfg.verify.stop_deadline_seconds, MAX_STOP_DEADLINE)  # belt and braces: config is validated too
    deadline = time.monotonic() + budget  # always below the hook timeout (§16.1)
    state = SessionState.load(store, str(payload.get("session_id") or "unknown"))
    key = _start_retries(payload, state)

    allowed, why = execution_permitted(store, cfg)
    if not allowed:
        state.save(store)
        return {"systemMessage": f"SeamSpec: locked rules were not checked: {why}."}

    journal_problems = journal.unjournaled_changes(store)  # e.g. a rule set to SUPERSEDED with Bash
    fingerprint = tree_fingerprint(store.root)
    if not journal_problems and fingerprint is not None and fingerprint == state.last_green_fingerprint:
        state.save(store)
        return None

    locked = [i for i in store.load_all("inv") if isinstance(i, Invariant) and i.status == InvStatus.LOCKED]
    total = len(locked)
    selection = cfg.verify.run_on_stop
    if selection == "auto":
        selection = "all" if len(locked) < cfg.verify.stop_all_threshold else "scoped"
    if selection == "scoped":  # pre-commit and CI still run all
        changed = changed_files(store.root)
        if changed is not None:
            locked = [i for i in locked if any(matches(i.scope.paths, f) for f in changed)]
    report = verifier.run(store.root, cfg, locked, deadline=deadline)
    verifier.save_last(store.root, report, total)

    if report.passed and not journal_problems:
        state.last_green_fingerprint = fingerprint
        state.stop_retries.pop(key, None)
        state.save(store)
        return None

    failing = set(report.failing_ids)
    other = journal_problems + report.config_failures
    if report.incomplete and not failing and not other and not cfg.hooks.fail_closed:
        state.save(store)
        return {
            "systemMessage": "SeamSpec: time ran out before every locked rule was checked. "
            "Pre-commit will run the full set."
        }
    strict_incomplete = report.incomplete and cfg.hooks.fail_closed  # strict: a cut-short run is a failure
    if failing and failing <= pending_supersede_ids(store) and not other and not strict_incomplete:
        state.save(store)
        return {
            "systemMessage": "SeamSpec: supersede requested for "
            f"{', '.join(sorted(failing))}. Run `seamspec review` to approve or decline it."
        }

    # The short block per failing rule first (id, title, the check that failed), then the runner's own
    # output: Claude Code keeps the start of a long hook message (dogfooding #11, ADR-20261013-4e9b).
    summary, _unexplained = failtext.summary(store, report)
    lines = other + summary + [failtext.raw(r) for r in report.results if not r.passed and not r.incomplete]
    if report.incomplete:
        lines.append("[INCOMPLETE] time ran out before every locked rule was checked.")
    declines = declined_lines(store, failing)  # a person said no: say so, or the agent asks again (ADR-20261024-6f0c)
    if failtext.did_not_start(report) and not other:  # an error first: a declined rule can break for other reasons
        hint = NOT_STARTED_HINT
    elif declines and len(declines) == len(failing):
        hint = DECLINED_HINT
    else:
        hint = SUPERSEDE_HINT
    details = "SeamSpec: locked rule check failed.\n" + "\n".join(lines + declines) + "\n" + hint
    return _block(state, store, cfg, key, details, ids=sorted(failing))


def _on_error(event: str, payload: dict[str, Any], store: Store | None, cfg: Config | None, exc: Exception):
    """Fail open by default. With fail_closed, Stop blocks through the same retry counter (§16.1 step
    10). PreToolUse always fails open: it is an early-warning layer, and denying every edit on a
    broken record would trap the agent. If config itself can't load, fail_closed is unknown: fail open
    (`seamspec doctor --ci` catches a broken config)."""
    msg = f"SeamSpec hook error: {exc}"
    if event == "stop" and store is not None and cfg is not None and cfg.hooks.fail_closed:
        state = SessionState.load(store, str(payload.get("session_id") or "unknown"))
        key = _start_retries(payload, state)
        return _block(state, store, cfg, key, msg + "\nAsk the user to run `seamspec status`.")
    return {"systemMessage": msg} if event == "stop" else None


# --- SessionStart: the agreements in force, before the first prompt (ADR-20261007-ac04) ---------------

SESSION_SOURCES = ("startup", "clear", "compact")  # resume/fork already carry the earlier context
# Claude Code replaces hook output over 10,000 characters with a file path and a 2,000-character
# preview, so the summary must stay well under that (ADR-20261011-6b2d).
SESSION_MAX_CHARS = 8000
CRITICAL_ASSERTION_MAX = 400  # a critical rule is always listed in full, up to this length each


CRITICAL_HEADING = (
    "SeamSpec: critical rules, always shown in full. A human approved each one and marked it "
    "critical; each has a test that must keep passing:"
)
RULES_HEADING = ("SeamSpec: rules in force in this repository. A human approved each rule, and each has a test "
                 "that must keep passing:")  # fmt: skip
DEAD_HEADING = ("SeamSpec: approaches tried before that failed (recorded, not approved); don't retry unless the "
                "reason no longer applies:")  # fmt: skip


RULES_HEADING_SHORT = ("SeamSpec: rules in force in this repository, titles only (`get_constraints` returns the full "
                       "rule). A human approved each rule, and each has a test that must keep passing:")  # fmt: skip
DEAD_HEADING_SHORT = ("SeamSpec: approaches tried before that failed (recorded, not approved), shortened here "
                      "(`get_constraints` has the full text); don't retry unless the reason no longer "
                      "applies:")  # fmt: skip


def _flat(text: str) -> str:
    """One line: a record's own line breaks must not turn into extra summary entries (Copilot, #41)."""
    return " ".join(text.split())


def _clip(text: str, limit: int = 100) -> str:
    text = _flat(text)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def session_summary(store: Store, max_chars: int = SESSION_MAX_CHARS) -> str | None:
    """The agreements in force, built from the ledger (ADR-20261007-ac04). Detail shrinks before
    anything is dropped, in steps (ADR-20261011-6b2d): everything in full; else rules in full and
    dead ends shortened; else rule titles with their scope; else rule titles alone; else counts per area. A dead
    end keeps a reason at every step that lists it: without the reason, "don't retry unless the
    reason no longer applies" can't be followed. None when there is nothing to say."""
    records = store.load_all("inv") + store.load_all("de")
    locked = sorted((r for r in records if isinstance(r, Invariant) and r.status == InvStatus.LOCKED),
                    key=lambda r: r.id)  # fmt: skip
    dead = sorted((r for r in records if isinstance(r, DeadEnd) and r.status == "ACTIVE"), key=lambda r: r.id)
    waiting = sum(isinstance(r, Invariant) and r.status == InvStatus.PROPOSED for r in records)
    waiting += len(pending_supersede_ids(store))
    moved = moved_note(store)
    if not locked and not dead and not waiting:
        return moved  # an empty ledger says nothing, unless the session's tools point at another project
    # Only LOCKED rules are human-approved; dead ends are recorded by agents or people, never approved.
    tail = []
    if locked:
        tail.append("If a request conflicts with one of these rules, don't change it on your own: call "
                    "`request_supersede` and ask the user first. For the full rules on a file, call "
                    "`get_constraints`.")  # fmt: skip
    if waiting:
        tail.append(f"SeamSpec: {waiting} item(s) wait for the user's review: remind them to run `seamspec review`.")
    if moved:
        tail.append(moved)

    def scope(r: Invariant, most: int | None = None) -> str:
        paths = [_flat(p) for p in r.scope.paths]
        if most is not None and len(paths) > most:
            return ", ".join(paths[:most]) + f", +{len(paths) - most} more"
        return ", ".join(paths)

    # Critical rules (ADR-20261013-c1a9) come first and in full at every level; only the others shrink.
    critical = [r for r in locked if r.critical]
    locked = [r for r in locked if not r.critical]
    critical_block = ([CRITICAL_HEADING] if critical else []) + [
        f"- {r.id} · {_flat(r.title)}: {_clip(r.assertion, CRITICAL_ASSERTION_MAX)} (scope: {scope(r, most=4)})"
        for r in critical
    ]
    rules_full = ([RULES_HEADING] if locked else []) + [
        f"- {r.id} · {_flat(r.title)}: {_flat(r.assertion)} (scope: {scope(r)})" for r in locked
    ]  # fmt: skip
    rules_short = ([RULES_HEADING_SHORT] if locked else []) + [
        f"- {r.id} · {_flat(r.title)} (scope: {scope(r, most=2)})" for r in locked
    ]
    rules_titles = ([RULES_HEADING_SHORT] if locked else []) + [f"- {r.id} · {_flat(r.title)}" for r in locked]
    dead_full = ([DEAD_HEADING] if dead else []) + [
        f"- {d.id}: {_flat(d.approach)} Why it failed: {_flat(d.failure_symptom)}" for d in dead
    ]
    dead_short = ([DEAD_HEADING_SHORT] if dead else []) + [
        f"- {d.id}: {_clip(d.approach, 120)} Why it failed: {_clip(d.failure_symptom, 200)}" for d in dead
    ]
    by_area: dict[str, list[int]] = {}
    for r in locked:
        by_area.setdefault(_area(list(r.scope.paths), store.root), [0, 0])[0] += 1
    for d in dead:
        by_area.setdefault(_area(list(d.scope.paths), store.root), [0, 0])[1] += 1
    others = "other " if critical else ""
    counts = [f"SeamSpec: {len(locked)} {others}rules in force (each approved by a human and backed by a test) and "
              f"{len(dead)} recorded dead ends, too many to list here. Call `get_constraints` for the files you "
              "work on; it returns every rule and dead end that applies. By area:"]  # fmt: skip
    counts += [f"- {area}: {n_r} rule(s), {n_d} dead end(s)" for area, (n_r, n_d) in sorted(by_area.items())]

    levels = (rules_full + dead_full, rules_full + dead_short, rules_short + dead_short, rules_titles + dead_short)
    for tier in (*levels, counts):
        text = "\n".join(critical_block + tier + tail)
        if len(text) <= max_chars:
            return text
    # Even the per-area list is too long: totals only (never silently empty). Critical rules stay.
    return "\n".join(critical_block + [counts[0].replace(" By area:", "")] + tail)


def session_start(payload: dict[str, Any], store: Store, cfg: Config) -> dict[str, Any] | None:
    """Context, not enforcement: runs in every mode and never runs tests. Also notes the dialog hooks
    that exist at session start, so ConfigChange only blocks ones added during the session."""
    if cfg.review.chat_approvals:
        try:
            _save_hook_baseline(store, hookguard.scan(_project_dirs(payload, store)))
        except OSError as exc:  # never at the cost of the summary
            print(f"seamspec: couldn't record dialog hooks: {exc}", file=sys.stderr)
    source = payload.get("source", "startup")
    if source not in SESSION_SOURCES:
        return None
    plans = "\n".join(braindump.planned_lines(store, cfg.braindump.path, cfg.braindump.marker))
    declines = "\n".join([DECLINED_HEADING, *lines]) if (lines := declined_lines(store)) else ""
    parts = [t for t in (session_summary(store), declines, plans, _braindump_nudge(store, cfg, source)) if t]
    if not parts:
        return None
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "\n".join(parts)}}


NUDGE_SOURCES = ("startup", "clear")  # never after compaction: it would interrupt a task in progress


def _braindump_nudge(store: Store, cfg: Config, source: str) -> str | None:
    """Tell the agent once that BRAINDUMP.md has new notes, so it can offer to sort them (§13.9).
    Only when what's pending changed since the last nudge; silent on any error (convenience, never
    enforcement)."""
    if cfg.braindump.nudge == "off" or source not in NUDGE_SOURCES:
        return None
    try:
        items = braindump.pending(store, cfg.braindump.path, cfg.braindump.marker)
        if not braindump.should_nudge(store, items):
            return None
        braindump.remember_nudge(store, items)
    except Exception:  # noqa: BLE001 - the nudge must never break a session start
        return None
    return (f"SeamSpec: {cfg.braindump.path} has {len(items)} new note(s). Ask the user once whether to sort them "
            "now (same as /seamspec:drain). Don't sort them without a yes, and don't ask again this session "
            "after a no.")  # fmt: skip


# --- ConfigChange: no new hook may answer SeamSpec's dialogs mid-session (ADR-20261006-c300, guard 1) ----------

CONFIG_SOURCES = ("user_settings", "project_settings", "local_settings", "skills")  # policy_settings can't be blocked
HOOK_BASELINE = "hookguard-baseline.json"


def _project_dirs(payload: dict[str, Any], store: Store) -> list[Path]:
    return [store.root, Path(payload.get("cwd") or store.root)]


def _save_hook_baseline(store: Store, problems: list[str]) -> None:
    atomic_write(store.local / HOOK_BASELINE, json.dumps(problems, indent=2) + "\n")


def _hook_baseline(store: Store) -> set[str]:
    try:
        data = json.loads((store.local / HOOK_BASELINE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {p for p in data if isinstance(p, str)} if isinstance(data, list) else set()


def config_change(payload: dict[str, Any], store: Store, cfg: Config) -> dict[str, Any] | None:
    """Block a settings or skill change that adds a hook able to answer or rewrite SeamSpec's dialogs.
    Hooks that were there at session start are left alone: chat approvals are refused while they exist.
    Claude Code shows no message for a blocked change, so it's recorded in the journal."""
    if not cfg.review.chat_approvals or payload.get("source") not in CONFIG_SOURCES:
        return None
    changed = payload.get("file_path")
    if changed:
        problems = hookguard.check_file(Path(changed))
    else:
        problems = hookguard.scan(_project_dirs(payload, store), launch_args=[])
    new = [p for p in problems if p not in _hook_baseline(store)]
    if not new:
        return None
    with contextlib.suppress(OSError):  # the change is blocked even when that can't be recorded
        journal.note(store, "config_change_blocked", source=payload.get("source"), file=changed, problems=new)
    return {"decision": "block", "reason": "SeamSpec: this change adds a hook that could answer its approval "
            "dialogs: " + "; ".join(new)}  # fmt: skip


HANDLERS = {
    "pre-tool-use": pre_tool_use,
    "stop": stop,
    "session-start": session_start,
    "config-change": config_change,
}


def main(event: str, stdin: str | None = None) -> str:
    """Run one hook event and return what to print (possibly empty)."""
    handler = HANDLERS[event]
    payload: dict[str, Any] = {}
    store: Store | None = None
    cfg: Config | None = None
    try:  # reading stdin and loading the ledger happen inside the handler too
        payload = json.loads(stdin if stdin is not None else sys.stdin.read())
        if not isinstance(payload, dict):
            raise ValueError("hook payload is not a JSON object")
        try:
            root = find_root(Path(payload.get("cwd") or "."))
        except Exception:
            return ""  # not a SeamSpec project: stay silent
        store = Store(root)
        cfg = load_config(root)
        out = handler(payload, store, cfg)
    except Exception as exc:
        print(f"seamspec hook error: {exc}", file=sys.stderr)
        out = _on_error(event, payload, store, cfg, exc)
    return json.dumps(out) if out else ""
