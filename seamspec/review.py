"""`seamspec review`: one interactive pass over everything waiting for a human (SPEC §15, §11).

Order: runner config changes (they gate approvals) → dead ends recorded since the last review
(so wrong ones get retired early, §11.3) → supersede requests → proposed invariants, oldest first,
each with its card, its checks and an optional red-green check (§11.4) → proposed decisions.
"""

from __future__ import annotations

import dataclasses
import io
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import typer

from .core import adr, formatting, lifecycle, redgreen, requests, testview, verifier
from .core.config import Config
from .core.hashing import sha256_bytes
from .core.models import DeadEnd, Invariant, InvStatus, utcnow
from .core.store import RecordError, Store, atomic_write

STATE = "review.json"


@dataclass
class Tally:
    approved: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    superseded: list[str] = field(default_factory=list)
    declined: list[str] = field(default_factory=list)
    retired: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


class Quit(Exception):
    pass


def _choice(label: str, keys: str, default: str) -> str:
    """One-letter answer from `keys`; re-asks on anything else. `q` stops the review."""
    while True:
        answer = str(typer.prompt(label, default=default, show_default=True)).strip().lower()[:1]
        if answer in keys:
            if answer == "q":
                raise Quit
            return answer
        typer.echo(f"  please answer one of: {', '.join(keys)}")


RULE_WIDTH = 72
TEXT_MAX = 300  # long origins and reasons are cut here, visibly


def _color() -> bool:
    """Styling only for a real terminal that hasn't opted out (https://no-color.org)."""
    return sys.stdout.isatty() and "NO_COLOR" not in os.environ


def _style(text: str, **how: Any) -> str:
    return typer.style(text, **how) if _color() else text


COLORS = {testview.RED: "red", testview.YELLOW: "yellow", testview.GREEN: "green"}


def plain(text: str) -> str:
    """Text an agent wrote, without the characters that move the cursor, change colors or reorder a line: they
    could draw over what SeamSpec says about the test (ADR-20270101-7c32)."""
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", "\N{REPLACEMENT CHARACTER}", text)


def flat(text: str) -> str:
    """The same on one line, so it can't look like a line of SeamSpec's own."""
    return plain(" ".join(text.split()))


def attention(shown: lifecycle.Shown) -> None:
    """The card's level once more, where the person decides."""
    level, text = shown.attention
    if level:
        typer.echo(_style(f"  {text}", fg=COLORS[level], bold=True))


def cut(text: str, limit: int = TEXT_MAX) -> str:
    """One line, cut with a visible "…" when it's longer than `limit` (dogfooding finding #7)."""
    text = flat(text)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _rel(store: Store, path: Path) -> str:
    """A path as the person would type it from the project folder."""
    try:
        return path.resolve().relative_to(store.root.resolve()).as_posix()
    except ValueError:
        return str(path)


def divider(label: str) -> None:
    """Each item starts with a rule and a line saying where the reviewer is: one item, one block."""
    typer.echo("")
    typer.echo(_style("─" * RULE_WIDTH, dim=True))
    typer.echo(_style(label, bold=True))


def show_invariant(store: Store, inv: Invariant, position: str | None = None, full: bool = False) -> lifecycle.Shown:
    """A rule for the reviewer: a card, then what its test checks (SPEC §15.1, ADR-20261011-8013,
    ADR-20261208-5b2e). Everything comes from the record or is read out of the test file; nothing the
    agent wrote *about* its test is shown. The test itself is named with its path and only printed with
    `full` (`--full`). For a proposed rule the card says how much attention the test needs and why: RED,
    YELLOW or GREEN (ADR-20270101-7c32). The lines that use the network or other programs are listed when
    they can all be found (ADR-20261208-e4a1).

    Returns what was shown, for `lifecycle.approve` / `supersede` to check the answer against."""
    divider(f"{position or f'Rule [{inv.status.value}]'} · {inv.id}")
    typer.echo(f"  Title:  {flat(inv.title)}")
    if inv.critical:  # ADR-20261013-c1a9
        said = "as proposed by the agent; " if inv.status.value == "PROPOSED" else ""
        typer.echo(f"  Critical: yes, always shown to the agent in full ({said}clear it with"
                   f" `seamspec critical {inv.id} --off`)")  # fmt: skip
    typer.echo(f"  Rule:   {flat(inv.assertion)}")
    typer.echo(f"  Where:  {flat(', '.join(inv.scope.paths))}")
    typer.echo(f"  Why:    {inv.origin.type}: {cut(inv.origin.text)}")
    for old_id, title, note in replaces(store, inv):
        typer.echo(f"  Replaces: {old_id} · {flat(title)} ({note})")
    card = lifecycle.Shown(inv, None)
    if (decision := lifecycle.linked_decision(store, inv)) is not None:
        card = dataclasses.replace(card, decision_sha256=_show_linked_decision(store, decision, full))
    harness = store.root / inv.verification.harness_path
    where = f"{inv.verification.harness_path} (runner: {inv.verification.runner})"
    if not harness.is_file():
        typer.echo(f"  Test:   {where}")
        typer.echo(_style("  ! the test file is missing", bold=True))
        return card
    data = harness.read_bytes()  # read once: the card and the hash are of the same bytes
    card = dataclasses.replace(card, harness_sha256=sha256_bytes(data))
    code = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8").read()  # line endings as `read_text` gives them
    notes = formatting.warnings(inv, data, store.root)
    view = testview.analyze(code, inv.verification.harness_path, notes)
    typer.echo(f"  Test:   {view.facts()} (runner: {inv.verification.runner})")
    typer.echo(f"          For entire test script refer to: {inv.verification.harness_path}")
    color = COLORS[view.level]
    if inv.status == InvStatus.PROPOSED:  # a locked one is only shown to be retired: nothing of it gets approved
        typer.echo(_style(f"\n  {view.headline}", fg=color, bold=True))
        for reason in view.reasons:
            typer.echo(_style(f"    - {reason.text}", fg=COLORS[reason.level]))
        where = f": {inv.verification.harness_path}" if view.level == testview.RED else ""
        card = dataclasses.replace(card, attention=(view.level, f"{view.headline}{where}"))

    if view.checks:
        how = "read from the test file by SeamSpec" if view.parsed else "lines that look like checks"
        typer.echo(f"\n  What this test checks ({how}):")
        for check in view.checks:
            typer.echo(f"    {check.line:>4}  {plain(check.text)}")
    if view.outside_lines and not full:  # what reaches outside, not the setup around it
        names = ", ".join(sorted(view.outside))
        typer.echo(f"\n  Lines that use {names} (the whole test: the file above, or --full):")
        lines = view.outside_lines[: testview.OUTSIDE_LINES_MAX]
        for number in lines:
            typer.echo(_style(f"    {number:>4}  {plain(view.lines[number - 1].strip())}", fg=color))
        if more := len(view.outside_lines) - len(lines):
            typer.echo(f"    … and {more} more line(s) that use it: see the file, or --full")
    if not full:
        return card
    typer.echo("\n  The full test (check lines are marked >):")
    marked = view.check_lines
    for number, line in enumerate(view.lines, 1):
        if number in marked:
            typer.echo(_style(f"    {number:>4} > {plain(line)}", bold=True))
        else:
            typer.echo(_style(f"    {number:>4} | {plain(line)}", dim=True))
    return card


def _show_linked_decision(store: Store, path: Path, full: bool) -> str:
    """Approving the rule accepts this decision too, so it is on the rule's card. Returns the hash of what was
    read, or UNREADABLE when it wasn't shown (as `lifecycle.decision_state`)."""
    try:
        data = path.read_bytes()
        record = adr.read(store, path, data)
    except (OSError, UnicodeError, adr.AdrError) as exc:
        typer.echo(_style(f"  ! the decision accepted with this rule can't be read: {exc}", bold=True))
        return lifecycle.UNREADABLE
    typer.echo(f"  Decision: {record.id} · {flat(record.title)} (accepted with this rule)")
    typer.echo(f"          For the entire decision refer to: {_rel(store, path)}")
    if full:
        _show_decision_text(record)
    return sha256_bytes(data)


def _show_decision_text(record: adr.Adr) -> None:
    lines = record.body.splitlines()
    if lines and lines[0] == f"# {record.id}: {record.title}":  # SeamSpec's own heading; both are on the card
        lines = lines[1:]
    for line in lines:
        typer.echo(f"  │ {plain(line)}".rstrip())  # the bar: the agent wrote it, as in the chat


def _gone(item_id: str) -> None:
    typer.echo(f"\n  {item_id} no longer waits for you: it was decided or removed after this review started.")


def _still(store: Store, inv_id: str, status: InvStatus) -> Invariant | None:
    """The rule as it is now, if it still has `status`. An item is read right before it is shown: the review
    may have been open for a while, and the agent can improve an item the person hasn't reached yet."""
    try:
        inv = store.get(inv_id)
    except KeyError:
        return None
    return inv if isinstance(inv, Invariant) and inv.status == status else None


def replaces(store: Store, inv: Invariant) -> list[tuple[str, str, str]]:
    """What this rule replaces, for its card, as (id, title, SeamSpec's note): rules already retired
    in its favor, and locked rules with a pending supersede request that names it (dogfooding #10: a
    replacement's screen didn't say what it replaced). The title is the agent's text."""
    asked = {r.invariant_id for r in requests.load_all(store) if r.replacement_id == inv.id}
    asked &= requests.pending_supersede_ids(store)
    lines = []
    for other in sorted(store.load_all("inv"), key=lambda i: i.id):
        if not isinstance(other, Invariant) or other.id == inv.id:
            continue
        if other.id in asked:
            lines.append((other.id, other.title, "still locked; retired when its supersede request is approved"))
        elif other.status == InvStatus.SUPERSEDED and other.superseded_by == inv.id:
            lines.append((other.id, other.title, "retired"))
    return lines


def paired_replacements(store: Store, reqs: list[requests.SupersedeRequest]) -> set[str]:
    """Proposed rules that are the replacement in a pending supersede request. They are decided
    together with that request, never on their own in the proposals list (ADR-20261013-7c2e)."""
    found = (_replacement(store, req) for req in reqs)
    return {rep.id for rep in found if rep is not None and rep.status == InvStatus.PROPOSED}


def _replacement(store: Store, req: requests.SupersedeRequest) -> Invariant | None:
    if not req.replacement_id:
        return None
    try:
        rep = store.get(req.replacement_id)
    except KeyError:
        return None
    return rep if isinstance(rep, Invariant) else None


def show_config_changes(store: Store, cfg: Config) -> dict[str, str]:
    """Print changed runner config files in full. Returns the fingerprints of exactly the bytes
    that were read for display, so a confirmation can be bound to what the human saw."""
    confirmed = verifier.read_fingerprints(store.root)
    if problem := verifier.fingerprints_problem(store.root):
        typer.echo(f"  {problem}.")
    shown: dict[str, str] = {}
    for runner in cfg.runners.values():
        for rel in runner.config_files:
            path = store.root / rel
            if not path.is_file():
                typer.echo(f"  {rel}: runner config file is missing")
                continue
            data = path.read_bytes()
            shown[rel] = sha256_bytes(data)
            if shown[rel] != confirmed.get(rel):
                typer.echo(f"  {rel}: " + ("to confirm again" if problem else "changed since it was last confirmed"))
                for line in data.decode("utf-8", errors="replace").splitlines():
                    typer.echo(f"    | {line}")
    return shown


def _state(store: Store) -> dict:
    try:
        data = json.loads((store.local / STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _last_review(store: Store) -> datetime | None:
    try:
        return datetime.fromisoformat(_state(store)["last_review_at"])
    except (ValueError, KeyError, TypeError):
        return None


def _seen_dead_ends(store: Store) -> set[str]:
    """Dead ends a human already kept or retired in a chat review (ADR-20261006-c300)."""
    seen = _state(store).get("seen_dead_ends")
    return {s for s in seen if isinstance(s, str)} if isinstance(seen, list) else set()


def _save_review(store: Store, cursor: datetime) -> None:
    """`cursor`: dead ends created after it count as new next time. Chat-seen ones after it stay seen."""
    data: dict = {"last_review_at": cursor.isoformat()}
    keep = sorted(d.id for d in store.load_all("de") if d.id in _seen_dead_ends(store) and d.created_at > cursor)
    if keep:
        data["seen_dead_ends"] = keep
    atomic_write(store.local / STATE, json.dumps(data) + "\n")


def mark_dead_end_seen(store: Store, de_id: str) -> None:
    """A chat review showed this dead end and the human answered keep or wrong: it's no longer new."""
    data = _state(store)
    data["seen_dead_ends"] = sorted(_seen_dead_ends(store) | {de_id})
    atomic_write(store.local / STATE, json.dumps(data) + "\n")


def pending(store: Store) -> tuple[list[DeadEnd], list[requests.SupersedeRequest], list[Invariant]]:
    since = _last_review(store)
    seen = _seen_dead_ends(store)
    dead_ends = sorted(
        (
            d
            for d in store.load_all("de")
            if isinstance(d, DeadEnd)
            and d.status == "ACTIVE"
            and (since is None or d.created_at > since)
            and d.id not in seen
        ),
        key=lambda d: (d.created_at, d.id),  # oldest first, like proposals
    )
    live = requests.pending_supersede_ids(store)
    reqs = sorted(
        (r for r in requests.load_all(store) if r.invariant_id in live),
        key=lambda r: (r.requested_at, r.invariant_id),  # oldest first, like everything else
    )
    proposals = sorted(
        (i for i in store.load_all("inv") if isinstance(i, Invariant) and i.status == InvStatus.PROPOSED),
        key=lambda i: (i.created_at, i.id),
    )
    return dead_ends, reqs, proposals


def pending_decisions(store: Store) -> list[adr.Adr]:
    """Proposed decisions with no rule of their own (ADR-20261013-d9e4). A decision linked to rules is
    decided with them, when its rule is approved."""
    return sorted((a for a in adr.load_all(store) if a.status == "PROPOSED" and not a.invariants), key=lambda a: a.id)


def note_damaged_decisions(store: Store) -> None:
    for problem in adr.load(store)[1]:
        typer.echo(_style(f"! a decision can't be read, so it isn't listed: {problem}", bold=True))


def _note_decision(out: dict[str, Any]) -> None:
    if "decision_problem" in out:
        typer.echo(_style(f"  ! {out['decision_problem']}", bold=True))


def run(store: Store, cfg: Config, full: bool = False) -> Tally:
    """`full`: print each test and decision in full, not only its card (`seamspec review --full`)."""
    tally = Tally()
    started = utcnow()  # dead ends created while reviewing still count as new next time
    previous = _last_review(store)
    dead_ends, reqs, proposals = pending(store)
    paired = paired_replacements(store, reqs)  # decided with their supersede request, as one item
    proposals = [p for p in proposals if p.id not in paired]
    decisions = pending_decisions(store)
    config_changed = bool(verifier.check_fingerprints(store.root, cfg))
    note_damaged_decisions(store)
    if not (config_changed or dead_ends or reqs or proposals or decisions):
        typer.echo("Nothing to review.")
        _save_review(store, started)
        return tally
    with_replacement = f" ({len(paired)} with a replacement rule)" if paired else ""
    typer.echo(
        f"To review: {len(proposals)} proposed rule(s), {len(reqs)} supersede request(s){with_replacement}, "
        f"{len(dead_ends)} new dead end(s)"
        + (f", {len(decisions)} proposed decision(s)" if decisions else "")
        + (", runner config changes" if config_changed else "")
        + "."
    )
    if (proposals or reqs) and not identity_ok(store):
        typer.echo("Stopped before anything was decided. Set the address, then run `seamspec review` again.")
        return tally
    seen: list[DeadEnd] = []  # dead ends actually shown and answered
    cursor = started
    try:
        config_ok = _review_config(store, cfg) if config_changed else True
        _review_dead_ends(store, dead_ends, tally, seen)
        _review_requests(store, cfg, reqs, config_ok, tally, full)
        _review_proposals(store, cfg, proposals, config_ok, tally, full)
        _review_decisions(store, decisions, tally, full)
    except Quit:
        typer.echo("Stopped. Anything not decided stays waiting.")
        if len(seen) < len(dead_ends):  # quit inside the dead-end list: keep the rest "new"
            cursor = seen[-1].created_at if seen else (previous or datetime.min.replace(tzinfo=started.tzinfo))
    _save_review(store, cursor)
    _summary(tally, cfg)
    return tally


def identity_ok(store: Store) -> bool:
    """Approving commits the approver's identity for good; say so first when it is a personal email."""
    warning = lifecycle.identity_warning(lifecycle.approver_identity(store))
    if warning is None:
        return True
    typer.echo(f"Note: {warning}")
    return typer.confirm("Continue with this address?", default=True)


def _review_decisions(store: Store, decisions: list[adr.Adr], tally: Tally, full: bool = False) -> None:
    """Decisions with no test of their own, e.g. sorted from BRAINDUMP.md (ADR-20261013-d9e4). Accepting
    one records the decision; it enforces nothing."""
    if decisions:
        typer.echo("\n== Proposed decisions (no test of their own: accepting records them, it enforces nothing)")
    for n, queued in enumerate(decisions, 1):
        try:
            record = adr.get(store, queued.id)  # as it is now, see `_still`
        except KeyError:
            _gone(queued.id)
            continue
        except adr.AdrError as exc:
            typer.echo(f"\n  {queued.id} can't be read, so it isn't shown: {exc}")
            tally.skipped.append(queued.id)
            continue
        if record.status != "PROPOSED" or record.invariants:
            _gone(queued.id)
            continue
        divider(f"Proposed decision {n} of {len(decisions)} · {record.id}")
        typer.echo(f"  Title:  {flat(record.title)}")
        typer.echo(f"  Where:  {flat(', '.join(record.scopes)) or '(not given)'}")
        if record.path is not None:
            typer.echo(f"  For the entire decision refer to: {_rel(store, record.path)}")
        if full or record.path is None:
            _show_decision_text(record)
        left = len(decisions) - n + 1
        if left > 1:  # a long plan can leave a pile of them (hands-on test, ADR-20261014-8a57)
            key = _choice(f"[a]ccept  [r]eject  [x] reject this and the {left - 1} after it  [s]kip  [q]uit",
                          "arxsq", "s")  # fmt: skip
        else:
            key = _choice("[a]ccept  [r]eject  [s]kip  [q]uit", "arsq", "s")
        if key == "s":
            tally.skipped.append(record.id)
            continue
        if key == "x":
            rest = decisions[n - 1 :]
            typer.echo("  This rejects:")
            for other in rest:
                typer.echo(f"    {other.id}  {cut(other.title, 70)}")
            if not typer.confirm(f"  Reject all {len(rest)}?", default=False):
                tally.skipped.append(record.id)
                continue
            done = len(tally.rejected)
            for other in rest:
                try:
                    lifecycle.decide_decision(store, other.id, accept=False)
                except (lifecycle.LifecycleError, adr.AdrError, KeyError) as exc:
                    typer.echo(f"  {other.id} not rejected: {exc}")
                    tally.skipped.append(other.id)
                    continue
                tally.rejected.append(other.id)
            typer.echo(f"  REJECTED {len(tally.rejected) - done} decisions")
            return
        try:
            lifecycle.decide_decision(store, record.id, accept=key == "a", shown=record if key == "a" else None)
        except (lifecycle.LifecycleError, adr.AdrError, KeyError) as exc:
            typer.echo(f"  not {'accepted' if key == 'a' else 'rejected'}: {exc}")
            tally.skipped.append(record.id)
            continue
        (tally.approved if key == "a" else tally.rejected).append(record.id)
        typer.echo(f"  {'ACCEPTED' if key == 'a' else 'REJECTED'} {record.id}")


def _review_config(store: Store, cfg: Config) -> bool:
    typer.echo("\n== Runner config changes (these control how every locked test runs)")
    shown = show_config_changes(store, cfg)
    if typer.confirm("Confirm these runner config changes?", default=False):
        with store.lock:
            unchanged = verifier.current_fingerprints(store.root, cfg) == shown
            if unchanged:
                verifier.confirm_fingerprints(store, shown)
        if not unchanged:
            typer.echo("  the files changed again while you were reviewing them: not confirmed. Run review again.")
            return False
        typer.echo("  confirmed.")
        return True
    typer.echo("  not confirmed: approvals are blocked, and every locked rule fails verification until you do.")
    return False


def _review_dead_ends(store: Store, dead_ends: list[DeadEnd], tally: Tally, seen: list[DeadEnd]) -> None:
    if dead_ends:
        typer.echo("\n== Dead ends recorded since your last review (they steer the agent; retire wrong ones)")
    for n, de in enumerate(dead_ends, 1):
        divider(f"Dead end {n} of {len(dead_ends)} · {de.id}")
        typer.echo(f"  Recorded: {de.source}, {de.created_at.date().isoformat()}")
        typer.echo(f"  Where:    {flat(', '.join(de.scope.paths))}")
        typer.echo(f"  Tried:    {plain(de.approach)}")
        typer.echo(f"  Failed:   {plain(de.failure_symptom)}")  # in full: the reason is what the reviewer judges
        if _choice("[k]eep  [w]rong, retire it  [q]uit", "kwq", "k") == "w":
            reason = typer.prompt("  Why is it wrong?", default="marked wrong in review")
            lifecycle.retire_dead_end(store, de.id, reason)
            tally.retired.append(de.id)
        seen.append(de)


def _review_requests(
    store: Store, cfg: Config, reqs: list[requests.SupersedeRequest], config_ok: bool, tally: Tally, full: bool = False
) -> None:
    """A supersede request and its replacement are one decision (dogfooding #10, ADR-20261013-7c2e):
    approving locks the replacement first and retires the old rule only then, so stopping at any
    point never leaves the behavior without a rule."""
    if reqs:
        typer.echo("\n== Supersede requests (a locked rule would stop running)")
    for n, queued in enumerate(reqs, 1):
        req = requests.get(store, queued.invariant_id)
        inv = _still(store, queued.invariant_id, InvStatus.LOCKED)
        if req is None or inv is None:
            _gone(f"The request to retire {queued.invariant_id}")
            continue
        where = f"Supersede request {n} of {len(reqs)}"
        rep = _replacement(store, req)
        swap = rep is not None and rep.status == InvStatus.PROPOSED
        shown = show_invariant(store, inv, f"{where}: the rule that would stop running", full)
        shown = dataclasses.replace(shown, request=req)
        shown_rep: lifecycle.Shown | None = None
        typer.echo(f"\n  Requested: {flat(req.reason)} ({req.requested_at})")
        if swap:
            assert rep is not None
            shown_rep = show_invariant(store, rep, f"{where}: its replacement", full)
            typer.echo("")
            if typer.confirm("Run the replacement now to check it fails without your change?", default=True):
                _red_green(store, cfg, shown_rep)
            attention(shown_rep)
            typer.echo(f"  One decision: approving locks {rep.id} and then retires {inv.id}.")
            keys, prompt = "adsq", "[a]pprove the replacement and retire the old rule  [d]ecline  [s]kip  [q]uit"
        elif rep is not None and rep.status == InvStatus.LOCKED:
            typer.echo(f"  Replacement: {rep.id} · {flat(rep.title)} (already locked)")
            keys, prompt = "adsq", "[a]pprove: retire the old rule  [d]ecline request  [s]kip  [q]uit"
        elif req.replacement_id:
            state = rep.status.value if rep is not None else "missing"
            typer.echo(
                f"  Replacement: {req.replacement_id} is {state}, so this request can't be approved as it stands."
            )
            typer.echo("  Decline it and ask for a new request, or retire the rule yourself: `seamspec supersede`.")
            keys, prompt = "dsq", "[d]ecline request  [s]kip  [q]uit"
        else:
            typer.echo(_style("  No replacement: after this, no rule protects this behavior.", bold=True))
            keys, prompt = "adsq", "[a]pprove: retire the rule  [d]ecline request  [s]kip  [q]uit"

        key = _choice(prompt, keys, "s")
        if key == "a":
            _approve_request(store, cfg, shown, shown_rep, config_ok, tally)
        elif key == "d":
            requests.decline(store, req.invariant_id)  # the agent is told the rule stays (ADR-20261024-6f0c)
            tally.declined.append(req.invariant_id)
            if swap and typer.confirm(f"  Also reject the replacement {req.replacement_id}?", default=True):
                assert rep is not None
                out = lifecycle.reject(store, cfg, rep.id, f"the supersede request for {inv.id} was declined")
                tally.rejected.append(rep.id)
                typer.echo(f"  REJECTED {rep.id}")
                _note_decision(out)
        else:
            tally.skipped.append(req.invariant_id)


def _approve_request(
    store: Store, cfg: Config, shown: lifecycle.Shown, rep: lifecycle.Shown | None, config_ok: bool, tally: Tally
) -> None:
    """`shown`: the rule to retire and the request, as shown. `rep`: the proposed replacement to lock first, as
    shown, or None when there is nothing to lock."""
    old = shown.invariant.id
    if rep is not None:
        new = rep.invariant.id
        if not config_ok:
            typer.echo("  can't approve while runner config changes are unconfirmed; nothing changed, skipped.")
            tally.skipped.append(old)
            return
        try:
            lifecycle.approve(store, cfg, new, shown=rep, replaces=shown)
        except lifecycle.LifecycleError as exc:
            typer.echo(f"  the replacement was not approved, so {old} stays locked: {exc}")
            tally.skipped.append(old)
            return
        tally.approved.append(new)
        typer.echo(f"  LOCKED {new}")
    try:
        out = lifecycle.supersede(store, cfg, old, shown=shown)
    except lifecycle.LifecycleError as exc:
        typer.echo(f"  {old} was not retired and stays locked: {exc}")
        tally.skipped.append(old)
        return
    tally.superseded.append(old)
    by = f" (replaced by {out['superseded_by']})" if out["superseded_by"] else " (no replacement)"
    typer.echo(f"  SUPERSEDED {old}{by}")
    _note_decision(out)


def _red_green(store: Store, cfg: Config, shown: lifecycle.Shown) -> None:
    """The person agreed to run the test on their screen: another one isn't run, or reported as its result."""
    try:
        lifecycle.check_shown(store, shown.invariant.id, shown)
        result = redgreen.check(store, cfg, shown.invariant, shown.harness_sha256)
        lifecycle.check_shown(store, shown.invariant.id, shown)
    except (lifecycle.LifecycleError, RecordError, OSError) as exc:
        typer.echo(f"  no result: {exc}")
        return
    typer.echo(_style("  " + flat(result.line()), bold=True))
    if result.hint():
        typer.echo(f"  {result.hint()}")


def _review_proposals(
    store: Store, cfg: Config, proposals: list[Invariant], config_ok: bool, tally: Tally, full: bool = False
) -> None:
    if proposals:
        typer.echo("\n== Proposed rules")
    for n, queued in enumerate(proposals, 1):
        inv = _still(store, queued.id, InvStatus.PROPOSED)
        if inv is None:
            _gone(queued.id)
            continue
        shown = show_invariant(store, inv, f"Proposed rule {n} of {len(proposals)}", full)
        typer.echo("")
        if typer.confirm("Run it now to check it fails without your change?", default=True):
            _red_green(store, cfg, shown)
        attention(shown)
        key = _choice("[a]pprove  [r]eject  [s]kip  [q]uit", "arsq", "s")
        if key == "a":
            if not config_ok:
                typer.echo("  can't approve while runner config changes are unconfirmed; skipped.")
                tally.skipped.append(inv.id)
                continue
            try:
                lifecycle.approve(store, cfg, inv.id, shown=shown)
                tally.approved.append(inv.id)
                typer.echo(f"  LOCKED {inv.id}")
            except lifecycle.LifecycleError as exc:
                typer.echo(f"  not approved: {exc}")
                tally.skipped.append(inv.id)
        elif key == "r":
            reason = typer.prompt("  Reason")
            dead = typer.confirm("  Also record as dead end?", default=False)
            out = lifecycle.reject(store, cfg, inv.id, reason, as_dead_end=dead)
            tally.rejected.append(inv.id)
            typer.echo(f"  REJECTED {inv.id}" + (f"; dead end {out['dead_end']}" if "dead_end" in out else ""))
            _note_decision(out)
        else:
            tally.skipped.append(inv.id)


def _summary(t: Tally, cfg: Config) -> None:
    parts = [
        (f"approved {len(t.approved)}", t.approved),
        (f"rejected {len(t.rejected)}", t.rejected),
        (f"superseded {len(t.superseded)}", t.superseded),
        (f"declined {len(t.declined)}", t.declined),
        (f"dead ends retired {len(t.retired)}", t.retired),
        (f"skipped {len(t.skipped)}", t.skipped),
    ]
    typer.echo("\nReview done: " + ", ".join(label for label, items in parts if items or label.startswith("approved")))
    if t.approved or t.rejected or t.superseded:
        outside = {f"{r.harness_dir.strip('/')}/" for r in cfg.runners.values()}  # where some rule tests live (§12A.5)
        places = [".seamspec/", *sorted(p for p in outside if not p.startswith(".seamspec/"))]
        typer.echo(f"Commit the {' and '.join(places)} changes so teammates and CI see them.")
