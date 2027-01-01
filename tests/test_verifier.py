"""Verifier against real pytest runs in throwaway repos (SPEC §12.2, §12A.4)."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

from seamspec.core import reports, verifier
from seamspec.core.config import RunnerCfg, load_config, parse_config
from seamspec.core.models import InvStatus

from .verify_helpers import write_locked

PASS = "from src.queue import backoff_delay\n\ndef test_cap():\n    assert backoff_delay(100) <= 30\n"
FAIL = "def test_fails():\n    assert 1 == 2\n"


def run(root: Path, invs, **kw) -> verifier.VerifyReport:
    return verifier.run(root, load_config(root), invs, **kw)


# --- end to end with pytest -------------------------------------------------------------------


def test_passing_harness_imports_project_code(py_repo: Path) -> None:
    inv = write_locked(py_repo, load_config(py_repo), "inv_00000001", PASS)
    report = run(py_repo, [inv])
    assert report.passed, report.to_dict()
    assert report.failing_ids == []


def test_failure_is_attributed_to_the_right_rule(py_repo: Path) -> None:
    cfg = load_config(py_repo)
    good = write_locked(py_repo, cfg, "inv_00000001", PASS)
    bad = write_locked(py_repo, cfg, "inv_00000002", FAIL)
    report = run(py_repo, [good, bad])
    assert not report.passed
    assert report.failing_ids == ["inv_00000002"]
    assert "assert 1 == 2" in report.results[0].output


def test_collection_error_blames_only_the_broken_harness(py_repo: Path) -> None:
    cfg = load_config(py_repo)
    broken = write_locked(py_repo, cfg, "inv_00000001", "import does_not_exist\n\ndef test_x():\n    pass\n")
    good = write_locked(py_repo, cfg, "inv_00000002", PASS)
    report = run(py_repo, [broken, good])
    assert report.failing_ids == ["inv_00000001"]


@pytest.mark.parametrize(
    "code",
    [
        "import pytest\n\n@pytest.mark.skip\ndef test_s():\n    pass\n",  # all skipped
        "x = 1\n",  # no tests at all
        "import pytest\npytest.skip('nope', allow_module_level=True)\n",  # module-level skip
    ],
)
def test_empty_or_all_skipped_harness_fails(py_repo: Path, code: str) -> None:
    cfg = load_config(py_repo)
    empty = write_locked(py_repo, cfg, "inv_00000001", code)
    good = write_locked(py_repo, cfg, "inv_00000002", PASS)
    report = run(py_repo, [empty, good])
    assert report.failing_ids == ["inv_00000001"]
    assert "Ran no tests, or skipped every test" in report.results[0].output


STUBBING_CONFTEST = (
    "import pytest\n\n@pytest.hookimpl(tryfirst=True)\n"
    "def pytest_runtest_call(item):\n    pytest.skip('stubbed by a conftest')\n"
)


def test_project_conftest_and_addopts_are_ignored(py_repo: Path) -> None:
    # Root conftest + addopts, and a conftest planted next to the harnesses (e.g. written with Bash,
    # past the PreToolUse protection): --noconftest and SeamSpec's own ini keep all of them out.
    (py_repo / "conftest.py").write_text(STUBBING_CONFTEST)
    (py_repo / ".seamspec/tests").mkdir(parents=True, exist_ok=True)
    (py_repo / ".seamspec/tests/conftest.py").write_text(STUBBING_CONFTEST)
    with (py_repo / "pyproject.toml").open("a") as f:
        f.write('\n[tool.pytest.ini_options]\naddopts = "-k nothing_matches"\n')
    inv = write_locked(py_repo, load_config(py_repo), "inv_00000001", PASS)
    assert run(py_repo, [inv]).passed


def test_harness_works_from_any_cwd(py_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    inv = write_locked(py_repo, load_config(py_repo), "inv_00000001", PASS)
    monkeypatch.chdir(py_repo / "src")
    assert run(py_repo, [inv]).passed


# --- integrity and runner config ---------------------------------------------------------------


def test_modified_harness_is_an_integrity_failure_and_not_run(py_repo: Path) -> None:
    inv = write_locked(py_repo, load_config(py_repo), "inv_00000001", PASS)
    (py_repo / inv.verification.harness_path).write_text(PASS + "\n# tweaked\n")
    report = run(py_repo, [inv])
    assert report.integrity_failures == ["inv_00000001: harness modified since approval"]
    assert report.results == [] and report.failing_ids == ["inv_00000001"]


def test_missing_harness_and_changed_assertion(py_repo: Path) -> None:
    cfg = load_config(py_repo)
    a = write_locked(py_repo, cfg, "inv_00000001", PASS)
    b = write_locked(py_repo, cfg, "inv_00000002", PASS)
    (py_repo / a.verification.harness_path).unlink()
    b = b.model_copy(update={"assertion": "Something else entirely now."})
    problems = run(py_repo, [a, b]).integrity_failures
    assert problems == ["inv_00000001: harness missing (.seamspec/tests/test_inv_00000001.py)",
                        "inv_00000002: assertion modified since approval"]  # fmt: skip


def test_init_records_fingerprints_so_fresh_repos_verify(py_repo: Path) -> None:
    assert json.loads((py_repo / ".seamspec/fingerprints.json").read_text()).keys() == {".seamspec/pytest.ini"}
    assert run(py_repo, []).passed


def test_changed_runner_config_fails_until_confirmed(py_repo: Path) -> None:
    inv = write_locked(py_repo, load_config(py_repo), "inv_00000001", PASS)
    ini = py_repo / ".seamspec/pytest.ini"
    ini.write_text(ini.read_text() + "addopts = -p no:randomly\n")
    report = run(py_repo, [inv])
    assert not report.passed
    assert report.config_failures == [".seamspec/pytest.ini: changed since it was last confirmed in `seamspec review`"]
    confirmed = verifier.current_fingerprints(py_repo, load_config(py_repo))
    assert run(py_repo, [inv], fingerprints=confirmed).passed


def test_proposed_invariants_skip_integrity(py_repo: Path) -> None:
    inv = write_locked(py_repo, load_config(py_repo), "inv_00000001", PASS, status=InvStatus.PROPOSED)
    assert run(py_repo, [inv]).passed


# --- environment -------------------------------------------------------------------------------


def test_env_is_scrubbed_and_has_no_verification_flag(py_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "s3cr3t")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k nothing_matches")
    monkeypatch.setenv("DATABASE_URL", "postgres://x")
    monkeypatch.setenv("LC_ALL", "C.UTF-8")
    cfg_path = py_repo / ".seamspec/config.toml"
    cfg_path.write_text(cfg_path.read_text().replace("env_passthrough = []", 'env_passthrough = ["DATABASE_URL"]'))
    code = (
        "import os\n\ndef test_env():\n"
        "    assert 'AWS_SECRET_ACCESS_KEY' not in os.environ\n"
        "    assert 'OPENAI_API_KEY' not in os.environ\n"
        "    assert os.environ['DATABASE_URL'] == 'postgres://x'\n"
        "    assert os.environ.get('LC_ALL') == 'C.UTF-8'\n"
        "    assert not [k for k in os.environ if 'SEAMSPEC' in k or 'VERIF' in k]\n"
    )
    inv = write_locked(py_repo, load_config(py_repo), "inv_00000001", code)
    report = run(py_repo, [inv])
    assert report.passed, report.results[0].output


def test_build_env_unit() -> None:
    cfg = parse_config('[execution]\nenv_passthrough = ["DATABASE_URL"]\n')
    env = verifier.build_env(cfg, {"PATH": "/bin", "GITHUB_TOKEN": "x", "DATABASE_URL": "d", "LC_CTYPE": "c"})
    assert env == {"PATH": "/bin", "DATABASE_URL": "d", "LC_CTYPE": "c"}


def test_build_env_puts_project_tools_first(tmp_path: Path) -> None:
    cfg = parse_config("")
    for rel in (".venv/bin", "node_modules/.bin"):
        (tmp_path / rel).mkdir(parents=True)
    env = verifier.build_env(cfg, {"PATH": "/usr/bin"}, root=tmp_path)
    assert env["PATH"].split(os.pathsep) == [
        str(tmp_path / ".venv/bin"),
        str(tmp_path / "node_modules/.bin"),
        "/usr/bin",
    ]
    # an activated virtualenv is the user's choice: .venv / venv stay out of the way
    env = verifier.build_env(cfg, {"PATH": "/usr/bin", "VIRTUAL_ENV": "/elsewhere"}, root=tmp_path)
    assert env["PATH"].split(os.pathsep) == [str(tmp_path / "node_modules/.bin"), "/usr/bin"]
    assert verifier.build_env(cfg, {}, root=tmp_path / "nothing") == {}
    # a runner's own PATH still gets the project's tools in front of it
    env = verifier.build_env(cfg, {"PATH": "/usr/bin"}, root=tmp_path, overrides={"PATH": "/custom/bin"})
    assert env["PATH"].split(os.pathsep)[-1] == "/custom/bin" and str(tmp_path / ".venv/bin") in env["PATH"]


@pytest.mark.skipif(os.name != "posix", reason="shell-script stand-in for a venv")
def test_project_venv_runs_without_activation(py_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hooks and GUI git clients start with a bare PATH: `pytest` still resolves to the project's .venv."""
    venv_bin = py_repo / ".venv/bin"
    venv_bin.mkdir(parents=True)
    script = venv_bin / "pytest"
    script.write_text(f'#!/bin/sh\ntouch "$0.ran"\nexec "{sys.executable}" -m pytest "$@"\n')
    script.chmod(0o755)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    inv = write_locked(py_repo, load_config(py_repo), "inv_00000001", PASS)
    report = run(py_repo, [inv])
    assert report.passed, report.results[0].output
    assert (venv_bin / "pytest.ran").exists()


# --- runner problems, timeouts and the deadline ------------------------------------------------


def _custom_runner(root: Path, cmd: list[str], report: str = "none", timeout: int = 120) -> None:
    """Replace the pytest runner with a small custom one for process-level tests."""
    cfg_path = root / ".seamspec/config.toml"
    text = cfg_path.read_text()
    start = text.index("[runners.pytest]")
    end = text.index("[hooks]")
    custom = (
        "[runners.pytest]\n"
        f"cmd = {json.dumps(cmd)}\n"
        'harness_dir = ".seamspec/tests"\nfilename = "test_{id}.py"\n'
        f'report = "{report}"\n\n'
    )
    text = text[:start] + custom + text[end:]
    text = text.replace("timeout_seconds = 120", f"timeout_seconds = {timeout}")
    cfg_path.write_text(text)


RUN_EACH = "import runpy, sys\nfails = 0\nfor p in sys.argv[1:]:\n    try:\n        runpy.run_path(p)\n    except Exception:\n        fails += 1\nsys.exit(1 if fails else 0)\n"  # noqa: E501


def test_isolated_reruns_attribute_without_a_report(py_repo: Path) -> None:
    (py_repo / ".seamspec/run_each.py").write_text(RUN_EACH)
    _custom_runner(py_repo, [sys.executable, ".seamspec/run_each.py", "{each}"])
    cfg = load_config(py_repo)
    ok = write_locked(py_repo, cfg, "inv_00000001", "x = 1\n")
    bad = write_locked(py_repo, cfg, "inv_00000002", "raise SystemExit(3)\n")
    bad2 = write_locked(py_repo, cfg, "inv_00000003", "raise ValueError('boom')\n")
    report = run(py_repo, [ok, bad, bad2])
    assert report.failing_ids == ["inv_00000002", "inv_00000003"]


def test_missing_runner_binary(py_repo: Path) -> None:
    _custom_runner(py_repo, ["seamspec-no-such-binary", "{each}"])
    inv = write_locked(py_repo, load_config(py_repo), "inv_00000001", "x = 1\n")
    result = run(py_repo, [inv]).results[0]
    assert not result.passed and "not found" in result.output


def test_unknown_runner(py_repo: Path) -> None:
    inv = write_locked(py_repo, load_config(py_repo), "inv_00000001", PASS)
    inv = inv.model_copy(update={"verification": inv.verification.model_copy(update={"runner": "nope"})})
    result = run(py_repo, [inv]).results[0]
    assert not result.passed and "Unknown runner 'nope'" in result.output


SPAWN_AND_HANG = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "open('child.pid', 'w').write(str(child.pid))\n"
    "time.sleep(60)\n"
)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX-only in v0.1")
def test_timeout_kills_the_whole_process_group(py_repo: Path) -> None:
    _custom_runner(py_repo, [sys.executable, "{each}"], timeout=2)
    inv = write_locked(py_repo, load_config(py_repo), "inv_00000001", SPAWN_AND_HANG)
    start = time.monotonic()
    result = run(py_repo, [inv]).results[0]
    assert result.timed_out and not result.passed and not result.incomplete
    assert time.monotonic() - start < 20
    pid = int((py_repo / "child.pid").read_text())
    for _ in range(50):
        if not _alive(pid):
            break
        time.sleep(0.1)
    assert not _alive(pid), "grandchild survived the timeout"


@pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX-only in v0.1")
def test_deadline_cut_is_incomplete_not_a_pass(py_repo: Path) -> None:
    _custom_runner(py_repo, [sys.executable, "{each}"])
    inv = write_locked(py_repo, load_config(py_repo), "inv_00000001", SPAWN_AND_HANG)
    report = run(py_repo, [inv], deadline=time.monotonic() + 2)
    assert report.incomplete and not report.passed
    assert report.failing_ids == []  # not a failure either: an explicit third outcome


def test_deadline_already_reached_runs_nothing(py_repo: Path) -> None:
    inv = write_locked(py_repo, load_config(py_repo), "inv_00000001", PASS)
    report = run(py_repo, [inv], deadline=time.monotonic() - 1)
    assert report.incomplete and "deadline reached" in report.results[0].output


def test_save_last(py_repo: Path) -> None:
    inv = write_locked(py_repo, load_config(py_repo), "inv_00000001", FAIL)
    report = run(py_repo, [inv])
    verifier.save_last(py_repo, report, 4)
    data = json.loads((py_repo / ".seamspec/.local/last_verify.json").read_text())
    assert data["passed"] is False and data["failing_ids"] == ["inv_00000001"] and data["at"].endswith("Z")
    assert (data["checked"], data["locked"]) == (1, 4)


# Code under test that ends the whole process with exit code 0: pytest stops there, without its report.
ENDS = {
    "os._exit": "import os\n\n\ndef backoff_delay(n):\n    os._exit(0)\n",
    "os.execv": "import os, sys\n\n\ndef backoff_delay(n):\n    os.execv(sys.executable, [sys.executable, '-c', ''])\n",
}


@pytest.mark.parametrize("how", ENDS)
def test_exit_code_0_without_a_report_is_not_a_pass(py_repo: Path, how: str) -> None:
    """Every rule "passed", and the commit went through, when tested code ended the process (Gemini, R21-F01;
    in every release up to 0.1.4). Run alone, a rule that doesn't touch that code still passes."""
    from seamspec.core import failtext
    from seamspec.core.store import Store

    cfg = load_config(py_repo)
    caught = write_locked(py_repo, cfg, "inv_00000001", PASS)
    other = write_locked(py_repo, cfg, "inv_00000002", "def test_other():\n    assert True\n")
    assert run(py_repo, [caught, other]).passed
    (py_repo / "src/queue.py").write_text(ENDS[how])

    alone = run(py_repo, [caught])
    assert not alone.passed and alone.failing_ids == ["inv_00000001"]
    assert alone.checked == 0 and alone.results[0].no_report
    together = run(py_repo, [caught, other])
    assert not together.passed and together.failing_ids == ["inv_00000001"]
    lines, unexplained = failtext.summary(Store(py_repo), together)
    assert any("no test is known to have passed" in ln for ln in lines) and unexplained
    assert "left no complete test report" in together.results[0].output

    cfg.verify.isolate_on_failure = 0  # too many rules to rerun one at a time: none of them counts as passed
    assert verifier.run(py_repo, cfg, [caught, other]).failing_ids == ["inv_00000001", "inv_00000002"]


EXITS = (
    "import pytest\n\n\ndef backoff_delay(n):\n    if n > 5:\n        pytest.exit('bye', returncode=0)\n    return n\n"
)
IN_A_CASE = (
    "import pytest\nfrom src.queue import backoff_delay\n\n\n@pytest.mark.parametrize('n,want', [(1, 1), (100, 30)])\n"
    "def test_cap(n, want):\n    assert backoff_delay(n) == want\n"
)
IN_TEARDOWN = (
    "import pytest\nfrom src.queue import backoff_delay\n\n\n@pytest.fixture\ndef late():\n"
    "    yield\n    backoff_delay(100)\n"
    "\n\ndef test_first(late):\n    assert True\n\n\ndef test_second():\n    assert backoff_delay(1) == 2\n"
)


@pytest.mark.parametrize("code", [IN_A_CASE, IN_TEARDOWN], ids=["in a case", "in teardown"])
def test_a_run_pytest_exit_cut_short_is_not_a_pass(py_repo: Path, code: str) -> None:
    """`pytest.exit(returncode=0)` after one case passed left a report of that case alone: the rule passed, and the
    next one, which never ran, was blamed (Gemini, R22-F01)."""
    (py_repo / "src/queue.py").write_text(EXITS)
    cfg = load_config(py_repo)
    cut = write_locked(py_repo, cfg, "inv_00000001", code)
    after = write_locked(py_repo, cfg, "inv_00000002", "def test_other():\n    assert True\n")
    assert run(py_repo, [cut]).failing_ids == ["inv_00000001"]
    assert run(py_repo, [cut, after]).failing_ids == ["inv_00000001"]


def test_pytest_exit_is_seen_when_a_wrapper_prints_to_stderr(py_repo: Path) -> None:
    """Only stdout was searched for pytest's `Exit` line (Copilot on #141)."""
    (py_repo / "src/queue.py").write_text(EXITS)
    (py_repo / "wrap.py").write_text(
        "import sys, pytest\nsys.stdout = sys.stderr\nsys.exit(pytest.main(sys.argv[1:]))\n"
    )
    config = py_repo / ".seamspec/config.toml"
    text = config.read_text()
    assert text.count('cmd = ["pytest", ') == 1
    config.write_text(text.replace('cmd = ["pytest", ', f'cmd = [{json.dumps(sys.executable)}, "wrap.py", '))
    cfg = load_config(py_repo)
    good = write_locked(py_repo, cfg, "inv_00000002", "def test_other():\n    assert True\n")
    assert run(py_repo, [good]).passed
    assert run(py_repo, [write_locked(py_repo, cfg, "inv_00000001", IN_TEARDOWN), good]).failing_ids == ["inv_00000001"]


def test_a_failed_check_does_not_hide_that_the_run_was_cut_short(py_repo: Path) -> None:
    """The reason and the runner's output were left out once one check had failed (Copilot on #141)."""
    from seamspec.core import failtext
    from seamspec.core.store import Store

    (py_repo / "src/queue.py").write_text(EXITS)
    code = (
        "from src.queue import backoff_delay\n\n\ndef test_a():\n    assert backoff_delay(1) == 2\n"
        "\n\ndef test_b():\n    backoff_delay(100)\n"
    )
    report = run(py_repo, [write_locked(py_repo, load_config(py_repo), "inv_00000001", code)])
    lines, unexplained = failtext.summary(Store(py_repo), report)
    assert any("assert 1 == 2" in ln for ln in lines) and any("without a complete report" in ln for ln in lines)
    assert unexplained and not failtext.did_not_start(report)  # a check did fail: still a regression


ENDS_ON_THE_SECOND_CALL = (
    "import os\n\nCALLS = []\n\n\ndef backoff_delay(n):\n    CALLS.append(n)\n"
    "    if len(CALLS) == 2:\n        os._exit(0)\n    return 1\n"
)


def test_a_run_cut_short_only_when_rules_run_together_keeps_its_reason(py_repo: Path) -> None:
    """Each rule passes alone, so the rerun dropped the reason and counted both as checked (Copilot on #141)."""
    from seamspec.core import failtext

    (py_repo / "src/queue.py").write_text(ENDS_ON_THE_SECOND_CALL)
    cfg = load_config(py_repo)
    code = "from src.queue import backoff_delay\n\n\ndef test_one():\n    assert backoff_delay(1) == 1\n"
    rules = [write_locked(py_repo, cfg, f"inv_0000000{n}", code) for n in (1, 2)]
    assert all(run(py_repo, [rule]).passed for rule in rules)
    report = run(py_repo, rules)
    assert not report.passed and report.failing_ids == ["inv_00000001", "inv_00000002"]
    assert report.results[0].no_report and report.checked == 0 and failtext.did_not_start(report)


def test_a_go_stream_with_the_same_rule_under_two_paths_needs_both() -> None:
    """One import path finished, the other only started (Copilot on #143)."""
    done = [{"Action": "pass", "Package": "m/inv_00000001", **t} for t in ({"Test": "TestA"}, {})]
    other = {"Action": "start", "Package": "gopath/inv_00000001"}
    for events, want in ((done, (set(), set())), ([*done, other], None), ([other, *done], None)):
        assert reports.go_test_json("\n".join(map(json.dumps, events)), ["inv_00000001"])[0] == want


def test_a_go_stream_without_one_of_the_rules_attributes_nothing() -> None:
    """The stream ended before the second package: that rule "ran no tests", and wasn't rerun (Copilot on #143)."""
    lines = [{"Action": "pass", "Package": "m/inv_00000001", **t} for t in ({"Test": "TestA"}, {})]
    stdout = "\n".join(json.dumps(e) for e in lines)
    assert reports.go_test_json(stdout, ["inv_00000001"])[0] == (set(), set())
    assert reports.go_test_json(stdout, ["inv_00000001", "inv_00000002"])[0] is None


def test_a_rule_failing_alone_does_not_hide_that_the_group_was_cut_short(py_repo: Path) -> None:
    from seamspec.core import failtext
    from seamspec.core.store import Store

    (py_repo / "src/queue.py").write_text(ENDS_ON_THE_SECOND_CALL)
    cfg = load_config(py_repo)
    code = "from src.queue import backoff_delay\n\n\ndef test_one():\n    assert backoff_delay(1) == {}\n"
    rules = [write_locked(py_repo, cfg, f"inv_0000000{n}", code.format(n)) for n in (1, 2)]
    report = run(py_repo, rules)
    assert report.failing_ids == ["inv_00000002"] and report.checked == 0
    lines, unexplained = failtext.summary(Store(py_repo), report)
    assert any("assert 1 == 2" in ln for ln in lines) and "no complete test report" in unexplained[0].output
    assert not failtext.did_not_start(report)


def test_a_rule_that_times_out_alone_is_said_to_time_out(py_repo: Path) -> None:
    """It was said to have stopped without a report, which nobody asked this runner for (Gemini, R22-F02)."""
    from seamspec.core import failtext
    from seamspec.core.store import Store

    code = "import sys, time\nif len(sys.argv) > 2: sys.exit(1)\ntime.sleep(30 if '2' in sys.argv[1] else 0)\n"
    (py_repo / ".seamspec/slow.py").write_text(code)
    _custom_runner(py_repo, [sys.executable, ".seamspec/slow.py", "{each}"], timeout=2)
    cfg = load_config(py_repo)
    report = run(py_repo, [write_locked(py_repo, cfg, f"inv_0000000{n}", PASS) for n in (1, 2)])
    assert report.failing_ids == ["inv_00000002"] and report.checked == 0 and not report.results[0].no_report
    assert "    its test timed out" in failtext.summary(Store(py_repo), report)[0]
    assert not failtext.did_not_start(report)


@pytest.mark.parametrize("report", ["junit", "go-test-json"])
def test_a_command_that_writes_no_report_is_not_a_pass(py_repo: Path, report: str) -> None:
    """Only `report = "none"` may go by the exit code. A `cmd` that lost its `{report}` is told so."""
    _custom_runner(py_repo, [sys.executable, "-c", "print('all good')"], report=report)
    inv = write_locked(py_repo, load_config(py_repo), "inv_00000001", PASS)
    result = run(py_repo, [inv]).results[0]
    assert not result.passed and result.no_report and "left no complete test report" in result.output
    lost = report == "junit"  # one cause is named, not both (R22-F04)
    assert ("add {report}" in result.output) == lost and ("ended the run" in result.output) != lost

    _custom_runner(py_repo, [sys.executable, "-c", "print('all good')"], report="none")
    inv = write_locked(py_repo, load_config(py_repo), "inv_00000002", PASS)
    assert run(py_repo, [inv]).passed


HANG = "import time\n\n\ndef test_hangs():\n    time.sleep(30)\n"


def test_checked_leaves_out_rules_that_may_not_have_run(py_repo: Path) -> None:
    """`status` said "FAILED (3 of 3 rules)" when a timeout or a broken setup stopped them (Gemini, R16-F02)."""
    cfg = load_config(py_repo)
    invs = [write_locked(py_repo, cfg, f"inv_0000000{n}", code) for n, code in enumerate((HANG, PASS, PASS), 1)]
    cfg.verify.timeout_seconds = 3
    report = verifier.run(py_repo, cfg, invs)
    assert report.results[0].timed_out and not report.incomplete and report.checked == 0
    assert verifier.run(py_repo, cfg, invs[1:]).checked == 2
    mixed = [invs[1], write_locked(py_repo, cfg, "inv_00000004", FAIL)]
    assert verifier.run(py_repo, cfg, mixed).checked == 2  # a failing check is a result

    (py_repo / ".seamspec/pytest.ini").unlink()  # pytest stops before any test, and writes no report
    report = verifier.run(py_repo, cfg, invs[1:])
    assert not report.passed and report.checked == 0 and report.results[0].no_report


@pytest.mark.parametrize("bad", ['<<<<<<< HEAD\n{"a": "b"}\n=======\n', "[]", b"\xff\xfe{}", ""])
def test_unreadable_fingerprints_fail_with_a_reason_and_no_crash(py_repo: Path, bad: str | bytes) -> None:
    """Merge conflict markers in the file used to end `verify` and `doctor` in a traceback."""
    inv = write_locked(py_repo, load_config(py_repo), "inv_00000001", PASS)
    path = py_repo / ".seamspec/fingerprints.json"
    path.write_bytes(bad if isinstance(bad, bytes) else bad.encode())
    report = run(py_repo, [inv])
    assert not report.passed  # nothing readable is confirmed, so nothing passes
    assert len(report.config_failures) == 1 and "can't be read" in report.config_failures[0]


# --- pure helpers --------------------------------------------------------------------------------


def test_expand_argv() -> None:
    runner = RunnerCfg(
        cmd=["go", "test", "-json", "--out={report}", "{each}"],
        harness_dir="internal/seamspec",
        filename="{id}/seamspec_test.go",
        each=["{dir}", "{dir}"],
    )
    from .conftest import make_invariant

    invs = [make_invariant("inv_00000001"), make_invariant("inv_00000002")]
    invs = [
        i.model_copy(
            update={"verification": i.verification.model_copy(update={"harness_path": runner.harness_path(i.id)})}
        )  # noqa: E501
        for i in invs
    ]
    argv = verifier.expand_argv(runner, invs, Path("/r/report.xml"))
    assert argv == ["go", "test", "-json", "--out=/r/report.xml",
                    "./internal/seamspec/inv_00000001", "./internal/seamspec/inv_00000001",
                    "./internal/seamspec/inv_00000002", "./internal/seamspec/inv_00000002"]  # fmt: skip


def test_truncate_keeps_head_and_tail() -> None:
    text = "H" * 3000 + "T" * 3000
    out = verifier._truncate(text, 400)
    assert out.startswith("H" * 100) and out.endswith("T" * 300) and "truncated 5600 chars" in out


def test_junit_parser(tmp_path: Path) -> None:
    xml = tmp_path / "r.xml"
    xml.write_text(
        "<testsuites><testsuite>"
        '<testcase classname="t.test_inv_00000001" name="a"/>'
        '<testcase classname="t.test_inv_00000002" name="b"><failure/></testcase>'
        '<testcase classname="" name="t.test_inv_00000003"><error/></testcase>'
        '<testcase classname="t.test_inv_00000004" name="c"><skipped/></testcase>'
        "</testsuite></testsuites>"
    )
    ids = [f"inv_0000000{n}" for n in range(1, 6)]
    failed, empty = reports.junit(xml, ids)
    assert failed == {"inv_00000002", "inv_00000003"}
    assert empty == {"inv_00000004", "inv_00000005"}
    assert reports.junit(tmp_path / "missing.xml", ids) is None
    (tmp_path / "bad.xml").write_text("<not xml")
    assert reports.junit(tmp_path / "bad.xml", ids) is None


def test_go_test_json_parser() -> None:
    events = [
        {"Action": "run", "Package": "m/internal/seamspec/inv_00000001", "Test": "TestA"},
        {"Action": "pass", "Package": "m/internal/seamspec/inv_00000001", "Test": "TestA"},
        {"Action": "output", "Package": "m/internal/seamspec/inv_00000002", "Output": "boom\n"},
        {"Action": "fail", "Package": "m/internal/seamspec/inv_00000002", "Test": "TestB"},
        {"Action": "skip", "Package": "m/internal/seamspec/inv_00000003", "Test": "TestC"},
        {"Action": "pass", "Package": "m/internal/seamspec/inv_00000001"},
        {"Action": "fail", "Package": "m/internal/seamspec/inv_00000002"},
        {"Action": "skip", "Package": "m/internal/seamspec/inv_00000003"},
    ]
    stdout = "\n".join(json.dumps(e) for e in events) + "\n# build noise\n"
    ids = ["inv_00000001", "inv_00000002", "inv_00000003"]
    attributed, text = reports.go_test_json(stdout, ids)
    assert attributed == ({"inv_00000002"}, {"inv_00000003"})
    assert "boom" in text and "# build noise" in text
    assert reports.go_test_json("not json at all", ids)[0] is None


def test_a_go_stream_cut_short_attributes_nothing() -> None:
    """One test passed, the next had only started, exit code 0: that was a pass (Copilot on #141)."""

    def parse(*events: tuple[str, str | None]) -> reports.Attribution | None:
        lines = [{"Action": a, "Package": "m/inv_00000001", **({"Test": t} if t else {})} for a, t in events]
        return reports.go_test_json("\n".join(json.dumps(e) for e in lines), ["inv_00000001"])[0]

    first = (("run", "TestA"), ("pass", "TestA"))
    assert parse(*first, ("pass", None)) == (set(), set())
    assert parse(*first) is None  # no result for the package
    assert parse(*first, ("run", "TestB")) is None
    assert parse(*first, ("run", "TestB"), ("pass", None)) is None  # TestB has no result
    assert parse(*first, ("pass", None), ("start", None)) is None  # a second run, cut short
    assert parse(("start", None), ("run", "TestA"), ("start", None), *first, ("pass", None)) is None  # the first was
    assert parse(("start", None), *first, ("pass", None), ("start", None), *first, ("pass", None)) == (set(), set())
    failed = (("start", None), ("run", "TestA"), ("fail", "TestA"), ("fail", None))
    assert parse(*failed, ("start", None), *first, ("pass", None)) == ({"inv_00000001"}, set())  # failed, run again
    assert parse(*first, ("run", "TestB"), ("fail", None)) == ({"inv_00000001"}, set())  # a panic: the package fails


# --- what failed, for the summary (dogfooding #11, ADR-20261013-4e9b) -------------------------------

PARAM = (
    "import pytest\nfrom src.queue import backoff_delay\n\n\n"
    '@pytest.mark.parametrize("n", [50, 100, 200])\ndef test_cap(n):\n    assert backoff_delay(n) <= 30\n'
)


def test_junit_checks_reads_line_and_message_and_counts_repeats(tmp_path: Path) -> None:
    xml = tmp_path / "r.xml"
    trace = (
        "def test_cap(n):\n&gt;   assert f(n) == 5\nE   assert 4 == 5\n\n"
        ".seamspec/tests/test_inv_00000001.py:29: AssertionError"
    )
    case = '<testcase classname="t.test_inv_00000001" name="a[{n}]">'
    one = case + '<failure message="assert 4 == 5&#10; + where 4 = f({n})">'
    xml.write_text(
        "<testsuites><testsuite>"
        f"{one.format(n=1)}{trace}</failure></testcase>"
        f"{one.format(n=2)}{trace}</failure></testcase>"
        '<testcase classname="" name="t.test_inv_00000002"><error message="collection failure">'
        "ImportError while importing test module\n.seamspec/tests/test_inv_00000002.py:1: in &lt;module&gt;\n"
        "    from src.queue import x\nE   ImportError: cannot import name 'x'</error></testcase>"
        '<testcase classname="tests/seamspec/inv_00000003.test.ts" name="cap"><failure message="expected 9 to be 3">'
        "AssertionError: expected 9 to be 3\n ❯ helper tests/seamspec/inv_00000003.test.ts:3:40\n"
        " ❯ tests/seamspec/inv_00000003.test.ts:9:1</failure></testcase>"
        '<testcase classname="t.test_inv_00000004" name="ok"/>'
        "</testsuite></testsuites>"
    )
    ids = [f"inv_0000000{n}" for n in range(1, 5)]
    checks = reports.junit_checks(xml, ids)
    assert checks == {
        "inv_00000001": [reports.FailedCheck(29, "assert 4 == 5", 2)],  # two cases, one line
        "inv_00000002": [reports.FailedCheck(1, "ImportError: cannot import name 'x'", errored=True)],
        "inv_00000003": [reports.FailedCheck(3, "expected 9 to be 3")],  # a JavaScript stack starts at the failure
    }
    assert reports.junit_checks(tmp_path / "missing.xml", ids) == {}
    (tmp_path / "bad.xml").write_text("<not xml")
    assert reports.junit_checks(tmp_path / "bad.xml", ids) == {}


def test_failure_summary_names_the_rule_and_the_check(py_repo: Path) -> None:
    from seamspec.core import failtext
    from seamspec.core.store import Store

    cfg = load_config(py_repo)
    a = write_locked(py_repo, cfg, "inv_00000001", PARAM)
    b = write_locked(py_repo, cfg, "inv_00000002", PASS)
    assert run(py_repo, [a, b]).results[0].checks == {}  # nothing recorded for a passing run
    (py_repo / "src/queue.py").write_text("def backoff_delay(n):\n    return 99.0\n")
    report = run(py_repo, [a, b])
    lines, unexplained = failtext.summary(Store(py_repo), report)
    assert unexplained == [] and failtext.count(report) == "2 rules fail"
    assert lines == [
        "  inv_00000001 · Rule inv_00000001",
        "    line 7: assert backoff_delay(n) <= 30",
        "      assert 99.0 <= 30  (3 test cases)",
        "    Test: .seamspec/tests/test_inv_00000001.py",
        "",
        "  inv_00000002 · Rule inv_00000002",
        "    line 4: assert backoff_delay(100) <= 30",
        "      assert 99.0 <= 30",
        "    Test: .seamspec/tests/test_inv_00000002.py",
    ]
    assert report.to_dict()["results"][0]["checks"]["inv_00000002"] == [
        {"line": 4, "message": "assert 99.0 <= 30", "cases": 1, "errored": False, "not_built": False}
    ]


def test_failure_summary_never_hides_what_it_cannot_explain(py_repo: Path) -> None:
    """A timeout, a tampered test, a test that ran nothing: each is listed with its reason, and a
    result with no report keeps its raw output."""
    from seamspec.core import failtext
    from seamspec.core.store import Store

    cfg = load_config(py_repo)
    empty = write_locked(py_repo, cfg, "inv_00000001", "def helper():\n    pass\n")
    tampered = write_locked(py_repo, cfg, "inv_00000002", PASS)
    (py_repo / tampered.verification.harness_path).write_text(PASS + "# edited\n")
    report = run(py_repo, [empty, tampered])
    lines, unexplained = failtext.summary(Store(py_repo), report)
    assert "  inv_00000002 · Rule inv_00000002" in lines and "    harness modified since approval" in lines
    assert "    ran no tests, or skipped every test (counts as a failure)" in lines and unexplained == []

    _custom_runner(py_repo, [sys.executable, "-c", "import sys; sys.exit(3)"], report="none")
    cfg = load_config(py_repo)
    one, two = (write_locked(py_repo, cfg, f"inv_0000000{n}", PASS) for n in (3, 4))
    report = run(py_repo, [one, two])
    lines, unexplained = failtext.summary(Store(py_repo), report)
    assert len(unexplained) == 1 and failtext.raw(unexplained[0]).startswith("[FAIL] ")
    assert any("the runner's report doesn't say" in ln for ln in lines)
