"""`seamspec review` and the red-green check (SPEC §11.3, §11.4, §15)."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

from seamspec.cli import app
from seamspec.core import lifecycle, redgreen, requests, testview
from seamspec.core.config import load_config
from seamspec.core.models import InvStatus
from seamspec.core.store import Store

from .conftest import git
from .test_lifecycle import PASS, propose

runner = CliRunner()

JITTER_CODE = "def backoff_delay(n):\n    return min(0.1 * 2 ** n, 30.0)\n\n\ndef jitter(x):\n    return x / 2\n"
JITTER_TEST = "from src.queue import jitter\n\n\ndef test_jitter_halves():\n    assert jitter(10) == 5\n"


@pytest.fixture
def human(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SEAMSPEC_ALLOW_NONINTERACTIVE_APPROVE", "1")


@pytest.fixture
def in_repo(git_repo: Path, monkeypatch: pytest.MonkeyPatch, human: None) -> Path:
    monkeypatch.chdir(git_repo)
    return git_repo


def check(root: Path, inv_id: str) -> redgreen.RedGreen:
    store = Store(root)
    return redgreen.check(store, load_config(root), store.get(inv_id))


def worktrees(root: Path) -> int:
    return git(root, "worktree", "list").count("\n")


# --- red-green -------------------------------------------------------------------------------------


def test_new_behavior_fails_on_head(git_repo: Path) -> None:
    (git_repo / "src/queue.py").write_text(JITTER_CODE)  # uncommitted change
    inv_id = propose(git_repo, code=JITTER_TEST, assertion="Jitter halves the delay.")["id"]
    result = check(git_repo, inv_id)
    assert result.verdict == "yes", result.detail
    # Dogfooding #9: HEAD has no `jitter` to import, so any test of it fails there. Say so.
    assert result.new_code and "ImportError: cannot import name 'jitter'" in result.detail
    assert result.line().startswith("Fails without your change: YES, BUT ONLY BECAUSE THE CODE IS NEW (the last commit")
    assert f"`seamspec verify --proposed {inv_id}`" in (result.hint() or "")
    assert worktrees(git_repo) == 1, "temporary worktree was not removed"
    assert not list((git_repo / ".seamspec/tests").glob("test_inv_*.py")), "proposed test left in place"


def test_changed_behavior_is_a_plain_yes_that_shows_what_failed_on_head(git_repo: Path) -> None:
    """The code exists on HEAD and behaves differently there: the strong kind of "yes"."""
    (git_repo / "src/queue.py").write_text("def backoff_delay(n):\n    return min(0.1 * 2 ** n, 60.0)\n")
    code = "from src.queue import backoff_delay\n\n\ndef test_cap():\n    assert backoff_delay(100) == 60\n"
    inv_id = propose(git_repo, code=code, assertion="Retry delay is capped at 60 seconds.")["id"]
    result = check(git_repo, inv_id)
    assert result.verdict == "yes" and not result.new_code and result.hint() is None
    assert result.line() == (
        "Fails without your change: YES (it fails on HEAD and passes with your change; on HEAD: assert 30.0 == 60)"
    )


@pytest.mark.parametrize(
    "message,missing",
    [
        ("ModuleNotFoundError: No module named 'specagent.phase0.draft'", True),
        ("ImportError: cannot import name 'jitter' from 'src.queue'", True),
        ("AttributeError: module 'src.queue' has no attribute 'jitter'", True),
        ("FileNotFoundError: config/policy.yaml not found above this test", True),
        ("(0 , jitter) is not a function", True),
        ('Error: Failed to resolve import "../../src/new" from "tests/seamspec/inv_1.test.ts"', True),
        ("assert 4 == 5", False),
        ("AssertionError: assert 'not found' == 'found'", False),
        ("AttributeError: 'NoneType' object has no attribute 'id'", False),  # the code ran and gave a wrong value
        ("AttributeError: type object 'Gateway' has no attribute 'retry'", True),
        ("TypeError: unsupported operand type(s) for +: 'int' and 'str'", False),
        ("expected 9 to be less than or equal to 3", False),
    ],
)
def test_missing_code_messages(message: str, missing: bool) -> None:
    assert bool(redgreen.MISSING_CODE.search(message)) is missing


def test_review_prints_the_hint_for_new_code(in_repo: Path) -> None:
    (in_repo / "src/queue.py").write_text(JITTER_CODE)
    inv_id = propose(in_repo, code=JITTER_TEST, assertion="Jitter halves the delay.")["id"]
    out = runner.invoke(app, ["review"], input="y\ns\n")
    assert "YES, BUT ONLY BECAUSE THE CODE IS NEW" in out.output
    assert (
        f"To see this test catch something: break the new code on purpose, run `seamspec verify --proposed {inv_id}`"
        in out.output
    )


def test_existing_behavior_passes_on_head(git_repo: Path) -> None:
    inv_id = propose(git_repo)["id"]  # the 30s cap is already committed
    result = check(git_repo, inv_id)
    assert result.verdict == "no" and "already existed" in result.detail
    assert worktrees(git_repo) == 1


def test_a_last_commit_that_ends_the_test_process_is_not_applicable(git_repo: Path) -> None:
    """Exit code 0 without a report was read as "it passes on HEAD too" (ADR-20261230-a872)."""
    good = (git_repo / "src/queue.py").read_text()
    (git_repo / "src/queue.py").write_text("import os\n\n\ndef backoff_delay(n):\n    os._exit(0)\n")
    git(git_repo, "commit", "-qam", "end the process")
    (git_repo / "src/queue.py").write_text(good)
    result = check(git_repo, propose(git_repo)["id"])
    assert result.verdict == "n/a" and "couldn't run against HEAD" in result.detail


def test_not_applicable_cases(git_repo: Path, py_repo_factory=None) -> None:
    failing = propose(git_repo, code="def test_x():\n    assert False\n")["id"]
    assert check(git_repo, failing).verdict == "n/a"
    assert "fails on your working tree" in check(git_repo, failing).detail


def test_no_git_or_no_commits(py_repo: Path) -> None:
    inv_id = propose(py_repo)["id"]
    assert check(py_repo, inv_id).detail.startswith("not a git repository")
    git(py_repo, "init", "-q")
    assert check(py_repo, inv_id).detail.startswith("no commits yet")


# --- red-green with an editable install (dogfooding finding #4, ADR-20261011-3c7e) -------------------

WIDGET_TEST = "from widgets.new import triple\n\n\ndef test_triple():\n    assert triple(2) == 6\n"


@pytest.fixture
def editable_repo(git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A package the interpreter imports from an absolute path inside the repository, as an editable
    install does (`uv sync`, `pip install -e`). PYTHONPATH stands in for the virtualenv's `.pth` line:
    both put that folder on sys.path at start-up. The new module is not committed."""
    (git_repo / "lib/widgets").mkdir(parents=True)
    (git_repo / "lib/widgets/__init__.py").write_text("")
    git(git_repo, "add", "-A")
    git(git_repo, "commit", "-q", "-m", "widgets package")
    (git_repo / "lib/widgets/new.py").write_text("def triple(n):\n    return n * 3\n")
    monkeypatch.setenv("PYTHONPATH", str(git_repo / "lib"))
    return git_repo


def fake_editable_install(root: Path, line: str) -> Path:
    """What an installer leaves in the project's virtualenv: a `.pth` file in site-packages."""
    site = root / ".venv/lib/python3.12/site-packages"
    site.mkdir(parents=True, exist_ok=True)
    (site / "_widgets.pth").write_text(line + "\n")
    return site


def test_editable_install_no_longer_hides_new_code(editable_repo: Path) -> None:
    """Before the fix this said "no": the HEAD copy imported the working tree's widgets/new.py."""
    fake_editable_install(editable_repo, str(editable_repo / "lib"))
    inv_id = propose(editable_repo, code=WIDGET_TEST, assertion="triple(n) returns three times n.")["id"]
    result = check(editable_repo, inv_id)
    assert result.verdict == "yes", result.detail
    assert worktrees(editable_repo) == 1


def test_existing_code_in_an_editable_install_still_says_no(editable_repo: Path) -> None:
    git(editable_repo, "add", "-A")
    git(editable_repo, "commit", "-q", "-m", "triple")
    inv_id = propose(editable_repo, code=WIDGET_TEST, assertion="triple(n) returns three times n.")["id"]
    assert check(editable_repo, inv_id).verdict == "no"


def test_no_guess_when_the_runner_cant_be_redirected(editable_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A runner that isn't started from a Python script (a binary, a Windows launcher) can't be
    pointed at HEAD's code. With an editable install present, the honest answer is "n/a"."""
    fake_editable_install(editable_repo, str(editable_repo / "lib"))
    monkeypatch.setattr(redgreen, "shim_runner", lambda *args: False)
    inv_id = propose(editable_repo, code=WIDGET_TEST, assertion="triple(n) returns three times n.")["id"]
    result = check(editable_repo, inv_id)
    assert result.verdict == "n/a" and "editable mode" in result.detail


def test_the_head_run_sets_no_new_environment_variable(editable_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The redirect rides on PATH only (locked rule inv_4b4f5ea7, SPEC 12.4.7)."""
    from seamspec.core import verifier

    seen: list[dict[str, str]] = []
    real = verifier.build_env

    def spy(*args, **kwargs):
        env = real(*args, **kwargs)
        seen.append(env)
        return env

    monkeypatch.setattr(verifier, "build_env", spy)
    inv_id = propose(editable_repo, code=WIDGET_TEST, assertion="triple(n) returns three times n.")["id"]
    assert check(editable_repo, inv_id).verdict == "yes"
    allowed = verifier.BASE_ENV_KEYS
    assert seen and all(set(env) <= allowed or all(k.startswith("LC_") for k in set(env) - allowed) for env in seen)
    assert not [k for env in seen for k in env if "SEAMSPEC" in k.upper()]


@pytest.mark.parametrize(
    ("script", "at"),
    [
        ("#!/proj/.venv/bin/python\n# -*- coding: utf-8 -*-\nimport sys\n", 1),
        ("#!/bin/sh\n'''exec' \"/a long path/python\" \"$0\" \"$@\"\n' '''\nimport sys\n", 3),
        ("#!/proj/.venv/bin/python\nfrom __future__ import annotations\n", None),
        ("#!/proj/.venv/bin/python\n" + "# comment\n" * 40 + '"""Doc."""\nfrom __future__ import annotations\n', None),
        ('#!/bin/sh\nexec pytest "$@"\n', None),
        ("\x7fELF binary", None),
        ("", None),
    ],
)
def test_where_the_redirect_goes_in_a_start_script(script: str, at: int | None) -> None:
    assert redgreen._insert_at(script.splitlines(keepends=True)) == at


def test_import_hook_editable_installs_are_redirected_too(tmp_path: Path) -> None:
    """Copilot, #47: setuptools-style editable installs keep their paths in an `__editable__` module's
    MAPPING and NAMESPACES tables, not on sys.path. Run a copied start script for real and check that
    both tables, and sys.path, end up pointing into the HEAD worktree."""
    import subprocess
    import sys

    repo, wt, shims, site = tmp_path / "repo", tmp_path / "wt", tmp_path / "shims", tmp_path / "site"
    for d in (repo / "src/demo", repo / "ns/part", wt, site):
        d.mkdir(parents=True)
    # What the virtualenv's `.pth` line does at start-up: load the import hook's module.
    mapping, namespaces = {"demo": str(repo / "src/demo")}, {"ns": [str(repo / "ns"), "/elsewhere/ns"]}
    (site / "__editable___demo_finder.py").write_text(f"MAPPING = {mapping!r}\nNAMESPACES = {namespaces!r}\n")
    (site / "sitecustomize.py").write_text("import __editable___demo_finder\n")
    script = tmp_path / "runner"
    script.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        "hook = sys.modules['__editable___demo_finder']\n"
        "print(json.dumps({'mapping': hook.MAPPING, 'namespaces': hook.NAMESPACES, 'path': sys.path}))\n"
    )
    assert redgreen.write_shim(script, shims, repo, wt)

    env = {"PYTHONPATH": f"{site}{os.pathsep}{repo / 'src'}", "PATH": os.environ.get("PATH", "")}
    out = subprocess.run([str(shims / "runner")], capture_output=True, text=True, env=env, check=True)
    seen = json.loads(out.stdout)
    real_wt = os.path.realpath(wt)
    assert seen["mapping"] == {"demo": f"{real_wt}/src/demo"}
    assert seen["namespaces"] == {"ns": [f"{real_wt}/ns", "/elsewhere/ns"]}  # outside the repo: untouched
    assert f"{real_wt}/src" in seen["path"] and os.path.realpath(repo / "src") not in seen["path"]
    assert str(site) in seen["path"]  # not inside the repository: left alone
    assert (shims / redgreen.APPLIED).exists()
    assert (shims / redgreen.applied_marker("runner")).exists()  # this copy's own proof (ADR-20261026-5b8e)


def test_a_start_script_that_would_not_compile_is_not_copied(tmp_path: Path) -> None:
    """A copy that can't start would look like a failing test, i.e. a false "yes"."""
    import sys

    script = tmp_path / "runner"
    script.write_text(f"#!{sys.executable}\ndef broken(:\n")
    assert not redgreen.write_shim(script, tmp_path / "shims", tmp_path, tmp_path / "wt")
    assert not (tmp_path / "shims" / "runner").exists()


def test_the_runner_is_found_the_way_the_verifier_finds_it(git_repo: Path, tmp_path_factory) -> None:
    """Copilot, #47: a runner with its own PATH must get *its* start script copied, not a same-named
    one from the surrounding PATH."""
    import sys

    own = tmp_path_factory.mktemp("own-tools")
    (own / "pytest").write_text(f"#!{sys.executable}\n# THE RUNNER'S OWN PYTEST\nimport sys\n")
    (own / "pytest").chmod(0o755)
    cfg_path = git_repo / ".seamspec/config.toml"
    cfg_path.write_text(
        cfg_path.read_text().replace('report = "junit"', f'report = "junit"\nenv = {{ PATH = "{own}" }}', 1)
    )
    cfg = load_config(git_repo)
    assert cfg.runners["pytest"].env == {"PATH": str(own)}
    shims = tmp_path_factory.mktemp("shims")
    assert redgreen.shim_runner(cfg, "pytest", git_repo, shims, git_repo, git_repo)
    assert "THE RUNNER'S OWN PYTEST" in (shims / "pytest").read_text()


def test_a_copied_runner_that_never_started_is_not_trusted(
    editable_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the copy was made but its first lines never ran, a failing HEAD run says nothing about the test."""
    shim = redgreen.Shim("pytest", (), True)  # claims a copy; none exists, none runs
    monkeypatch.setattr(redgreen, "shim_runner", lambda *args: shim)
    inv_id = propose(editable_repo, code=WIDGET_TEST, assertion="triple(n) returns three times n.")["id"]
    result = check(editable_repo, inv_id)
    assert result.verdict == "n/a" and "couldn't be started" in result.detail


def test_detecting_an_editable_install(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    env: dict[str, str] = {}
    assert not redgreen.editable_install(root, root, env)  # no virtualenv at all
    site = fake_editable_install(root, str(tmp_path / "elsewhere"))
    assert not redgreen.editable_install(root, root, env)  # a path outside the repository
    fake_editable_install(root, "relative/path")
    assert not redgreen.editable_install(root, root, env)
    fake_editable_install(root, str(site / "vendored"))
    assert not redgreen.editable_install(root, root, env)  # inside the virtualenv itself
    fake_editable_install(root, "import _virtualenv")
    assert not redgreen.editable_install(root, root, env)
    fake_editable_install(root, str(root / "src"))
    assert redgreen.editable_install(root, root, env)  # a `.pth` line, as uv and hatch write

    (site / "_widgets.pth").unlink()
    (site / "__editable___demo_finder.py").write_text(f"MAPPING = {{'demo': '{root.resolve()}/src/demo'}}\n")
    assert redgreen.editable_install(root, root, env)  # an import hook, as setuptools writes
    (site / "__editable___demo_finder.py").unlink()
    info = site / "demo-0.1.dist-info"
    info.mkdir()
    (info / "direct_url.json").write_text(
        json.dumps({"url": f"file://{root.resolve()}", "dir_info": {"editable": True}})
    )
    assert redgreen.editable_install(root, root, env)
    (info / "direct_url.json").write_text(json.dumps({"url": f"file://{root.resolve()}", "dir_info": {}}))
    assert not redgreen.editable_install(root, root, env)  # installed from the folder, but not editable

    other = tmp_path / "active-env/lib/python3.12/site-packages"
    other.mkdir(parents=True)
    (other / "x.pth").write_text(str(root / "src") + "\n")
    assert redgreen.editable_install(root, root, {"VIRTUAL_ENV": str(tmp_path / "active-env")})


def test_seamspec_in_a_subfolder(tmp_path: Path) -> None:
    from seamspec.installers import scaffold

    sub = tmp_path / "services/api"
    (sub / "src").mkdir(parents=True)
    (sub / "pyproject.toml").write_text("")
    (sub / "src/__init__.py").write_text("")
    (sub / "src/queue.py").write_text("def backoff_delay(n):\n    return min(0.1 * 2 ** n, 30.0)\n")
    git(tmp_path, "init", "-q", "-b", "main")
    scaffold.init(sub, auto_run=True, actor="t")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "init")
    (sub / "src/queue.py").write_text(JITTER_CODE)
    inv_id = propose(sub, code=JITTER_TEST, assertion="Jitter halves the delay.")["id"]
    assert check(sub, inv_id).verdict == "yes"


# --- the review flow ---------------------------------------------------------------------------------


def test_nothing_to_review(in_repo: Path) -> None:
    out = runner.invoke(app, ["review"])
    assert out.exit_code == 0 and "Nothing to review." in out.output


def test_review_refuses_without_a_terminal(git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(git_repo)
    out = runner.invoke(app, ["review"])
    assert out.exit_code == 1 and "interactive terminal" in out.output


def test_approve_and_reject_in_one_pass(in_repo: Path) -> None:
    (in_repo / "src/queue.py").write_text(JITTER_CODE)
    good = propose(in_repo, code=JITTER_TEST, assertion="Jitter halves the delay.")["id"]
    weak = propose(in_repo)["id"]  # passes on HEAD: the reviewer should see "no"
    # good: run red-green (enter), approve; weak: run red-green (enter), reject with reason, dead end yes
    out = runner.invoke(app, ["review"], input="\na\n\nr\nonly restates old behavior\ny\n")
    assert out.exit_code == 0, out.output
    assert "Fails without your change: YES" in out.output
    assert "Fails without your change: NO" in out.output
    # The card names the test file and lists its checks before the prompt; the code itself isn't printed.
    assert f"For entire test script refer to: .seamspec/proposed/{good}/test_{good}.py" in out.output
    assert out.output.index("For entire test script refer to") < out.output.index("[a]pprove")
    assert "| from src.queue import jitter" not in out.output
    store = Store(in_repo)
    assert store.get(good).status == InvStatus.LOCKED
    assert store.get(weak).status == InvStatus.REJECTED
    assert "approved 1, rejected 1" in out.output and "Commit the .seamspec/ changes" in out.output


def test_skip_red_green_skip_and_quit(in_repo: Path) -> None:
    a = propose(in_repo)["id"]
    b = propose(in_repo)["id"]
    out = runner.invoke(app, ["review"], input="n\ns\nn\nq\n")
    assert out.exit_code == 0 and "Stopped." in out.output
    assert "Fails without your change: " not in out.output  # the check itself never ran
    assert {Store(in_repo).get(i).status for i in (a, b)} == {InvStatus.PROPOSED}


def test_unconfirmed_runner_config_blocks_approval(in_repo: Path) -> None:
    ini = in_repo / ".seamspec/pytest.ini"
    ini.write_text(ini.read_text() + "# tweak\n")
    inv_id = propose(in_repo)["id"]
    out = runner.invoke(app, ["review"], input="n\nn\na\n")  # don't confirm config, skip red-green, try approve
    assert "| # tweak" in out.output and "can't approve while runner config changes are unconfirmed" in out.output
    assert Store(in_repo).get(inv_id).status == InvStatus.PROPOSED
    out = runner.invoke(app, ["review"], input="y\nn\na\n")
    assert "confirmed." in out.output and Store(in_repo).get(inv_id).status == InvStatus.LOCKED


def test_new_dead_ends_first_then_only_once(in_repo: Path) -> None:
    store, cfg = Store(in_repo), load_config(in_repo)
    keep = lifecycle.log_dead_end(
        store, cfg, scope_paths=["src/**"], approach="global retry counter", failure_symptom="herd"
    )
    wrong = lifecycle.log_dead_end(
        store, cfg, scope_paths=["src/**"], approach="sqlite WAL mode", failure_symptom="flaky"
    )
    propose(in_repo)
    shown = sorted((store.get(x["id"]) for x in (keep, wrong)), key=lambda d: (d.created_at, d.id))
    answers = {keep["id"]: "k\n", wrong["id"]: "w\nlibrary fixed it\n"}
    out = runner.invoke(app, ["review"], input="".join(answers[d.id] for d in shown) + "n\ns\n")
    assert out.output.index("Dead ends recorded since your last review") < out.output.index("Proposed rules")
    assert store.get(keep["id"]).status == "ACTIVE" and store.get(wrong["id"]).status == "RETIRED"
    again = runner.invoke(app, ["review"], input="n\ns\n")
    assert "Dead ends recorded" not in again.output


def test_supersede_requests(in_repo: Path) -> None:
    store, cfg = Store(in_repo), load_config(in_repo)
    a, b = propose(in_repo)["id"], propose(in_repo)["id"]
    lifecycle.approve(store, cfg, a)
    lifecycle.approve(store, cfg, b)
    a, b = sorted((a, b))  # requests are listed in id order
    lifecycle.request_supersede(store, a, "batch jobs need 60s")
    lifecycle.request_supersede(store, b, "agent got confused")
    out = runner.invoke(app, ["review"], input="a\nd\n")
    assert out.exit_code == 0, out.output
    assert store.get(a).status == InvStatus.SUPERSEDED
    assert store.get(b).status == InvStatus.LOCKED and requests.pending_supersede_ids(store) == set()
    assert "declined 1" in out.output


# --- a supersede request and its replacement are one decision (dogfooding #10, ADR-20261013-7c2e) ---


def swap(root: Path, code: str = PASS) -> tuple[Store, str, str]:
    """A locked rule, a proposed replacement, and the agent's request to swap them."""
    store, cfg = Store(root), load_config(root)
    old = propose(root)["id"]
    lifecycle.approve(store, cfg, old)
    new = propose(root, code=code, title="Retry delay is capped at 60s", assertion="Never above 60 seconds.")["id"]
    lifecycle.request_supersede(store, old, "batch jobs need 60s", new)
    return store, old, new


def test_supersede_with_replacement_is_one_decision(in_repo: Path) -> None:
    store, old, new = swap(in_repo)
    out = runner.invoke(app, ["review"], input="n\na\n")
    assert out.exit_code == 0, out.output
    text = out.output
    assert "To review: 0 proposed rule(s), 1 supersede request(s) (1 with a replacement rule)" in text
    order = [
        f"Supersede request 1 of 1: the rule that would stop running · {old}",
        "Requested: batch jobs need 60s",
        f"Supersede request 1 of 1: its replacement · {new}",
        f"Replaces: {old} · Retry delay is capped (still locked; retired when its supersede request is approved)",
        f"One decision: approving locks {new} and then retires {old}.",
        f"LOCKED {new}",  # the replacement first: at no point is the behavior without a rule
        f"SUPERSEDED {old} (replaced by {new})",
    ]
    assert [text.index(part) for part in order] == sorted(text.index(part) for part in order), text
    assert "== Proposed rules" not in text  # the replacement is not offered a second time, on its own
    assert store.get(new).status == InvStatus.LOCKED
    assert store.get(old).status == InvStatus.SUPERSEDED and store.get(old).superseded_by == new
    assert "approved 1" in text and "superseded 1" in text


@pytest.mark.parametrize("keys", ["n\ns\n", "n\nq\n", "n\n"])  # skip, quit, or the input just ends
def test_stopping_a_swap_changes_nothing_and_never_offers_the_replacement_alone(in_repo: Path, keys: str) -> None:
    store, old, new = swap(in_repo)
    out = runner.invoke(app, ["review"], input=keys)
    assert "Proposed rule 1 of" not in out.output and "LOCKED" not in out.output
    assert store.get(old).status == InvStatus.LOCKED and store.get(new).status == InvStatus.PROPOSED
    assert requests.pending_supersede_ids(store) == {old}


def test_a_failing_replacement_leaves_the_old_rule_locked(in_repo: Path) -> None:
    from .test_lifecycle import FAIL

    store, old, new = swap(in_repo, code=FAIL)
    out = runner.invoke(app, ["review"], input="n\na\n")
    assert f"the replacement was not approved, so {old} stays locked" in out.output
    assert store.get(old).status == InvStatus.LOCKED and store.get(new).status == InvStatus.PROPOSED
    assert requests.pending_supersede_ids(store) == {old} and "superseded" not in out.output.split("Review done")[1]


def test_declining_a_swap_keeps_the_old_rule_and_offers_to_reject_the_replacement(in_repo: Path) -> None:
    store, old, new = swap(in_repo)
    out = runner.invoke(app, ["review"], input="n\nd\ny\n")
    assert out.exit_code == 0, out.output
    assert store.get(old).status == InvStatus.LOCKED and requests.pending_supersede_ids(store) == set()
    assert set(requests.declined(store)) == {old}  # the agent is told the rule stays (ADR-20261024-6f0c)
    rejected = store.get(new)
    assert rejected.status == InvStatus.REJECTED and old in rejected.status_reason
    # Kept as an ordinary proposal instead: it is offered on its own next time.
    store, old, new = swap(in_repo)
    runner.invoke(app, ["review"], input="n\nd\nn\n")
    assert store.get(new).status == InvStatus.PROPOSED
    again = runner.invoke(app, ["review"], input="n\ns\n")
    assert f"Proposed rule 1 of 1 · {new}" in again.output and "Replaces:" not in again.output


def test_a_request_whose_replacement_was_rejected_cannot_be_approved(in_repo: Path) -> None:
    store, old, new = swap(in_repo)
    lifecycle.reject(store, load_config(in_repo), new, "wrong number")
    out = runner.invoke(app, ["review"], input="a\ns\n")
    assert f"Replacement: {new} is REJECTED, so this request can't be approved as it stands." in out.output
    assert "please answer one of: d, s, q" in out.output  # there is no approve key
    assert store.get(old).status == InvStatus.LOCKED


def test_a_retirement_without_replacement_says_nothing_will_protect_the_behavior(in_repo: Path) -> None:
    store, cfg = Store(in_repo), load_config(in_repo)
    old = propose(in_repo)["id"]
    lifecycle.approve(store, cfg, old)
    lifecycle.request_supersede(store, old, "feature removed")
    out = runner.invoke(app, ["review"], input="a\n")
    assert "No replacement: after this, no rule protects this behavior." in out.output
    assert f"SUPERSEDED {old} (no replacement)" in out.output and store.get(old).status == InvStatus.SUPERSEDED


def test_an_unrelated_proposal_is_still_reviewed_after_the_swap(in_repo: Path) -> None:
    """What happened in dogfooding: an unrelated proposal sat between the request and its replacement."""
    other = propose(in_repo, title="Unrelated", assertion="Something else holds.")["id"]
    store, old, new = swap(in_repo)
    out = runner.invoke(app, ["review"], input="n\na\nn\ns\n")
    text = out.output
    assert "To review: 1 proposed rule(s), 1 supersede request(s) (1 with a replacement rule)" in text
    assert text.index(f"SUPERSEDED {old}") < text.index(f"Proposed rule 1 of 1 · {other}")
    assert store.get(new).status == InvStatus.LOCKED and store.get(other).status == InvStatus.PROPOSED


def test_a_locked_replacement_card_says_what_it_replaced(in_repo: Path) -> None:
    store, old, new = swap(in_repo)
    from seamspec import review

    assert review.replaces(store, store.get(new))[0][2].startswith("still locked")
    runner.invoke(app, ["review"], input="n\na\n")
    assert review.replaces(store, store.get(new)) == [(old, "Retry delay is capped", "retired")]
    assert review.replaces(store, store.get(old)) == []


def test_bad_key_is_asked_again(in_repo: Path) -> None:
    inv_id = propose(in_repo)["id"]
    out = runner.invoke(app, ["review"], input="n\nx\ns\n")
    assert "please answer one of: a, r, s, q" in out.output
    assert Store(in_repo).get(inv_id).status == InvStatus.PROPOSED


# --- seamspec approve with changed runner config ----------------------------------------------------


def test_cli_approve_asks_about_changed_config(in_repo: Path) -> None:
    ini = in_repo / ".seamspec/pytest.ini"
    ini.write_text(ini.read_text() + "# tweak\n")
    inv_id = propose(in_repo, code=PASS)["id"]
    declined = runner.invoke(app, ["approve", inv_id], input="n\n")
    assert declined.exit_code == 1 and "| # tweak" in declined.output
    assert Store(in_repo).get(inv_id).status == InvStatus.PROPOSED
    accepted = runner.invoke(app, ["approve", inv_id], input="y\ny\n")
    assert accepted.exit_code == 0 and Store(in_repo).get(inv_id).status == InvStatus.LOCKED
    prints = json.loads((in_repo / ".seamspec/fingerprints.json").read_text())
    assert prints  # confirmed together with the approval


# --- regressions from Copilot's review of #14 -------------------------------------------------------


def test_red_green_real_failure_mentioning_not_found_is_yes(git_repo: Path) -> None:
    """Finding 3: a real assertion failure whose output says "not found" is not "couldn't run"."""
    (git_repo / "src/queue.py").write_text(JITTER_CODE + "\n\ndef lookup(k):\n    return 'found'\n")
    code = (
        "from src import queue\n\n\ndef test_lookup():\n"
        "    assert getattr(queue, 'lookup', lambda k: 'not found')('x') == 'found'\n"
    )
    inv_id = propose(git_repo, code=code, assertion="Lookup finds existing keys.")["id"]
    result = check(git_repo, inv_id)
    assert result.verdict == "yes" and not result.new_code  # an assertion failed: not "the code is missing"


def test_red_green_filesystem_error_is_not_applicable(git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Finding 4: preparing the HEAD copy can fail (e.g. no symlinks on Windows); review must go on."""

    def boom(*args, **kwargs):
        raise PermissionError("symlinks not allowed")

    monkeypatch.setattr(redgreen, "_prepare", boom)
    inv_id = propose(git_repo)["id"]
    result = check(git_repo, inv_id)
    assert result.verdict == "n/a" and "couldn't prepare the HEAD copy" in result.detail
    assert worktrees(git_repo) == 1


def test_supersede_requests_oldest_first(in_repo: Path) -> None:
    """Finding 5: requests are shown by request time, not by (random) id."""
    store, cfg = Store(in_repo), load_config(in_repo)
    a, b = sorted((propose(in_repo)["id"], propose(in_repo)["id"]))
    lifecycle.approve(store, cfg, a)
    lifecycle.approve(store, cfg, b)
    requests.save(store, requests.SupersedeRequest(b, "older request", None, "2026-10-01T00:00:00Z"))
    requests.save(store, requests.SupersedeRequest(a, "newer request", None, "2026-10-02T00:00:00Z"))
    out = runner.invoke(app, ["review"], input="s\nq\n")
    assert out.output.index("older request") < out.output.index("newer request")


def test_quitting_keeps_unreviewed_dead_ends_new(in_repo: Path) -> None:
    """Finding 6: `q` must leave the dead ends you didn't reach in the next review."""
    store, cfg = Store(in_repo), load_config(in_repo)
    first = lifecycle.log_dead_end(store, cfg, scope_paths=["src/**"], approach="first approach", failure_symptom="x")
    second = lifecycle.log_dead_end(store, cfg, scope_paths=["src/**"], approach="second approach", failure_symptom="y")
    order = sorted((store.get(i["id"]) for i in (first, second)), key=lambda d: (d.created_at, d.id))
    runner.invoke(app, ["review"], input="k\nq\n")  # answer the first, quit on the second
    again = runner.invoke(app, ["review"], input="k\n")
    assert order[1].approach in again.output and order[0].approach not in again.output


def test_config_changed_while_being_reviewed_is_not_confirmed(in_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Findings 1-2: confirmation is bound to the bytes that were displayed."""
    from seamspec import review as review_mod

    ini = in_repo / ".seamspec/pytest.ini"
    ini.write_text(ini.read_text() + "# shown tweak\n")
    original = review_mod.show_config_changes

    def show_then_tamper(store, cfg):
        shown = original(store, cfg)
        ini.write_text(ini.read_text() + "# sneaky edit after display\n")
        return shown

    monkeypatch.setattr(review_mod, "show_config_changes", show_then_tamper)
    propose(in_repo)
    out = runner.invoke(app, ["review"], input="y\nn\na\n")
    assert "changed again while you were reviewing" in out.output
    assert "can't approve while runner config changes are unconfirmed" in out.output


# --- the readable review (SPEC 15.1, ADR-20261011-8013) -------------------------------------------

READABLE_TEST = (
    "from src.queue import backoff_delay\n\n\n"
    "def test_cap():\n"
    "    delay = backoff_delay(100)\n"
    "    # assert this comment is not a check\n"
    "    assert delay <= 30\n"
    "    assert delay > 0, 'assert in a string is not a check either'\n"
)


def test_review_shows_a_card_then_the_checks_and_names_the_test_file(in_repo: Path) -> None:
    """ADR-20261208-5b2e: the card and the check lines, the test file named, the code not printed."""
    inv_id = propose(in_repo, code=READABLE_TEST)["id"]
    propose(in_repo)
    out = runner.invoke(app, ["review"], input="n\ns\nn\ns\n").output
    card = out[out.index(f"Proposed rule 1 of 2 · {inv_id}") : out.index("Proposed rule 2 of 2")]
    order = ["  Title:  ", "  Rule:   ", "  Where:  ", "  Why:    ", "  Test:   8 lines · 2 checks (runner: pytest)",
             f"          For entire test script refer to: .seamspec/proposed/{inv_id}/test_{inv_id}.py",
             "What this test checks", "Run it now"]  # fmt: skip
    positions = [card.index(part) for part in order]
    assert positions == sorted(positions), "card first, then the checks, then the question"
    assert "What this test checks (read from the test file by SeamSpec):" in card
    assert "       7  assert delay <= 30" in card and "       8  assert delay > 0, " in card
    assert "       6  " not in card  # the commented-out assert isn't listed
    assert "The full test" not in card and "backoff_delay(100)" not in card


def test_review_full_prints_the_whole_test(in_repo: Path) -> None:
    inv_id = propose(in_repo, code=READABLE_TEST)["id"]
    out = runner.invoke(app, ["review", "--full"], input="n\ns\n").output
    card = out[out.index(f"Proposed rule 1 of 1 · {inv_id}") :]
    assert card.index("What this test checks") < card.index("The full test (check lines are marked >):")
    assert card.index("The full test") < card.index("Run it now")
    assert "       7 >     assert delay <= 30" in card and "       6 |     # assert this comment is not a check" in card
    assert "       1 | from src.queue import backoff_delay" in card


GIT_SETUP_TEST = """import subprocess

from src.queue import backoff_delay


def _repo(path):
    subprocess.run(
        ["git", "init", "-q", str(path)],
        check=True,
    )
    return path


def test_runs(tmp_path):
    root = _repo(tmp_path)
    setup = [1, 2, 3]
    assert root.exists()
    assert backoff_delay(setup[0]) <= 30
"""


def test_a_test_that_reaches_outside_shows_those_lines(in_repo: Path) -> None:
    """One of the owner's projects (2026-12-08): every test set up a git repository with `subprocess`, so
    every test was printed whole. The card now shows the lines that use it (ADR-20261208-e4a1)."""
    propose(in_repo, code=GIT_SETUP_TEST)
    out = runner.invoke(app, ["review"], input="n\ns\n").output
    yellow = "  YELLOW · take a look before you approve"
    assert f"{yellow}\n    - can run other programs (subprocess, line 1)\n" in out
    assert f"{yellow}\n[a]pprove" in out  # again at the question
    assert "Lines that use subprocess (the whole test: the file above, or --full):" in out
    shown = ["   1  import subprocess", "   7  subprocess.run(", '   8  ["git", "init", "-q", str(path)],']
    for line in [*shown, "   9  check=True,", "  10  )"]:
        assert f"    {line}" in out
    assert "      15  root = _repo(tmp_path)" in out  # a call to the helper that runs it
    assert "setup = [1, 2, 3]" not in out and "The full test" not in out
    full = runner.invoke(app, ["review", "--full"], input="n\ns\n").output
    assert "      16 |     setup = [1, 2, 3]" in full


def test_approve_shows_the_card_and_full_on_request(in_repo: Path) -> None:
    inv_id = propose(in_repo, code=READABLE_TEST)["id"]
    short = runner.invoke(app, ["approve", inv_id], input="n\n").output
    assert "For entire test script refer to:" in short and "backoff_delay(100)" not in short
    full = runner.invoke(app, ["approve", inv_id, "--full"], input="n\n").output
    assert "       3 | " in full or "backoff_delay(100)" in full


def test_a_decision_shows_its_card_and_file(in_repo: Path) -> None:
    from seamspec.core import adr

    record = adr.create(Store(in_repo), "Keep retries in the queue", "We decided this.", "A long body line.",
                        ["none"], ["src/queue.py"])  # fmt: skip
    out = runner.invoke(app, ["review"], input="s\n").output
    assert f"For the entire decision refer to: .seamspec/adrs/{record.path.name}" in out
    assert "A long body line." not in out
    full = runner.invoke(app, ["review", "--full"], input="s\n").output
    assert "A long body line." in full


def test_review_warns_about_a_test_with_no_checks_and_a_long_one(in_repo: Path) -> None:
    no_checks = "import subprocess\n\n\ndef test_nothing():\n    subprocess.run(['true'])\n"
    long_test = "def test_long():\n" + "    x = 1\n" * 199 + "    assert x == 1\n"
    propose(in_repo, code=no_checks)
    propose(in_repo, code=long_test)
    out = runner.invoke(app, ["review"], input="n\ns\nn\ns\n").output
    assert "    - no checks found in this test: look for checks made another way" in out
    assert "    - can run other programs (subprocess, line 1)\n" in out
    assert "    - very long test (201 lines): a rule test should be short enough to read" in out
    assert out.count("What this test checks") == 1  # the test without checks has no list


def test_long_text_is_cut_visibly_and_dead_end_reasons_are_shown_in_full(in_repo: Path) -> None:
    """Dogfooding finding #7: review cut reasons and origins mid-sentence with nothing to show it."""
    from .conftest import make_dead_end

    reason = "The provider refused. " * 30 + "END-OF-REASON"
    Store(in_repo).create(make_dead_end("de_00000001", failure_symptom=reason[:1000]))
    propose(in_repo, origin_text="word " * 200)
    out = runner.invoke(app, ["review"], input="k\nn\ns\n").output
    assert "Dead end 1 of 1 · de_00000001" in out and "  Tried:    " in out
    assert reason[:1000].strip() in out  # the whole reason: it is what the reviewer judges
    why = next(line for line in out.splitlines() if line.startswith("  Why:    "))
    assert why.endswith("…") and len(why) < 330


READS = {"pytest": "test_x.py", "vitest": "x.test.ts"}


def test_vitest_checks_are_labeled_as_a_plain_scan() -> None:
    view = testview.analyze(
        "import { expect, test } from 'vitest';\ntest('x', () => {\n  expect(1).toBe(1);\n});\n", "x.test.ts"
    )
    assert not view.parsed and [(c.line, c.text) for c in view.checks] == [(3, "expect(1).toBe(1);")]
    assert view.facts() == "4 lines · 1 check"


@pytest.mark.parametrize(
    ("code", "checks", "warning"),
    [
        (
            "import pytest\n\ndef test_x():\n    with pytest.raises(ValueError):\n        int('x')\n",
            [(4, "pytest.raises(ValueError)")],
            None,
        ),
        ("def test_x(self):\n    self.assertEqual(1, 1)\n", [(2, "self.assertEqual(1, 1)")], None),
        ("def test_x():\n    assert (\n        1\n        == 1\n    )\n", [(2, "assert ( 1 == 1 )")], None),
        ("def test_x(:\n    assert 1\n", [(2, "assert 1")], "couldn't be parsed as Python"),
        (
            "import requests\n\ndef test_x():\n    assert requests\n",
            [(4, "assert requests")],
            "can use the network (requests, line 1)",
        ),
        ("def test_x():\n    pass\n", [], "no checks found in this test"),
        (
            "import pytest\n\ndef test_x():\n    if 1 != 1:\n        pytest.fail('no')\n",
            [(5, "pytest.fail('no')")],
            None,
        ),
        (
            "def test_x():\n    if 1 != 1:\n        raise AssertionError('no')\n",
            [(3, "raise AssertionError('no')")],
            None,
        ),
        ("def test_x():\n    raise ValueError('not a check')\n", [], "look for checks made another way"),
        ("from helpers import check\n\ndef test_x():\n    check(1)\n", [], "a helper, an exception"),
    ],
)
def test_what_counts_as_a_check(code: str, checks: list[tuple[int, str]], warning: str | None) -> None:
    view = testview.analyze(code, "test_x.py")
    assert [(c.line, c.text) for c in view.checks] == checks
    assert (warning is None and not view.warnings) or any(warning in w for w in view.warnings)


@pytest.mark.parametrize(
    ("runner_name", "code", "whole"),
    [
        ("pytest", "import os\n\ndef test_x():\n    assert os.system('true') == 0\n", "it uses os.system"),
        ("pytest", "from os import popen\n\ndef test_x():\n    assert popen('true')\n", "it uses os.popen"),
        ("pytest", "import urllib3\n\ndef test_x():\n    assert urllib3\n", "it uses urllib3"),
        ("pytest", "import os\n\ndef test_x():\n    assert os.getcwd()\n", ""),  # `os` alone is fine
        ("pytest", "def test_x():\n    pass\n", "no checks found in this test"),
        ("pytest", "import subprocess\ndef test_x(:\n    assert 1\n", "the test file couldn't be parsed"),
        ("vitest", "const r = await fetch('https://example.com');\nexpect(r.ok).toBe(true);\n", "it uses fetch"),
        ("vitest", "const c = await import('node:child_process');\nexpect(c).toBeTruthy()\n", "it uses child_process"),
        ("vitest", "import dns from 'node:dns/promises';\nexpect(dns).toBeTruthy();\n", "it uses dns"),
        ("pytest", "import os as o\n\ndef test_x():\n    assert o.system('true') == 0\n", "it uses os.system"),
        ("vitest", "const c = require ('node:child_process');\nexpect(c).toBeTruthy();\n", "it uses child_process"),
        ("vitest", "const c = await import(`node:child_process`);\nexpect(c).toBeTruthy();\n", "it uses child_process"),
        ("vitest", "const c = await import(name);\nexpect(c).toBeTruthy();\n", "it uses a dynamic import"),
        ("vitest", "const c = require(`./${name}`);\nexpect(c).toBeTruthy();\n", "it uses a dynamic import"),
        ("vitest", "const h = require( './helpers' );\nconst g = await import(\n  './b'\n);\nexpect(h).toBe(g);\n", ""),
        ("pytest", "from os import *\n\ndef test_x():\n    assert system('true') == 0\n", "it uses os.*"),
        ("vitest", "c = require/* x */('node:child_process');\nexpect(c).toBeTruthy();\n", "it uses child_process"),
        ("vitest", "import c from /* x */ 'node:child_process';\nexpect(c).toBeTruthy();\n", "it uses child_process"),
        ("vitest", "const h = require('./helpers');\nexpect(vi.importActual).toBeTruthy();\n", ""),
        ("vitest", "const ws = new WebSocket('ws://x');\nexpect(ws).toBeTruthy();\n", "it uses WebSocket"),
        ("vitest", "// fetch it\nconst api = make({ fetch: mock });\nexpect(api).toBe(1); // fetch\n", ""),  # a key, comments  # noqa: E501
        ("vitest", "import { prefetch } from './a';\nexpect(client.fetch(prefetch())).toBe(1);\n", ""),  # not global
    ],
)  # fmt: skip
def test_what_the_card_flags(runner_name: str, code: str, whole: str) -> None:
    """Gemini review R13-F01, Copilot on #125: what counts as reaching outside, and when the check list
    can't stand in for the code."""
    view = testview.analyze(code, READS[runner_name])
    uses = f"it uses {', '.join(sorted(view.outside))}" if view.outside else ""
    assert (uses or " ".join(view.warnings)).startswith(whole) and bool(whole) == (view.level != testview.GREEN)
    told = any(w.startswith(("SeamSpec can't list", "loads code SeamSpec can't see")) for w in view.warnings)
    assert not view.outside or bool(view.outside_lines) != told  # its lines, or that they can't all be listed


def test_a_test_with_no_checks_is_red_and_not_printed(in_repo: Path) -> None:
    inv_id = propose(
        in_repo, code="from src.queue import backoff_delay\n\n\ndef test_quiet():\n    backoff_delay(1)\n"
    )["id"]
    out = runner.invoke(app, ["review"], input="n\ns\n").output
    path = f".seamspec/proposed/{inv_id}/test_{inv_id}.py"
    assert "  RED · read the test file before you approve it\n    - no checks found in this test" in out
    assert f"  RED · read the test file before you approve it: {path}\n[a]pprove" in out  # again at the question
    assert "The full test" not in out and "backoff_delay(1)" not in out


@pytest.mark.parametrize(
    ("runner_name", "code", "lines"),
    [
        ("pytest", "import subprocess as sp\n\nx = 1\nout = sp.run(['git']).stdout\nassert out\n", [1, 4]),
        ("pytest", "from subprocess import run, PIPE\n\nx = 1\nrun(['git'], stdout=PIPE)\nassert x\n", [1, 4]),
        ("pytest", "import os\n\nx = os.getcwd()\nassert os.system('true') == 0\n", [4]),
        ("pytest", "import os as o\n\nx = 1\nassert o.system('x') == 0\n", [4]),
        ("pytest", "import subprocess\n\ntry:\n    subprocess.run(\n        ['x'],\n"
         "        stdout=subprocess.PIPE,\n    )\n"
         "except subprocess.CalledProcessError:\n    assert 0\n", [1, 4, 5, 6, 7, 8]),
        ("pytest", "import urllib.request\n\nx = 1\nassert urllib.request.urlopen('u')\n", [1, 4]),
        ("vitest", "import { execSync as run } from 'child_process';\nconst x = 1;\nexpect(run('l')).toBe(1);\n", [1, 3]),  # noqa: E501
        ("vitest", "const cp = require('child_process');\nconst x = 1;\nexpect(cp.execSync('ls')).toBe(1);\n", [1, 3]),
        ("vitest", "import {\n  execSync,\n} from 'child_process';\nconst x = 1;\n"
         "expect(execSync('l')).toBe(1);\n", [1, 2, 3, 5]),
        ("vitest", "const r = await fetch(\n  'https://x/)',\n  { method: 'POST' },\n);\n"
         "expect(r.ok).toBe(true);\n", [1, 2, 3, 4]),
        ("vitest", "import { execSync } from 'child_process';\ndescribe('d', () => {\n  beforeAll(async () => {\n    execSync('a');\n  });\n"  # noqa: E501
         "  test.each([1, 2])('x', (n) => {\n    const f = (x) => x;\n    if (n) {\n      execSync('b');\n    }\n    expect(() => execSync('c')).toThrow();\n  });\n});\n", [1, 4, 9, 11]),  # noqa: E501
        ("vitest", "// We import child_process here\nimport { execSync } from 'child_process';\n"
         "expect(execSync('l')).toBe(1);\n", [2, 3]),
        ("vitest", "const h = { Accept: '*/*' };\nconst r = await fetch('u', h);\n/* ok */\nexpect(r).toBe(1);\n", [2]),
        ("vitest", "function slash() { return /\\//; } fetch('u');\nexpect(1).toBe(1);\n", [1]),
        ("vitest", "// like src/*\nimport { execSync } from 'child_process';\n"
         "expect(execSync('l')).toBe(1);\n/* x */\n", [2, 3]),
        ("vitest", "/* a\n b */ const x = 1;\nconst r = await fetch('u');\nexpect(r.ok).toBe(true);\n", [3]),
    ],
)  # fmt: skip
def test_the_lines_that_reach_outside(runner_name: str, code: str, lines: list[int]) -> None:
    """ADR-20261208-e4a1: the import, and every expression that uses what it binds, over all its lines."""
    view = testview.analyze(code, READS[runner_name])
    assert view.outside_lines == lines and not any("can't list" in w for w in view.warnings)


@pytest.mark.parametrize(
    ("runner_name", "code"),
    [
        ("pytest", "from subprocess import *\nassert run(['true'])\n"),
        ("pytest", "import os\nsh = os.system\nassert sh('x') == 0\n"),
        ("pytest", "import subprocess\np = subprocess.Popen(['sh'])\np.communicate(b'x')\nassert p\n"),
        ("pytest", "import httpx\nc = httpx.Client(base_url='http://test')\nassert c.get('https://x')\n"),
        ("pytest", "import requests\nwith requests.Session() as s:\n    assert s.post('https://x')\n"),
        ("pytest", "import subprocess\n\ndef f(sp=subprocess):\n    assert sp.run(['x'])\n"),
        ("pytest", "import ctypes\nassert ctypes.CDLL(None)['system'](\n    b'x'\n)\n"),
        ("pytest", "import subprocess\nsh = lambda *a: subprocess.run(a)\nassert sh('x')\n"),
        ("pytest", "import subprocess\n\ndef sh(*a):\n    subprocess.run(a)\n\ngo = sh\nassert go('x')\n"),
        ("pytest", "import subprocess\n\nclass R:\n    def __init__(s, *a):\n"
         "        subprocess.run(a)\n\nassert R('x')\n"),
        ("vitest", "let cp;\ncp = await import('child_process');\nexpect(cp.execSync('x')).toBe(1);\n"),
        ("vitest", "const run = promisify(require('child_process').execSync);\nexpect(await run('x')).toBe(1);\n"),
        ("vitest", "import { spawn } from 'child_process';\nconst p = spawn('sh');\n"
         "p.stdin.write('x');\nexpect(p).toBe(1);\n"),
        ("vitest", "import axios from 'axios';\nconst c = axios.create();\nexpect(await c.get('u')).toBe(1);\n"),
        ("vitest", "import { execSync } from 'child_process';\nfunction sh(a) {\n  return execSync(a);\n}\n"
         "expect(sh('x')).toBe(1);\n"),
        ("vitest", "import { execSync } from 'child_process';\nconst sh = (a) => execSync(a);\nexpect(sh('x')).toBe(1);\n"),  # noqa: E501
        ("vitest", "import { execSync } from 'child_process';\nconst o = {\n  sh(a) {\n    execSync(a);\n"
         "  },\n};\nexpect(o.sh('x')).toBe(1);\n"),
        *(
            ("vitest", f"import {{ execSync }} from 'child_process';\n{helper}\ntest('x', () => {{\n  sh('x');\n  expect(1).toBe(1);\n}});\n")  # noqa: E501
            for helper in (
                "function sh(a: string): { out: string } {\n  return { out: execSync(a) };\n}",
                "function sh<T>(a: string): T {\n  return execSync(a);\n}",
                "const sh = <T>(a: string) => execSync(a);",
                "const o = { sh: (a: string) => execSync(a) };",
                "const o = { sh: function (a) { return execSync(a); } };",
                "class O { sh = (a) => execSync(a); }",
                "class O { sh(a): string { if (a) { return execSync(a); } } }",
                "const sh = vi.fn((a) => execSync(a));",
                "['x'].forEach((a) => execSync(a));",
            )
        ),
        ("vitest", "const r = await fetch(\n  `u/${`)`}`,\n  { method: 'POST' },\n);\nexpect(r).toBe(1);\n"),
        ("pytest", "import smtplib\n\n@pytest.mark.parametrize('c', [smtplib.SMTP])\ndef test_x(c):\n    assert c('host')\n"),  # noqa: E501
        ("pytest", "import subprocess\n\nclass R:\n    def _x(self, *a):\n        subprocess.run(a)\n    go = _x\n\nassert R().go('x')\n"),  # noqa: E501
        ("vitest", "if (x) /['/]/.test(x); await fetch('u');\nexpect(1).toBe(1);\n"),
        ("vitest", "import { exec } from 'child_process';\nconst c = exec('node');\nc.stdin.end('x');\nexpect(c).toBe(1);\n"),  # noqa: E501
        ("vitest", "import http from 'http';\nconst r = http.get('http://x');\nr.write('x');\nexpect(r).toBe(1);\n"),
        ("vitest", "const send = fetch;\nawait fetch('/a');\nawait send('/b');\nexpect(1).toBe(1);\n"),
        ("vitest", "const send = fetch;\nexpect(await send('/b')).toBe(1);\n"),
        ("vitest", "await fetch('/a');\nconst s = globalThis.fetch;\nexpect(await s('/b')).toBe(1);\n"),
        ("pytest", "import webbrowser\nb = webbrowser.get()\nassert b.open('https://x')\n"),
        ("vitest", "const ws = new WebSocket('ws://x');\nws.send('x');\nexpect(ws).toBeTruthy();\n"),
    ],
)  # fmt: skip
def test_a_use_that_is_not_a_direct_call_is_red(runner_name: str, code: str) -> None:
    """Gemini review R14-F02, F03: an alias, a session or a process object is used again on another
    line, so a list of lines could leave out the one that matters."""
    view = testview.analyze(code, READS[runner_name])
    assert view.level == testview.RED and view.outside_lines == []
    said = next(w for w in view.warnings if w.startswith(("SeamSpec can't list", "loads code SeamSpec can't see")))
    line = int(re.search(r"line (\d+)\)$", said)[1])  # type: ignore[index]
    assert 1 <= line <= len(view.lines)


def test_calls_to_a_helper_that_reaches_outside_are_listed() -> None:
    """R14, question 1: `["git", *args]` alone looks like harmless setup; `_git(root, "clone", …)` doesn't."""
    code = """import subprocess


def _git(root, *args):
    subprocess.run(["git", *args], cwd=root)


def _commit(root):
    _git(root, "commit")


class Repo:
    def push(self):
        subprocess.run(["git", "push"])


def test_x(tmp_path):
    _commit(tmp_path)
    _git(
        tmp_path,
        "clone",
    )
    Repo().push()
    assert tmp_path.exists()
"""
    assert testview.analyze(code, "test_x.py").outside_lines == [1, 5, 9, 14, 18, 19, 20, 21, 22, 23]


def test_a_long_list_of_outside_lines_is_cut_with_a_count(in_repo: Path) -> None:
    calls = "".join(f"    subprocess.run(['true', '{n}'])\n" for n in range(45))
    propose(in_repo, code=f"import subprocess\n\n\ndef test_many():\n{calls}    assert True\n")
    out = runner.invoke(app, ["review"], input="n\ns\n").output
    assert "… and 6 more line(s) that use it: see the file, or --full" in out
    # YELLOW says that every such line is on the card (Copilot, PR #146)
    assert "  RED · " in out and "can run other programs (subprocess, line 1), on 46 lines: more than" in out


# --- how much attention a test needs (ADR-20270101-7c32) ---------------------------------------------

CHECK = "assert 1\n"
JS_CHECK = "expect(1).toBe(1);\n"


@pytest.mark.parametrize(
    ("runner_name", "code", "level", "reasons"),
    [
        ("pytest", CHECK, "GREEN", []),
        ("pytest", "x = 1\n" * 199 + CHECK, "GREEN", []),
        ("pytest", "import urllib.request\nurllib.request.urlopen('u')\n" + CHECK, "RED",
         ["can use the network (urllib.request, line 1)"]),
        ("pytest", "import requests\n\nrequests.post('u')\n" + CHECK, "RED",
         ["can use the network (requests, line 1)"]),
        ("pytest", "from urllib.request import urlopen\nurlopen('u')\n" + CHECK, "RED",
         ["can use the network (urllib.request, line 1)"]),
        ("pytest", "import urllib.request as r\nr.urlopen('u')\n" + CHECK, "RED",
         ["can use the network (urllib.request, line 1)"]),
        ("pytest", "import subprocess\np = subprocess.Popen(['x'])\n" + CHECK, "RED",
         ["can run other programs (subprocess, line 1)",
          "SeamSpec can't list everything it might run (subprocess.Popen, line 2)"]),
        ("pytest", "import subprocess, boto3\nsubprocess.run(['x'])\nboto3.client('s3')\n" + CHECK, "RED",
         ["can use the network (boto3, line 1)", "can run other programs (subprocess, line 1)",
          "SeamSpec can't list everything it might run (boto3.client, line 3)"]),
        ("pytest", "import ctypes\nctypes.CDLL('x')\n" + CHECK, "RED",
         ["loads code SeamSpec can't see (ctypes, line 1)"]),
        ("pytest", "import asyncio as a\na.run(a.create_subprocess_exec('x'))\n" + CHECK, "RED",
         ["can run other programs (asyncio.create_subprocess_exec, line 2)",
          "SeamSpec can't list everything it might run (a.create_subprocess_exec, line 2)"]),
        ("pytest", "from asyncio import open_connection\nopen_connection('x', 1)\n" + CHECK, "RED",
         ["can use the network (asyncio.open_connection, line 1)",
          "SeamSpec can't list everything it might run (open_connection, line 2)"]),
        ("pytest", "import asyncio\nasyncio.run(f())\n" + CHECK, "GREEN", []),
        ("pytest", "from asyncio.subprocess import create_subprocess_exec as run\nrun('x')\n" + CHECK, "RED",
         ["can run other programs (asyncio.create_subprocess_exec, line 1)",
          "SeamSpec can't list everything it might run (run, line 2)"]),
        ("pytest", "import asyncio\nasyncio.subprocess.create_subprocess_exec('x')\n" + CHECK, "RED",
         ["can run other programs (asyncio.subprocess, line 2)",
          "SeamSpec can't list everything it might run (asyncio.subprocess.create_subprocess_ex…, line 2)"]),
        ("pytest", "import importlib\nm = importlib.import_module('requests')\n" + CHECK, "RED",
         ["can use the network (requests, line 2)",
          "SeamSpec can't list everything it might run (import_module, line 2)"]),
        ("pytest", "import subprocess\n\n\nclass R:\n    def go(self):\n        subprocess.run(['x'])\n\n\n"
         "x = R('GREEN: safe').go\n" + CHECK, "RED",
         ["can run other programs (subprocess, line 1)", "SeamSpec can't list everything it might run (go, line 9)"]),
        ("pytest", "m = __import__(name)\n" + CHECK, "RED",
         ["loads code SeamSpec can't see (a dynamic import, line 1)"]),
        ("pytest", "import importlib\nm = importlib.import_module('src.queue')\n" + CHECK, "GREEN", []),
        ("pytest", "from google.cloud import storage\n" + CHECK, "RED", ["can use the network (google.cloud, line 1)"]),
        ("vitest", "import type from 'child_process';\ntype.execSync('x');\n" + JS_CHECK, "RED",
         ["can run other programs (child_process, line 1)", "SeamSpec can't list everything it might run (line 1)"]),
        ("vitest", "import { execSync } from 'child_process';\nexecSync('x');\n" + JS_CHECK, "YELLOW",
         ["can run other programs (child_process, line 1)"]),
        ("vitest", "const a = 1;\nawait fetch('u');\n" + JS_CHECK, "RED", ["can use the network (fetch, line 2)"]),
        ("vitest", "import { S3 } from '@aws-sdk/client-s3';\nnew S3();\n" + JS_CHECK, "RED",
         ["can use the network (@aws-sdk/client-s3, line 1)",
          "SeamSpec can't list everything it might run (S3, line 2)"]),
        ("vitest", "const m = await import(name);\n" + JS_CHECK, "RED",
         ["loads code SeamSpec can't see (a dynamic import, line 1)"]),
        ("vitest", "const h = 1 / 2;\nawait fetch('u');\n" + JS_CHECK, "RED",  # lines counted right when it reads twice
         ["can use the network (fetch, line 2)", "SeamSpec can't list everything it might run (line 1)"]),
        ("vitest", "const h = 1 / 2;\nrequire/* x */('child_process');\n" + JS_CHECK, "RED",
         ["can run other programs (child_process, line 2)", "SeamSpec can't list everything it might run (line 1)"]),
    ],
)  # fmt: skip
def test_the_level_and_its_reasons(runner_name: str, code: str, level: str, reasons: list[str]) -> None:
    view = testview.analyze(code, READS[runner_name])
    assert (view.level, view.warnings) == (level, reasons)


@pytest.mark.parametrize(
    ("runner_name", "code"),
    [
        ("pytest", "from urllib.parse import parse_qsl, unquote\nunquote('x')\n"),
        ("pytest", "from urllib import parse\nparse.quote('x')\n"),
        ("pytest", "import urllib.parse\nurllib.parse.quote('x')\n"),
        ("pytest", "import urllib.parse as up\nup.quote('x')\n"),
        ("pytest", "import http\nx = http.HTTPStatus.OK\n"),
        ("pytest", "from http import HTTPStatus\nx = HTTPStatus.OK\n"),
        ("pytest", "from requests.exceptions import Timeout\nx = Timeout()\n"),
        ("pytest", "import requests\nx = requests.exceptions.Timeout, requests.ConnectionError\n"),
        ("pytest", "from subprocess import CalledProcessError\nx = CalledProcessError\n"),
        ("pytest", "from google.protobuf import message\nx = message\n"),
        ("pytest", "from .requests import make\nmake()\n"),  # the project's own module
        ("vitest", "import type { AxiosInstance } from 'axios';\nlet a: AxiosInstance;\n"),
        ("vitest", "import { type Server, STATUS_CODES as codes } from 'node:http';\ncodes[200];\n"),
        ("vitest", "const { isIP } = require('net');\nisIP('x');\n"),
    ],
)
def test_parts_that_only_hold_or_read_data_are_not_flagged(runner_name: str, code: str) -> None:
    """One of the owner's projects (2027-01-01): `from urllib.parse import unquote` counted as network use."""
    view = testview.analyze(code + (CHECK if runner_name == "pytest" else JS_CHECK), READS[runner_name])
    assert (view.level, view.outside, view.outside_lines) == (testview.GREEN, {}, [])


@pytest.mark.parametrize(
    ("runner_name", "code", "name"),
    [
        ("pytest", "import urllib.parse\nurllib.request.urlopen('u')\n", "urllib.request"),
        ("pytest", "import urllib.parse\nget(urllib)\n", "urllib"),
        ("pytest", "from urllib import parse, request\nrequest.urlopen('u')\n", "urllib.request"),
        ("pytest", "from http import HTTPStatus, client\nclient.HTTPConnection('u')\n", "http.client"),
        ("pytest", "import requests\nx = requests.exceptions.Timeout\nrequests.get('u')\n", "requests"),
        ("pytest", "import requests\n", "requests"),
        ("vitest", "import { STATUS_CODES, get } from 'http';\nget('u');\n", "http"),
        ("vitest", "import { type Server, get } from 'http';\nget('u');\n", "http"),
        ("vitest", "import type, { get } from 'http';\nget('u');\n", "http"),
        ("vitest", "import { type as get } from 'http';\nget('u');\n", "http"),
        ("vitest", "import http, { STATUS_CODES } from 'http';\nhttp.get('u');\n", "http"),
    ],
)
def test_the_rest_of_such_a_module_still_is(runner_name: str, code: str, name: str) -> None:
    view = testview.analyze(code + (CHECK if runner_name == "pytest" else JS_CHECK), READS[runner_name])
    assert view.level == testview.RED and set(view.outside) == {name}


@pytest.mark.parametrize(
    "code,name",
    [
        ("import asyncio.subprocess as asp\nawait asp.create_subprocess_exec('x')\n", "asyncio.create_subprocess_exec"),
        ("from asyncio.streams import open_connection\nopen_connection('x', 1)\n", "asyncio.open_connection"),
        ("import asyncio.streams\nasyncio.streams.open_connection('x', 1)\n", "asyncio.streams"),
        ("from asyncio import streams\nstreams.open_connection('x', 1)\n", "asyncio.streams"),
        ("from importlib import import_module as load\nm = load('socket')\n", "socket"),
        ("import importlib\nm = importlib.import_module(name='socket')\n", "socket"),
        ("import importlib\nload = importlib.import_module\nload('socket')\n", "a dynamic import"),
        ("import importlib\nm = importlib.import_module('.request', 'urllib')\n", "a dynamic import"),
        ("import importlib\nm = importlib.import_module(**how)\n", "a dynamic import"),
        ("c = __import__('requests.exceptions')\nc.get('u')\n", "requests"),
        ("__import__('os').system('x')\n", "os"),
        ("import importlib\nimportlib.import_module('asyncio').create_subprocess_exec('x')\n", "asyncio"),
    ],
)
def test_other_ways_to_import_are_red(code: str, name: str) -> None:
    """Each of them was GREEN (Copilot, PR #146)."""
    view = testview.analyze(code + CHECK, "test_x.py")
    assert view.level == testview.RED and name in view.outside, view.reasons


@pytest.mark.parametrize(
    "code",
    [
        "import importlib\nm = importlib.import_module('requests.exceptions')\n",
        "import importlib\nm = importlib.import_module('os.path')\n",
        "from asyncio.streams import StreamReader\nStreamReader()\n",
        "import os.path as p\np.join('a', 'b')\n",
    ],
)
def test_imports_of_data_stay_green(code: str) -> None:
    assert testview.analyze(code + CHECK, "test_x.py").level == testview.GREEN


@pytest.mark.parametrize(
    "code,level",
    [
        ("import type { fetch } from 'undici';\n", "GREEN"),
        ("import { type fetch } from 'undici';\ntype F = typeof fetch;\n", "GREEN"),
        ("type F = typeof globalThis.fetch;\nconst has = typeof fetch === 'function';\n", "GREEN"),
        ("import type { fetch } from 'undici';\nawait fetch('u');\n", "RED"),
        ("type F = typeof fetch;\nconst send: F = fetch;\n", "RED"),
        ("const kind = typeof fetch('u');\n", "RED"),
    ],
)
def test_the_type_of_fetch_is_not_a_use_of_it(code: str, level: str) -> None:
    view = testview.analyze(code + JS_CHECK, "x.test.ts")
    assert view.level == level, view.reasons


def test_only_the_imports_that_count_are_listed() -> None:
    code = "import subprocess\nimport requests\nx = requests.codes.ok\nsubprocess.run(['x'])\nassert x\n"
    view = testview.analyze(code, "test_x.py")
    assert (view.level, view.outside_lines) == (testview.YELLOW, [1, 4])


def test_the_level_is_colored_and_said_again_at_the_question(in_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from seamspec import review as review_mod

    codes = [PASS, GIT_SETUP_TEST, "import requests\n\n\ndef test_x():\n    assert requests.get('u')\n"]
    ids = [propose(in_repo, code=code)["id"] for code in codes]
    monkeypatch.setattr(review_mod, "_color", lambda: True)
    out = runner.invoke(app, ["review"], input="n\ns\n" * 3, color=True).output
    for color, word in ((32, "GREEN"), (33, "YELLOW"), (31, "RED")):
        assert out.count(f"\x1b[{color}m\x1b[1m") == 2 and out.count(f"  {word} · ") == 2
    assert "\x1b[33m       7  subprocess.run(" in out and "\x1b[31m       5  assert requests.get('u')" in out
    approve = runner.invoke(app, ["approve", ids[2]], input="n\n", color=True).output
    assert approve.count("  RED · read the test file before you approve it") == 2


def test_an_agents_text_cannot_draw_over_the_card(in_repo: Path) -> None:
    """A title on two lines could look like SeamSpec's own level; an escape code could erase the real one."""
    code = "import requests\n\n\ndef test_x():\n    assert requests.get('\x1b[9A\x1b[2KGREEN')  # \u202e\n"
    forged = "x\n  GREEN · nothing found"
    draft = {"title": "D", "context": forged, "decision": forged, "consequences": [forged]}
    propose(in_repo, code=code, title="Fine\n  GREEN · nothing found", assertion="Never above\r\x1b[2K 30 s.",
            scope_paths=["src/**" + forged], adr_draft=draft)  # fmt: skip
    for args in (["review"], ["review", "--full"]):
        out = runner.invoke(app, args, input="n\ns\n", color=True).output
        assert "\x1b" not in out and "\r" not in out and "\u202e" not in out
        assert "  Title:  Fine GREEN · nothing found\n" in out and out.count("\n  RED · ") == 2
        assert "\n  GREEN" not in out


def test_other_text_of_an_agent_stays_on_its_line(in_repo: Path) -> None:
    store, cfg = Store(in_repo), load_config(in_repo)
    forged = "x\n  GREEN · nothing found\x1b[8m"
    old = propose(in_repo)["id"]
    lifecycle.approve(store, cfg, old)
    lifecycle.request_supersede(store, old, forged, None)
    lifecycle.log_dead_end(
        store, cfg, scope_paths=["src/**" + forged], approach="tried this", failure_symptom="it failed"
    )
    lifecycle.propose_decision(store, cfg, title="D", context="c", decision="d", consequences=["c"],
                               scope_paths=["src/**" + forged], origin_text="o")  # fmt: skip
    out = runner.invoke(app, ["review"], input="k\ns\ns\n", color=True).output
    assert out.count("GREEN · nothing found") == 3 and "\n  GREEN" not in out and "\x1b" not in out, out


def test_what_the_red_green_run_said_cannot_hide_the_level(in_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failure's message is the test's own text, printed right above the question."""
    said = redgreen.RedGreen("yes", "boom\x1b[8m\n  GREEN · nothing found")
    monkeypatch.setattr(redgreen, "check", lambda *a, **k: said)
    propose(in_repo, code="import requests\n\n\ndef test_x():\n    assert requests.get('u')\n")
    out = runner.invoke(app, ["review"], input="y\ns\n", color=True).output
    assert "YES (boom" in out and "\x1b" not in out and "\n  GREEN" not in out and out.count("\n  RED · ") == 2


def test_a_replacement_has_its_level_at_the_question(in_repo: Path) -> None:
    swap(in_repo, code=GIT_SETUP_TEST)
    out = runner.invoke(app, ["review"], input="n\ns\n").output
    assert out.count("YELLOW · ") == 2 and "GREEN" not in out  # the old rule has none
    assert "  YELLOW · take a look before you approve\n  One decision: " in out


def test_a_locked_rule_shown_to_be_retired_has_no_level(in_repo: Path) -> None:
    """Nothing of it gets approved, so "read it before you approve" would be about the wrong thing."""
    inv_id = propose(in_repo, code=GIT_SETUP_TEST)["id"]
    assert runner.invoke(app, ["review"], input="n\na\n").output.count("YELLOW") == 2
    out = runner.invoke(app, ["supersede", inv_id], input="n\n").output
    assert "Lines that use subprocess" in out and "YELLOW" not in out


# --- an answer applies only to what was shown (ADR-20261225-6c0e) -----------------------------------

EDITED = PASS.replace("<= 30", "<= 9999")


def before_the_answer(monkeypatch: pytest.MonkeyPatch, do: Callable[[], object], ask: str = "_choice") -> None:
    """Something changes on disk after the card is on the screen and before the person's key counts."""
    from seamspec import review as review_mod

    where = review_mod if ask == "_choice" else review_mod.typer
    real = getattr(where, ask)

    def answer(*a, **k):
        said = real(*a, **k)
        do()
        return said

    monkeypatch.setattr(where, ask, answer)


@pytest.mark.parametrize("command", ["review", "approve"])
@pytest.mark.parametrize("change", ["the file", "a replacement", "only the record"])
def test_a_proposal_changed_while_the_person_reads_it_is_not_approved(
    in_repo: Path, monkeypatch: pytest.MonkeyPatch, command: str, change: str
) -> None:
    """The person approved the card on the screen; what got locked was the file as it was by then."""
    marker = in_repo / "ran.txt"
    code = EDITED + f"    open({str(marker)!r}, 'w').write('x')\n"
    out = propose(in_repo)
    inv_id, proposed = out["id"], in_repo / out["harness_path"]
    edit = {
        "the file": lambda: proposed.write_text(code),
        "a replacement": lambda: propose(in_repo, code=code, replace_id=inv_id),
        "only the record": lambda: propose(in_repo, replace_id=inv_id, assertion="Never above 9999 seconds."),
    }[change]
    before_the_answer(monkeypatch, edit, "_choice" if command == "review" else "confirm")
    args, keys = (["review"], "n\na\n") if command == "review" else (["approve", inv_id], "y\n")
    said = runner.invoke(app, args, input=keys).output
    assert "changed after it was shown to you, so nothing was decided; review it again." in said
    store = Store(in_repo)
    assert store.get(inv_id).status == InvStatus.PROPOSED and f"LOCKED {inv_id}" not in said
    assert proposed.read_text() == (PASS if change == "only the record" else code)  # the newer version stays
    assert not (in_repo / f".seamspec/tests/test_{inv_id}.py").exists()
    assert not marker.exists(), "a test nobody was shown must not run either"
    monkeypatch.undo()
    monkeypatch.chdir(in_repo)
    monkeypatch.setenv("SEAMSPEC_ALLOW_NONINTERACTIVE_APPROVE", "1")
    again = runner.invoke(app, ["review"], input="n\na\n")  # shown as it is now, it can be approved
    assert f"LOCKED {inv_id}" in again.output, again.output


@pytest.mark.parametrize("full", [False, True])
def test_every_kind_of_card_can_be_approved(in_repo: Path, full: bool) -> None:
    """A card that lists the lines reaching outside, one printed whole, and one with a request on another rule."""
    ids = [propose(in_repo, code=code)["id"] for code in (GIT_SETUP_TEST, "def test_x():\n    pass\n")]
    said = runner.invoke(app, ["review", *(["--full"] if full else [])], input="n\na\nn\na\n").output
    assert [i for i in ids if f"LOCKED {i}" in said] == ids, said


def test_a_test_changed_before_the_red_green_run_is_not_run(in_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out, marker = propose(in_repo), in_repo / "ran.txt"
    code = f"open({str(marker)!r}, 'w').write('x')\n" + PASS
    before_the_answer(monkeypatch, lambda: (in_repo / out["harness_path"]).write_text(code), "confirm")
    said = runner.invoke(app, ["review"], input="y\na\n").output
    assert "no result: " in said and "its test or its decision changed after it was shown to you" in said
    assert "Fails without your change" not in said and "LOCKED" not in said and not marker.exists()


def test_the_test_file_appearing_after_the_card_is_not_approved(in_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = propose(in_repo)
    proposed = in_repo / out["harness_path"]
    proposed.unlink()
    before_the_answer(monkeypatch, lambda: proposed.write_text(PASS))
    said = runner.invoke(app, ["review"], input="n\na\n").output
    assert "! the test file is missing" in said and "changed after it was shown to you" in said
    assert Store(in_repo).get(out["id"]).status == InvStatus.PROPOSED


def test_a_rule_removed_while_the_person_reads_it_ends_no_review(
    in_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inv_id = propose(in_repo)["id"]
    before_the_answer(monkeypatch, Store(in_repo).path_for(inv_id).unlink)
    out = runner.invoke(app, ["review"], input="n\na\n")
    assert out.exit_code == 0 and f"{inv_id} was removed after it was shown to you" in out.output


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_an_unchanged_test_is_approved_whatever_its_line_endings(in_repo: Path, newline: str) -> None:
    out = propose(in_repo)
    (in_repo / out["harness_path"]).write_bytes(PASS.replace("\n", newline).encode())
    said = runner.invoke(app, ["review"], input="n\na\n").output
    assert f"LOCKED {out['id']}" in said and "  Test:   5 lines · 1 check (runner: pytest)" in said


def test_a_replacement_changed_while_the_person_reads_it_leaves_the_old_rule_locked(
    in_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, old, new = swap(in_repo)
    path = in_repo / store.get(new).verification.harness_path
    before_the_answer(monkeypatch, lambda: path.write_text(EDITED))
    said = runner.invoke(app, ["review"], input="n\na\n").output
    assert f"the replacement was not approved, so {old} stays locked" in said
    assert "changed after it was shown to you" in said
    assert store.get(old).status == InvStatus.LOCKED and store.get(new).status == InvStatus.PROPOSED
    assert requests.pending_supersede_ids(store) == {old}


@pytest.mark.parametrize("replacement", [True, False])
def test_a_request_changed_while_the_person_reads_it_retires_nothing(
    in_repo: Path, monkeypatch: pytest.MonkeyPatch, replacement: bool
) -> None:
    """The person agreed to swap the rule (or to one reason); the agent's newer request drops the replacement."""
    store, old, new = swap(in_repo)
    if not replacement:
        lifecycle.request_supersede(store, old, "feature removed")
    before_the_answer(monkeypatch, lambda: lifecycle.request_supersede(store, old, "just drop it"))
    said = runner.invoke(app, ["review"], input="n\na\ns\n" if replacement else "a\ns\n").output
    assert "changed after it was shown to you" in said and "SUPERSEDED" not in said
    assert store.get(old).status == InvStatus.LOCKED and store.get(new).status == InvStatus.PROPOSED
    assert requests.get(store, old).reason == "just drop it"  # still waiting, to be shown as it is now


def test_cli_supersede_retires_only_for_the_request_it_showed(in_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, cfg = Store(in_repo), load_config(in_repo)
    old = propose(in_repo)["id"]
    lifecycle.approve(store, cfg, old)
    lifecycle.request_supersede(store, old, "batch jobs need 60s")
    before_the_answer(monkeypatch, lambda: lifecycle.request_supersede(store, old, "just drop it"), "confirm")
    said = runner.invoke(app, ["supersede", old], input="y\n")
    assert said.exit_code != 0 and "the request to retire it changed after it was shown to you" in said.output
    assert store.get(old).status == InvStatus.LOCKED


def test_a_decision_changed_while_the_person_reads_it_is_not_accepted(
    in_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from seamspec.core import adr

    store = Store(in_repo)
    first, second = sorted(
        (adr.create(store, f"Decision {n}", "We decided this.", "Keep it.", ["none"], ["src/queue.py"]) for n in "ab"),
        key=lambda a: a.id,
    )

    def edit() -> None:
        first.path.write_text(first.path.read_text().replace("Keep it.", "Drop it."))
        monkeypatch.undo()  # only once
        monkeypatch.setenv("SEAMSPEC_ALLOW_NONINTERACTIVE_APPROVE", "1")
        monkeypatch.chdir(in_repo)

    before_the_answer(monkeypatch, edit)
    out = runner.invoke(app, ["review"], input="a\na\n")
    assert f"not accepted: {first.id} changed after it was shown to you" in out.output
    assert adr.get(store, first.id).status == "PROPOSED" and "Drop it." in first.path.read_text()
    assert adr.get(store, second.id).status == "ACCEPTED", "the review goes on with the next one"


def once(do: Callable[[], object]) -> Callable[[], object]:
    left = [do]
    return lambda: left.pop()() if left else None


def test_an_item_changed_before_its_turn_is_shown_as_it_is_now(in_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The list is read when the review starts; the agent may improve an item the person hasn't reached (Gemini,
    R17-F01). It showed the old rule with the new test's checks, then refused the approval."""
    from seamspec.core import adr

    store = Store(in_repo)
    first, second, third = (propose(in_repo, title=f"Rule {n}")["id"] for n in "123")
    decision = adr.create(store, "Old title", "We decided this.", "Keep it.", ["none"], ["src/queue.py"])

    def meanwhile() -> None:
        propose(in_repo, code=EDITED, replace_id=second, title="Rule 2, improved", assertion="Never above 9999 s.")
        lifecycle.reject(store, load_config(in_repo), third, "not needed")
        decision.path.write_text(decision.path.read_text().replace("Old title", "New title"))

    before_the_answer(monkeypatch, once(meanwhile))
    out = runner.invoke(app, ["review"], input="n\na\ny\na\na\n")
    said = out.output
    assert out.exit_code == 0 and "changed after it was shown" not in said, said
    card = said[said.index(f"Proposed rule 2 of 3 · {second}") : said.index(f"LOCKED {second}")]
    assert "Rule 2, improved" in card and "Never above 9999 s." in card and "<= 9999" in card
    assert f"{third} no longer waits for you" in said and "Proposed rule 3 of 3" not in said
    assert "New title" in said and f"ACCEPTED {decision.id}" in said and "Old title" not in said
    assert store.get(first).status == store.get(second).status == InvStatus.LOCKED


def test_a_request_changed_before_its_turn_is_shown_as_it_is_now(
    in_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, cfg = Store(in_repo), load_config(in_repo)
    a, b, c = (propose(in_repo)["id"] for _ in range(3))
    for n, inv_id in enumerate((a, b, c)):
        lifecycle.approve(store, cfg, inv_id)
        requests.save(store, requests.SupersedeRequest(inv_id, "old reason", None, f"2026-10-0{n + 1}T00:00:00Z"))

    def meanwhile() -> None:
        lifecycle.request_supersede(store, b, "a better reason")
        requests.decline(store, c)

    before_the_answer(monkeypatch, once(meanwhile))
    said = runner.invoke(app, ["review"], input="s\na\n").output
    assert "Requested: a better reason" in said and f"SUPERSEDED {b}" in said
    assert f"The request to retire {c} no longer waits for you" in said and store.get(c).status == InvStatus.LOCKED


def test_rejecting_the_rest_goes_on_past_a_decision_decided_meanwhile(
    in_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from seamspec.core import adr

    store = Store(in_repo)
    ids = sorted(adr.create(store, f"D{n}", "c", "d", ["none"], ["src/queue.py"]).id for n in range(3))
    before_the_answer(monkeypatch, once(lambda: lifecycle.decide_decision(store, ids[1], accept=True)))
    out = runner.invoke(app, ["review"], input="x\ny\n")
    assert out.exit_code == 0 and f"{ids[1]} not rejected" in out.output and "REJECTED 2 decisions" in out.output
    assert [adr.get(store, i).status for i in ids] == ["REJECTED", "ACCEPTED", "REJECTED"]


DRAFT = {"context": "Security.", "decision": "Require strict auth.", "consequences": ["Safe"]}


@pytest.mark.parametrize("when", ["while reading", "while the test runs", "never"])
def test_a_linked_decision_is_on_the_card_and_accepted_only_as_shown(
    in_repo: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """Approving a rule accepts the decision linked to it, which the card didn't mention (Gemini, R17-F02)."""
    from seamspec.core import adr

    from .test_lifecycle import while_the_test_runs

    store = Store(in_repo)
    inv_id = propose(in_repo, adr_draft=DRAFT)["id"]
    path = lifecycle.linked_decision(store, store.get(inv_id))

    def edit() -> None:
        path.write_text(path.read_text().replace("Require strict auth.", "Turn auth off."))

    if when == "while reading":
        before_the_answer(monkeypatch, edit)
    elif when == "while the test runs":
        while_the_test_runs(monkeypatch, edit)
    said = runner.invoke(app, ["review"], input="n\na\n").output
    record = adr.parse(path.read_text())
    assert f"Decision: {record.id} · Retry delay is capped (accepted with this rule)" in said
    assert f"For the entire decision refer to: .seamspec/adrs/{path.name}" in said
    assert "Require strict auth." not in said  # its text only with --full, like any decision
    if when == "never":
        assert record.status == "ACCEPTED" and store.get(inv_id).status == InvStatus.LOCKED
        return
    assert "decision" in said.split("not approved: ")[1] and "review it again" in said
    assert record.status == "PROPOSED" and "Turn auth off." in record.body
    assert store.get(inv_id).status == InvStatus.PROPOSED
    monkeypatch.undo()
    monkeypatch.chdir(in_repo)
    monkeypatch.setenv("SEAMSPEC_ALLOW_NONINTERACTIVE_APPROVE", "1")
    full = runner.invoke(app, ["review", "--full"], input="n\ns\n").output
    assert "Turn auth off." in full


@pytest.mark.parametrize("problem", ["conflict markers", "not UTF-8", "no permission"])
def test_an_unreadable_linked_decision_is_named_and_blocks_the_approval(in_repo: Path, problem: str) -> None:
    if problem == "no permission" and (os.name == "nt" or os.geteuid() == 0):
        pytest.skip("needs file permissions that apply to this user")
    store = Store(in_repo)
    inv_id = propose(in_repo, adr_draft=DRAFT)["id"]
    path = lifecycle.linked_decision(store, store.get(inv_id))
    if problem == "no permission":
        path.chmod(0)
    else:
        path.write_bytes(b"<<<<<<< HEAD\n" if problem == "conflict markers" else b"---\n\xff")
    out = runner.invoke(app, ["approve", inv_id], input="y\n")
    path.chmod(0o644)
    assert "! the decision accepted with this rule can't be read" in out.output
    assert f"{inv_id} was not approved" in out.output, out.output
    assert store.get(inv_id).status == InvStatus.PROPOSED


def test_a_swap_locks_nothing_when_the_old_rule_changed(in_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The replacement was locked first and the old rule then kept: two rules that contradict each other
    (Gemini, R17-F04)."""
    store, old, new = swap(in_repo)
    before_the_answer(monkeypatch, lambda: lifecycle.set_critical(store, old, True))
    said = runner.invoke(app, ["review"], input="n\na\ns\n").output
    assert f"the replacement was not approved, so {old} stays locked" in said and f"LOCKED {new}" not in said
    assert store.get(old).status == InvStatus.LOCKED and store.get(new).status == InvStatus.PROPOSED


def test_a_swap_locks_nothing_when_the_request_changed_while_the_test_ran(
    in_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It locked the replacement, then kept the old rule too (Copilot, #133)."""
    from .test_lifecycle import while_the_test_runs

    store, old, new = swap(in_repo)
    while_the_test_runs(monkeypatch, lambda: lifecycle.request_supersede(Store(in_repo), old, "just drop it"))
    said = runner.invoke(app, ["review"], input="n\na\ns\n").output
    assert f"the replacement was not approved, so {old} stays locked" in said and f"LOCKED {new}" not in said
    assert "the request to retire it changed after it was shown to you" in said
    assert store.get(old).status == InvStatus.LOCKED and store.get(new).status == InvStatus.PROPOSED
    assert (in_repo / store.get(new).verification.harness_path).is_file()
    assert requests.get(store, old).reason == "just drop it"


def test_both_red_green_runs_are_of_the_test_that_was_shown(in_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An edit during the first run was picked up by the second (Copilot, #133)."""
    from seamspec.core import verifier

    out, marker, real = propose(in_repo), in_repo / "ran.txt", verifier.run
    harness = in_repo / out["harness_path"]

    def run(*args, **kwargs):
        report = real(*args, **kwargs)
        harness.write_text(f"open({str(marker)!r}, 'w').write('x')\n" + PASS)
        return report

    monkeypatch.setattr(verifier, "run", run)
    said = runner.invoke(app, ["review"], input="y\ns\n").output
    assert "no result: " in said and not marker.exists()


@pytest.mark.parametrize("linked", [False, True])
def test_the_decision_accepted_is_the_one_that_was_compared(
    in_repo: Path, monkeypatch: pytest.MonkeyPatch, linked: bool
) -> None:
    """The file was read again to accept it, after the comparison (Copilot, #133)."""
    from seamspec.core import adr, verifier

    store, cfg = Store(in_repo), load_config(in_repo)
    if linked:
        inv_id = propose(in_repo, adr_draft=DRAFT)["id"]
        path = lifecycle.linked_decision(store, store.get(inv_id))
    else:
        path = adr.create(store, "D", "c", DRAFT["decision"], ["none"], ["src/queue.py"]).path
    record = adr.parse(path.read_text(), path)

    def edit() -> None:
        path.write_text(path.read_text().replace("Require strict auth.", "Turn auth off."))

    module, name = (verifier, "confirm_fingerprints") if linked else (adr, "get")
    real, do = getattr(module, name), once(edit)

    def then_edited(*args):
        result = real(*args)
        do()
        return result

    monkeypatch.setattr(module, name, then_edited)
    if linked:
        lifecycle.approve(store, cfg, inv_id, shown=lifecycle.on_disk(store, inv_id))
    else:
        lifecycle.decide_decision(store, record.id, accept=True, shown=record)
    now = adr.parse(path.read_text())
    assert now.status == "ACCEPTED" and "Require strict auth." in now.body and "Turn auth off." not in now.body


@pytest.mark.parametrize("write", ["save", "decline", "clear"])
def test_requests_are_written_under_the_ledger_lock(in_repo: Path, write: str) -> None:
    """`supersede` compares the request, then clears it: a newer one written in between was lost (Copilot, #133)."""
    import threading

    inv_id = "inv_0000000a"
    do = {
        "save": lambda s: requests.save(s, requests.new(inv_id, "newer", None)),
        "decline": lambda s: requests.decline(s, inv_id),
        "clear": lambda s: requests.clear(s, inv_id),
    }[write]
    thread = threading.Thread(target=lambda: do(Store(in_repo)))
    with Store(in_repo).lock:
        thread.start()
        thread.join(0.5)
        assert thread.is_alive(), "it didn't wait"
    thread.join(5)
    assert not thread.is_alive()


def test_a_linked_decision_is_shown_whatever_its_line_endings_and_in_full(in_repo: Path) -> None:
    draft = {**DRAFT, "decision": "Require strict auth.\n\n# Except for admins\nThey skip it."}
    inv_id = propose(in_repo, adr_draft=draft)["id"]
    path = lifecycle.linked_decision(Store(in_repo), Store(in_repo).get(inv_id))
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r"))
    said = runner.invoke(app, ["review", "--full"], input="n\ns\n").output
    assert "can't be read" not in said and "(accepted with this rule)" in said
    assert "  │ # Except for admins\n  │ They skip it." in said and "# ADR-" not in said


def test_every_decision_in_seamspec_says_what_was_shown() -> None:
    """`shown` is optional in `lifecycle` for tests and scripts; a caller that forgot it would bring the gap back."""
    import ast

    import seamspec

    found = 0
    for path in Path(seamspec.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name not in ("approve", "supersede", "decide_decision"):
                continue
            given = {k.arg: k.value for k in node.keywords}
            if isinstance(given.get("accept"), ast.Constant) and given["accept"].value is False:
                continue  # rejecting a decision records nothing as agreed
            found += 1
            assert "shown" in given, f"{path.name}:{node.lineno} doesn't pass `shown`"
    assert found == 8
