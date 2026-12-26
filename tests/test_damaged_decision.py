"""One decision file that can't be read never stops SeamSpec, and is named where decisions are listed
(ADR-20261225-b4e7). It ended `status`, `review`, the agent's proposals and `get_constraints` in an error."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from typer.testing import CliRunner

from seamspec import brief, mcp_server
from seamspec.cli import app
from seamspec.core import adr, doctor, lifecycle
from seamspec.core.config import load_config
from seamspec.core.models import InvStatus
from seamspec.core.store import Store

from .test_lifecycle import propose

runner = CliRunner()
DRAFT = {"context": "Outages.", "decision": "Use capped backoff.", "consequences": []}
NO_PERMISSIONS = os.name != "posix" or os.geteuid() == 0


def damage(path: Path, how: str) -> None:
    if how == "no permission":
        path.chmod(0)
    elif how == "conflict markers":
        path.write_text("<<<<<<< HEAD\n" + path.read_text())
    elif how == "a conflict in the text":
        path.write_text(path.read_text() + "<<<<<<< HEAD\nKeep it.\n=======\nDrop it.\n>>>>>>> other\n")
    elif how == "not UTF-8":
        path.write_bytes(path.read_bytes() + b"caf\xe9\n")
    else:
        lines = [f"scopes: {how}" if x.startswith("scopes:") else x for x in path.read_text().splitlines()]
        path.write_text("\n".join(lines) + "\n")


@pytest.fixture(params=["conflict markers", "a conflict in the text", "not UTF-8", "no permission", "true"])
def damaged(request: pytest.FixtureRequest, git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A project with one good and one damaged decision; yields the damaged file's path in the project."""
    if request.param == "no permission" and NO_PERMISSIONS:
        pytest.skip("needs file permissions that apply to this user")
    monkeypatch.setenv("SEAMSPEC_ALLOW_NONINTERACTIVE_APPROVE", "1")
    monkeypatch.setenv("SEAMSPEC_ROOT", str(git_repo))
    monkeypatch.chdir(git_repo)
    store = Store(git_repo)
    adr.create(store, "Good one", "c", "d", [], scopes=["src/**"])
    path = adr.create(store, "Bad one", "c", "d", [], scopes=["src/**"]).path
    assert path is not None
    damage(path, request.param)
    yield path.relative_to(git_repo).as_posix()
    path.chmod(0o644)


def test_the_readable_decisions_are_still_there(git_repo: Path, damaged: str) -> None:
    records, problems = adr.load(Store(git_repo))
    assert [r.title for r in records] == ["Good one"]
    assert len(problems) == 1 and problems[0].startswith(f"{damaged}: ")
    said = adr.summary(Store(git_repo))
    assert "Good one" in said and f"Can't be read: {damaged}" in said


def test_status_and_doctor_name_the_file(git_repo: Path, damaged: str) -> None:
    out = runner.invoke(app, ["status"])
    assert out.exit_code == 0 and "1 awaiting review" in out.output
    assert f"can't be read, so it isn't counted: {damaged}" in out.output
    assert json.loads(runner.invoke(app, ["status", "--json"]).output)["unreadable_decisions"][0].startswith(damaged)
    for ci in (False, True):
        found = [f for f in doctor.run(git_repo, ci=ci).findings if f.check == "decisions"]
        assert [f.level for f in found] == ["warning"] and damaged in found[0].message


def test_review_goes_on_and_names_the_file(git_repo: Path, damaged: str) -> None:
    out = runner.invoke(app, ["review"], input="a\n")
    assert out.exit_code == 0, out.output
    assert f"can't be read, so it isn't listed: {damaged}" in out.output
    assert [r.status for r in adr.load_all(Store(git_repo))] == ["ACCEPTED"]


def test_the_agent_can_still_propose_and_read_the_rules(git_repo: Path, damaged: str) -> None:
    inv_id = propose(git_repo, adr_draft=DRAFT)["id"]
    lifecycle.propose_decision(
        Store(git_repo), load_config(git_repo), title="t", context="c", decision="d", consequences=[],
        scope_paths=["src/**"], origin_text="as agreed",
    )  # fmt: skip
    got = mcp_server.get_constraints(["src/queue.py"])
    assert "error" not in got and got["unreadable_decisions"][0].startswith(damaged)
    assert {"Good one", "t"} <= {a["title"] for a in got["adrs"]}
    material = brief.material(Store(git_repo))
    assert inv_id in [i["id"] for i in material["items"]]
    assert material["unreadable_decisions"][0].startswith(damaged)


@pytest.mark.parametrize("how", ["conflict markers", "not UTF-8", "no permission"])
@pytest.mark.parametrize("retire", [False, True])
def test_a_rule_is_retired_or_rejected_although_its_decision_is_damaged(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch, how: str, retire: bool
) -> None:
    """The rule was saved as rejected, then the command ended in a traceback, without the dead end."""
    if how == "no permission" and NO_PERMISSIONS:
        pytest.skip("needs file permissions that apply to this user")
    monkeypatch.setenv("SEAMSPEC_ALLOW_NONINTERACTIVE_APPROVE", "1")
    monkeypatch.chdir(git_repo)
    store = Store(git_repo)
    out = propose(git_repo, adr_draft=DRAFT)
    if retire:
        lifecycle.approve(store, load_config(git_repo), out["id"])
    path = adr.path_for(store, out["adr_id"])
    assert path is not None
    damage(path, how)
    args = ["supersede", out["id"]] if retire else ["reject", out["id"], "--dead-end"]
    said = runner.invoke(app, [*args, "--reason", "no longer needed"], input="y\n")
    path.chmod(0o644)
    status = InvStatus.SUPERSEDED if retire else InvStatus.REJECTED
    assert said.exit_code == 0, said.output
    assert store.get(out["id"]).status == status
    assert f"its decision {out['adr_id']} wasn't marked {status.value} (" in said.output
    assert f"set `status: {status.value}` in it by hand" in said.output
    assert len(store.load_all("de")) == (0 if retire else 1)


@pytest.mark.parametrize("key", ["scopes", "invariants"])
@pytest.mark.parametrize("value", ["", "null", "false", "{}", '""', '"src/**"', "src/**", "[1]", "\n  - src/**"])
def test_only_a_list_of_strings_is_a_list(key: str, value: str) -> None:
    """`false` or a YAML list over several lines was read as "none", so a decision linked to a rule could be
    accepted on its own (Copilot, #134)."""
    head = "id: ADR-20261225-aaaa\ntitle: T\nstatus: PROPOSED\ndate: 2026-12-25"
    assert adr.parse(f"---\n{head}\n---\nbody\n").invariants == []  # the key left out
    with pytest.raises(adr.AdrError, match=f"{key} must be a list of strings"):
        adr.parse(f"---\n{head}\n{key}: {value}\n---\nbody\n")


def test_a_comment_after_a_value_is_not_damage() -> None:
    record = adr.parse(
        '---\nid: ADR-20261225-aaaa  # ours\ntitle: "Use #1" # the queue\nstatus: PROPOSED # yet\ndate: 2026-12-25\n'
        'scopes: ["src/#a/**", "b"] # service files\ninvariants: []   # none\nsupersedes: null # new\n---\nbody\n'
    )
    assert (record.title, record.scopes, record.invariants) == ("Use #1", ["src/#a/**", "b"], [])
    assert record.supersedes is None and record.id == "ADR-20261225-aaaa"


def test_a_decision_may_quote_conflict_markers(git_repo: Path) -> None:
    store = Store(git_repo)
    text = "Refuse files with:\n<<<<<<< HEAD\na\n=======\nb\n>>>>>>> other"
    adr.create(store, "Conflicts", "c", text, [], scopes=["src/**"])
    records, problems = adr.load(store)
    assert not problems and "    <<<<<<< HEAD\na\n=======\nb\n    >>>>>>> other" in records[0].body


def test_a_rule_whose_decision_has_a_conflict_in_its_text_is_not_approved(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SEAMSPEC_ALLOW_NONINTERACTIVE_APPROVE", "1")
    store, out = Store(git_repo), propose(git_repo, adr_draft=DRAFT)
    damage(adr.path_for(store, out["adr_id"]), "a conflict in the text")
    with pytest.raises(lifecycle.ApprovalError, match="unresolved merge conflict"):
        lifecycle.approve(store, load_config(git_repo), out["id"])
    assert store.get(out["id"]).status == InvStatus.PROPOSED


def test_a_project_without_damage_gets_no_extra_keys(git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEAMSPEC_ROOT", str(git_repo))
    adr.create(Store(git_repo), "Good one", "c", "d", [], scopes=["src/**"])
    assert "unreadable_decisions" not in mcp_server.get_constraints(["src/queue.py"])
    assert "unreadable_decisions" not in brief.material(Store(git_repo))
    assert not [f for f in doctor.run(git_repo).findings if f.check == "decisions"]
