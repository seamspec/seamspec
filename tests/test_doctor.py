"""`seamspec doctor` and `doctor --ci` (SPEC §16.5)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from seamspec.cli import app
from seamspec.core import doctor, lifecycle
from seamspec.core.config import load_config
from seamspec.core.store import Store

from .conftest import git
from .test_lifecycle import propose

runner = CliRunner()


@pytest.fixture
def locked_repo(git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    """A repo with one LOCKED rule, committed: the base for forward-only checks."""
    monkeypatch.setenv("SEAMSPEC_ALLOW_NONINTERACTIVE_APPROVE", "1")
    inv_id = propose(git_repo)["id"]
    lifecycle.approve(Store(git_repo), load_config(git_repo), inv_id)
    git(git_repo, "add", "-A")
    git(git_repo, "commit", "-q", "--no-verify", "-m", "lock a rule")
    git(git_repo, "tag", "base")
    return git_repo, inv_id


def errors(report: doctor.DoctorReport, check: str | None = None) -> list[str]:
    return [f.message for f in report.findings if f.level == "error" and (check is None or f.check == check)]


def test_healthy_repo_is_clean(locked_repo: tuple[Path, str]) -> None:
    root, _ = locked_repo
    local = doctor.run(root)
    assert local.ok, local.findings
    ci = doctor.run(root, ci=True, base_ref="base")
    assert ci.ok and "None." in (ci.summary or "")


def test_broken_record_is_named(locked_repo: tuple[Path, str]) -> None:
    root, _ = locked_repo
    (root / ".seamspec/invariants/inv_deadbeef.json").write_text('{"id": "inv_deadbeef"}')
    msgs = errors(doctor.run(root), "schema")
    assert msgs and msgs[0].startswith(".seamspec/invariants/inv_deadbeef.json")


def test_tampered_harness_fails_integrity(locked_repo: tuple[Path, str]) -> None:
    root, inv_id = locked_repo
    harness = root / Store(root).get(inv_id).verification.harness_path
    harness.write_text(harness.read_text() + "\n# tweaked\n")
    assert any(inv_id in m for m in errors(doctor.run(root), "integrity"))


def test_changed_runner_config_is_an_error(locked_repo: tuple[Path, str]) -> None:
    root, _ = locked_repo
    ini = root / ".seamspec/pytest.ini"
    ini.write_text(ini.read_text() + "addopts = -p no:warnings\n")
    assert errors(doctor.run(root), "runner config")


# --- forward-only (CI) -----------------------------------------------------------------------------


def test_editing_a_locked_rule_and_its_hash_is_caught_in_ci(locked_repo: tuple[Path, str]) -> None:
    """An agent that rewrites the test *and* its recorded hash passes the integrity check; CI must not."""
    root, inv_id = locked_repo
    store = Store(root)
    inv = store.get(inv_id)
    harness = root / inv.verification.harness_path
    harness.write_text(harness.read_text().replace("<= 30", "<= 60"))
    from seamspec.core.hashing import sha256_file

    inv.verification.harness_sha256 = sha256_file(harness)
    store.save(inv)
    report = doctor.run(root, ci=True, base_ref="base")
    assert any("verification changed without a supersede" in m for m in errors(report, "forward-only"))
    assert any("changed without a supersede" in m for m in errors(report, "harness protection"))


def test_deleting_or_moving_back_a_locked_rule_is_caught(locked_repo: tuple[Path, str]) -> None:
    root, inv_id = locked_repo
    path = root / f".seamspec/invariants/{inv_id}.json"
    data = json.loads(path.read_text())
    data.update(status="PROPOSED", approved_at=None, approved_by=None)
    path.write_text(json.dumps(data))
    assert any("moved back from LOCKED to PROPOSED" in m for m in errors(doctor.run(root, ci=True, base_ref="base")))
    path.unlink()
    assert any("record was deleted" in m for m in errors(doctor.run(root, ci=True, base_ref="base")))


def test_supersede_passes_and_is_listed_in_the_retirement_summary(locked_repo: tuple[Path, str]) -> None:
    root, inv_id = locked_repo
    store, cfg = Store(root), load_config(root)
    lifecycle.supersede(store, cfg, inv_id, reason="cap is now 60s")
    report = doctor.run(root, ci=True, base_ref="base")
    assert report.ok, report.findings
    assert f"`{inv_id}`" in report.summary and "LOCKED → SUPERSEDED" in report.summary


def test_new_dead_ends_and_config_changes_are_listed(locked_repo: tuple[Path, str]) -> None:
    root, _ = locked_repo
    store, cfg = Store(root), load_config(root)
    de = lifecycle.log_dead_end(store, cfg, scope_paths=["src/**"], approach="A thread pool for retries.",
                                failure_symptom="It deadlocked.", source="manual")  # fmt: skip
    prints = root / ".seamspec/fingerprints.json"
    prints.write_text(json.dumps({**json.loads(prints.read_text()), ".seamspec/pytest.ini": "0" * 64}))
    summary = doctor.run(root, ci=True, base_ref="base").summary or ""
    assert f"`{de['id']}`" in summary and "(none) → ACTIVE" in summary
    assert "`.seamspec/pytest.ini`" in summary


def test_unreadable_base_says_how_to_fix_it(locked_repo: tuple[Path, str]) -> None:
    root, _ = locked_repo
    report = doctor.run(root, ci=True, base_ref="origin/nope")
    assert any("fetch-depth: 0" in m for m in errors(report, "forward-only")) and report.summary is None


def test_default_base_follows_github(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_BASE_REF", "main")
    assert doctor.default_base() == "origin/main"
    monkeypatch.delenv("GITHUB_BASE_REF")
    assert doctor.default_base() == "HEAD~1"


# --- local-only warnings ---------------------------------------------------------------------------


def test_local_warnings(locked_repo: tuple[Path, str]) -> None:
    root, _ = locked_repo
    (root / ".claude").mkdir(exist_ok=True)
    (root / ".claude/settings.local.json").write_text('{"permissions": {"allow": ["Bash(seamspec verify:*)"]}}')
    (root / "CLAUDE.md").write_text("# Project\n")  # no SeamSpec block
    report = doctor.run(root)
    checks = {f.check for f in report.findings if f.level == "warning"}
    assert {"allowlist", "directive"} <= checks
    assert report.ok  # warnings never fail


def test_directive_warning_says_foreign_lines_are_kept(locked_repo: tuple[Path, str]) -> None:
    """Dogfooding #8: the owner asked whether rerunning init would delete their line. Doctor answers."""
    from seamspec.installers import directive

    root, _ = locked_repo
    directive.install(root)
    path = root / "CLAUDE.md"
    path.write_text(path.read_text().replace(directive.BEGIN, directive.BEGIN + "\nCommit straight to main."))
    messages = [f.message for f in doctor.run(root).findings if f.check == "directive"]
    assert len(messages) == 1 and messages[0].startswith("1 line inside the SeamSpec block in CLAUDE.md was not")
    assert "keeps them" in messages[0]


def test_cli_exit_codes_and_step_summary(locked_repo: tuple[Path, str], monkeypatch: pytest.MonkeyPatch,
                                         tmp_path: Path) -> None:  # fmt: skip
    root, inv_id = locked_repo
    monkeypatch.chdir(root)
    step = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(step))
    ok = runner.invoke(app, ["doctor", "--ci", "--base", "base"])
    assert ok.exit_code == 0 and "✓ forward-only" in ok.output and step.read_text().startswith("## SeamSpec")
    (root / f".seamspec/invariants/{inv_id}.json").unlink()
    bad = runner.invoke(app, ["doctor", "--ci", "--base", "base", "--json"])
    assert bad.exit_code == 1 and json.loads(bad.output)["ok"] is False


# --- modes (ADR-20261007-1b4c) ---------------------------------------------------------------------


def test_strict_mode_expects_ci_and_real_codeowners(locked_repo: tuple[Path, str]) -> None:
    from seamspec.installers import ci, scaffold

    root, _ = locked_repo
    scaffold.init(root, mode="strict", auto_run=True, claude_md=False)
    msgs = [f.message for f in doctor.run(root).findings if f.check == "mode"]
    assert any("seamspec.yml" in m for m in msgs) and any("CODEOWNERS" in m for m in msgs)
    cfg = load_config(root)
    ci.install_workflow(root, cfg)
    ci.install_codeowners(root, cfg)
    msgs = [f.message for f in doctor.run(root).findings if f.check == "mode"]
    assert msgs == [f"replace @your-team/leads in {ci.CODEOWNERS_REL} with real reviewers"]
    # Named, then `init` reruns: the block's comment still mentions the placeholder, which doesn't count (#103).
    path = root / ci.CODEOWNERS_REL
    path.write_text(path.read_text().replace("@your-team/leads", "@maya"))
    ci.install_codeowners(root, cfg)
    assert ci.PLACEHOLDER_OWNER in path.read_text()  # in the marker line
    assert [f.message for f in doctor.run(root).findings if f.check == "mode"] == []


def test_a_mode_change_is_shown_to_reviewers(locked_repo: tuple[Path, str]) -> None:
    from seamspec.installers import scaffold

    root, _ = locked_repo
    scaffold.init(root, mode="advisory", claude_md=False)
    summary = doctor.run(root, ci=True, base_ref="base").summary or ""
    assert "**Mode changed: enforced → advisory**" in summary


def test_unreadable_fingerprints_are_reported_and_review_repairs_them(
    locked_repo: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A merge conflict in the file ended `doctor` in a traceback instead of naming the file."""
    root, _ = locked_repo
    path = root / ".seamspec/fingerprints.json"
    good = path.read_text()
    path.write_text("<<<<<<< HEAD\n" + good)
    report = doctor.run(root, ci=True, base_ref="HEAD")
    assert [e for e in errors(report, "runner config") if "can't be read" in e]
    assert "Can't be compared: the file can't be read here." in (report.summary or "")

    monkeypatch.chdir(root)
    monkeypatch.setenv("SEAMSPEC_ALLOW_NONINTERACTIVE_APPROVE", "1")
    out = CliRunner().invoke(app, ["review"], input="y\n")
    assert "can't be read" in out.output and "confirmed." in out.output, out.output
    assert json.loads(path.read_text()) == json.loads(good)


def test_the_summary_says_where_fingerprints_cannot_be_read(locked_repo: tuple[Path, str]) -> None:
    root, _ = locked_repo
    path = root / ".seamspec/fingerprints.json"
    good = path.read_text()
    path.write_text("")  # an empty file on the base is unreadable too, not "nothing confirmed"
    git(root, "commit", "-qam", "broken", "--no-verify")
    both = doctor.run(root, ci=True, base_ref="HEAD").summary or ""
    assert "the file can't be read here and on HEAD." in both
    path.write_text(good)
    assert "the file can't be read on HEAD." in (doctor.run(root, ci=True, base_ref="HEAD").summary or "")


def test_approve_repairs_unreadable_fingerprints_after_a_yes(git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(git_repo)
    monkeypatch.setenv("SEAMSPEC_ALLOW_NONINTERACTIVE_APPROVE", "1")
    path = git_repo / ".seamspec/fingerprints.json"
    good = path.read_text()
    path.write_text("<<<<<<< HEAD\n" + good)
    inv_id = propose(git_repo)["id"]
    out = CliRunner().invoke(app, ["approve", inv_id], input="n\n")
    assert out.exit_code != 0 and "can't be read" in out.output and path.read_text().startswith("<<<<")
    out = CliRunner().invoke(app, ["approve", inv_id], input="y\ny\n")
    assert out.exit_code == 0 and json.loads(path.read_text()) == json.loads(good), out.output
