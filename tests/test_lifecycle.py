"""Lifecycle against real repos and real pytest runs (SPEC §11, §12A.5, §19.8)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import filelock
import pytest

from seamspec.core import adr, journal, lifecycle, requests, verifier
from seamspec.core.config import load_config
from seamspec.core.models import DeadEnd, Invariant, InvStatus
from seamspec.core.schemas import validation_errors
from seamspec.core.store import Store

PASS = "from src.queue import backoff_delay\n\n\ndef test_cap():\n    assert backoff_delay(100) <= 30\n"
FAIL = "def test_fails():\n    assert 1 == 2\n"


@pytest.fixture
def human(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEAMSPEC_ALLOW_NONINTERACTIVE_APPROVE", "1")


def shown(root: Path) -> dict[str, str]:
    """Fingerprints of the runner config as a reviewer would be shown it right now."""
    return verifier.current_fingerprints(root, load_config(root))


def propose(root: Path, code: str = PASS, **kw) -> dict:
    fields = dict(
        title="Retry delay is capped",
        assertion="Retry delay never exceeds 30 seconds.",
        scope_paths=["src/queue*"],
        runner="pytest",
        harness_code=code,
        origin_text="Add backoff, never more than 30s.",
    )
    fields.update(kw)
    return lifecycle.propose_invariant(Store(root), load_config(root), **fields)


# --- propose -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "env",
    [
        {"GIT_AUTHOR_NAME": "Maya Rao", "GIT_AUTHOR_EMAIL": "maya@example.com"},
        # no user.name anywhere: git falls back to the OS full name (if any); so must SeamSpec (dogfooding #5)
        {"GIT_AUTHOR_EMAIL": "maya@example.com"},
    ],
)
def test_approver_is_the_identity_git_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env: dict) -> None:
    import getpass
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    for key in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-global-config"))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    git_says = subprocess.run(["git", "var", "GIT_AUTHOR_IDENT"], cwd=tmp_path, capture_output=True, text=True)
    expected = git_says.stdout.strip().rsplit(" ", 2)[0] if git_says.returncode == 0 else getpass.getuser()
    if expected.startswith("<"):  # git found no name at all
        expected = getpass.getuser()
    assert lifecycle.approver_identity(Store(tmp_path)) == expected
    if "GIT_AUTHOR_NAME" in env:
        assert expected == "Maya Rao <maya@example.com>"


def test_propose_writes_outside_test_trees_and_runs_nothing(py_repo: Path) -> None:
    marker = py_repo / "ran.txt"
    out = propose(py_repo, code=f"open({str(marker)!r}, 'w').write('x')\n" + PASS)
    inv_id = out["id"]
    assert out["status"] == "PROPOSED" and out["verify"]["run"] == f"seamspec verify --proposed {inv_id}"
    assert out["harness_path"] == f".seamspec/proposed/{inv_id}/test_{inv_id}.py"
    assert (py_repo / out["harness_path"]).is_file()
    assert not (py_repo / f".seamspec/tests/test_{inv_id}.py").exists()
    assert not marker.exists(), "proposing must never execute the harness"
    data = json.loads((py_repo / f".seamspec/invariants/{inv_id}.json").read_text())
    assert validation_errors("invariant", data) == []


def test_propose_rejects_unknown_runner_and_empty_harness(py_repo: Path) -> None:
    with pytest.raises(lifecycle.LifecycleError, match="unknown runner 'jest'"):
        propose(py_repo, runner="jest")
    with pytest.raises(lifecycle.LifecycleError, match="empty"):
        propose(py_repo, code="   ")


def test_queue_full_for_agents_not_humans(py_repo: Path) -> None:
    cfg_path = py_repo / ".seamspec/config.toml"
    cfg_path.write_text(cfg_path.read_text().replace("max_pending = 10", "max_pending = 2"))
    propose(py_repo)
    propose(py_repo)
    full = propose(py_repo)
    assert full == {"error": "queue_full", "pending": 2,
                    "message": "Review queue is full. Ask the user to run `seamspec review`."}  # fmt: skip
    assert "id" in propose(py_repo, by_human=True)


def test_replace_updates_in_place_and_is_exempt_from_cap(py_repo: Path) -> None:
    cfg_path = py_repo / ".seamspec/config.toml"
    cfg_path.write_text(cfg_path.read_text().replace("max_pending = 10", "max_pending = 1"))
    first = propose(py_repo, code=FAIL)
    again = propose(py_repo, code=PASS, replace_id=first["id"], assertion="Retry delay is at most 30 seconds.")
    assert again["id"] == first["id"]
    assert (py_repo / again["harness_path"]).read_text() == PASS
    assert Store(py_repo).get(first["id"]).assertion == "Retry delay is at most 30 seconds."


def test_replace_only_proposed(py_repo: Path, human: None) -> None:
    inv_id = propose(py_repo)["id"]
    lifecycle.approve(Store(py_repo), load_config(py_repo), inv_id)
    with pytest.raises(lifecycle.LifecycleError, match="not a PROPOSED"):
        propose(py_repo, replace_id=inv_id)


def test_origin_text_is_redacted(py_repo: Path) -> None:
    out = propose(py_repo, origin_text="use key AKIAABCDEFGHIJKLMNOP and password=hunter2 please")
    text = Store(py_repo).get(out["id"]).origin.text
    assert "AKIA" not in text and "hunter2" not in text and text.count("[REDACTED]") == 2


def test_adr_draft_is_created_and_linked(py_repo: Path) -> None:
    out = propose(
        py_repo, adr_draft={"context": "Retry storms.", "decision": "Cap at 30s.", "consequences": ["Bounded"]}
    )
    record = adr.get(Store(py_repo), out["adr_id"])
    assert record.status == "PROPOSED" and record.invariants == [out["id"]]
    assert f"`{out['id']}` — Retry delay never exceeds 30 seconds." in record.body


# --- approve -------------------------------------------------------------------------------------


def test_approve_needs_a_terminal(py_repo: Path) -> None:
    inv_id = propose(py_repo)["id"]
    with pytest.raises(lifecycle.ApprovalError, match="interactive terminal"):
        lifecycle.approve(Store(py_repo), load_config(py_repo), inv_id)


def test_approve_locks_moves_hashes_and_journals(git_repo: Path, human: None) -> None:
    out = propose(git_repo, adr_draft={"context": "c", "decision": "d", "consequences": []})
    store = Store(git_repo)
    result = lifecycle.approve(store, load_config(git_repo), out["id"])
    inv = store.get(out["id"])
    assert isinstance(inv, Invariant) and inv.status == InvStatus.LOCKED
    assert inv.verification.harness_path == f".seamspec/tests/test_{out['id']}.py"
    assert not (git_repo / out["harness_path"]).exists()
    assert not (git_repo / ".seamspec/proposed" / out["id"]).exists()
    assert inv.approved_by == "Maya Rao <maya@example.com>"
    assert verifier.check_integrity(git_repo, inv) is None
    assert result.report.passed
    assert validation_errors("invariant", json.loads(store.path_for(inv.id).read_text())) == []
    assert [(e["id"], e["from"], e["to"]) for e in journal.entries(store)] == [(inv.id, "PROPOSED", "LOCKED")]
    assert adr.get(store, out["adr_id"]).status == "ACCEPTED"
    assert verifier.run(git_repo, load_config(git_repo), [inv]).passed


def test_failing_test_is_not_approved_and_nothing_changes(py_repo: Path, human: None) -> None:
    out = propose(py_repo, code=FAIL)
    prints_before = (py_repo / ".seamspec/fingerprints.json").read_text()
    ini = py_repo / ".seamspec/pytest.ini"
    ini.write_text(ini.read_text() + "# reviewed tweak\n")
    store = Store(py_repo)
    with pytest.raises(lifecycle.ApprovalError, match="not passing"):
        lifecycle.approve(store, load_config(py_repo), out["id"], confirm_config=shown(py_repo))
    assert store.get(out["id"]).status == InvStatus.PROPOSED
    assert (py_repo / out["harness_path"]).is_file()
    assert not (py_repo / f".seamspec/tests/test_{out['id']}.py").exists()
    assert (py_repo / ".seamspec/fingerprints.json").read_text() == prints_before
    assert journal.entries(store) == []


def test_changed_runner_config_needs_explicit_confirmation(py_repo: Path, human: None) -> None:
    ini = py_repo / ".seamspec/pytest.ini"
    ini.write_text(ini.read_text() + "# reviewed tweak\n")
    assert verifier.check_fingerprints(py_repo, load_config(py_repo))
    out = propose(py_repo)
    with pytest.raises(lifecycle.ApprovalError, match="runner config changed"):
        lifecycle.approve(Store(py_repo), load_config(py_repo), out["id"])
    assert Store(py_repo).get(out["id"]).status == InvStatus.PROPOSED
    stale = shown(py_repo)
    ini.write_text(ini.read_text() + "# changed again after being shown\n")
    with pytest.raises(lifecycle.ApprovalError, match="changed again after it was shown"):
        lifecycle.approve(Store(py_repo), load_config(py_repo), out["id"], confirm_config=stale)
    lifecycle.approve(Store(py_repo), load_config(py_repo), out["id"], confirm_config=shown(py_repo))
    assert verifier.check_fingerprints(py_repo, load_config(py_repo)) == []


def test_approve_wrong_status(py_repo: Path, human: None) -> None:
    out = propose(py_repo)
    lifecycle.approve(Store(py_repo), load_config(py_repo), out["id"])
    with pytest.raises(lifecycle.ApprovalError, match="LOCKED, not PROPOSED"):
        lifecycle.approve(Store(py_repo), load_config(py_repo), out["id"])


# --- reject, supersede, dead ends ------------------------------------------------------------------


def test_reject_retires_harness_and_can_record_dead_end(py_repo: Path, human: None) -> None:
    out = propose(py_repo)
    store = Store(py_repo)
    res = lifecycle.reject(store, load_config(py_repo), out["id"], "Wrong approach: cap belongs in config", True)
    inv = store.get(out["id"])
    assert inv.status == InvStatus.REJECTED and inv.status_reason.startswith("Wrong approach")
    assert inv.verification.harness_path == f".seamspec/retired/{out['id']}/test_{out['id']}.py"
    assert (py_repo / inv.verification.harness_path).is_file()
    de = store.get(res["dead_end"])
    assert isinstance(de, DeadEnd) and de.related_invariant == out["id"] and de.approach == inv.assertion


def test_supersede_via_request(git_repo: Path, human: None) -> None:
    store, cfg = Store(git_repo), load_config(git_repo)
    old = propose(git_repo)["id"]
    lifecycle.approve(store, cfg, old)
    new = propose(git_repo, assertion="Retry delay never exceeds 60 seconds.")["id"]

    lifecycle.request_supersede(store, old, "Batch jobs need 60s", new)
    assert requests.pending_supersede_ids(store) == {old}
    # Dogfooding #10: the old rule is never retired while its replacement is only proposed.
    with pytest.raises(lifecycle.LifecycleError, match=f"its replacement {new} is still only proposed"):
        lifecycle.supersede(store, cfg, old)
    assert store.get(old).status == InvStatus.LOCKED and requests.pending_supersede_ids(store) == {old}
    lifecycle.approve(store, cfg, new)
    out = lifecycle.supersede(store, cfg, old)
    inv = store.get(old)
    assert out == {"id": old, "status": "SUPERSEDED", "superseded_by": new}
    assert inv.status_reason == "Batch jobs need 60s"
    assert inv.verification.harness_path.startswith(".seamspec/retired/")
    assert not (git_repo / f".seamspec/tests/test_{old}.py").exists()
    assert requests.pending_supersede_ids(store) == set()
    assert journal.unjournaled_changes(store) == []


def test_supersede_rules(py_repo: Path, human: None) -> None:
    store, cfg = Store(py_repo), load_config(py_repo)
    proposed = propose(py_repo)["id"]
    with pytest.raises(lifecycle.LifecycleError, match="not LOCKED"):
        lifecycle.request_supersede(store, proposed, "x")
    lifecycle.approve(store, cfg, proposed)
    with pytest.raises(lifecycle.LifecycleError, match="reason"):
        lifecycle.supersede(store, cfg, proposed)
    with pytest.raises(lifecycle.LifecycleError, match="replace itself"):
        lifecycle.request_supersede(store, proposed, "x", proposed)
    with pytest.raises(lifecycle.LifecycleError, match="must be PROPOSED or LOCKED"):
        lifecycle.supersede(store, cfg, proposed, reason="x", replacement_id="inv_00000000")  # no such rule
    assert lifecycle.supersede(store, cfg, proposed, reason="Feature removed")["superseded_by"] is None


def test_dead_end_log_and_retire(py_repo: Path, human: None) -> None:
    store, cfg = Store(py_repo), load_config(py_repo)
    out = lifecycle.log_dead_end(
        store, cfg, scope_paths=["src/**"], approach="shared global retry counter", failure_symptom="x" * 5000
    )
    de = store.get(out["id"])
    assert de.status == "ACTIVE" and len(de.failure_symptom) == 1000 and de.source == "agent"
    lifecycle.retire_dead_end(store, out["id"], "fixed upstream")
    assert store.get(out["id"]).status == "RETIRED"
    with pytest.raises(lifecycle.LifecycleError, match="already RETIRED"):
        lifecycle.retire_dead_end(store, out["id"], "again")


def test_harness_in_place_copies_and_cleans_up(py_repo: Path) -> None:
    out = propose(py_repo)
    store, cfg = Store(py_repo), load_config(py_repo)
    inv = store.get(out["id"])
    final = py_repo / f".seamspec/tests/test_{out['id']}.py"
    with lifecycle.harness_in_place(store, cfg, inv) as staged:
        assert final.is_file() and staged.verification.harness_path == f".seamspec/tests/test_{out['id']}.py"
        assert verifier.run(py_repo, cfg, [staged]).passed
    assert not final.exists() and (py_repo / out["harness_path"]).is_file()


# --- a failed or interrupted approval leaves everything as it was ------------------------------------

SLOW = """import os, pathlib, time

def test_slow():
    pathlib.Path("started").write_text(str(os.getpid()))
    time.sleep(60)
"""


def ledger_state(root: Path) -> dict[str, bytes]:
    skip = (".local", "__pycache__")
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in (root / ".seamspec").rglob("*")
        if p.is_file() and not any(part in skip for part in p.parts)
    }


@pytest.mark.skipif(os.name != "posix", reason="sends SIGINT")
def test_ctrl_c_while_approving_puts_the_test_back_and_stops_it(py_repo: Path) -> None:
    """Ctrl-C used to leave the test in the harness folder, where the next approve said "already exists", and
    left it running: the runner has its own session, so the terminal's Ctrl-C never reached it."""
    inv_id = propose(py_repo, code=SLOW)["id"]
    before = ledger_state(py_repo)
    code = (
        "import signal, sys; from pathlib import Path; from seamspec.core import lifecycle;"
        "signal.signal(signal.SIGINT, signal.default_int_handler);"  # a background shell job starts with it ignored
        "from seamspec.core.config import load_config; from seamspec.core.store import Store;"
        "r = Path(sys.argv[1]); lifecycle.approve(Store(r), load_config(r), sys.argv[2])"
    )
    env = {**os.environ, "SEAMSPEC_ALLOW_NONINTERACTIVE_APPROVE": "1"}
    proc = subprocess.Popen([sys.executable, "-c", code, str(py_repo), inv_id], env=env, stderr=subprocess.PIPE)
    started = py_repo / "started"
    try:
        deadline = time.monotonic() + 30
        while not (started.is_file() and started.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        test_pid = int(started.read_text())
        proc.send_signal(signal.SIGINT)
        _, err = proc.communicate(timeout=20)
    finally:
        proc.kill()
    assert proc.returncode != 0 and b"KeyboardInterrupt" in err
    assert ledger_state(py_repo) == before
    for _ in range(100):  # killed; the system may take a moment to clear it away
        try:
            os.kill(test_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(test_pid, signal.SIGKILL)
        pytest.fail("the rule's test was still running")


@pytest.mark.parametrize("broken", ["save", "decision", "journal"])
def test_an_approval_that_cannot_be_written_changes_nothing(
    py_repo: Path, human: None, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    ini = py_repo / ".seamspec/pytest.ini"
    ini.write_text(ini.read_text() + "# reviewed tweak\n")  # so approving also rewrites the fingerprints
    out = propose(py_repo, adr_draft={"context": "c", "decision": "d", "consequences": []})
    inv_id = out["id"]
    before = ledger_state(py_repo)

    def full(*_a: object, **_k: object) -> None:
        raise OSError("No space left on device")

    with monkeypatch.context() as m:
        target = {"save": (Store, "save"), "decision": (adr, "set_status"), "journal": (journal, "append")}
        m.setattr(*target[broken], full)
        with pytest.raises(lifecycle.ApprovalError, match="was not approved: No space"):
            lifecycle.approve(Store(py_repo), load_config(py_repo), inv_id, confirm_config=shown(py_repo))
    assert ledger_state(py_repo) == before
    assert journal.entries(Store(py_repo)) == []
    result = lifecycle.approve(Store(py_repo), load_config(py_repo), inv_id, confirm_config=shown(py_repo))
    assert result.invariant.status == InvStatus.LOCKED  # and running it again works
    assert adr.get(Store(py_repo), out["adr_id"]).status == "ACCEPTED"


def test_a_decision_that_cannot_be_read_stops_the_approval(py_repo: Path, human: None) -> None:
    """It locked the rule and left the decision proposed, which no command could repair (Gemini, R16-F01)."""
    out = propose(py_repo, adr_draft={"context": "c", "decision": "d", "consequences": []})
    store = Store(py_repo)
    path = adr.path_for(store, out["adr_id"])
    assert path is not None
    good = path.read_text()
    path.write_text("<<<<<<< HEAD\n" + good)
    before = ledger_state(py_repo)
    with pytest.raises(lifecycle.ApprovalError, match="was not approved"):
        lifecycle.approve(store, load_config(py_repo), out["id"])
    assert ledger_state(py_repo) == before
    path.write_text(good)
    lifecycle.approve(store, load_config(py_repo), out["id"])
    assert adr.get(store, out["adr_id"]).status == "ACCEPTED"


def test_a_file_that_cannot_be_restored_is_named_and_does_not_stop_the_rest(
    py_repo: Path, human: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    ini = py_repo / ".seamspec/pytest.ini"
    ini.write_text(ini.read_text() + "# reviewed tweak\n")
    out = propose(py_repo, adr_draft={"context": "c", "decision": "d", "consequences": []})
    before = ledger_state(py_repo)
    prints = py_repo / verifier.FINGERPRINTS_REL
    real = lifecycle.atomic_write

    def write(path: Path, data: str | bytes, *a: object, **k: object) -> None:
        if path == prints:
            raise OSError("still full")
        real(path, data, *a, **k)

    def fail(*_a: object, **_k: object) -> None:
        raise OSError("first error")

    monkeypatch.setattr(lifecycle, "atomic_write", write)
    monkeypatch.setattr(journal, "append", fail)
    with pytest.raises(lifecycle.ApprovalError, match="first error") as err:
        lifecycle.approve(Store(py_repo), load_config(py_repo), out["id"], confirm_config=shown(py_repo))
    assert ".seamspec/fingerprints.json could not be put back as it was (still full)" in str(err.value)
    after = ledger_state(py_repo)
    assert {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)} == {".seamspec/fingerprints.json"}


def while_the_test_runs(monkeypatch: pytest.MonkeyPatch, do: Callable[[], object]) -> None:
    """Something else happens (in another terminal, say) while an approval runs the rule's test."""
    real = verifier.run

    def run(*a, **k):
        monkeypatch.setattr(verifier, "run", real)
        report = real(*a, **k)
        do()
        return report

    monkeypatch.setattr(verifier, "run", run)


@pytest.mark.parametrize("code", [PASS, FAIL])
def test_a_failed_approval_keeps_what_someone_else_confirmed_meanwhile(
    py_repo: Path, human: None, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    """The undo used to put back the fingerprints from before the test ran, so another review's confirmation
    was lost (Copilot, #132)."""
    out = propose(py_repo, code=code)
    ini = py_repo / ".seamspec/pytest.ini"

    def confirm() -> None:
        ini.write_text(ini.read_text() + "# confirmed in another review\n")
        (py_repo / verifier.FINGERPRINTS_REL).write_text(json.dumps(shown(py_repo)))
        journal.append(Store(py_repo), "inv_00000001", "PROPOSED", "LOCKED", "someone else")

    while_the_test_runs(monkeypatch, confirm)
    expected = "not passing" if code == FAIL else "runner config changed while"
    with pytest.raises(lifecycle.ApprovalError, match=expected):
        lifecycle.approve(Store(py_repo), load_config(py_repo), out["id"])
    assert verifier.read_fingerprints(py_repo) == shown(py_repo)
    assert [e["id"] for e in journal.entries(Store(py_repo))] == ["inv_00000001"]
    assert (py_repo / out["harness_path"]).is_file()


def test_a_rule_rejected_while_its_test_runs_is_not_approved(
    py_repo: Path, human: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, cfg = propose(py_repo), load_config(py_repo)
    while_the_test_runs(monkeypatch, lambda: lifecycle.reject(Store(py_repo), cfg, out["id"], "not wanted"))
    with pytest.raises(lifecycle.ApprovalError, match="was changed while its test was running"):
        lifecycle.approve(Store(py_repo), cfg, out["id"])
    assert Store(py_repo).get(out["id"]).status == InvStatus.REJECTED
    assert [e["to"] for e in journal.entries(Store(py_repo))] == ["REJECTED"]


def add_second_runner(root: Path) -> None:
    cfg_file = root / ".seamspec/config.toml"
    toml = cfg_file.read_text()
    section = toml[toml.index("[runners.pytest]") :].split("\n\n")[0]
    cfg_file.write_text(
        toml + "\n" + section.replace("runners.pytest", "runners.other").replace("test_{id}", "test_o_{id}")
    )


NEW_CODE = PASS.replace("<= 30", "<= 40")


@pytest.mark.parametrize(
    "change",
    [{"assertion": "Retry delay never exceeds 40 seconds."}, {}, {"runner": "other"}],
    ids=["new wording", "only new test code", "another runner"],
)
@pytest.mark.parametrize("code", [PASS, FAIL], ids=["old test passes", "old test fails"])
def test_a_proposal_replaced_while_its_old_test_runs(
    py_repo: Path, human: None, monkeypatch: pytest.MonkeyPatch, change: dict, code: str
) -> None:
    """The old test stayed in the harness folder, and blocked the next approval (Copilot, #132)."""
    add_second_runner(py_repo)
    inv_id = propose(py_repo, code=code)["id"]
    new: dict = {}
    while_the_test_runs(monkeypatch, lambda: new.update(propose(py_repo, NEW_CODE, replace_id=inv_id, **change)))
    with pytest.raises(lifecycle.ApprovalError, match="not passing" if code == FAIL else "was changed while"):
        lifecycle.approve(Store(py_repo), load_config(py_repo), inv_id)
    assert not (py_repo / f".seamspec/tests/test_{inv_id}.py").exists()
    assert [p.name for p in (py_repo / f".seamspec/proposed/{inv_id}").iterdir()] == [Path(new["harness_path"]).name]
    assert (py_repo / new["harness_path"]).read_text() == NEW_CODE
    assert journal.entries(Store(py_repo)) == []
    if "runner" not in change:
        lifecycle.approve(Store(py_repo), load_config(py_repo), inv_id)
        assert (py_repo / f".seamspec/tests/test_{inv_id}.py").read_text() == NEW_CODE


def test_a_replacement_approved_meanwhile_does_not_leave_the_old_test_behind(
    py_repo: Path, human: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rule is locked, but with the replacement's test, not this one (Copilot, #132)."""
    add_second_runner(py_repo)
    inv_id, cfg = propose(py_repo)["id"], load_config(py_repo)

    def replace_and_approve() -> None:
        propose(py_repo, NEW_CODE, replace_id=inv_id, runner="other")
        lifecycle.approve(Store(py_repo), cfg, inv_id)

    while_the_test_runs(monkeypatch, replace_and_approve)
    with pytest.raises(lifecycle.ApprovalError, match="was changed while"):
        lifecycle.approve(Store(py_repo), cfg, inv_id)
    inv = Store(py_repo).get(inv_id)
    assert isinstance(inv, Invariant) and inv.status == InvStatus.LOCKED and inv.verification.runner == "other"
    assert [p.name for p in (py_repo / ".seamspec/tests").glob("test_*.py")] == [f"test_o_{inv_id}.py"]
    assert not (py_repo / f".seamspec/proposed/{inv_id}").exists()
    assert verifier.run(py_repo, cfg, [inv]).passed


def test_a_test_edited_while_it_runs_is_not_locked(py_repo: Path, human: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The runner had loaded the old code; the new code was hashed and locked without ever running (Copilot, #132)."""
    out = propose(py_repo)
    final = py_repo / f".seamspec/tests/test_{out['id']}.py"
    while_the_test_runs(monkeypatch, lambda: final.write_text(FAIL))
    with pytest.raises(lifecycle.ApprovalError, match="edited while it was running"):
        lifecycle.approve(Store(py_repo), load_config(py_repo), out["id"])
    inv = Store(py_repo).get(out["id"])
    assert isinstance(inv, Invariant) and inv.status == InvStatus.PROPOSED
    assert not final.exists() and (py_repo / out["harness_path"]).read_text() == FAIL  # waits for a new review


def test_a_replacement_cannot_reopen_a_rule_approved_meanwhile(
    py_repo: Path, human: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    inv_id, real = propose(py_repo)["id"], lifecycle.proposed_path

    def path(*a: object) -> str:  # called after the replacement has read the record, before it writes
        monkeypatch.setattr(lifecycle, "proposed_path", real)
        lifecycle.approve(Store(py_repo), load_config(py_repo), inv_id)
        return real(*a)

    monkeypatch.setattr(lifecycle, "proposed_path", path)
    with pytest.raises(lifecycle.LifecycleError, match="changed in the meantime"):
        propose(py_repo, NEW_CODE, replace_id=inv_id)
    inv = Store(py_repo).get(inv_id)
    assert isinstance(inv, Invariant) and inv.status == InvStatus.LOCKED
    assert not (py_repo / f".seamspec/proposed/{inv_id}").exists()


def test_a_record_that_becomes_unreadable_while_its_test_runs(
    py_repo: Path, human: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = propose(py_repo)
    record = Store(py_repo).path_for(out["id"])
    good = record.read_bytes()
    while_the_test_runs(monkeypatch, lambda: record.write_bytes(b"\xff\xfe" + good))
    with pytest.raises(lifecycle.ApprovalError, match=f"was not approved: .*{out['id']}.json"):
        lifecycle.approve(Store(py_repo), load_config(py_repo), out["id"])
    assert (py_repo / out["harness_path"]).is_file()
    record.write_bytes(good)
    lifecycle.approve(Store(py_repo), load_config(py_repo), out["id"])


def test_an_approval_is_written_under_the_ledger_lock(
    py_repo: Path, human: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, real, held = propose(py_repo), journal.append, []

    def append(*a: object, **k: object) -> None:
        with pytest.raises(filelock.Timeout):
            Store(py_repo).lock.acquire(timeout=0)
        held.append(True)
        real(*a, **k)

    monkeypatch.setattr(journal, "append", append)
    lifecycle.approve(Store(py_repo), load_config(py_repo), out["id"])
    assert held == [True]
    with Store(py_repo).lock.acquire(timeout=0):  # and released afterwards
        pass


def test_an_interrupt_right_after_the_last_write_leaves_the_rule_approved(
    py_repo: Path, human: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, real = propose(py_repo), Store.save

    def save(self: Store, record: Invariant) -> None:
        real(self, record)
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(Store, "save", save)
        with pytest.raises(KeyboardInterrupt):
            lifecycle.approve(Store(py_repo), load_config(py_repo), out["id"])
    store = Store(py_repo)
    inv = store.get(out["id"])
    assert isinstance(inv, Invariant) and inv.status == InvStatus.LOCKED
    assert verifier.run(py_repo, load_config(py_repo), [inv]).passed
    assert journal.unjournaled_changes(store) == []


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs a file this user can't read")
def test_a_decision_that_cannot_be_opened_is_an_approval_error(py_repo: Path, human: None) -> None:
    """It ended in a traceback: the file was read before errors were handled (Copilot, #132)."""
    out = propose(py_repo, adr_draft={"context": "c", "decision": "d", "consequences": []})
    path = adr.path_for(Store(py_repo), out["adr_id"])
    assert path is not None
    before = ledger_state(py_repo)
    path.chmod(0)
    try:
        with pytest.raises(lifecycle.ApprovalError, match="was not approved: .*Permission denied"):
            lifecycle.approve(Store(py_repo), load_config(py_repo), out["id"])
    finally:
        path.chmod(0o644)
    assert ledger_state(py_repo) == before


@pytest.mark.parametrize("why", ["failing test", "interrupt"])
def test_a_test_that_cannot_be_moved_back_is_named(
    py_repo: Path, human: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], why: str
) -> None:
    out = propose(py_repo, code=FAIL)
    final = f".seamspec/tests/test_{out['id']}.py"
    real = os.replace

    def replace(src: Path, dst: Path) -> None:
        if Path(dst) == py_repo / out["harness_path"]:
            raise OSError("No space left on device")
        real(src, dst)

    def interrupt() -> None:
        assert (py_repo / out["harness_path"]).parent.is_dir()  # kept, so the way back needs no disk space
        if why == "interrupt":
            raise KeyboardInterrupt

    while_the_test_runs(monkeypatch, interrupt)
    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(KeyboardInterrupt if why == "interrupt" else lifecycle.ApprovalError) as err:
        lifecycle.approve(Store(py_repo), load_config(py_repo), out["id"])
    said = capsys.readouterr().err if why == "interrupt" else str(err.value)
    assert f"move {final} to {out['harness_path']}" in said and "No space left" in said
    assert why == "interrupt" or "not passing" in said  # the first reason is still there


def test_an_approved_rule_leaves_no_empty_proposal_folder(py_repo: Path, human: None) -> None:
    out = propose(py_repo)
    lifecycle.approve(Store(py_repo), load_config(py_repo), out["id"])
    assert not (py_repo / out["harness_path"]).parent.exists()


def test_a_journal_line_is_written_whole_or_not_at_all(py_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = Store(py_repo)
    journal.append(store, "inv_00000001", "PROPOSED", "LOCKED", "a")
    before = (store.local / journal.JOURNAL).read_bytes()

    def half_open(*a: object, **k: object):
        f = open(*a, **k)  # noqa: SIM115

        class Half:
            def __enter__(self):
                return self

            def __exit__(self, *_: object) -> None:
                f.close()

            def __getattr__(self, name: str):
                return getattr(f, name)

            def write(self, data: bytes) -> None:
                f.write(data[: len(data) // 2])
                f.flush()
                raise OSError("No space left on device")

        return Half()

    with monkeypatch.context() as m:
        m.setattr(journal, "open", half_open, raising=False)
        with pytest.raises(OSError, match="No space"):
            journal.append(store, "inv_00000002", "PROPOSED", "LOCKED", "a")
    assert (store.local / journal.JOURNAL).read_bytes() == before


def test_half_a_journal_line_does_not_swallow_the_next_entry(py_repo: Path) -> None:
    store = Store(py_repo)
    (store.local / journal.JOURNAL).write_text('{"id": "inv_0000')  # killed while writing
    journal.append(store, "inv_00000002", "PROPOSED", "LOCKED", "a")
    assert [e["id"] for e in journal.entries(store)] == ["inv_00000002"]
