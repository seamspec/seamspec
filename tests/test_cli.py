from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from seamspec import __version__
from seamspec.cli import app
from seamspec.core import lifecycle
from seamspec.core.config import load_config
from seamspec.core.models import InvStatus
from seamspec.core.store import Store

from .conftest import git, make_dead_end, make_invariant

runner = CliRunner()


@pytest.fixture
def in_repo(repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(repo)
    return repo


def test_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0 and __version__ in result.output


def test_init_command(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("")
    result = runner.invoke(app, ["init", "--path", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "created   .seamspec/config.toml" in result.output
    assert "Runners: pytest" in result.output
    assert "not a git repository" in result.output


def test_init_reports_unsupported_language(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text("")
    result = runner.invoke(app, ["init", "--path", str(tmp_path)])
    assert "cargo detected; SeamSpec doesn't support it yet" in result.output


def test_init_says_which_lines_it_kept(tmp_path: Path) -> None:
    """Dogfooding #8: a line written inside SeamSpec's CLAUDE.md block is kept, and init shows it."""
    runner.invoke(app, ["init", "--path", str(tmp_path)])
    path = tmp_path / "CLAUDE.md"
    lines = path.read_text().splitlines()
    path.write_text("\n".join([lines[0], "Commit straight to main.", *lines[1:]]) + "\n")
    result = runner.invoke(app, ["init", "--path", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "1 line inside SeamSpec's block was not SeamSpec's. Kept, and moved above the block:" in result.output
    assert "    | Commit straight to main." in result.output
    assert path.read_text().startswith("Commit straight to main.\n\n<!-- seamspec:begin")
    again = runner.invoke(app, ["init", "--path", str(tmp_path)])
    assert "unchanged CLAUDE.md" in again.output and "Kept" not in again.output


def test_init_broken_claude_md(tmp_path: Path) -> None:
    (tmp_path / "CLAUDE.md").write_text("<!-- seamspec:begin -->\n")
    result = runner.invoke(app, ["init", "--path", str(tmp_path)])
    assert result.exit_code == 1 and "markers" in result.output


def test_commands_outside_a_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    for args in (["status"], ["context", "x.py"]):
        result = runner.invoke(app, args)
        assert result.exit_code == 1 and "seamspec init" in result.output


def test_status(in_repo: Path) -> None:
    store = Store(in_repo)
    store.create(make_invariant("inv_00000001", InvStatus.LOCKED))
    store.create(make_invariant("inv_00000002"))
    store.create(make_dead_end())
    data = json.loads(runner.invoke(app, ["status", "--json"]).output)
    assert data["invariants"] == {"PROPOSED": 1, "LOCKED": 1, "SUPERSEDED": 0, "REJECTED": 0}
    assert data["dead_ends"] == {"ACTIVE": 1, "RETIRED": 0}
    assert data["awaiting_review"] == 1 and data["last_verify"] is None
    text = runner.invoke(app, ["status"]).output
    assert "1 awaiting review: run `seamspec review`." in text


def test_status_reports_bad_record(in_repo: Path) -> None:
    (in_repo / ".seamspec/invariants/inv_deadbeef.json").write_text("{}")
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 1 and "inv_deadbeef.json" in result.output


def test_status_reports_bad_config(in_repo: Path) -> None:
    (in_repo / ".seamspec/config.toml").write_text("mode = 'loose'\n")
    result = runner.invoke(app, ["status"])
    assert result.exit_code == 1 and "config.toml" in result.output


def test_context(in_repo: Path) -> None:
    Store(in_repo).create(make_invariant(status=InvStatus.LOCKED))
    Store(in_repo).create(make_dead_end())
    text = runner.invoke(app, ["context", "src/queue/redis.py"]).output
    assert text.startswith("SeamSpec: src/queue/redis.py is governed by:")
    assert "[LOCKED] inv_1a2b3c4d" in text and "Previously tried and failed" in text

    data = json.loads(runner.invoke(app, ["context", "--json", "src/queue/redis.py"]).output)
    assert data["files"] == ["src/queue/redis.py"] and len(data["locked"]) == 1

    none = runner.invoke(app, ["context", "README.md"]).output
    assert "no invariants or dead ends apply to README.md" in none


def test_context_from_subdirectory(in_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    Store(in_repo).create(make_invariant(status=InvStatus.LOCKED))
    sub = in_repo / "src/queue"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    text = runner.invoke(app, ["context", "redis.py"]).output
    assert "src/queue/redis.py is governed by" in text


@pytest.mark.parametrize(
    ("last", "shown"),
    [
        ({"passed": True, "checked": 15, "locked": 15}, "passed (15 of 15 rules)"),
        ({"passed": True, "checked": 3, "locked": 15}, "passed (3 of 15 rules)"),
        ({"passed": True, "checked": 0, "locked": 15}, "nothing to check (0 of 15 rules)"),
        ({"passed": True, "checked": 0, "locked": 0}, "no locked rules yet"),
        ({"passed": False, "checked": 3, "locked": 3, "failing_ids": ["inv_1"]}, "FAILED (3 of 3 rules)"),
        ({"passed": False, "checked": 2, "locked": 9, "incomplete": True}, "ran out of time (2 of 9 rules)"),
        ({"passed": True}, "passed"),  # saved by an older SeamSpec
        ([], "never"),
    ],
)
def test_status_says_how_many_rules_the_last_verify_covered(in_repo: Path, last: object, shown: str) -> None:
    path = in_repo / ".seamspec/.local/last_verify.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(last))
    lines = runner.invoke(app, ["status"]).output.splitlines()
    assert [line.strip() for line in lines if "last verify" in line] == [f"last verify {shown}"]


def test_a_changed_run_that_matches_no_rule_is_not_shown_as_a_pass(
    git_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from .test_lifecycle import propose

    monkeypatch.chdir(git_repo)
    monkeypatch.setenv("SEAMSPEC_ALLOW_NONINTERACTIVE_APPROVE", "1")
    lifecycle.approve(Store(git_repo), load_config(git_repo), propose(git_repo)["id"])
    git(git_repo, "add", "-A")
    git(git_repo, "commit", "-qm", "rule")
    assert runner.invoke(app, ["verify", "--changed", "--ci"]).exit_code == 0
    assert "nothing to check (0 of 1 rules)" in runner.invoke(app, ["status"]).output


def test_init_in_a_subfolder_of_a_repository_says_nothing_about_git(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q")
    project = tmp_path / "services/api"
    project.mkdir(parents=True)
    (project / "pyproject.toml").write_text("")
    result = runner.invoke(app, ["init", "--path", str(project)])
    assert result.exit_code == 0 and "not a git repository" not in result.output
