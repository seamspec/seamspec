"""The commit check and red-green import the copy's code in every Python of the run (ADR-20261225-9e41): pytest,
its xdist workers, and what a test starts itself. Real virtualenvs, with both forms of editable install."""

from __future__ import annotations

import os
import subprocess
import sys
import sysconfig
import tempfile
import zipapp
from pathlib import Path

import pytest
import typer

from seamspec import cli
from seamspec.core import redgreen, snapshot, venvcopy
from seamspec.core.config import load_config
from seamspec.core.models import Invariant
from seamspec.core.store import Store

from .conftest import git
from .test_lifecycle import propose
from .test_xdist import run_in_parallel
from .verify_helpers import write_locked

# What setuptools leaves in site-packages for a layout a path can't express, with a `.pth` line that loads it.
IMPORT_HOOK = """import importlib.util, os, sys
MAPPING = {mapping!r}
NAMESPACES = {{}}


class Finder:
    @classmethod
    def find_spec(cls, name, path=None, target=None):
        init = os.path.join(MAPPING.get(name, "/none"), "__init__.py")
        if os.path.exists(init):
            return importlib.util.spec_from_file_location(name, init, submodule_search_locations=[MAPPING[name]])


sys.meta_path.append(Finder)
"""
TRIPLE = "def triple(n):\n    return n * 3\n"
SHOW = "from widgets.new import triple; print(triple(2))"
IMPORTED = "from widgets.new import triple\n\n\ndef test_triple():\n    assert triple(2) == 6\n"


def started(command: str) -> str:
    """A rule test that runs `command` and reads what it prints."""
    return (
        "import subprocess, sys\nfrom pathlib import Path\n\nHERE = Path(__file__).parents[2]\n\n\ndef test_triple():\n"
        f"    out = subprocess.run({command}, capture_output=True, text=True)\n"
        "    assert out.stdout.strip() == '6', out.stdout + out.stderr\n"
    )


TESTS = {
    "inv_0000000a": IMPORTED,
    "inv_0000000b": started(f"[sys.executable, '-c', {SHOW!r}]"),
    "inv_0000000c": started(f"['python', '-c', {SHOW!r}]"),  # found on PATH
    "inv_0000000d": started("['widgets']"),  # the project's own command
    "inv_0000000e": started(f"[str(HERE / '.venv/bin/python'), '-c', {SHOW!r}]"),
    "inv_0000000f": started(f"[sys.executable, '-c', {SHOW!r}], env={{}}"),
}


def script(path: Path, python: Path, body: str) -> None:
    path.write_text(f"#!{python}\n{body}")
    path.chmod(0o755)


def make_project(root: Path, form: str) -> Path:
    """`widgets` in lib/, installed in editable mode in the project's own virtualenv; new.py isn't committed."""
    venv = root / ".venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    site = next(venv.glob("lib/python*/site-packages"))
    (site / "_dev.pth").write_text(sysconfig.get_path("purelib") + "\n")  # pytest and xdist
    (root / "lib/widgets").mkdir(parents=True)
    (root / "lib/widgets/__init__.py").write_text("")
    if form == "path":
        (site / "_widgets.pth").write_text(f"{root / 'lib'}\n")
    else:
        hook = IMPORT_HOOK.format(mapping={"widgets": str(root / "lib/widgets")})
        (site / "__editable___widgets_finder.py").write_text(hook)
        (site / "__editable__.widgets.pth").write_text("import __editable___widgets_finder\n")
    script(
        venv / "bin/pytest",
        venv / "bin/python",
        "import sys\nfrom pytest import console_main\nsys.exit(console_main())\n",
    )
    script(venv / "bin/widgets", venv / "bin/python", SHOW + "\n")
    with (root / ".gitignore").open("a") as f:
        f.write(".venv/\n.tmp/\n")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "widgets")
    (root / "lib/widgets/new.py").write_text(TRIPLE)
    return root


@pytest.fixture(params=["path", "import hook"])
def project(request: pytest.FixtureRequest, git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    return make_project(git_repo, request.param)


def break_staged(root: Path) -> None:
    """Broken code staged, and fixed on disk only."""
    module = root / "lib/widgets/new.py"
    module.write_text(TRIPLE.replace("3", "4"))
    git(root, "add", str(module))
    module.write_text(TRIPLE)


def commit_check(root: Path, tests: dict[str, str]) -> list[str]:
    """The rules the commit check finds broken, run as `git commit` runs it."""
    cfg = load_config(root)
    git(root, "add", ".seamspec")  # a changed config is committed with the rest
    rules: list[Invariant] = [write_locked(root, cfg, inv_id, code) for inv_id, code in tests.items()]
    report = cli._verify_staged(root, cfg, rules)
    assert report.passed == (not report.failing_ids), report.to_dict()
    return sorted(report.failing_ids)


def judges_staged_code(root: Path, tests: dict[str, str]) -> None:
    """Broken code is caught, and right code passes: a runner that can't start fails every rule too."""
    break_staged(root)
    assert commit_check(root, tests) == sorted(tests)
    module = root / "lib/widgets/new.py"
    git(root, "add", str(module))
    module.write_text(TRIPLE.replace("3", "5"))  # now broken on disk only
    assert commit_check(root, tests) == []


def red_green(root: Path, code: str) -> redgreen.RedGreen:
    store = Store(root)
    return redgreen.check(store, load_config(root), store.get(propose(root, code=code)["id"]))


def files(folder: Path) -> dict[str, bytes | str]:
    found = [p for p in folder.rglob("*") if "__pycache__" not in p.parts and (p.is_symlink() or p.is_file())]
    return {str(p.relative_to(folder)): os.readlink(p) if p.is_symlink() else p.read_bytes() for p in found}


@pytest.mark.parametrize("workers", [False, True], ids=["one process", "xdist"])
def test_the_commit_check_tests_the_staged_code_in_every_process(project: Path, workers: bool) -> None:
    """A broken commit went through when a worker, or a Python the test started, loaded the file on disk."""
    if workers:
        run_in_parallel(project)
    before = files(project / ".venv")
    judges_staged_code(project, TESTS)
    assert files(project / ".venv") == before  # the project's own virtualenv is never written to


def test_red_green_tests_the_last_commit_in_every_process(project: Path) -> None:
    """It answered "passes on HEAD too" about code the last commit doesn't have."""
    run_in_parallel(project)
    assert red_green(project, IMPORTED).verdict == "yes"
    assert red_green(project, TESTS["inv_0000000b"]).verdict == "yes"
    git(project, "add", "-A")
    git(project, "commit", "-q", "-m", "triple")
    assert red_green(project, TESTS["inv_0000000b"]).verdict == "no"


@pytest.fixture
def hooked(git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    return make_project(git_repo, "import hook")


def test_a_temporary_folder_inside_the_repository(hooked: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """TMPDIR in the project, as agent sandboxes set it: the copy is itself inside the repository (Gemini, R19-F01)."""
    (hooked / ".tmp").mkdir()
    monkeypatch.setenv("TMPDIR", str(hooked / ".tmp"))
    monkeypatch.setattr(tempfile, "tempdir", None)
    run_in_parallel(hooked)
    judges_staged_code(hooked, TESTS)
    assert red_green(hooked, "def test_always():\n    assert True\n").verdict == "no"


def test_an_activated_virtualenv(hooked: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIRTUAL_ENV", str(hooked / ".venv"))
    monkeypatch.setenv("PATH", f"{hooked / '.venv/bin'}{os.pathsep}{os.environ['PATH']}")
    judges_staged_code(hooked, TESTS)


@pytest.mark.parametrize("name", ["a b ", "x" * 120, "a b " + "x" * 120], ids=["space", "long", "both"])
def test_a_temporary_folder_that_a_script_line_cant_hold(
    hooked: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """`#!` ends at a space, and at about 127 characters (Gemini, R19-F06)."""
    with tempfile.TemporaryDirectory(prefix=name, dir="/tmp") as folder:  # pytest's own folder is long already
        python = os.path.join(os.path.realpath(folder), "seamspec-commit-12345678/venv-12345678/bin/python")
        assert (len(python) + 3 > venvcopy.SHEBANG_MAX) == ("x" in name)
        monkeypatch.setattr(tempfile, "tempdir", folder)
        judges_staged_code(hooked, TESTS)


def test_a_zipapp_and_an_older_pythons_folder_in_the_virtualenv(hooked: Path) -> None:
    """Either left the project without a stand-in, so its commits were refused (Gemini, R19-F07)."""
    app = hooked / "app"
    app.mkdir()
    (app / "__main__.py").write_text(SHOW + "\n")
    zipapp.create_archive(
        app, hooked / ".venv/bin/zipped", interpreter=str(hooked / ".venv/bin/python"), compressed=True
    )
    (hooked / ".venv/lib/python3.9/site-packages").mkdir(parents=True)
    tests = {**TESTS, "inv_000000aa": started("['zipped']")}
    judges_staged_code(hooked, tests)


@pytest.mark.parametrize("longer", [True, False])
def test_a_zipapp_starts_whatever_the_length_of_its_first_line(tmp_path: Path, longer: bool) -> None:
    """Python refuses a zip whose data starts before its offsets say, so a shorter first line broke it."""
    real, copy = (tmp_path / n for n in (("v", "a-longer-name") if longer else ("a-longer-name", "v")))
    (tmp_path / "app").mkdir()
    (tmp_path / "app/__main__.py").write_text("print(6)\n")
    for venv in (real, copy):
        (venv / "bin").mkdir(parents=True)
        (venv / "bin/python").symlink_to(sys.executable)
    zipapp.create_archive(tmp_path / "app", real / "bin/zipped", interpreter=str(real / "bin/python"))
    venvcopy._command(real / "bin/zipped", copy / "bin/zipped", Path(os.path.realpath(real)), copy)
    assert str(copy).encode() in (copy / "bin/zipped").read_bytes()
    assert subprocess.run([copy / "bin/zipped"], capture_output=True, text=True).stdout == "6\n"


def test_compiled_packages_in_a_folder_of_their_own(hooked: Path) -> None:
    """`lib64` as a real folder, as on Fedora (Gemini, R19-F07)."""
    site = next((hooked / ".venv/lib").glob("python*/site-packages"))
    other = hooked / ".venv/lib64" / site.relative_to(hooked / ".venv/lib")
    if (hooked / ".venv/lib64").is_symlink():
        (hooked / ".venv/lib64").unlink()
    other.mkdir(parents=True)
    (other / "compiled.py").write_text("ANSWER = 42\n")
    (hooked / "untracked.txt").write_text("the disk differs\n")
    assert (
        commit_check(
            hooked, {"inv_0000000a": "from compiled import ANSWER\n\n\ndef test_it():\n    assert ANSWER == 42\n"}
        )
        == []
    )


@pytest.mark.parametrize("activated", [True, False])
def test_pytest_installed_as_a_tool_beside_the_projects_virtualenv(
    hooked: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch, activated: bool
) -> None:
    """`uv tool install pytest`: the project's own commands come from another virtualenv than pytest's, which
    is on PATH with or without VIRTUAL_ENV (Gemini, R19-F08). The link has another name (R19-F09)."""
    tool = tmp_path_factory.mktemp("tools")
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(tool / "venv")], check=True)
    site = next((tool / "venv/lib").glob("python*/site-packages"))
    (site / "_dev.pth").write_text(sysconfig.get_path("purelib") + "\n")
    (hooked / ".venv/bin/pytest").rename(tool / "venv/bin/pytest")
    script(
        tool / "venv/bin/pytest", tool / "venv/bin/python", "import sys\nfrom pytest import main\nsys.exit(main())\n"
    )
    (tool / "bin").mkdir()
    (tool / "bin/my-pytest").symlink_to(tool / "venv/bin/pytest")
    config = hooked / ".seamspec/config.toml"
    config.write_text(config.read_text().replace('cmd = ["pytest"', 'cmd = ["my-pytest"'))
    if activated:
        monkeypatch.setenv("VIRTUAL_ENV", str(hooked / ".venv"))
    monkeypatch.setenv("PATH", os.pathsep.join([str(tool / "bin"), str(hooked / ".venv/bin"), os.environ["PATH"]]))
    tests = {k: TESTS[k] for k in ("inv_0000000c", "inv_0000000d", "inv_0000000e")}  # not pytest's own Python
    judges_staged_code(hooked, tests)


def test_a_virtualenv_without_a_stand_in_on_path_proves_nothing(
    hooked: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    odd = tmp_path_factory.mktemp("odd")
    (odd / "bin").mkdir()
    (odd / "pyvenv.cfg").write_text("home = /nowhere\n")  # no site-packages
    monkeypatch.setenv("PATH", f"{odd / 'bin'}{os.pathsep}{os.environ['PATH']}")
    break_staged(hooked)
    with pytest.raises(typer.Exit):
        commit_check(hooked, TESTS)


def use_runner(root: Path, name: str, body: str) -> None:
    script(root / ".venv/bin" / name, root / ".venv/bin/python", body)
    config = root / ".seamspec/config.toml"
    config.write_text(config.read_text().replace('cmd = ["pytest"', f'cmd = ["{name}"'))


def test_pytest_under_another_name(hooked: Path) -> None:
    """Debian's `pytest-3` (Gemini, R19-F02)."""
    use_runner(hooked, "pytest-3", "import sys\nfrom pytest import main\nsys.exit(main())\n")
    run_in_parallel(hooked)
    judges_staged_code(hooked, TESTS)


def test_a_plugin_loaded_from_the_projects_code(hooked: Path) -> None:
    """`addopts = -p …` imports it before any plugin SeamSpec could add (Gemini, R19-F03)."""
    (hooked / "lib/widgets/plug.py").write_text("from widgets.new import triple\n")
    git(hooked, "add", "-A")
    git(hooked, "commit", "-q", "-m", "plugin")
    ini = hooked / ".seamspec/pytest.ini"
    ini.write_text(ini.read_text() + "addopts = -p widgets.plug\n")
    from seamspec.core import verifier

    verifier.confirm_fingerprints(Store(hooked), verifier.current_fingerprints(hooked, load_config(hooked)))
    run_in_parallel(hooked)
    judges_staged_code(hooked, TESTS)


def test_a_wrapper_that_starts_another_pytest_proves_nothing(hooked: Path) -> None:
    """It may start one in a virtualenv nobody redirected (Gemini, R19-F02 and F04)."""
    real = hooked / ".venv/bin/pytest-real"
    script(real, hooked / ".venv/bin/python", "import sys\nfrom pytest import main\nsys.exit(main())\n")
    use_runner(hooked, "pytest", f"import os, sys\nos.execv({str(real)!r}, [{str(real)!r}, *sys.argv[1:]])\n")
    break_staged(hooked)
    with pytest.raises(typer.Exit):
        commit_check(hooked, TESTS)
    verdict = red_green(hooked, "def test_always():\n    assert True\n")
    assert verdict.verdict == "n/a" and "editable mode" in verdict.detail
    for left in (hooked / ".venv").glob("lib/python*/site-packages/*editable*"):
        left.unlink()  # not an editable install: the wrapper is no problem
    assert red_green(hooked, "def test_always():\n    assert True\n").verdict == "no"


def test_a_run_on_the_last_commit_without_a_report_is_no_answer(hooked: Path) -> None:
    """pytest that stops before any test looked like a test that fails without the change (Gemini, R19-F04)."""
    body = "import os, sys\nfrom pytest import main\nsys.exit(4 if 'seamspec-redgreen' in os.getcwd() else main())\n"
    use_runner(hooked, "pytest", body)
    verdict = red_green(hooked, "def test_always():\n    assert True\n")
    assert verdict.verdict == "n/a" and "couldn't run against HEAD" in verdict.detail


def test_without_a_stand_in_an_editable_install_fails_closed(hooked: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(redgreen.venvcopy, "_stand_in", lambda *args: None)
    break_staged(hooked)
    with pytest.raises(typer.Exit):
        commit_check(hooked, TESTS)
    assert red_green(hooked, IMPORTED).verdict == "n/a"
    assert "editable mode" in snapshot.EDITABLE
