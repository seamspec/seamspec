"""`seamspec init` installs the Claude Code plugin through `claude plugin ...` (SPEC §16.1)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from collections.abc import Iterator
from pathlib import Path
from wsgiref.simple_server import WSGIRequestHandler, make_server

import pytest
from typer.testing import CliRunner

from seamspec.cli import app
from seamspec.core import doctor
from seamspec.installers import claude_plugin

runner = CliRunner()
CHECKOUT = Path(__file__).resolve().parents[1]

FAKE = """#!/bin/sh
echo "$*" >> "$FAKE_CLAUDE_LOG"
if [ -n "$FAKE_CLAUDE_OLD" ] && [ "$*" != "plugin list --json" ]; then  # like Claude Code 2.1.153
  case "$*" in *--json*) echo "error: unknown option '--json'" >&2; exit 1 ;; esac
  case "$*" in "plugin install"*)
    [ -n "$FAKE_CLAUDE_OLD_UNLISTED" ] || printf '[{"id":"seamspec@seamspec","version":"0.1.1","scope":"%s",\
"enabled":true,"projectPath":"%s"}]' "$5" "$PWD" > "$FAKE_CLAUDE_LIST"
    echo "✔ Successfully installed plugin: seamspec@seamspec (scope: $5)"; exit 0 ;;
  esac
fi
case "$*" in
  "plugin list --json")
    if [ -n "$FAKE_CLAUDE_LIST_FAIL" ]; then echo "error: $FAKE_CLAUDE_LIST_FAIL" >&2; exit 1; fi
    cat "$FAKE_CLAUDE_LIST" 2>/dev/null || echo "[]" ;;
  *"$FAKE_CLAUDE_FAIL"*) echo '{"outcome":"error","message":"boom"}'; exit 1 ;;
  "plugin update"*)
    if [ -f "$FAKE_CLAUDE_LIST.after" ]; then cp "$FAKE_CLAUDE_LIST.after" "$FAKE_CLAUDE_LIST"; fi
    echo '{"outcome":"ok","message":"updated"}' ;;
  "plugin marketplace add"*)
    mkdir -p .claude
    settings=.claude/settings.local.json; [ "$6" = project ] && settings=.claude/settings.json
    case "$4" in
      *://*"#"*) printf '{"extraKnownMarketplaces":{"seamspec":{"source":{"source":"git","url":"%s","ref":"%s"}}}}' \
        "${4%%#*}" "${4#*#}" > "$settings" ;;
      *) [ -f "$settings" ] || echo '{}' > "$settings" ;;
    esac
    echo '{"outcome":"ok","message":"added"}' ;;
  *) mkdir -p .claude && echo '{}' > .claude/settings.local.json; echo '{"outcome":"ok","message":"done"}' ;;
esac
"""


@pytest.fixture
def fake_claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A `claude` stand-in first on PATH; returns its call log."""
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    (bindir / "claude").write_text(FAKE)
    (bindir / "claude").chmod(0o755)
    log = tmp_path / "claude.log"
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("FAKE_CLAUDE_LIST", str(tmp_path / "list.json"))
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "nothing-fails")
    monkeypatch.delenv(claude_plugin.SOURCE_ENV, raising=False)
    return log


def calls(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)  # a project; init asks first outside git
    return root


def worktree(project: Path, tmp_path: Path) -> Path:
    """A linked git worktree of the project."""
    git = ["git", "-C", str(project), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    subprocess.run([*git, "worktree", "add", "-q", str(tmp_path / "linked"), "-b", "feat"], check=True)
    return tmp_path / "linked"


@pytest.fixture
def released_build(monkeypatch: pytest.MonkeyPatch) -> str:
    """SeamSpec 0.1.0 installed from PyPI: no checkout to point at."""
    monkeypatch.setattr(claude_plugin, "checkout", lambda: None)
    monkeypatch.setattr(claude_plugin, "released", lambda: True)
    monkeypatch.setattr(claude_plugin, "__version__", "0.1.0")
    return "https://github.com/seamspec/seamspec.git#v0.1.0"


def test_marketplace_is_the_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(claude_plugin.SOURCE_ENV, raising=False)
    assert claude_plugin.marketplace_source() == str(CHECKOUT)
    market = json.loads((CHECKOUT / ".claude-plugin/marketplace.json").read_text())
    assert market["name"] == "seamspec"  # PLUGIN_ID is <plugin>@<marketplace>
    assert market["plugins"] == [{**market["plugins"][0], "name": "seamspec", "source": "./seamspec-plugin"}]


def test_install_runs_claudes_own_cli_at_local_scope(fake_claude: Path, project: Path) -> None:
    result = claude_plugin.install(project)
    assert result.status == "installed" and result.gitignore == "created"
    assert calls(fake_claude) == [
        "plugin list --json",
        f"plugin marketplace add {CHECKOUT} --scope local --json",
        "plugin install seamspec@seamspec --scope local --json",
    ]
    assert ".claude/settings.local.json" in (project / ".gitignore").read_text()  # holds this machine's path


@pytest.mark.parametrize("scope", ["local", "user"])
def test_already_enabled_is_left_alone(fake_claude: Path, project: Path, tmp_path: Path, scope: str) -> None:
    entry = {"id": "seamspec@seamspec", "scope": scope, "enabled": True}
    if scope == "local":
        entry["projectPath"] = str(project)
    (tmp_path / "list.json").write_text(json.dumps([entry]))
    assert claude_plugin.install(project).status == "unchanged"
    assert calls(fake_claude) == ["plugin list --json"]


def test_enabled_for_another_project_does_not_count(fake_claude: Path, project: Path, tmp_path: Path) -> None:
    other = {"id": "seamspec@seamspec", "scope": "local", "enabled": True, "projectPath": str(tmp_path)}
    (tmp_path / "list.json").write_text(json.dumps([other]))
    assert claude_plugin.install(project).status == "installed"


def test_a_failing_step_is_reported(fake_claude: Path, project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "plugin install")
    result = claude_plugin.install(project)
    assert result.status == "failed" and "claude plugin install" in result.message and "boom" in result.message
    # `marketplace add` already wrote this machine's path into settings.local.json: still ignored
    assert result.gitignore == "created" and ".claude/settings.local.json" in (project / ".gitignore").read_text()


def test_a_manual_install_is_ignored_too(fake_claude: Path, project: Path, tmp_path: Path) -> None:
    """Installed by hand earlier: init reports unchanged and still keeps the local settings out of git."""
    (tmp_path / "list.json").write_text(
        json.dumps([{"id": "seamspec@seamspec", "scope": "local", "enabled": True, "projectPath": str(project)}])
    )
    (project / ".claude").mkdir()
    (project / ".claude/settings.local.json").write_text("{}")
    result = claude_plugin.install(project)
    assert result.status == "unchanged" and result.gitignore == "created"
    assert ".claude/settings.local.json" in (project / ".gitignore").read_text()


def test_no_claude_cli_is_skipped(project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    result = claude_plugin.install(project)
    assert result.status == "skipped" and "not found" in result.message


def test_an_unreleased_build_without_a_checkout_is_skipped(
    fake_claude: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claude_plugin, "checkout", lambda: None)
    monkeypatch.setattr(claude_plugin, "released", lambda: False)
    assert claude_plugin.marketplace_source() is None  # no tag to pin the plugin to
    result = claude_plugin.install(project)
    assert result.status == "skipped" and "unreleased build" in result.message and "--editable" in result.message
    assert calls(fake_claude) == []


# --- a released SeamSpec: the plugin from GitHub, pinned to the installed version (ADR-20261023-7d41) ---


def test_a_release_pins_the_plugin_to_its_own_tag(fake_claude: Path, released_build: str) -> None:
    assert claude_plugin.marketplace_source() == released_build
    assert claude_plugin.release_source("0.2.1") == "https://github.com/seamspec/seamspec.git#v0.2.1"


def test_the_environment_variable_overrides_the_source(fake_claude: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(claude_plugin.SOURCE_ENV, " seamspec/seamspec#main ")
    assert claude_plugin.marketplace_source() == "seamspec/seamspec#main"


@pytest.mark.parametrize(
    ("source", "ok"),
    [
        ("https://github.com/seamspec/seamspec.git#v0.1.0", True),
        ("seamspec/seamspec", True),
        ("seamspec/seamspec#v0.1.0", True),
        (str(CHECKOUT), False),
        ("./seamspec-plugin", False),
        ("tests/fixtures", False),  # looks like owner/repo, but it's a folder here
    ],
)
def test_only_a_published_source_can_be_shared(source: str, ok: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(CHECKOUT)
    assert claude_plugin.shareable(source) is ok


def test_project_scope_puts_the_published_plugin_in_the_committed_settings(
    fake_claude: Path, project: Path, released_build: str
) -> None:
    result = claude_plugin.install(project, "project")
    assert result.status == "installed" and ".claude/settings.json (commit it)" in result.message
    assert calls(fake_claude) == [
        "plugin list --json",
        f"plugin marketplace add {released_build} --scope project --json",
        "plugin install seamspec@seamspec --scope project --json",
    ]


@pytest.mark.parametrize("scope", ["local", "user"])
def test_enabled_for_you_alone_still_installs_for_the_team(
    fake_claude: Path, project: Path, tmp_path: Path, released_build: str, scope: str
) -> None:
    """`--plugin-scope project` reported unchanged when only this user had the plugin on (#97)."""
    entry = {"id": "seamspec@seamspec", "scope": scope, "enabled": True, "projectPath": str(project)}
    (tmp_path / "list.json").write_text(json.dumps([entry]))
    result = claude_plugin.install(project, "project")
    assert result.status == "installed" and "--scope project" in calls(fake_claude)[-1]


def test_project_scope_already_committed_is_left_alone(
    fake_claude: Path, project: Path, tmp_path: Path, released_build: str
) -> None:
    entry = {"id": "seamspec@seamspec", "scope": "project", "enabled": True, "projectPath": str(project)}
    (tmp_path / "list.json").write_text(json.dumps([entry]))
    result = claude_plugin.install(project, "project")
    assert result.status == "unchanged" and "for everyone in this repository" in result.message
    assert calls(fake_claude) == ["plugin list --json"]


def test_project_scope_never_shares_a_path_on_this_machine(fake_claude: Path, project: Path) -> None:
    result = claude_plugin.install(project, "project")
    assert result.status == "skipped" and "--plugin-scope local" in result.message
    assert calls(fake_claude) == []


# --- through `seamspec init` -------------------------------------------------------------------


def init(project: Path, *args: str, input: str = "") -> str:
    result = runner.invoke(app, ["init", "--path", str(project), "--mode", "advisory", "--no-claude-md", *args], input)
    assert result.exit_code == 0, result.output
    return result.output


def test_no_terminal_never_changes_claude_settings(fake_claude: Path, project: Path) -> None:
    out = init(project)
    assert "seamspec init --plugin" in out
    assert calls(fake_claude) == []


def test_flag_installs_without_asking(fake_claude: Path, project: Path) -> None:
    out = init(project, "--plugin")
    assert "Claude Code plugin: installed" in out and "/reload-plugins" in out
    assert len(calls(fake_claude)) == 3


def test_no_plugin_flag_runs_nothing(fake_claude: Path, project: Path) -> None:
    init(project, "--no-plugin")
    assert calls(fake_claude) == []


@pytest.mark.parametrize("answer", ["y", "n"])
def test_terminal_shows_the_commands_then_asks(
    fake_claude: Path, project: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    monkeypatch.setattr("seamspec.cli._interactive", lambda: True)
    out = init(project, input=f"{answer}\n")
    assert f"claude plugin marketplace add {CHECKOUT} --scope local" in out
    assert "claude plugin install seamspec@seamspec --scope local" in out
    assert "just you, just this repository" in out
    assert ("Claude Code plugin: installed" in out) is (answer == "y")
    assert len(calls(fake_claude)) == (3 if answer == "y" else 1)


def test_plugin_scope_flag_installs_for_the_team(fake_claude: Path, project: Path, released_build: str) -> None:
    out = init(project, "--plugin", "--plugin-scope", "project")
    assert "enabled for everyone" in out and "Commit .claude/settings.json" in out
    assert f"plugin marketplace add {released_build} --scope project --json" in calls(fake_claude)


def test_a_wrong_plugin_scope_changes_nothing(fake_claude: Path, project: Path) -> None:
    result = runner.invoke(app, ["init", "--path", str(project), "--plugin", "--plugin-scope", "team"])
    assert result.exit_code != 0 and "local or project" in result.output
    assert not (project / ".seamspec").exists() and calls(fake_claude) == []


@pytest.mark.parametrize(("team", "scope"), [("y", "project"), ("n", "local"), ("", "local")])
def test_terminal_asks_whether_the_team_gets_it_too(
    fake_claude: Path, project: Path, released_build: str, monkeypatch: pytest.MonkeyPatch, team: str, scope: str
) -> None:
    monkeypatch.setattr("seamspec.cli._interactive", lambda: True)
    out = init(project, input=f"y\n{team}\n")
    assert "Turn it on for everyone who works in this repository?" in out
    assert ("SeamSpec will run these instead:" in out) is (scope == "project")
    assert f"plugin install seamspec@seamspec --scope {scope} --json" in calls(fake_claude)


def test_terminal_never_asks_about_the_team_for_a_checkout(
    fake_claude: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("seamspec.cli._interactive", lambda: True)
    out = init(project, input="y\n")
    assert "Turn it on for everyone" not in out
    assert "plugin install seamspec@seamspec --scope local --json" in calls(fake_claude)


# --- an upgrade moves the pin (ADR-20261105-bf19) --------------------------------------------------


REPO_URL = "https://github.com/seamspec/seamspec.git"


def installed(project: Path, tmp_path: Path, version: str = "0.1.0", ref: str = "v0.1.0", scope: str = "local") -> None:
    """The plugin as `seamspec init` left it at an earlier version: settings pin plus Claude Code's list."""
    settings = {
        "extraKnownMarketplaces": {"seamspec": {"source": {"source": "git", "url": REPO_URL, "ref": ref}}},
        "enabledPlugins": {"seamspec@seamspec": True},
    }
    (project / ".claude").mkdir(exist_ok=True)
    (project / claude_plugin.SETTINGS[scope]).write_text(json.dumps(settings))
    entry = {
        "id": "seamspec@seamspec",
        "version": version,
        "scope": scope,
        "enabled": True,
        "projectPath": str(project),
    }
    (tmp_path / "list.json").write_text(json.dumps([entry]))


def moves_to(project: Path, tmp_path: Path, version: str, scope: str = "local") -> None:
    """The copy the fake `claude plugin update` leaves behind; its `marketplace add` moves the pin."""
    entry = {
        "id": "seamspec@seamspec",
        "version": version,
        "scope": scope,
        "enabled": True,
        "projectPath": str(project),
    }
    (tmp_path / "list.json.after").write_text(json.dumps([entry]))


@pytest.fixture
def next_release(released_build: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """The same install after `uv tool upgrade seamspec`."""
    monkeypatch.setattr(claude_plugin, "__version__", "0.1.1")
    return f"{REPO_URL}#v0.1.1"


def test_a_new_version_finds_the_old_pin(fake_claude: Path, project: Path, tmp_path: Path, next_release: str) -> None:
    installed(project, tmp_path)
    found = claude_plugin.upgrades(project)
    assert [(u.scope, u.pinned_ref, u.version, u.source) for u in found] == [("local", "v0.1.0", "0.1.0", next_release)]


def test_upgrade_moves_the_pin_then_updates_the_plugin(
    fake_claude: Path, project: Path, tmp_path: Path, next_release: str
) -> None:
    installed(project, tmp_path)
    moves_to(project, tmp_path, "0.1.1")
    result = claude_plugin.install(project)
    assert result.status == "upgraded" and "v0.1.1" in result.message
    assert calls(fake_claude)[1:3] == [
        f"plugin marketplace add {next_release} --scope local --json",
        "plugin update seamspec@seamspec --scope local --json",
    ]
    assert claude_plugin.upgrades(project) == []


def test_the_matching_version_is_left_alone(
    fake_claude: Path, project: Path, tmp_path: Path, released_build: str
) -> None:
    installed(project, tmp_path)
    assert claude_plugin.upgrades(project) == []
    assert claude_plugin.install(project).status == "unchanged"
    assert not any("marketplace add" in call or "update" in call for call in calls(fake_claude))


def test_a_pin_already_moved_by_a_teammate_still_updates_this_copy(
    fake_claude: Path, project: Path, tmp_path: Path, next_release: str
) -> None:
    """A teammate committed the new tag; this machine still has the old plugin."""
    installed(project, tmp_path, version="0.1.0", ref="v0.1.1", scope="project")
    assert [(u.scope, u.version) for u in claude_plugin.upgrades(project)] == [("project", "0.1.0")]


def test_project_scope_moves_the_committed_pin(
    fake_claude: Path, project: Path, tmp_path: Path, next_release: str
) -> None:
    installed(project, tmp_path, scope="project")
    moves_to(project, tmp_path, "0.1.1", scope="project")
    result = claude_plugin.install(project, "project")
    assert result.status == "upgraded" and ".claude/settings.json" in result.message
    assert "plugin update seamspec@seamspec --scope project --json" in calls(fake_claude)
    settings = json.loads((project / ".claude/settings.json").read_text())
    assert settings["extraKnownMarketplaces"]["seamspec"]["source"]["ref"] == "v0.1.1"


def test_a_failed_move_is_reported(
    fake_claude: Path, project: Path, tmp_path: Path, next_release: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    installed(project, tmp_path)
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "plugin update")
    result = claude_plugin.install(project)
    assert result.status == "failed" and "claude plugin update" in result.message and "boom" in result.message


def test_a_move_that_changes_nothing_is_not_called_success(
    fake_claude: Path, project: Path, tmp_path: Path, next_release: str
) -> None:
    """Every command says ok but the plugin stays put: say so, don't report it as moved."""
    installed(project, tmp_path)
    result = claude_plugin.install(project)
    assert result.status == "failed" and "didn't move" in result.message and "0.1.0" in result.message


def test_a_failed_check_afterwards_is_not_called_success(
    fake_claude: Path, project: Path, tmp_path: Path, next_release: str
) -> None:
    """`claude plugin list` breaks after the update: unknown isn't the same as moved."""
    installed(project, tmp_path)
    (tmp_path / "list.json.after").write_text("not json")
    result = claude_plugin.install(project)
    assert result.status == "failed" and "can't confirm" in result.message


def test_plugin_scope_local_never_moves_the_committed_pin(
    fake_claude: Path, project: Path, tmp_path: Path, next_release: str
) -> None:
    installed(project, tmp_path, scope="project")
    before = (project / ".claude/settings.json").read_text()
    out = init(project, "--plugin", "--plugin-scope", "local")
    assert "upgraded" not in out and (project / ".claude/settings.json").read_text() == before
    assert not any("--scope project" in call for call in calls(fake_claude))


@pytest.mark.parametrize("url", ["https://github.com/someone/fork.git", "https://example.com/seamspec.git"])
def test_a_pin_to_another_repository_is_left_alone(
    fake_claude: Path, project: Path, tmp_path: Path, next_release: str, url: str
) -> None:
    installed(project, tmp_path)
    settings = json.loads((project / ".claude/settings.local.json").read_text())
    settings["extraKnownMarketplaces"]["seamspec"]["source"]["url"] = url
    (project / ".claude/settings.local.json").write_text(json.dumps(settings))
    assert claude_plugin.upgrades(project) == []


def test_a_checkout_never_moves_a_pin(fake_claude: Path, project: Path, tmp_path: Path) -> None:
    installed(project, tmp_path)
    assert claude_plugin.upgrades(project) == []
    assert calls(fake_claude) == []  # and without running `claude`


def test_a_user_scope_install_is_left_alone(
    fake_claude: Path, project: Path, tmp_path: Path, next_release: str
) -> None:
    """It covers every project on the machine, so one repository's `init` doesn't change it."""
    installed(project, tmp_path)
    entry = {"id": "seamspec@seamspec", "version": "0.1.0", "scope": "user", "enabled": True}
    (tmp_path / "list.json").write_text(json.dumps([entry]))
    assert claude_plugin.upgrades(project) == []


def test_no_pin_here_runs_nothing(fake_claude: Path, project: Path, next_release: str) -> None:
    assert claude_plugin.upgrades(project) == []
    assert calls(fake_claude) == []


@pytest.mark.parametrize("answer", ["y", "n"])
def test_init_asks_before_moving_it(
    fake_claude: Path, project: Path, tmp_path: Path, next_release: str, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    monkeypatch.setattr("seamspec.cli._interactive", lambda: True)
    installed(project, tmp_path)
    moves_to(project, tmp_path, "0.1.1")
    out = init(project, input=f"{answer}\n")
    assert f"claude plugin marketplace add {next_release} --scope local" in out
    assert "claude plugin update seamspec@seamspec --scope local" in out
    assert ("Claude Code plugin: upgraded" in out) is (answer == "y")
    assert ("Restart Claude Code" in out) is (answer == "y")
    assert ("not moved" in out) is (answer == "n")
    assert any("plugin update" in call for call in calls(fake_claude)) is (answer == "y")


def test_init_plugin_flag_moves_it_without_asking(
    fake_claude: Path, project: Path, tmp_path: Path, next_release: str
) -> None:
    installed(project, tmp_path)
    moves_to(project, tmp_path, "0.1.1")
    assert "Claude Code plugin: upgraded" in init(project, "--plugin")


def test_init_without_a_terminal_never_moves_it(
    fake_claude: Path, project: Path, tmp_path: Path, next_release: str
) -> None:
    installed(project, tmp_path)
    out = init(project)
    assert "seamspec init --plugin" in out and calls(fake_claude) == []


def test_init_says_to_commit_a_moved_team_pin(
    fake_claude: Path, project: Path, tmp_path: Path, next_release: str
) -> None:
    installed(project, tmp_path, scope="project")
    moves_to(project, tmp_path, "0.1.1", scope="project")
    assert "Commit .claude/settings.json" in init(project, "--plugin")


def test_doctor_warns_about_an_old_plugin(fake_claude: Path, project: Path, tmp_path: Path, next_release: str) -> None:
    init(project)
    installed(project, tmp_path)
    report = doctor.run(project)
    found = [f for f in report.findings if f.check == "claude plugin"]
    assert [f.level for f in found] == ["warning"] and "seamspec init --plugin" in found[0].message
    assert "claude plugin" in report.checks


def test_doctor_is_quiet_when_the_plugin_matches(
    fake_claude: Path, project: Path, tmp_path: Path, released_build: str
) -> None:
    init(project)
    installed(project, tmp_path)
    assert not [f for f in doctor.run(project).findings if f.check == "claude plugin"]


# --- the real Claude Code CLI, in a throwaway CLAUDE_CONFIG_DIR (conftest) -------------------------


@pytest.mark.skipif(shutil.which("claude") is None, reason="Claude Code CLI not installed")
def test_real_claude_cli_enables_it_for_this_repository_only(project: Path, tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    first = claude_plugin.install(project)
    assert first.status == "installed", first.message
    settings = json.loads((project / ".claude/settings.local.json").read_text())
    assert settings["enabledPlugins"] == {"seamspec@seamspec": True}
    assert claude_plugin.install(project).status == "unchanged"
    other = tmp_path / "other"
    other.mkdir()
    assert not claude_plugin.enabled_here(other)


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def plugin_server(tmp_path: Path) -> Iterator[str]:
    """A marketplace with tags v1.0.0 and v1.0.1, served over HTTP by `git http-backend`: Claude Code
    only clones real git servers, and SeamSpec's next tag doesn't exist until it is released."""
    work = tmp_path / "market"
    (work / ".claude-plugin").mkdir(parents=True)
    (work / "plugin/.claude-plugin").mkdir(parents=True)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(work)]
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    marketplace = {
        "name": "seamspec",
        "owner": {"name": "t"},
        "plugins": [{"name": "seamspec", "source": "./plugin", "description": "t"}],
    }
    (work / ".claude-plugin/marketplace.json").write_text(json.dumps(marketplace))
    for version in ("1.0.0", "1.0.1"):
        plugin = {"name": "seamspec", "version": version, "description": "t"}
        (work / "plugin/.claude-plugin/plugin.json").write_text(json.dumps(plugin))
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-qm", version], check=True)
        subprocess.run([*git, "tag", f"v{version}"], check=True)
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(tmp_path / "market.git")], check=True)

    def app_(environ: dict, start_response):  # type: ignore[no-untyped-def]
        length = int(environ.get("CONTENT_LENGTH") or 0)
        env = {
            **os.environ,
            "GIT_PROJECT_ROOT": str(tmp_path),
            "GIT_HTTP_EXPORT_ALL": "1",
            "PATH_INFO": environ["PATH_INFO"],
            "QUERY_STRING": environ.get("QUERY_STRING", ""),
            "REQUEST_METHOD": environ["REQUEST_METHOD"],
            "CONTENT_TYPE": environ.get("CONTENT_TYPE", ""),
            "CONTENT_LENGTH": str(length),
            "REMOTE_ADDR": "127.0.0.1",
        }
        for name, var in (("HTTP_GIT_PROTOCOL", "GIT_PROTOCOL"), ("HTTP_CONTENT_ENCODING", "HTTP_CONTENT_ENCODING")):
            if environ.get(name):
                env[var] = environ[name]
        body = environ["wsgi.input"].read(length) if length else b""
        out = subprocess.run(["git", "http-backend"], input=body, capture_output=True, env=env).stdout
        head, _, rest = out.partition(b"\r\n\r\n")
        headers = [tuple(line.decode().split(": ", 1)) for line in head.split(b"\r\n") if b": " in line]
        status = next((value for name, value in headers if name == "Status"), "200 OK")
        start_response(status, [(name, value) for name, value in headers if name != "Status"])
        return [rest]

    server = make_server("127.0.0.1", 0, app_, handler_class=_QuietHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/market.git"
    server.shutdown()
    server.server_close()


@pytest.mark.skipif(shutil.which("claude") is None, reason="Claude Code CLI not installed")
def test_real_claude_cli_moves_the_pin_and_updates_the_plugin(
    project: Path, plugin_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    monkeypatch.setenv(claude_plugin.SOURCE_ENV, f"{plugin_server}#v1.0.0")
    first = claude_plugin.install(project)
    assert first.status == "installed", first.message
    assert claude_plugin.upgrades(project) == []

    monkeypatch.setenv(claude_plugin.SOURCE_ENV, f"{plugin_server}#v1.0.1")  # the upgrade
    assert [(u.pinned_ref, u.version) for u in claude_plugin.upgrades(project)] == [("v1.0.0", "1.0.0")]
    moved = claude_plugin.install(project)
    assert moved.status == "upgraded", moved.message
    assert claude_plugin.upgrades(project) == []
    settings = json.loads((project / ".claude/settings.local.json").read_text())
    assert settings["extraKnownMarketplaces"]["seamspec"]["source"]["ref"] == "v1.0.1"
    entries, _ = claude_plugin._listed(project)
    assert [(p["version"], p["enabled"]) for p in entries or []] == [("1.0.1", True)]


@pytest.mark.skipif(shutil.which("claude") is None, reason="Claude Code CLI not installed")
def test_real_claude_cli_shares_a_local_install_with_a_linked_worktree(
    project: Path, tmp_path: Path, plugin_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    linked = worktree(project, tmp_path)
    monkeypatch.setenv(claude_plugin.SOURCE_ENV, f"{plugin_server}#v1.0.0")
    assert claude_plugin.install(project).status == "installed"
    here = claude_plugin.precheck(linked)
    assert here is not None and here.status == "unchanged" and "already enabled" in here.message
    claude_plugin.ignore_main_settings(linked)
    ignored = ["git", "-C", str(project), "check-ignore", "-q", ".claude/settings.local.json"]
    assert subprocess.run(ignored).returncode == 0
    monkeypatch.setenv(claude_plugin.SOURCE_ENV, f"{plugin_server}#v1.0.1")  # moved from the linked worktree
    assert [u.version for u in claude_plugin.upgrades(linked)] == ["1.0.0"]
    moved = claude_plugin.install(linked)
    assert moved.status == "upgraded", moved.message
    assert claude_plugin.upgrades(project) == [] and claude_plugin.upgrades(linked) == []
    assert not (linked / ".claude").exists()


@pytest.mark.skipif(shutil.which("claude") is None, reason="Claude Code CLI not installed")
def test_real_claude_cli_turns_it_back_on_with_the_command_shown(project: Path, tmp_path: Path) -> None:
    """On for the user, off here: `--scope user` fails with "already enabled at user scope"."""
    run = lambda *a: subprocess.run(["claude", "plugin", *a], cwd=project, capture_output=True, text=True)  # noqa: E731
    run("marketplace", "add", str(CHECKOUT), "--scope", "user")
    run("install", "seamspec@seamspec", "--scope", "user")
    run("disable", "seamspec@seamspec", "--scope", "local")
    off = claude_plugin.precheck(project)
    assert off is not None and "but turned off" in off.message
    command = off.message.split("`")[1]
    assert command == "claude plugin enable seamspec@seamspec --scope local"
    assert run(*command.split()[2:]).returncode == 0
    assert claude_plugin.enabled_here(project)


# --- an older Claude Code without --json (found on the owner's work laptop, ADR-20261119-6b2e) ---------


@pytest.fixture
def older_claude(fake_claude: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Claude Code 2.1.153: `plugin marketplace add` and `plugin install` reject --json; `plugin list --json` works."""
    monkeypatch.setenv("FAKE_CLAUDE_OLD", "1")
    return fake_claude


def test_an_older_claude_code_still_gets_the_plugin(older_claude: Path, project: Path) -> None:
    result = claude_plugin.install(project)
    assert result.status == "installed", result.message
    made = calls(older_claude)
    assert any(c.startswith("plugin marketplace add") and c.endswith("--json") for c in made)  # tried first
    assert any(c.startswith("plugin marketplace add") and not c.endswith("--json") for c in made)  # then without
    assert any(c.startswith("plugin install") and not c.endswith("--json") for c in made)
    assert claude_plugin.enabled_here(project)  # confirmed through `plugin list --json`


def test_without_json_an_install_the_list_doesnt_show_is_a_failure(
    older_claude: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No --json result to trust: SeamSpec only says "installed" when Claude Code's list shows it."""
    monkeypatch.setenv("FAKE_CLAUDE_OLD_UNLISTED", "1")
    result = claude_plugin.install(project)
    assert result.status == "failed" and "doesn't show seamspec@seamspec enabled here" in result.message


def test_a_failed_install_prints_the_commands_and_doctor_reminds_until_it_is_installed(
    fake_claude: Path, project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the work laptop, init's install failed and `doctor` still showed the plugin check as passing."""
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "plugin install")
    out = init(project, "--plugin")
    assert "Claude Code plugin: failed" in out and "To install it yourself" in out
    assert (
        "    claude plugin marketplace add " in out
        and "    claude plugin install seamspec@seamspec --scope local" in out
    )
    assert "--json" not in out.split("To install it yourself", 1)[1]  # commands a person can type anywhere

    warnings = [f.message for f in doctor.run(project).findings if f.check == "claude plugin"]
    assert len(warnings) == 1 and "couldn't install the Claude Code plugin" in warnings[0]
    assert "`claude plugin install seamspec@seamspec --scope local`" in warnings[0]

    # installed by hand afterwards: the reminder stops, with nothing else to do
    (tmp_path / "list.json").write_text(
        json.dumps([{"id": "seamspec@seamspec", "scope": "local", "enabled": True, "projectPath": str(project)}])
    )
    assert not [f for f in doctor.run(project).findings if f.check == "claude plugin"]


def test_a_working_install_forgets_an_earlier_failure(
    fake_claude: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "plugin install")
    init(project, "--plugin")
    assert (project / claude_plugin.FAILURE_REL).is_file()
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "nothing-fails")
    assert "Claude Code plugin: installed" in init(project, "--plugin")
    assert not (project / claude_plugin.FAILURE_REL).exists()


def test_no_install_attempt_means_no_reminder(fake_claude: Path, project: Path) -> None:
    """A repository that never asked for the plugin (or a machine without Claude Code) gets no warning."""
    init(project, "--no-plugin")
    assert not [f for f in doctor.run(project).findings if f.check == "claude plugin"]


def test_recovery_commands_quote_a_folder_with_spaces(monkeypatch: pytest.MonkeyPatch) -> None:
    """Copied into a shell, a checkout under "Work Projects" must stay one argument."""
    monkeypatch.setattr(claude_plugin, "marketplace_source", lambda: "/Users/alice/Work Projects/seamspec")
    assert claude_plugin.manual_commands("local")[0] == (
        "claude plugin marketplace add '/Users/alice/Work Projects/seamspec' --scope local"
    )


def test_a_working_local_install_keeps_the_teams_failure(fake_claude: Path, project: Path) -> None:
    """The team-wide (project) install failed; this person then got it locally. The team still lacks it."""
    init(project, "--no-plugin")
    failed = claude_plugin.PluginResult("failed", "boom", scopes=("project",))
    claude_plugin.remember(project, failed, ("project",))
    assert "Claude Code plugin: installed" in init(project, "--plugin", "--plugin-scope", "local")
    warnings = [f.message for f in doctor.run(project).findings if f.check == "claude plugin"]
    assert len(warnings) == 1 and "project scope" in warnings[0] and "--scope project" in warnings[0]


def test_a_failed_upgrade_names_the_scope_it_left_behind_and_how_to_move_it(
    fake_claude: Path, project: Path, tmp_path: Path, next_release: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Local moved, the team's (project) copy failed: record and print the move for the project scope."""
    init(project, "--no-plugin")
    for scope in ("local", "project"):
        installed(project, tmp_path, scope=scope)
    both = [
        {"id": "seamspec@seamspec", "version": "0.1.0", "scope": s, "enabled": True, "projectPath": str(project)}
        for s in ("local", "project")
    ]
    (tmp_path / "list.json").write_text(json.dumps(both))
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "update seamspec@seamspec --scope project")
    (tmp_path / "list.json.after").write_text(json.dumps([both[0] | {"version": "0.1.1"}]))  # project copy gone

    out = init(project, "--plugin")
    assert "Claude Code plugin: failed" in out and "To move it yourself" in out
    manual = out.split("To move it yourself", 1)[1]
    assert "claude plugin update seamspec@seamspec --scope project" in manual
    assert "--scope local" not in manual and "plugin install" not in manual
    warnings = [f.message for f in doctor.run(project).findings if f.check == "claude plugin"]
    assert any("couldn't move" in w and "project scope" in w for w in warnings)


def test_a_failed_upgrade_also_records_an_earlier_scope_it_cant_confirm(
    fake_claude: Path, project: Path, tmp_path: Path, next_release: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Local's commands said ok but its plugin is gone, then project's failed: both need the reminder."""
    for scope in ("local", "project"):
        installed(project, tmp_path, scope=scope)
    both = [
        {"id": "seamspec@seamspec", "version": "0.1.0", "scope": s, "enabled": True, "projectPath": str(project)}
        for s in ("local", "project")
    ]
    (tmp_path / "list.json").write_text(json.dumps(both))
    (tmp_path / "list.json.after").write_text("[]")  # the local update leaves nothing installed
    monkeypatch.setenv("FAKE_CLAUDE_FAIL", "--scope project")
    pending = claude_plugin.upgrades(project)
    assert [item.scope for item in pending] == ["local", "project"]
    result = claude_plugin.upgrade(project, pending)
    assert result.status == "failed" and result.scopes == ("local", "project")


# --- an install that's already there, wherever it came from (ADR-20261201-3f1a) ---------------------------
# Found on one of the owner's projects: the plugin was on for seven other folders and the owner read the question as an
# offer to install a second copy. Each case below: no second copy without an explicit yes.

INSTALLS = [  # what `claude plugin list --json` shows (projectPath "HERE" is replaced with the project)
    pytest.param({"id": "seamspec@seamspec", "scope": "user", "version": "0.1.2"}, id="user scope"),
    pytest.param({"id": "seamspec@seamspec", "scope": "local", "projectPath": "HERE", "version": "0.1.2"}, id="local"),
    pytest.param({"id": "seamspec@seamspec-dev", "scope": "user", "version": "0.1.0-dev"}, id="dev marketplace, user"),
    pytest.param({"id": "seamspec@my-checkout", "scope": "local", "projectPath": "HERE"}, id="dev marketplace, local"),
]


def listing(tmp_path: Path, project: Path, *entries: dict) -> None:
    rows = [{"enabled": True, **e} for e in entries]
    for row in rows:
        if row.get("projectPath") == "HERE":
            row["projectPath"] = str(project)
    (tmp_path / "list.json").write_text(json.dumps(rows))


def installs(log: Path) -> list[str]:
    return [c for c in calls(log) if c.startswith(("plugin install", "plugin marketplace add", "plugin update"))]


@pytest.mark.parametrize("entry", INSTALLS)
def test_an_install_that_applies_here_is_reported_and_not_asked_about(
    fake_claude: Path, project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: dict
) -> None:
    monkeypatch.setattr("seamspec.cli._interactive", lambda: True)
    monkeypatch.setattr(claude_plugin, "__version__", "0.1.2")  # nothing to update, whatever the next release
    listing(tmp_path, project, entry)
    out = init(project)  # no input: a question would read EOF and fail
    line = next(ln for ln in out.splitlines() if ln.startswith("Claude Code plugin:"))
    assert line.startswith(f"Claude Code plugin: unchanged ({entry['id']} is already enabled for this repository (")
    assert f"{entry['scope']} scope" in line and line.endswith("nothing to do)")
    assert "Install the SeamSpec plugin" not in out and installs(fake_claude) == []


def test_an_install_turned_off_here_says_how_to_turn_it_on(
    fake_claude: Path, project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("seamspec.cli._interactive", lambda: True)
    listing(tmp_path, project, {"id": "seamspec@seamspec", "scope": "user", "enabled": False, "version": "0.1.2"})
    out = init(project)
    assert "but turned off; `claude plugin enable seamspec@seamspec --scope user` turns it on" in out
    assert "Install the SeamSpec plugin" not in out and installs(fake_claude) == []


def test_installed_elsewhere_only_says_so_before_asking(
    fake_claude: Path, project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("seamspec.cli._interactive", lambda: True)
    other = [{"id": "seamspec@seamspec", "scope": "local", "projectPath": str(tmp_path / f"p{i}")} for i in range(7)]
    listing(tmp_path, project, *other)
    out = init(project, input="n\n")
    assert "installed on this machine for 7 other folders, but not for this one. Yes turns it on here too." in out
    assert "(Skip it if you don't use Claude Code.) [Y/n]" in out
    assert installs(fake_claude) == []


def test_nothing_installed_anywhere_asks_as_before(
    fake_claude: Path, project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("seamspec.cli._interactive", lambda: True)
    out = init(project, input="y\n")
    assert "other folder" not in out and "[Y/n]" in out
    assert "Claude Code plugin: installed" in out


def test_when_claude_code_doesnt_answer_the_default_is_no(
    fake_claude: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("seamspec.cli._interactive", lambda: True)
    monkeypatch.setenv("FAKE_CLAUDE_LIST_FAIL", "the plugin cache is locked")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(project / "no-config"))
    out = init(project, input="\n")  # Enter
    assert "couldn't tell whether the plugin is already on here" in out and "the plugin cache is locked" in out
    assert "[y/N]" in out and "Claude Code plugin: not installed" in out
    assert installs(fake_claude) == []


def test_when_claude_code_doesnt_answer_its_settings_files_are_read(
    fake_claude: Path, project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("seamspec.cli._interactive", lambda: True)
    monkeypatch.setenv("FAKE_CLAUDE_LIST_FAIL", "timeout")
    config = tmp_path / "claude-config"
    config.mkdir()
    (config / "settings.json").write_text(json.dumps({"enabledPlugins": {"seamspec@seamspec-dev": True}}))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    out = init(project)
    assert "Claude Code plugin: unchanged (seamspec is enabled in your user settings" in out
    assert installs(fake_claude) == []


def test_an_older_user_scope_install_gets_the_update_commands(
    fake_claude: Path, project: Path, tmp_path: Path, released_build: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claude_plugin, "__version__", "0.1.3")
    monkeypatch.setattr(
        claude_plugin, "release_source", lambda version=None: "https://github.com/seamspec/seamspec.git#v0.1.3"
    )
    listing(tmp_path, project, {"id": "seamspec@seamspec", "scope": "user", "version": "0.1.2"})
    result = claude_plugin.install(project)
    assert result.status == "unchanged" and "(user scope, v0.1.2); nothing to do" in result.message
    assert "This SeamSpec is 0.1.3: update it with `claude plugin marketplace add" in result.message
    assert "--scope user`; `claude plugin update seamspec@seamspec --scope user`" in result.message
    assert installs(fake_claude) == []


def test_the_plugin_flag_still_installs_when_its_only_elsewhere(
    fake_claude: Path, project: Path, tmp_path: Path
) -> None:
    listing(tmp_path, project, {"id": "seamspec@seamspec", "scope": "local", "projectPath": str(tmp_path / "other")})
    out = init(project, "--plugin")
    assert "Claude Code plugin: installed" in out


def test_doctor_says_when_it_couldnt_check_the_plugin(
    fake_claude: Path, project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It showed `✓ claude plugin` while `claude plugin list` was failing."""

    def warnings() -> list[str]:
        return [f.message for f in doctor.run(project).findings if f.check == "claude plugin"]

    init(project, "--no-plugin")
    monkeypatch.setenv("FAKE_CLAUDE_LIST_FAIL", "the plugin cache is locked")
    assert warnings() == []  # nothing turns the plugin on here
    settings = project / ".claude" / "settings.local.json"
    settings.parent.mkdir(exist_ok=True)
    settings.write_text(json.dumps({"enabledPlugins": {"seamspec@seamspec": True}}))
    assert len(warnings()) == 1
    assert "couldn't check the Claude Code plugin" in warnings()[0] and "the plugin cache is locked" in warnings()[0]
    monkeypatch.delenv("FAKE_CLAUDE_LIST_FAIL")
    assert warnings() == []


# --- Gemini's review of the question (R15): `enabled` is the result for this folder, not for the entry's scope -----


def switches(folder: Path, name: str, **plugins: bool) -> None:
    """A Claude Code settings file that turns `seamspec@<marketplace>` on or off."""
    folder.mkdir(parents=True, exist_ok=True)
    text = json.dumps({"enabledPlugins": {f"seamspec@{market}": on for market, on in plugins.items()}})
    (folder / name).write_text(text)


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    return tmp_path / "claude-config"


MINE = {"id": "seamspec@seamspec", "scope": "local", "projectPath": "HERE", "version": "9.9.9", "projectEnabled": False}
ELSEWHERE = {**MINE, "projectPath": "/somewhere/else"}


@pytest.mark.parametrize(
    ("entry", "off_in", "scope"),
    [
        ({**MINE, "scope": "user"}, "settings.local.json", "local"),
        ({**MINE, "scope": "user"}, "settings.json", "local"),  # the committed file is the team's
        ({**MINE, "scope": "user"}, None, "user"),
        ({**MINE, "scope": "project"}, "settings.local.json", "local"),
    ],
)
def test_the_command_turns_it_on_where_it_was_turned_off(
    fake_claude: Path, project: Path, tmp_path: Path, entry: dict, off_in: str | None, scope: str
) -> None:
    listing(tmp_path, project, {**entry, "enabled": False})
    if off_in:
        switches(project / ".claude", off_in, seamspec=False)
    result = claude_plugin.precheck(project)
    assert result is not None and f"`claude plugin enable seamspec@seamspec --scope {scope}`" in result.message


def test_the_teams_setting_is_read_not_this_persons(
    fake_claude: Path, project: Path, tmp_path: Path, released_build: str
) -> None:
    entry = {**MINE, "scope": "project"}
    switches(project / ".claude", "settings.json", seamspec=False)  # off for the team, on for this person
    listing(tmp_path, project, {**entry, "enabled": True})
    assert not claude_plugin.enabled_here(project, "project") and claude_plugin.enabled_here(project)
    result = claude_plugin.precheck(project, "project")
    assert result is not None and "`claude plugin enable seamspec@seamspec --scope project`" in result.message
    switches(project / ".claude", "settings.json", seamspec=True)  # and the other way round
    listing(tmp_path, project, {**entry, "enabled": False, "projectEnabled": True})
    assert claude_plugin.enabled_here(project, "project") and not claude_plugin.enabled_here(project)
    result = claude_plugin.precheck(project, "project")
    assert result is not None and "already enabled for everyone" in result.message


def test_a_linked_worktree_uses_the_main_ones_install(fake_claude: Path, project: Path, tmp_path: Path, config) -> None:
    linked = worktree(project, tmp_path)
    switches(project / ".claude", "settings.local.json", seamspec=True)
    listing(tmp_path, project, MINE)
    result = claude_plugin.precheck(linked)
    assert result is not None and "already enabled for this repository (local scope" in result.message
    assert claude_plugin._settings_enabling(linked) == [".claude/settings.local.json"]
    switches(project / ".claude", "settings.local.json", seamspec=False)
    listing(tmp_path, project, {**MINE, "enabled": False})
    result = claude_plugin.precheck(linked)
    assert result is not None and "but turned off" in result.message


def test_a_second_clone_whose_committed_settings_turn_it_on(fake_claude: Path, project: Path, tmp_path: Path) -> None:
    listing(tmp_path, project, {**ELSEWHERE, "projectEnabled": True})
    result = claude_plugin.precheck(project)
    assert result is not None and "already enabled for this repository (project scope" in result.message


def test_an_install_for_another_folder_still_asks(fake_claude: Path, project: Path, tmp_path: Path) -> None:
    listing(tmp_path, project, {**ELSEWHERE, "enabled": False})
    assert claude_plugin.precheck(project) is None
    assert "for 1 other folder, but not for this one" in (claude_plugin.question_context(project)[0] or "")


def test_a_narrower_settings_file_wins_when_claude_code_doesnt_answer(
    fake_claude: Path, project: Path, config: Path, released_build: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_LIST_FAIL", "timeout")
    switches(config, "settings.json", seamspec=True)
    assert claude_plugin.precheck(project) is not None and claude_plugin.unchecked(project)
    assert claude_plugin.precheck(project, "project") is None  # on for this person, not for the team
    switches(project / ".claude", "settings.local.json", seamspec=False)
    assert claude_plugin.precheck(project) is None and claude_plugin.unchecked(project) is None
    switches(project / ".claude", "settings.json", seamspec=True)
    result = claude_plugin.precheck(project, "project")
    assert result is not None and "enabled in .claude/settings.json (" in result.message


def test_asking_for_the_team_says_its_already_on_for_you(
    fake_claude: Path, project: Path, tmp_path: Path, released_build: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("seamspec.cli._interactive", lambda: True)
    listing(tmp_path, project, MINE, {**ELSEWHERE, "enabled": True})
    out = init(project, "--plugin-scope", "project", input="n\n")
    assert "already on here for you (local scope, v9.9.9). Yes turns it on for everyone" in out
    assert "but not for this one" not in out and "[Y/n]" in out


def test_a_second_marketplaces_copy_is_never_added_silently(
    fake_claude: Path, project: Path, tmp_path: Path, released_build: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude Code runs both: it only treats the same id as one plugin."""
    listing(tmp_path, project, {**MINE, "id": "seamspec@my-dev"})
    warning = "`claude plugin disable seamspec@my-dev --scope local`"
    assert warning in init(project, "--plugin", "--plugin-scope", "project")
    monkeypatch.setattr("seamspec.cli._interactive", lambda: True)
    log = len(calls(fake_claude))
    out = init(project, "--plugin-scope", "project", input="\n")  # Enter
    assert warning in out and "[y/N]" in out and "not installed" in out
    assert not [c for c in calls(fake_claude)[log:] if "install" in c]


@pytest.mark.parametrize("scope", ["local", "project"])
def test_an_older_copy_with_no_pin_here_gets_the_update_commands(
    fake_claude: Path, project: Path, tmp_path: Path, released_build: str, scope: str
) -> None:
    listing(tmp_path, project, {**MINE, "scope": scope, "version": "0.0.9"})
    result = claude_plugin.install(project)
    assert result.status == "unchanged"
    assert f"`claude plugin update seamspec@seamspec --scope {scope}`" in result.message


def test_odd_paths_of_other_projects_dont_matter(fake_claude: Path, project: Path, tmp_path: Path) -> None:
    (tmp_path / "a").symlink_to(tmp_path / "b")
    (tmp_path / "b").symlink_to(tmp_path / "a")
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    paths = [str(tmp_path / name) for name in ("real", "link")]
    entries = [{**ELSEWHERE, "enabled": False, "projectPath": p} for p in [*paths, None]]
    listing(tmp_path, project, *entries)
    assert claude_plugin.survey(project, fresh=True).elsewhere == 1
    listing(tmp_path, project, {**ELSEWHERE, "enabled": False, "projectPath": str(tmp_path / "a")})
    assert claude_plugin.precheck(project) is None


# --- Copilot's review of PR #131 ----------------------------------------------------------------------------


def test_a_linked_worktrees_own_settings_count_until_the_main_ones_say_otherwise(
    fake_claude: Path, project: Path, tmp_path: Path, config: Path
) -> None:
    linked = worktree(project, tmp_path)
    switches(linked / ".claude", "settings.local.json", seamspec=True)
    assert claude_plugin._settings_enabling(linked) == [".claude/settings.local.json"]
    switches(project / ".claude", "settings.local.json")  # says nothing about the plugin
    assert claude_plugin._settings_enabling(linked) == [".claude/settings.local.json"]
    switches(project / ".claude", "settings.local.json", seamspec=False)
    assert claude_plugin._settings_enabling(linked) == []


@pytest.mark.skipif(shutil.which("claude") is None, reason="Claude Code CLI not installed")
def test_real_claude_cli_merges_both_local_settings_in_a_linked_worktree(project: Path, tmp_path: Path) -> None:
    linked = worktree(project, tmp_path)
    for args in (["marketplace", "add", str(CHECKOUT)], ["install", "seamspec@seamspec"]):
        subprocess.run(["claude", "plugin", *args, "--scope", "user"], cwd=project, capture_output=True)
    subprocess.run(["claude", "plugin", "disable", "seamspec@seamspec", "--scope", "user"], cwd=project)
    switches(linked / ".claude", "settings.local.json", seamspec=True)
    assert claude_plugin.enabled_here(linked)
    switches(project / ".claude", "settings.local.json", seamspec=False)
    assert not claude_plugin.enabled_here(linked)


def test_the_main_worktrees_local_settings_are_never_committed(
    fake_claude: Path, project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))  # no ignore file of the person's own
    linked = worktree(project, tmp_path)
    switches(project / ".claude", "settings.local.json", seamspec=True)
    listing(tmp_path, project, MINE)
    monkeypatch.setattr("seamspec.cli._interactive", lambda: True)
    assert "updated   .git/info/exclude (.claude/settings.local.json, in the main worktree)" in init(linked)
    status = ["git", "-C", str(project), "status", "--short", "-uall"]
    assert ".claude" not in subprocess.run(status, capture_output=True, text=True).stdout
    assert ".git/info/exclude" not in init(linked)  # once is enough


@pytest.mark.parametrize("why", ["list fails", "never enabled", "turned off"])
def test_a_failed_install_is_remembered_until_the_plugin_is_settled(
    fake_claude: Path, project: Path, tmp_path: Path, config: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    init(project, "--no-plugin")
    claude_plugin.remember(project, claude_plugin.PluginResult("failed", "boom", scopes=("local",)), ("local",))
    if why == "list fails":  # only the settings say it is on
        monkeypatch.setenv("FAKE_CLAUDE_LIST_FAIL", "timeout")
        switches(config, "settings.json", seamspec=True)
    else:
        listing(tmp_path, project, {**MINE, "enabled": False})
    if why == "turned off":
        switches(project / ".claude", "settings.local.json", seamspec=False)
    assert "Claude Code plugin: unchanged" in init(project, "--plugin")
    assert (project / claude_plugin.FAILURE_REL).exists() == (why != "turned off")


def test_another_marketplaces_user_copy_is_turned_off_only_here(
    fake_claude: Path, project: Path, tmp_path: Path, released_build: str
) -> None:
    listing(tmp_path, project, {**MINE, "id": "seamspec@my-dev", "scope": "user"})
    out = init(project, "--plugin", "--plugin-scope", "project")
    assert "`claude plugin disable seamspec@my-dev --scope local`" in out


def test_a_main_gitignore_that_brings_the_file_back_is_reported(
    fake_claude: Path, project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    linked = worktree(project, tmp_path)
    switches(project / ".claude", "settings.local.json", seamspec=True)
    (project / ".gitignore").write_text("!.claude/**\n")
    for _ in range(2):  # and again on the next run, though the exclude line is there by then
        note = claude_plugin.ignore_main_settings(linked) or ""
        assert note.startswith("by hand") and str(project.resolve() / ".gitignore") in note
    (project / ".gitignore").write_text("!.claude/**\n.claude/settings.local.json\n")
    assert claude_plugin.ignore_main_settings(linked) is None


def test_a_project_in_a_subfolder_protects_both_files(
    fake_claude: Path, project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr("seamspec.cli._interactive", lambda: True)
    api = project / "services/api"
    for folder in (project, api):
        switches(folder / ".claude", "settings.local.json", seamspec=True)
    listing(tmp_path, api, MINE)
    out = init(api)
    assert ".gitignore (.claude/settings.local.json)" in out and "updated   .git/info/exclude" in out
    status = ["git", "-C", str(project), "status", "--short", "-uall"]
    assert "settings.local.json" not in subprocess.run(status, capture_output=True, text=True).stdout


@pytest.mark.skipif(shutil.which("claude") is None, reason="Claude Code CLI not installed")
def test_real_claude_cli_moves_the_teams_pin_when_its_off_for_this_person(
    project: Path, plugin_server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claude_plugin, "shareable", lambda source: True)
    monkeypatch.setenv(claude_plugin.SOURCE_ENV, f"{plugin_server}#v1.0.0")
    assert claude_plugin.install(project, "project").status == "installed"
    off = ["claude", "plugin", "disable", "seamspec@seamspec", "--scope", "local"]
    assert subprocess.run(off, cwd=project, capture_output=True).returncode == 0
    monkeypatch.setenv(claude_plugin.SOURCE_ENV, f"{plugin_server}#v1.0.1")
    assert [(u.scope, u.version) for u in claude_plugin.upgrades(project)] == [("project", "1.0.0")]
    moved = claude_plugin.install(project, "project")
    assert moved.status == "upgraded", moved.message
    assert claude_plugin.upgrades(project) == []
    assert not claude_plugin.enabled_here(project) and claude_plugin.enabled_here(project, "project")
