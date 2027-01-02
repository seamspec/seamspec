"""Invariant and dead-end lifecycle (SPEC §11, §19.8).

Agents may propose invariants, log dead ends and request supersedes. Only a human at an
interactive terminal may approve, reject, supersede or retire. Every human status change is
journaled (§11.1).
"""

from __future__ import annotations

import contextlib
import getpass
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import ValidationError
from typing_extensions import TypedDict  # pydantic needs this one on Python < 3.12

from . import adr, braindump, journal, requests, verifier
from .config import Config
from .hashing import sha256_bytes, sha256_file, sha256_text
from .models import DeadEnd, Invariant, InvStatus, Origin, Scope, Verification, Via, utcnow
from .redact import redact
from .store import RecordError, Store, atomic_write

PROPOSED_DIR = Path(".seamspec") / "proposed"
RETIRED_DIR = Path(".seamspec") / "retired"
ORIGIN_MAX = 2000
SYMPTOM_MAX = 1000


class LifecycleError(RuntimeError):
    pass


class ApprovalError(LifecycleError):
    pass


class AdrDraft(TypedDict):
    context: str
    decision: str
    consequences: list[str]


# --- identity and interactivity ------------------------------------------------------------------


def require_interactive(via: Via = "terminal") -> None:
    """Human-only transitions need a terminal, or a chat dialog the human answered (`via="chat"`,
    ADR-20261006-c300; only the MCP `open_review` tool passes it). A speed bump, not a security
    boundary (§19.8)."""
    if via == "chat":
        return
    if os.environ.get("SEAMSPEC_ALLOW_NONINTERACTIVE_APPROVE") == "1":
        return
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ApprovalError("This needs an interactive terminal. Run `seamspec review` yourself.")


def approver_identity(store: Store) -> str:
    """The identity git records for commits here, `Name <email>` (§11.1). Asks git itself
    (`git var GIT_AUTHOR_IDENT`), so env overrides and git's own fallback to the OS full name
    apply; falls back to the OS user name when git can't say."""
    try:
        out = subprocess.run(
            ["git", "var", "GIT_AUTHOR_IDENT"], cwd=store.root, capture_output=True, text=True, timeout=5
        )
    except (OSError, subprocess.TimeoutExpired):
        out = None
    if out is not None and out.returncode == 0:
        ident = out.stdout.strip().rsplit(" ", 2)[0]  # drop git's "<timestamp> <tz>"
        if ident.endswith(">") and not ident.startswith("<"):
            return ident
    return getpass.getuser()


# Mail providers people use for personal addresses, matched exactly (country variants listed). A work
# address in a work repo is expected, and a forge's noreply address is the fix, so only these are
# flagged (SessionWalk dogfooding, ADR-20261105-a7d2).
PERSONAL_MAIL = frozenset({
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com", "yahoo.com",
    "ymail.com", "rocketmail.com", "icloud.com", "me.com", "mac.com", "aol.com", "proton.me",
    "protonmail.com", "pm.me", "gmx.com", "gmx.de", "gmx.net", "web.de", "mail.com", "yandex.com",
    "yandex.ru", "zoho.com", "fastmail.com", "hey.com", "qq.com", "163.com", "126.com",
    "yahoo.co.uk", "yahoo.co.in", "yahoo.co.jp", "yahoo.com.au", "yahoo.com.br", "yahoo.ca", "yahoo.de",
    "yahoo.es", "yahoo.fr", "yahoo.it", "hotmail.co.uk", "hotmail.de", "hotmail.es", "hotmail.fr",
    "hotmail.it", "outlook.de", "outlook.es", "outlook.fr", "outlook.it", "live.ca", "live.co.uk",
    "live.de", "live.fr", "live.it",
})  # fmt: skip


def personal_email(identity: str) -> str | None:
    """The email in a `Name <email>` identity when it is at a personal mail provider, else None."""
    if not identity.endswith(">") or "<" not in identity:
        return None
    email = identity.rsplit("<", 1)[1][:-1].strip()
    domain = email.rpartition("@")[2].lower()
    if domain in PERSONAL_MAIL:
        return email
    return None


def identity_warning(identity: str) -> str | None:
    """What to tell a human about to approve as `identity`, when approving would commit a personal email."""
    email = personal_email(identity)
    if email is None:
        return None
    return (
        f"Approving records your git identity, {email}, in the rule's committed record, and a locked rule"
        " can't be edited afterwards. If this repository is or may become public, set your forge's"
        " noreply address first (`git config user.email <noreply address>`; on GitHub, Settings > Emails)."
    )


# --- harness locations ---------------------------------------------------------------------------


def proposed_path(cfg: Config, runner: str, inv_id: str) -> str:
    """Proposed harnesses wait outside every test tree (§12A.5), in a folder of their own."""
    filename = PurePosixPath(cfg.runners[runner].filename.format(id=inv_id)).name
    return str(PurePosixPath(PROPOSED_DIR.as_posix()) / inv_id / filename)


def _tidy(harness: Path, inv_id: str) -> None:
    """Remove the folder a test left, when it is the rule's own (Go: `internal/seamspec/<id>/`) and empty."""
    if inv_id in harness.parent.name:
        with contextlib.suppress(OSError):
            harness.parent.rmdir()


def _move(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.replace(src, dst)
    with contextlib.suppress(OSError):  # tidy empty per-id folders
        src.parent.rmdir()


@contextlib.contextmanager
def harness_in_place(store: Store, cfg: Config, inv: Invariant, code: bytes | None = None) -> Iterator[Invariant]:
    """Temporarily copy a PROPOSED harness to its runner's location, so the runner finds it
    exactly as it will once approved (used by `verify --proposed` and red-green). `code`: the test as the
    caller read it, to run that and not what is in the file by now."""
    runner = cfg.runners.get(inv.verification.runner)
    if runner is None:
        raise LifecycleError(f"unknown runner {inv.verification.runner!r}")
    src = store.root / inv.verification.harness_path
    final_rel = runner.harness_path(inv.id)
    dst = store.root / final_rel
    if dst.exists():
        raise LifecycleError(f"{final_rel} already exists; remove it before verifying {inv.id}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if code is None:
        shutil.copyfile(src, dst)
    else:
        dst.write_bytes(code)
    try:
        yield inv.model_copy(update={"verification": inv.verification.model_copy(update={"harness_path": final_rel})})
    finally:
        dst.unlink(missing_ok=True)
        _tidy(dst, inv.id)


# --- agent-side operations -----------------------------------------------------------------------


def _prose(cfg: Config, text: str) -> str:
    """Words that go into a committed record, with secret-looking text masked when the config says so.
    Every field the agent writes, not just the origin: a key repeated in a title stays out too (#97)."""
    return redact(text) if cfg.braindump.redact_secrets else text


def _origin(cfg: Config, origin_type: str, text: str, ref: str | None) -> Origin:
    text = _prose(cfg, text)
    return Origin(type=origin_type, text=text[:ORIGIN_MAX], ref=ref)  # type: ignore[arg-type]


BRAINDUMP_REF = "bd_"


def _from_braindump(
    store: Store, cfg: Config, ref: str | None, became: braindump.Became, record_id: str, text: str
) -> None:
    """A record made from a braindump item marks the item as processed (§13.2). The note's own words
    are remembered when it is still in the file, not the agent's rewording of it."""
    if ref and ref.startswith(BRAINDUMP_REF):
        text = _prose(cfg, braindump.note_text(store, cfg.braindump.path, cfg.braindump.marker, ref) or text)
        braindump.record(store, ref, became, record_id, text)


def pending_count(store: Store) -> int:
    """The review backlog: proposed rules, plus proposed decisions with no rule of their own. Both
    wait for the same human, so both count toward `proposals.max_pending` (ADR-20261014-8a57)."""
    rules = sum(1 for i in store.load_all("inv") if i.status == InvStatus.PROPOSED)
    return rules + sum(1 for a in adr.load_all(store) if a.status == "PROPOSED" and not a.invariants)


def _queue_full(store: Store) -> dict[str, Any]:
    return {
        "error": "queue_full",
        "pending": pending_count(store),
        "message": "Review queue is full. Ask the user to run `seamspec review`.",
    }


def propose_invariant(
    store: Store,
    cfg: Config,
    *,
    title: str,
    assertion: str,
    scope_paths: list[str],
    runner: str,
    harness_code: str,
    origin_text: str,
    origin_type: Literal["prompt", "braindump", "manual"] = "prompt",
    origin_ref: str | None = None,
    scope_tags: list[str] | None = None,
    replace_id: str | None = None,
    adr_draft: AdrDraft | None = None,
    by_human: bool = False,
    critical: bool = False,
) -> dict[str, Any]:
    """Create (or, with `replace_id`, update) a PROPOSED invariant. Never runs anything (§12.4.3).
    `critical` is a suggestion: the human sees it in review, and approving keeps it."""
    if runner not in cfg.runners:
        raise LifecycleError(f"unknown runner {runner!r}; configured: {', '.join(sorted(cfg.runners)) or 'none'}")
    if not harness_code.strip():
        raise LifecycleError("harness_code is empty")

    existing: Invariant | None = None
    if replace_id is not None:
        found = store.get(replace_id)
        if not isinstance(found, Invariant) or found.status != InvStatus.PROPOSED:
            raise LifecycleError(f"{replace_id} is not a PROPOSED invariant; only proposals can be replaced")
        existing = found
    elif not by_human and pending_count(store) >= cfg.proposals.max_pending:
        return _queue_full(store)

    title, assertion = _prose(cfg, title), _prose(cfg, assertion)
    inv_id = existing.id if existing else store.new_id("inv")
    harness_rel = proposed_path(cfg, runner, inv_id)
    try:
        inv = Invariant(
            id=inv_id,
            title=title,
            assertion=assertion,
            scope=Scope(paths=scope_paths, tags=scope_tags or []),
            status=InvStatus.PROPOSED,
            origin=_origin(cfg, origin_type, origin_text, origin_ref),
            verification=Verification(runner=runner, harness_path=harness_rel),
            adr_id=existing.adr_id if existing else None,
            created_at=existing.created_at if existing else utcnow(),
            critical=critical,
        )
    except ValidationError as exc:
        raise LifecycleError(f"invalid proposal: {exc}") from exc

    with store.lock:  # an approval of the version being replaced may be running, or have just finished
        if existing and store.get(existing.id) != existing:
            raise LifecycleError(f"{existing.id} was changed in the meantime; read it again before replacing it")
        if existing and existing.verification.harness_path != harness_rel:
            (store.root / existing.verification.harness_path).unlink(missing_ok=True)
        atomic_write(store.root / harness_rel, harness_code if harness_code.endswith("\n") else harness_code + "\n")

        if adr_draft is not None and inv.adr_id is None:
            record = adr.create(
                store,
                title=title,
                context=_prose(cfg, adr_draft["context"]),
                decision=_prose(cfg, adr_draft["decision"]),
                consequences=[_prose(cfg, c) for c in adr_draft.get("consequences", [])],
                scopes=scope_paths,
                invariants=[(inv_id, assertion)],
            )
            inv.adr_id = record.id

        (store.save if existing else store.create)(inv)
    if origin_type == "braindump":
        _from_braindump(store, cfg, origin_ref, "invariant", inv_id, origin_text)
    return {
        "id": inv_id,
        "status": "PROPOSED",
        "harness_path": harness_rel,
        "adr_id": inv.adr_id,
        "verify": {"status": "pending", "run": f"seamspec verify --proposed {inv_id}"},
    }


def log_dead_end(
    store: Store,
    cfg: Config,
    *,
    scope_paths: list[str],
    approach: str,
    failure_symptom: str,
    related_invariant: str | None = None,
    source: Literal["verifier", "braindump", "manual", "agent"] = "agent",
    origin_ref: str | None = None,
) -> dict[str, Any]:
    """Record a failed approach. No approval needed: dead ends never gate anything (§11.3).
    `origin_ref`: the braindump item it came from, if any; that item is then processed."""
    if related_invariant is not None:
        store.get(related_invariant)  # must exist
    if origin_ref and origin_ref.startswith(BRAINDUMP_REF):
        source = "braindump"
    symptom, approach = _prose(cfg, failure_symptom), _prose(cfg, approach)
    try:
        de = DeadEnd(
            id=store.new_id("de"),
            scope=Scope(paths=scope_paths),
            approach=approach,
            failure_symptom=symptom[:SYMPTOM_MAX],
            source=source,
            related_invariant=related_invariant,
            origin_ref=origin_ref,
        )
    except ValidationError as exc:
        raise LifecycleError(f"invalid dead end: {exc}") from exc
    store.create(de)
    _from_braindump(store, cfg, origin_ref, "dead_end", de.id, approach)
    return {"id": de.id, "status": "ACTIVE"}


def propose_decision(
    store: Store,
    cfg: Config,
    *,
    title: str,
    context: str,
    decision: str,
    consequences: list[str],
    scope_paths: list[str],
    origin_text: str,
    origin_ref: str | None = None,
) -> dict[str, Any]:
    """A decision with no test of its own: a PROPOSED decision record (ADR) that a human accepts or
    rejects in `seamspec review` (§13.6, ADR-20261013-d9e4). Never locks anything."""
    for name, value in (("title", title), ("context", context), ("decision", decision)):
        if not value.strip():
            raise LifecycleError(f"{name} is empty")
    if not scope_paths:
        raise LifecycleError("scope_paths is empty")
    if pending_count(store) >= cfg.proposals.max_pending:
        return _queue_full(store)  # one long plan once made 20 decisions in a single sort
    origin = _origin(cfg, "braindump" if origin_ref else "prompt", origin_text, origin_ref)
    where = f"braindump item `{origin_ref}`" if origin_ref else "the conversation"
    record = adr.create(
        store,
        title=_prose(cfg, title.strip()),
        context=f"{_prose(cfg, context.strip())}\n\nFrom {where}: {origin.text}",
        decision=_prose(cfg, decision),
        consequences=[_prose(cfg, c) for c in consequences],
        scopes=scope_paths,
    )
    _from_braindump(store, cfg, origin_ref, "decision", record.id, origin_text)
    return {"adr_id": record.id, "status": "PROPOSED"}


def decide_decision(store: Store, adr_id: str, accept: bool, actor: str | None = None, via: Via = "terminal",
                    client: str | None = None, shown: adr.Adr | None = None) -> dict[str, Any]:  # fmt: skip
    """Accept or reject a proposed decision that has no rule of its own (human only). A decision
    linked to rules follows them: it is accepted when its rule is approved (§11.1). Refused if the
    decision is no longer what the caller showed the human (`shown`)."""
    require_interactive(via)
    status = "ACCEPTED" if accept else "REJECTED"
    with store.lock:
        record = adr.get(store, adr_id)
        if record.status != "PROPOSED":
            raise LifecycleError(f"{adr_id} is {record.status}, not PROPOSED")
        if record.invariants:
            raise LifecycleError(f"{adr_id} belongs to {', '.join(record.invariants)}: it follows their review")
        if shown and shown != record:
            raise LifecycleError(_changed_since(adr_id))
        adr.mark(store, record, status)  # the record just compared, not the file read again
    journal.note(store, "decision_accepted" if accept else "decision_rejected", item=adr_id,
                 actor=actor or approver_identity(store), via=via, client=client)  # fmt: skip
    return {"id": adr_id, "status": status}


def request_supersede(
    store: Store, invariant_id: str, reason: str, replacement_id: str | None = None
) -> dict[str, Any]:
    """Ask the human to retire or replace a LOCKED invariant (§11.2). Changes no record."""
    if not reason.strip():
        raise LifecycleError("a reason is required")
    with store.lock:  # the rule may be retired by a person right now
        inv = store.get(invariant_id)
        if not isinstance(inv, Invariant) or inv.status != InvStatus.LOCKED:
            raise LifecycleError(f"{invariant_id} is not LOCKED; only locked invariants can be superseded")
        if replacement_id is not None:
            _check_replacement(store, invariant_id, replacement_id)
        requests.save(store, requests.new(invariant_id, reason.strip(), replacement_id))
    return {"request_id": invariant_id, "status": "pending", "next": "Ask the user to run `seamspec review`."}


def _check_replacement(store: Store, old_id: str, replacement_id: str) -> Invariant:
    if replacement_id == old_id:
        raise LifecycleError("an invariant can't replace itself")
    try:
        rep = store.get(replacement_id)
    except KeyError:
        rep = None
    if not isinstance(rep, Invariant) or rep.status not in (InvStatus.PROPOSED, InvStatus.LOCKED):
        raise LifecycleError(f"replacement {replacement_id} must be PROPOSED or LOCKED")
    return rep


# --- human-only operations -----------------------------------------------------------------------


def _get_inv(store: Store, inv_id: str, shown: Shown | None = None) -> Invariant:
    try:
        inv = store.get(inv_id)
    except KeyError:
        if shown is None:
            raise
        raise LifecycleError(f"{inv_id} was removed after it was shown to you, so nothing was decided.") from None
    if not isinstance(inv, Invariant):
        raise LifecycleError(f"{inv_id} is not an invariant")
    return inv


def _retire_harness(store: Store, inv: Invariant) -> str:
    """Move a harness out of every test tree to .seamspec/retired/<id>/ (§12A.5)."""
    src = store.root / inv.verification.harness_path
    dst_rel = str(PurePosixPath(RETIRED_DIR.as_posix()) / inv.id / PurePosixPath(inv.verification.harness_path).name)
    if src.is_file():
        _move(src, store.root / dst_rel)
        return dst_rel
    return inv.verification.harness_path


@dataclass(frozen=True)
class Shown:
    """What a person was shown before deciding on a rule: the record, and the hash of the test file bytes the
    card was made from. Passed back with the answer, so it can't apply to something they didn't see
    (ADR-20261225-6c0e)."""

    invariant: Invariant
    harness_sha256: str | None  # None: the test file was missing
    request: requests.SupersedeRequest | None = None  # retiring a rule: the agent's request, if there was one
    decision_sha256: str | None = None  # approving a rule: the file of the decision accepted with it, if any
    # The card's level (RED, YELLOW, GREEN) and its summary, to say again at the question. Not part of what changed.
    attention: tuple[str, str] = field(default=("", ""), compare=False)


def linked_decision(store: Store, inv: Invariant) -> Path | None:
    """The file of the decision that approving `inv` accepts with it, if there is one."""
    return adr.path_for(store, inv.adr_id) if inv.status == InvStatus.PROPOSED and inv.adr_id else None


UNREADABLE = "unreadable"  # in place of a hash; never equal to one, so a file readable again counts as changed


def _sha(path: Path | None) -> str | None:
    try:
        data = _bytes(path) if path else None
    except OSError:
        return UNREADABLE
    return None if data is None else sha256_bytes(data)


def decision_state(store: Store, inv: Invariant) -> tuple[str | None, str | None]:
    """The hash of the file of the decision accepted with `inv` (None: there is none), and why it can't be read,
    if so. The hash is then UNREADABLE whatever the file holds: the person was shown neither title nor text, so
    once it can be read it counts as changed (ADR-20261226-5d07)."""
    path = linked_decision(store, inv)
    if path is None:
        return None, None
    try:
        data = path.read_bytes()
        adr.read(store, path, data)
    except OSError as exc:
        return UNREADABLE, f"{path.relative_to(store.root).as_posix()}: {exc.strerror or exc}"
    except adr.AdrError as exc:
        return UNREADABLE, str(exc)
    return sha256_bytes(data), None


def on_disk(store: Store, inv_id: str, shown: Shown | None = None) -> Shown:
    """The rule, its test, any request to retire it and any decision accepted with it, as they are now, to
    compare with what was `shown`."""
    inv = _get_inv(store, inv_id, shown)
    test = store.root / inv.verification.harness_path
    return Shown(inv, _sha(test), requests.get(store, inv_id), decision_state(store, inv)[0])


def check_shown(store: Store, inv_id: str, shown: Shown | None) -> Shown:
    """What is on disk now; a LifecycleError naming what changed if that isn't what was `shown`."""
    now = on_disk(store, inv_id, shown)
    if shown and shown != now:
        what = "the request to retire it" if shown.request != now.request else "the rule, its test or its decision"
        raise LifecycleError(_changed_since(f"{inv_id}: {what}"))
    return now


def _changed_since(what: str) -> str:
    return f"{what} changed after it was shown to you, so nothing was decided; review it again."


@dataclass
class ApprovalResult:
    invariant: Invariant
    report: verifier.VerifyReport


def approve(
    store: Store,
    cfg: Config,
    inv_id: str,
    actor: str | None = None,
    confirm_config: dict[str, str] | None = None,
    via: Via = "terminal",
    client: str | None = None,
    shown: Shown | None = None,
    replaces: Shown | None = None,
) -> ApprovalResult:
    """PROPOSED → LOCKED. The caller has shown the human the test's card, its checks and how much
    attention it needs (§12.4.3 rule 4), and passes it as `shown`: approval is refused if the record,
    the test file or the linked decision changed since. Every caller in SeamSpec passes it (a test checks this).
    `replaces`: the locked rule this one is swapped for, as shown with its request. If that changed, also while
    the test ran, this rule isn't locked, or two rules that contradict each other would be.

    Approval writes the runner config fingerprints. If the runner config changed since it was last
    confirmed, the caller must pass `confirm_config`: the fingerprints of exactly the bytes it showed
    the human (`review.show_config_changes`). If the files changed again after that, approval is
    refused, so an unseen version can never be confirmed."""
    require_interactive(via)
    inv = _get_inv(store, inv_id, shown)
    if inv.status != InvStatus.PROPOSED:
        raise ApprovalError(f"{inv_id} is {inv.status.value}, not PROPOSED")
    if shown and shown.invariant != inv:
        raise ApprovalError(_changed_since(inv_id))
    decision_sha, problem = decision_state(store, inv)
    if shown and shown.decision_sha256 != decision_sha:
        raise ApprovalError(_changed_since(f"{inv_id}: the decision accepted with it"))
    if problem:  # before its test runs: it couldn't be approved anyway
        raise ApprovalError(f"{inv_id} was not approved: {problem}")
    runner = cfg.runners.get(inv.verification.runner)
    if runner is None:
        raise ApprovalError(f"{inv_id} uses unknown runner {inv.verification.runner!r}")

    changed = verifier.check_fingerprints(store.root, cfg)
    prints = verifier.current_fingerprints(store.root, cfg)
    if changed:
        if confirm_config is None:
            raise ApprovalError(
                "runner config changed since it was last confirmed:\n  "
                + "\n  ".join(changed)
                + "\nReview it first (`seamspec review`), or confirm it when approving."
            )
        if prints != confirm_config:
            raise ApprovalError("runner config changed again after it was shown to you; review it again.")
    proposed = store.root / inv.verification.harness_path
    final_rel = runner.harness_path(inv.id)
    final = store.root / final_rel
    staged = inv.model_copy(update={"verification": inv.verification.model_copy(update={"harness_path": final_rel})})
    if replaces:
        check_shown(store, replaces.invariant.id, replaces)
    with _harness_moved(store, inv, proposed, final) as harness_sha:
        if shown and shown.harness_sha256 != harness_sha:  # before running it: unseen code doesn't run either
            raise ApprovalError(_changed_since(f"{inv_id}: its test file"))
        report = verifier.run(store.root, cfg, [staged], fingerprints=prints)
        if not report.passed:
            raise ApprovalError(f"{inv_id}: its test is not passing, so it can't be approved.\n{_report_text(report)}")
        locked = _lock(store, cfg, inv, staged, final, harness_sha, decision_sha, prints, actor, via, client, replaces)
    with contextlib.suppress(OSError):  # tidy the empty per-id folder; kept until now for the way back
        proposed.parent.rmdir()
    return ApprovalResult(locked, report)


@contextlib.contextmanager
def _harness_moved(store: Store, inv: Invariant, proposed: Path, final: Path) -> Iterator[str]:
    """The test runs where it will live once locked; yields its hash from before it runs. If the approval
    fails or is interrupted (Ctrl-C too, hence BaseException), it goes back to `proposed/`, so approving can
    simply be run again. A file that can't be read or written is an ApprovalError, so a review goes on with
    the next item."""
    moving = False
    try:
        with store.lock:  # two approvals of one rule: the second must not take the first one's test back
            if final.exists():
                rel = final.relative_to(store.root).as_posix()
                raise ApprovalError(f"{rel} already exists; remove it before approving {inv.id}")
            if not proposed.is_file():
                raise ApprovalError(f"{inv.id}: harness {inv.verification.harness_path} is missing")
            final.parent.mkdir(parents=True, exist_ok=True)
            moving = True
            os.replace(proposed, final)  # not _move: the folder stays, so going back needs no disk space
            harness_sha = sha256_file(final)
        yield harness_sha
    except BaseException as exc:
        if moving:
            try:
                with store.lock:
                    _take_back(store, inv, proposed, final)
            except OSError as err:
                exc.add_note(
                    f"Its test could not be moved back ({err}). Before approving again, move "
                    f"{final.relative_to(store.root).as_posix()} to {inv.verification.harness_path}, or delete it "
                    "if a newer version is there."
                )
        notes = "".join(f"\n{note}" for note in getattr(exc, "__notes__", []))
        if isinstance(exc, (OSError, UnicodeError, adr.AdrError, RecordError)):
            raise ApprovalError(f"{inv.id} was not approved: {exc}{notes}") from exc
        if notes and isinstance(exc, LifecycleError):
            raise ApprovalError(f"{exc}{notes}") from exc
        if notes and isinstance(exc, KeyboardInterrupt):  # stays an interrupt, whose notes nobody would see
            print(f"{inv.id} was not approved.{notes}", file=sys.stderr)
        raise


def _take_back(store: Store, inv: Invariant, proposed: Path, final: Path) -> None:
    """Undo the move, unless the rule was locked with this very test after all. If the proposal was replaced
    while its test ran (perhaps for another runner, so under another name, and perhaps approved already), this
    older version goes, as in any replacement."""
    now = _record(store, inv.id)
    where = now.verification.harness_path if now else inv.verification.harness_path
    if not final.exists() or where == final.relative_to(store.root).as_posix():
        return
    if proposed.exists() or where != inv.verification.harness_path:
        final.unlink()
        _tidy(final, inv.id)
        return
    proposed.parent.mkdir(parents=True, exist_ok=True)
    os.replace(final, proposed)
    _tidy(final, inv.id)


def _record(store: Store, inv_id: str) -> Invariant | None:
    """The rule as it is on disk now; None if it is gone or can't be read."""
    try:
        record = store.get(inv_id)
    except (KeyError, RecordError):
        return None
    return record if isinstance(record, Invariant) else None


def _lock(
    store: Store,
    cfg: Config,
    inv: Invariant,
    staged: Invariant,
    final: Path,
    harness_sha: str,
    decision_sha: str | None,
    prints: dict[str, str],
    actor: str | None,
    via: Via,
    client: str | None,
    replaces: Shown | None,
) -> Invariant:
    """Write what an approval records, all or nothing. Every writer of these files holds `store.lock`, so what
    is undone here is only ever this approval's own. The record goes last: writing it is what locks the rule."""
    who = actor or approver_identity(store)
    with store.lock:
        # The test may have run for minutes: someone else can have decided or confirmed something since.
        # A replacement with only new test code leaves the record as it was, but its test is in `proposed/`.
        replaced = (store.root / inv.verification.harness_path).exists()
        if replaced or not store.path_for(inv.id).is_file() or store.get(inv.id) != inv:
            raise ApprovalError(f"{inv.id} was changed while its test was running; review it again.")
        if sha256_file(final) != harness_sha:  # else the hash below would lock code that never ran
            raise ApprovalError(f"{inv.id}: its test file was edited while it was running; review it again.")
        decision = linked_decision(store, inv)
        text = decision.read_bytes() if decision else None  # read once: what is compared is what is accepted
        if (None if text is None else sha256_bytes(text)) != decision_sha:
            raise ApprovalError(f"{inv.id}: its decision was changed while its test was running; review it again.")
        record = adr.read(store, decision, text) if decision else None
        if verifier.current_fingerprints(store.root, cfg) != prints:
            raise ApprovalError(f"runner config changed while {inv.id}'s test was running; review it again.")
        if replaces:
            check_shown(store, replaces.invariant.id, replaces)
        locked = staged.model_copy(
            update={
                "status": InvStatus.LOCKED,
                "approved_at": utcnow(),
                "approved_by": who,
                "decided_via": via,
                "verification": staged.verification.model_copy(
                    update={"harness_sha256": harness_sha, "assertion_sha256": sha256_text(staged.assertion)}
                ),
            }
        )
        locked = Invariant.model_validate(locked.model_dump())
        prints_file = store.root / verifier.FINGERPRINTS_REL
        before = {prints_file: _bytes(prints_file)}
        if decision:
            before[decision] = text
        journal_size = journal.size(store)
        try:
            verifier.confirm_fingerprints(store, prints)
            if record:
                adr.mark(store, record, "ACCEPTED")
            journal.append(store, staged.id, "PROPOSED", "LOCKED", who, via, client)
            store.save(locked)
        except BaseException as exc:
            now = _record(store, inv.id)
            if not (now and now.status == InvStatus.LOCKED):  # else interrupted after the last write: approved
                _put_back(store, before, journal_size, exc)
            raise
    return locked


def _bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _put_back(store: Store, before: dict[Path, bytes | None], journal_size: int, exc: BaseException) -> None:
    """Undo `_lock`'s writes. One that can't be undone doesn't stop the others; `exc` says which."""

    def restore(path: Path, data: bytes | None) -> None:
        if data is None:
            path.unlink(missing_ok=True)
        elif _bytes(path) != data:
            atomic_write(path, data)

    steps: list[tuple[Path, Callable[[], None]]] = [
        (store.local / journal.JOURNAL, partial(journal.cut_back, store, journal_size)),
        *((path, partial(restore, path, data)) for path, data in before.items()),
    ]
    for path, undo in steps:
        try:
            undo()
        except OSError as err:
            exc.add_note(f"{path.relative_to(store.root).as_posix()} could not be put back as it was ({err}).")


def _decision_follows(store: Store, inv: Invariant, status: adr.AdrStatus) -> dict[str, str]:
    """Give the rule's linked decision its new status. The rule is already decided and saved, so a decision
    that can't be read or written is reported, not raised (ADR-20261225-b4e7)."""
    if not inv.adr_id:
        return {}
    try:
        adr.set_status(store, inv.adr_id, status)
    except KeyError:
        return {}
    except (adr.AdrError, OSError) as exc:
        return {
            "decision_problem": f"its decision {inv.adr_id} wasn't marked {status} ({exc}). Repair the file and set "
            f"`status: {status}` in it by hand"
        }
    return {}


def reject(
    store: Store,
    cfg: Config,
    inv_id: str,
    reason: str,
    as_dead_end: bool = False,
    actor: str | None = None,
    via: Via = "terminal",
    client: str | None = None,
) -> dict[str, Any]:
    """PROPOSED → REJECTED, optionally recording the approach as a dead end (§11.1)."""
    require_interactive(via)
    if not reason.strip():
        raise LifecycleError("a reason is required")
    inv = _get_inv(store, inv_id)
    if inv.status != InvStatus.PROPOSED:
        raise LifecycleError(f"{inv_id} is {inv.status.value}, not PROPOSED")
    who = actor or approver_identity(store)
    harness = _retire_harness(store, inv)
    rejected = inv.model_copy(
        update={
            "status": InvStatus.REJECTED,
            "status_reason": reason.strip(),
            "decided_via": via,
            "verification": inv.verification.model_copy(update={"harness_path": harness}),
        }
    )
    store.save(Invariant.model_validate(rejected.model_dump()))
    journal.append(store, inv.id, "PROPOSED", "REJECTED", who, via, client)
    out: dict[str, Any] = {"id": inv_id, "status": "REJECTED", **_decision_follows(store, inv, "REJECTED")}
    if as_dead_end:
        out["dead_end"] = log_dead_end(
            store,
            cfg,
            scope_paths=inv.scope.paths,
            approach=inv.assertion,
            failure_symptom=reason.strip(),
            related_invariant=inv.id,
            source="manual",
        )["id"]
    return out


def supersede(
    store: Store,
    cfg: Config,
    inv_id: str,
    reason: str | None = None,
    replacement_id: str | None = None,
    actor: str | None = None,
    via: Via = "terminal",
    client: str | None = None,
    shown: Shown | None = None,
) -> dict[str, Any]:
    """LOCKED → SUPERSEDED, by explicit command or by approving a pending request (§11.2).

    A replacement must already be LOCKED: the old rule is never retired in favor of a rule that is
    still only proposed, or a review that stops in between would leave the behavior with no rule at
    all (dogfooding #10, ADR-20261013-7c2e). Callers approve the replacement first. A retirement
    with no replacement stays possible, and says so. Refused if the rule, its test or the agent's request
    is no longer what the caller showed the human (`shown`)."""
    require_interactive(via)
    who = actor or approver_identity(store)
    with store.lock:
        now = check_shown(store, inv_id, shown)
        inv, pending = now.invariant, now.request
        if inv.status != InvStatus.LOCKED:
            raise LifecycleError(f"{inv_id} is {inv.status.value}, not LOCKED")
        reason = (reason or (pending.reason if pending else "")).strip()
        replacement_id = replacement_id or (pending.replacement_id if pending else None)
        if not reason:
            raise LifecycleError("a reason is required (or a pending supersede request)")
        if replacement_id is not None and _check_replacement(store, inv_id, replacement_id).status != InvStatus.LOCKED:
            raise LifecycleError(
                f"{inv_id} isn't retired yet: its replacement {replacement_id} is still only proposed. Approve the"
                " replacement first (`seamspec review` does both as one decision), so the behavior is never left"
                " without a rule."
            )

        harness = _retire_harness(store, inv)
        retired = inv.model_copy(
            update={
                "status": InvStatus.SUPERSEDED,
                "status_reason": reason,
                "superseded_by": replacement_id,
                "decided_via": via,
                "verification": inv.verification.model_copy(update={"harness_path": harness}),
            }
        )
        store.save(Invariant.model_validate(retired.model_dump()))
        journal.append(store, inv.id, "LOCKED", "SUPERSEDED", who, via, client)
        requests.clear(store, inv_id)
        follows = _decision_follows(store, inv, "SUPERSEDED")
        return {"id": inv_id, "status": "SUPERSEDED", "superseded_by": replacement_id, **follows}


def set_critical(
    store: Store, inv_id: str, critical: bool, actor: str | None = None, via: Via = "terminal",
    client: str | None = None,
) -> dict[str, Any]:  # fmt: skip
    """Mark a rule critical, or clear the mark (human only, ADR-20261013-c1a9). PROPOSED or LOCKED.
    Not a status change, so it is a journal note, not a transition."""
    require_interactive(via)
    inv = _get_inv(store, inv_id)
    if inv.status not in (InvStatus.PROPOSED, InvStatus.LOCKED):
        raise LifecycleError(f"{inv_id} is {inv.status.value}: only a proposed or locked rule can be marked")
    if inv.critical != critical:
        store.save(Invariant.model_validate({**inv.model_dump(), "critical": critical}))
        journal.note(store, "critical_marked" if critical else "critical_cleared", item=inv_id,
                     actor=actor or approver_identity(store), via=via, client=client)  # fmt: skip
    return {"id": inv_id, "critical": critical}


def retire_dead_end(
    store: Store,
    de_id: str,
    reason: str,
    via: Via = "terminal",
    actor: str | None = None,
    client: str | None = None,
) -> dict[str, Any]:
    """ACTIVE → RETIRED, e.g. once a library upgrade makes the approach valid again (§11.3). Journaled
    like the other human decisions (Copilot, #43)."""
    require_interactive(via)
    if not reason.strip():
        raise LifecycleError("a reason is required")
    de = store.get(de_id)
    if not isinstance(de, DeadEnd):
        raise LifecycleError(f"{de_id} is not a dead end")
    if de.status != "ACTIVE":
        raise LifecycleError(f"{de_id} is already {de.status}")
    store.save(
        DeadEnd.model_validate(
            {**de.model_dump(), "status": "RETIRED", "retired_reason": reason.strip(), "decided_via": via}
        )
    )
    journal.append(store, de_id, "ACTIVE", "RETIRED", actor or approver_identity(store), via, client)
    return {"id": de_id, "status": "RETIRED"}


def _report_text(report: verifier.VerifyReport) -> str:
    parts = report.integrity_failures + report.config_failures
    parts += [r.output for r in report.results if not r.passed]
    return "\n".join(parts)[-3000:]
