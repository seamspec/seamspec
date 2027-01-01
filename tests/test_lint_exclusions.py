"""`seamspec init` keeps the project's linters and formatters out of SeamSpec's files (ADR-20261201-7c4e).

Found while setting SeamSpec up through SWERepo on an established Python repository: its CI ran `ruff check .`
and `ruff format --check .` over `.seamspec/tests/`, and a `ruff format .` would have rewritten locked rule
tests, which SeamSpec then refuses as tampering. The real tools run at the end of this file.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pathspec
import pytest
from typer.testing import CliRunner

from seamspec import cli
from seamspec.cli import app
from seamspec.core import doctor
from seamspec.core.config import RunnerCfg
from seamspec.installers import lint_exclusions as le

runner = CliRunner()
BIN = Path(sys.executable).parent
LOCKED = "import os,sys\nx = [1,2 ,3]\n"  # every tool here would change or flag this


def project(tmp_path: Path, files: dict[str, str]) -> Path:
    root = tmp_path / "project"
    root.mkdir(parents=True, exist_ok=True)
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


def run(root: Path, runners: dict | None = None) -> le.Plan:
    planned = le.plan(root, runners)
    le.apply(root, planned)
    return planned


def statuses(planned: le.Plan) -> dict[str, str]:
    return {i.tool: i.status for i in planned.items}


def added_lines(before: str, after: str) -> list[str]:
    """The lines `after` has that `before` doesn't, when `after` only inserts lines (else fails)."""
    old, new = before.splitlines(), after.splitlines()
    out, i = [], 0
    for line in new:
        if i < len(old) and line == old[i]:
            i += 1
        else:
            out.append(line)
    assert i == len(old), "a line of the person's file changed"
    return out


# --- ruff --------------------------------------------------------------------------------------------


def test_ruff_gets_extend_exclude_right_under_its_table(tmp_path: Path) -> None:
    before = '[project]\nname = "x"\n\n[tool.ruff]\nline-length = 100\n\n[tool.ruff.lint]\nselect = ["E"]\n'
    root = project(tmp_path, {"pyproject.toml": before})
    planned = run(root)
    after = (root / "pyproject.toml").read_text()
    assert statuses(planned) == {"ruff": "added"}
    assert added_lines(before, after) == ['extend-exclude = [".seamspec"]']
    assert after.index("extend-exclude") < after.index("[tool.ruff.lint]")
    assert tomllib.loads(after)["tool"]["ruff"]["extend-exclude"] == [".seamspec"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ('["docs"]', '["docs", ".seamspec"]'),
        ('["docs",]', '["docs", ".seamspec"]'),
        ("[]", '[".seamspec"]'),
        (
            '[\n    "build",  # generated\n    "dist"\n]',
            '[\n    "build",  # generated\n    "dist",\n    ".seamspec",\n]',
        ),
        ('[\n  "build",\n]', '[\n  "build",\n  ".seamspec",\n]'),
    ],
)
def test_ruff_adds_one_item_to_an_existing_list(tmp_path: Path, value: str, expected: str) -> None:
    root = project(tmp_path, {"pyproject.toml": f"[tool.ruff]\nextend-exclude = {value}  # keep\nline-length = 1\n"})
    planned = run(root)
    assert statuses(planned) == {"ruff": "updated"}
    after = (root / "pyproject.toml").read_text()
    assert after == f"[tool.ruff]\nextend-exclude = {expected}  # keep\nline-length = 1\n"


@pytest.mark.parametrize("pattern", [".seamspec", "./.seamspec/", ".*", "**/.seamspec", ".seamspec/**"])
def test_ruff_already_covered_is_left_alone(tmp_path: Path, pattern: str) -> None:
    text = f'[tool.ruff]\nexclude = ["{pattern}"]\n'
    root = project(tmp_path, {"pyproject.toml": text})
    assert statuses(run(root)) == {"ruff": "covered"}
    assert (root / "pyproject.toml").read_text() == text


def test_ruff_toml_wins_over_pyproject_and_gets_a_root_key(tmp_path: Path) -> None:
    """ruff reads ruff.toml and ignores [tool.ruff] when both exist; the key goes before ruff.toml's first table."""
    ruff = "# shared settings\nline-length = 100\n\n[lint]\nselect = ['E']\n"
    root = project(tmp_path, {"ruff.toml": ruff, "pyproject.toml": "[tool.ruff]\nline-length = 1\n"})
    planned = run(root)
    assert [(i.tool, i.path, i.status) for i in planned.items] == [("ruff", "ruff.toml", "added")]
    assert (root / "pyproject.toml").read_text() == "[tool.ruff]\nline-length = 1\n"
    data = tomllib.loads((root / "ruff.toml").read_text())
    assert data["extend-exclude"] == [".seamspec"] and "extend-exclude" not in data["lint"]


def test_only_subtables_of_tool_ruff_get_a_table_of_their_own(tmp_path: Path) -> None:
    before = '[tool.ruff.lint]\nselect = ["E"]\n'
    root = project(tmp_path, {"pyproject.toml": before})
    assert statuses(run(root)) == {"ruff": "added"}
    data = tomllib.loads((root / "pyproject.toml").read_text())
    assert data["tool"]["ruff"] == {"lint": {"select": ["E"]}, "extend-exclude": [".seamspec"]}


def test_dotted_keys_are_left_to_the_person(tmp_path: Path) -> None:
    text = "tool.ruff.line-length = 100\n"
    root = project(tmp_path, {"pyproject.toml": text})
    planned = run(root)
    assert statuses(planned) == {"ruff": "manual"} and "own table" in planned.items[0].why
    assert (root / "pyproject.toml").read_text() == text


def test_no_ruff_settings_means_nothing_to_do(tmp_path: Path) -> None:
    root = project(tmp_path, {"pyproject.toml": '[project]\nname = "x"\n'})
    assert run(root).items == []


# --- black, isort, flake8, pylint --------------------------------------------------------------------


def test_black_gets_a_pattern(tmp_path: Path) -> None:
    root = project(tmp_path, {"pyproject.toml": "[tool.black]\nline-length = 100\n"})
    assert statuses(run(root)) == {"black": "added"}
    pattern = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["black"]["extend-exclude"]
    assert pattern == r"^/\.seamspec/"


@pytest.mark.parametrize(
    ("written", "value"),
    [
        ("'^/build/'", r"^/build/|^/\.seamspec/"),
        ('"^/build/"', r"^/build/|^/\.seamspec/"),
        ("'''\n/(\n  # generated\n  build\n)/\n'''", "/(\n  # generated\n  build\n)/\n| ^/\\.seamspec/\n"),
    ],
)
def test_black_appends_to_an_existing_pattern(tmp_path: Path, written: str, value: str) -> None:
    root = project(tmp_path, {"pyproject.toml": f"[tool.black]\nextend-exclude = {written}\n"})
    assert statuses(run(root)) == {"black": "updated"}
    assert tomllib.loads((root / "pyproject.toml").read_text())["tool"]["black"]["extend-exclude"] == value


def test_isort_in_its_own_file_and_in_setup_cfg(tmp_path: Path) -> None:
    root = project(tmp_path, {".isort.cfg": "[settings]\nprofile = black\n", "setup.cfg": "[isort]\nskip = x\n"})
    planned = run(root)
    assert [(i.tool, i.path, i.status) for i in planned.items] == [("isort", ".isort.cfg", "added")]
    assert (root / ".isort.cfg").read_text() == "[settings]\nextend_skip = .seamspec\nprofile = black\n"
    assert (root / "setup.cfg").read_text() == "[isort]\nskip = x\n"  # isort reads .isort.cfg first


def test_isort_in_pyproject_adds_to_its_list(tmp_path: Path) -> None:
    root = project(tmp_path, {"pyproject.toml": '[tool.isort]\nextend_skip = ["gen"]\n'})
    assert statuses(run(root)) == {"isort": "updated"}
    assert tomllib.loads((root / "pyproject.toml").read_text())["tool"]["isort"]["extend_skip"] == ["gen", ".seamspec"]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("[flake8]\nmax-line-length = 100\n", "[flake8]\nextend-exclude = .seamspec\nmax-line-length = 100\n"),
        ("[flake8]\nextend-exclude = build,dist\n", "[flake8]\nextend-exclude = build,dist,.seamspec\n"),
        (
            "[flake8]\nextend-exclude =\n    build,\n    dist\n",
            "[flake8]\nextend-exclude =\n    build,\n    dist,\n    .seamspec\n",
        ),
    ],
)
def test_flake8(tmp_path: Path, before: str, after: str) -> None:
    root = project(tmp_path, {".flake8": before})
    run(root)
    assert (root / ".flake8").read_text() == after


def test_flake8_reads_setup_cfg_before_dot_flake8(tmp_path: Path) -> None:
    root = project(tmp_path, {"setup.cfg": "[metadata]\nname = x\n\n[flake8]\nselect = E\n", ".flake8": "[flake8]\n"})
    planned = run(root)
    assert [(i.tool, i.path) for i in planned.items] == [("flake8", "setup.cfg")]
    assert (root / ".flake8").read_text() == "[flake8]\n"


def test_pylint_in_pyproject_and_in_pylintrc(tmp_path: Path) -> None:
    root = project(tmp_path, {"pyproject.toml": "[tool.pylint.main]\njobs = 2\n"})
    assert statuses(run(root)) == {"pylint": "added"}
    assert tomllib.loads((root / "pyproject.toml").read_text())["tool"]["pylint"]["main"]["ignore-paths"] == [
        le.PYLINT_PATTERN
    ]
    other = project(tmp_path / "b", {".pylintrc": "[MAIN]\njobs=2\n"})
    assert statuses(run(other)) == {"pylint": "added"}
    assert (other / ".pylintrc").read_text() == f"[MAIN]\nignore-paths = {le.PYLINT_PATTERN}\njobs=2\n"


def test_pylint_ignore_already_naming_the_folder_counts(tmp_path: Path) -> None:
    root = project(tmp_path, {".pylintrc": "[MAIN]\nignore=CVS,.seamspec\n"})
    assert statuses(run(root)) == {"pylint": "covered"}


# --- pre-commit, prettier, eslint ----------------------------------------------------------------------


def test_pre_commit_gets_a_top_level_exclude(tmp_path: Path) -> None:
    before = "# hooks\nminimum_pre_commit_version: '3'\nrepos:\n  - repo: local\n    hooks: []\n"
    root = project(tmp_path, {".pre-commit-config.yaml": before})
    assert statuses(run(root)) == {"pre-commit": "added"}
    after = (root / ".pre-commit-config.yaml").read_text()
    assert after == "# hooks\nexclude: '^\\.seamspec/'\n" + before.removeprefix("# hooks\n")


def test_pre_commit_also_skips_the_vitest_tests(tmp_path: Path) -> None:
    root = project(tmp_path, {".pre-commit-config.yaml": "repos: []\n"})
    runners = {"vitest": type("R", (), {"harness_dir": "tests/seamspec", "filename": "{id}.test.ts"})()}
    run(root, runners)
    assert (root / ".pre-commit-config.yaml").read_text().startswith("exclude: '^(\\.seamspec|tests/seamspec)/'\n")


@pytest.mark.parametrize(
    ("exclude", "status"),
    [("'^(\\.seamspec|docs)/'", "covered"), ("^docs/", "manual"), ("|\n  ^docs/", "manual")],
)
def test_an_existing_pre_commit_exclude_is_never_rewritten(tmp_path: Path, exclude: str, status: str) -> None:
    text = f"exclude: {exclude}\nrepos: []\n"
    root = project(tmp_path, {".pre-commit-config.yaml": text})
    planned = run(root)
    assert statuses(planned) == {"pre-commit": status}
    assert (root / ".pre-commit-config.yaml").read_text() == text
    if status == "manual":
        assert ".seamspec/" in planned.items[0].line


def test_prettier_gets_an_ignore_file(tmp_path: Path) -> None:
    root = project(tmp_path, {".prettierrc": "{}\n"})
    runners = {"vitest": type("R", (), {"harness_dir": "tests/seamspec", "filename": "{id}.test.ts"})()}
    assert statuses(run(root, runners)) == {"prettier": "added"}
    lines = (root / ".prettierignore").read_text().splitlines()
    assert lines[1:] == [".seamspec/", "tests/seamspec/"]
    package = '{"devDependencies": {"prettier": "3"}}'
    other = project(tmp_path / "b", {"package.json": package, ".prettierignore": "dist\n"})
    assert statuses(run(other)) == {"prettier": "updated"}
    assert (other / ".prettierignore").read_text().splitlines()[0] == "dist"
    assert statuses(run(other)) == {"prettier": "covered"}


def test_eslint_and_biome_are_reported_not_edited(tmp_path: Path) -> None:
    root = project(tmp_path, {"eslint.config.js": "export default [];\n", "biome.json": '{"files": {}}\n'})
    planned = run(root)
    assert statuses(planned) == {"eslint": "manual", "biome": "manual"}
    assert (root / "eslint.config.js").read_text() == "export default [];\n"
    (root / "eslint.config.js").write_text('export default [{ignores: [".seamspec/"]}];\n')
    assert statuses(le.plan(root))["eslint"] == "covered"


# --- never break the person's file, never edit another tool's block --------------------------------------


def test_a_file_that_doesnt_parse_is_left_alone(tmp_path: Path) -> None:
    text = "[tool.ruff]\nline-length = \n"
    root = project(tmp_path, {"pyproject.toml": text, ".flake8": "[flake8\nselect = E\n"})
    planned = run(root)
    assert statuses(planned) == {"ruff": "manual", "flake8": "manual"}
    assert all(i.line for i in planned.items)  # what to add by hand
    assert (root / "pyproject.toml").read_text() == text


BLOCK = "# swerepo:begin\n[tool.ruff]\nline-length = 120{extra}\n# swerepo:end\n"


def test_another_tools_block_is_never_edited(tmp_path: Path) -> None:
    text = '[project]\nname = "x"\n\n' + BLOCK.format(extra="")
    root = project(tmp_path, {"pyproject.toml": text})
    planned = run(root)
    assert statuses(planned) == {"ruff": "manual"} and "swerepo's marked block" in planned.items[0].why
    assert (root / "pyproject.toml").read_text() == text


def test_a_block_that_already_excludes_it_is_fine(tmp_path: Path) -> None:
    text = "[tool.black]\nline-length = 100\n\n" + BLOCK.format(extra='\nextend-exclude = [".seamspec"]')
    root = project(tmp_path, {"pyproject.toml": text})
    planned = run(root)
    assert statuses(planned) == {"ruff": "covered", "black": "added"}
    after = (root / "pyproject.toml").read_text()
    assert after.endswith(BLOCK.format(extra='\nextend-exclude = [".seamspec"]'))  # the block is untouched


def test_a_second_run_changes_nothing(tmp_path: Path) -> None:
    root = project(
        tmp_path,
        {
            "pyproject.toml": "[tool.ruff]\nline-length = 1\n\n[tool.black]\n\n[tool.isort]\n\n[tool.pylint.main]\n",
            "setup.cfg": "[flake8]\n",
            ".pre-commit-config.yaml": "repos: []\n",
        },
    )
    first = run(root)
    assert set(statuses(first).values()) == {"added"}
    snapshot = {p.name: p.read_text() for p in root.iterdir()}
    second = run(root)
    assert set(statuses(second).values()) == {"covered"} and second.texts == {}
    assert {p.name: p.read_text() for p in root.iterdir()} == snapshot


# --- init and doctor -----------------------------------------------------------------------------------


def test_init_shows_each_change_and_doctor_stops_warning(tmp_path: Path) -> None:
    root = project(tmp_path, {"pyproject.toml": '[project]\nname = "x"\n\n[tool.ruff]\nline-length = 100\n'})
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    first = runner.invoke(app, ["init", "--path", str(root), "--no-plugin", "--no-ci", "--hosts", "none"])
    assert first.exit_code == 0, first.output
    assert '  added     pyproject.toml (ruff): extend-exclude = [".seamspec"]' in first.output
    assert not [f for f in doctor.run(root).findings if f.check == "linters"]
    second = runner.invoke(app, ["init", "--path", str(root), "--no-plugin", "--no-ci", "--hosts", "none"])
    assert "Linters and formatters" not in second.output


def test_doctor_names_what_to_add(tmp_path: Path) -> None:
    root = project(tmp_path, {"pyproject.toml": "[tool.ruff]\nline-length = 100\n"})
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    runner.invoke(app, ["init", "--path", str(root), "--no-plugin", "--no-ci", "--hosts", "none"])
    (root / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n")  # someone removed it again
    found = [f.message for f in doctor.run(root).findings if f.check == "linters"]
    assert found and 'extend-exclude = [".seamspec"]' in found[0] and "seamspec init" in found[0]


# --- the real tools ------------------------------------------------------------------------------------


def tool(name: str) -> str:
    path = BIN / name
    if not path.exists():
        pytest.skip(f"{name} isn't installed (uv sync installs the dev tools)")
    return str(path)


def test_the_real_tools_skip_seamspec_after_init(tmp_path: Path) -> None:
    root = project(
        tmp_path,
        {
            "pyproject.toml": '[project]\nname = "x"\n\n[tool.ruff]\n\n[tool.black]\n\n[tool.isort]\n'
            "\n[tool.pylint.main]\n",
            ".flake8": "[flake8]\n",
            ".seamspec/tests/test_inv_1a2b3c4d.py": LOCKED,
            "src/app.py": "import os,sys\n",
        },
    )
    formatters = [[tool("ruff"), "format", "."], [tool("black"), "."], [tool("isort"), "."]]
    linters = [[tool("ruff"), "check", "."], [tool("flake8"), "."], [tool("pylint"), "--recursive=y", "."]]

    def output(command: list[str]) -> str:
        out = subprocess.run(command, cwd=root, capture_output=True, text=True)
        return out.stdout + out.stderr

    assert all(".seamspec/" in output(c) for c in linters)  # without the exclusions, they reach it
    run(root)
    for command in linters:
        out = output(command)
        assert "app.py" in out and ".seamspec/" not in out, (command, out)  # it ran, and only on the project
    for command in formatters:
        (root / "src/app.py").write_text("import os,sys\nx = {  'a':1 }\n")
        done = subprocess.run(command, cwd=root, capture_output=True, text=True)
        assert done.returncode == 0, (command, done.stderr)
        assert (root / "src/app.py").read_text() != "import os,sys\nx = {  'a':1 }\n", command
        assert (root / ".seamspec/tests/test_inv_1a2b3c4d.py").read_text() == LOCKED, command


def test_pre_commit_never_hands_a_locked_test_to_a_hook(tmp_path: Path) -> None:
    hook = (
        "repos:\n  - repo: local\n    hooks:\n      - id: show\n        name: show\n        language: system\n"
        "        types: [python]\n        entry: python3 -c \"import sys; print('GOT', sys.argv[1:])\"\n"
    )
    files = {".pre-commit-config.yaml": hook, ".seamspec/tests/test_inv_1.py": LOCKED, "a.py": "x=1\n"}
    root = project(tmp_path, files)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    env = {**os.environ, "PRE_COMMIT_HOME": str(tmp_path / "pc"), "PATH": f"{BIN}{os.pathsep}{os.environ['PATH']}"}

    def hooks_got() -> str:
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
        out = subprocess.run([tool("pre-commit"), "run", "--all-files", "--verbose"], cwd=root, env=env,
                             capture_output=True, text=True)  # fmt: skip
        assert "GOT" in out.stdout, out.stdout + out.stderr
        return out.stdout

    assert ".seamspec/" in hooks_got()
    run(root)
    assert ".seamspec/" not in hooks_got() and "a.py" in hooks_got()


def test_seamspecs_own_repository_is_already_covered() -> None:
    planned = le.plan(Path(__file__).resolve().parents[1])
    assert planned.changes == [] and planned.problems == []


# --- edge cases from the peer review (notes: I13 round 1) ---------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "value"),
    [
        ("'^(\\.seamspec|docs)/'  # keep out", "^(\\.seamspec|docs)/"),
        ('"^(\\\\.seamspec|docs)/"  # keep out', "^(\\.seamspec|docs)/"),
        ("^\\.seamspec/\t# tab before the comment", "^\\.seamspec/"),
        ('"^café/"', "^café/"),
        ('"\\x41\\u00e9\\N"', "Aé\x85"),
        ('"^(\\x|docs)/"', None),  # a truncated escape: pre-commit couldn't load it either
        ('"^\\q/"', None),
        ('"^a" b"', None),
    ],
)
def test_pre_commit_exclude_is_read_as_yaml_reads_it(raw: str, value: str | None) -> None:
    assert le._yaml_scalar(raw) == value


def test_a_pre_commit_exclude_seamspec_cant_read_is_reported_not_a_crash(tmp_path: Path) -> None:
    root = project(tmp_path, {".pre-commit-config.yaml": 'exclude: "^(\\x|docs)/"\nrepos: []\n'})
    planned = run(root)
    assert statuses(planned) == {"pre-commit": "manual"} and "doesn't read" in planned.items[0].why


def test_pylint_options_straight_under_tool_pylint(tmp_path: Path) -> None:
    text = '[tool.pylint]\ndisable = ["C0114"]\nignore-paths = ["^build/.*"]\n'
    root = project(tmp_path, {"pyproject.toml": text})
    assert statuses(run(root)) == {"pylint": "updated"}
    pylint = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["pylint"]
    assert pylint == {"disable": ["C0114"], "ignore-paths": ["^build/.*", le.PYLINT_PATTERN]}  # no [tool.pylint.main]
    assert statuses(run(root)) == {"pylint": "covered"}
    fresh = project(tmp_path / "b", {"pyproject.toml": "[tool.pylint]\njobs = 2\n"})
    run(fresh)
    pylint = tomllib.loads((fresh / "pyproject.toml").read_text())["tool"]["pylint"]
    assert pylint == {"jobs": 2, "ignore-paths": [le.PYLINT_PATTERN]}
    only_sections = project(tmp_path / "c", {"pyproject.toml": "[tool.pylint.format]\nmax-line-length = 100\n"})
    run(only_sections)
    assert "main" in tomllib.loads((only_sections / "pyproject.toml").read_text())["tool"]["pylint"]
    twice = '[tool.pylint]\nignore-paths = ["a"]\n\n[tool.pylint.main]\nignore-paths = ["b"]\n'
    both = project(tmp_path / "d", {"pyproject.toml": twice})
    assert statuses(run(both)) == {"pylint": "manual"}
    assert (both / "pyproject.toml").read_text() == twice


def test_pylintrc_inline_comment_keeps_the_item_out_of_the_comment(tmp_path: Path) -> None:
    root = project(tmp_path, {".pylintrc": "[MAIN]\nignore-paths = ^build/.*  # generated build dir\n"})
    assert statuses(run(root)) == {"pylint": "updated"}
    after = f"[MAIN]\nignore-paths = ^build/.*,{le.PYLINT_PATTERN}  # generated build dir\n"
    assert (root / ".pylintrc").read_text() == after
    assert statuses(run(root)) == {"pylint": "covered"}
    hidden = project(tmp_path / "b", {".pylintrc": f"[MAIN]\nignore-paths = ^build/.*  # {le.PYLINT_PATTERN}\n"})
    assert statuses(le.plan(hidden)) == {"pylint": "updated"}  # pylint never sees a pattern inside a comment


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            "[flake8]\nextend-exclude = build  # generated\n",
            "[flake8]\nextend-exclude = build,.seamspec  # generated\n",
        ),
        ("[flake8]\nextend-exclude:\n", "[flake8]\nextend-exclude: .seamspec\n"),
        (
            "[flake8]\nextend-exclude =\n    build,  # generated\n    dist  # also\n",
            "[flake8]\nextend-exclude =\n    build,  # generated\n    dist,  # also\n    .seamspec\n",
        ),
    ],
)
def test_ini_comments_and_colons(tmp_path: Path, before: str, after: str) -> None:
    root = project(tmp_path, {".flake8": before})
    assert statuses(run(root)) == {"flake8": "updated"}
    assert (root / ".flake8").read_text() == after


def test_isort_reading_a_hash_as_part_of_the_value_is_left_to_the_person(tmp_path: Path) -> None:
    text = "[settings]\nextend_skip = build  # generated\n"
    root = project(tmp_path, {".isort.cfg": text})
    assert statuses(run(root)) == {"isort": "manual"}  # isort keeps "# generated" in the value
    assert (root / ".isort.cfg").read_text() == text


def test_a_root_key_never_lands_in_a_block_or_under_a_headers_comment(tmp_path: Path) -> None:
    text = 'line-length = 100\n\n# swerepo:begin\n[lint]\nselect = ["E"]\n# swerepo:end\n'
    root = project(tmp_path, {"ruff.toml": text})
    assert statuses(run(root)) == {"ruff": "added"}
    after = (root / "ruff.toml").read_text()
    assert after == 'line-length = 100\nextend-exclude = [".seamspec"]\n\n' + text.split("\n\n", 1)[1]
    commented = project(tmp_path / "b", {"ruff.toml": 'line-length = 100\n# Lint rules\n[lint]\nselect = ["E"]\n'})
    run(commented)
    lines = (commented / "ruff.toml").read_text().splitlines()
    assert lines[:3] == ["line-length = 100", 'extend-exclude = [".seamspec"]', "# Lint rules"]


def test_nothing_is_appended_inside_a_block_that_runs_to_the_end(tmp_path: Path) -> None:
    for rel, text in (("ruff.toml", "# swerepo:begin\n[lint]\n"), (".pylintrc", "# swerepo:begin\njobs = 2\n")):
        root = project(tmp_path / rel, {rel: text})
        planned = run(root)
        assert [i.status for i in planned.items] == ["manual"], (rel, planned.items)
        assert (root / rel).read_text() == text


@pytest.mark.parametrize("written", ['""', "'''\n  # nothing yet\n'''"])
def test_black_with_an_empty_pattern_gets_one_that_works(tmp_path: Path, written: str) -> None:
    root = project(tmp_path, {"pyproject.toml": f"[tool.black]\nextend-exclude = {written}\n"})
    assert le._black_covers(tomllib.loads(f"x = {written}")["x"]) is False
    assert statuses(run(root)) == {"black": "updated"}
    pattern = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["black"]["extend-exclude"]
    assert not pattern.lstrip().startswith("|") and le._black_covers(pattern)


def test_black_ignores_a_zero_length_match_as_black_does() -> None:
    assert le._black_covers("|^/\\.seamspec/") is False  # the empty alternative matches first, at length 0
    assert le._black_covers("^/\\.seamspec/") is True


@pytest.mark.parametrize(
    ("setting", "status"),
    [
        ('extend-exclude = ["*/tests/*"]', "updated"),
        ('extend-exclude = [".seamspec/tests"]', "updated"),
        ('exclude = "build/*"', "added"),  # a string where ruff wants a list covers nothing
        ('extend-exclude = [".seamspec/*"]', "covered"),
    ],
)
def test_ruff_covered_means_the_whole_folder(tmp_path: Path, setting: str, status: str) -> None:
    root = project(tmp_path, {"pyproject.toml": f"[tool.ruff]\n{setting}\n"})
    assert statuses(le.plan(root)) == {"ruff": status}


VITEST = {"vitest": type("R", (), {"harness_dir": "./tests/seamspec/", "filename": "{id}.test.ts"})()}


def test_eslint_must_name_every_folder(tmp_path: Path) -> None:
    root = project(tmp_path, {"eslint.config.js": 'export default [{ignores: [".seamspec/"]}];\n'})
    assert statuses(le.plan(root, VITEST)) == {"eslint": "manual"}  # tests/seamspec/ isn't ignored
    (root / "eslint.config.js").write_text('export default [{ignores: [".seamspec/", "tests/seamspec/"]}];\n')
    assert statuses(le.plan(root, VITEST)) == {"eslint": "covered"}
    pkg = project(tmp_path / "b", {"package.json": '{"eslintConfig": {"ignorePatterns": [".seamspec/"]}}'})
    assert statuses(le.plan(pkg)) == {"eslint": "covered"}


def test_prettierignore_must_skip_the_whole_folder(tmp_path: Path) -> None:
    root = project(tmp_path, {".prettierrc": "{}\n", ".prettierignore": "*.test.ts\n"})
    assert statuses(run(root, VITEST)) == {"prettier": "updated"}
    lines = (root / ".prettierignore").read_text().splitlines()
    assert lines == ["*.test.ts", f"# {le.COMMENT}", ".seamspec/", "tests/seamspec/"]  # not only its tests
    assert statuses(le.plan(root, VITEST)) == {"prettier": "covered"}


def test_harness_folders_are_normalised() -> None:
    assert le.outside_harnesses(VITEST) == ["tests/seamspec/"]


def test_line_endings_are_kept(tmp_path: Path) -> None:
    root = project(tmp_path, {})
    (root / "pyproject.toml").write_bytes(b'[project]\r\nname = "x"\r\n\r\n[tool.ruff]\r\nline-length = 100\r\n')
    run(root)
    assert (root / "pyproject.toml").read_bytes() == (
        b'[project]\r\nname = "x"\r\n\r\n[tool.ruff]\r\nextend-exclude = [".seamspec"]\r\nline-length = 100\r\n'
    )


@pytest.mark.parametrize("deps", ['[dependency-groups]\ndev = ["ruff>=0.6"]\n', '[project]\ndependencies = ["Ruff"]\n'])
def test_ruff_with_no_settings_is_named_not_configured(tmp_path: Path, deps: str) -> None:
    root = project(tmp_path, {"pyproject.toml": deps})
    planned = run(root)
    assert statuses(planned) == {"ruff": "manual"} and "[tool.ruff]" in planned.items[0].line
    assert (root / "pyproject.toml").read_text() == deps  # SeamSpec doesn't create its settings
    nested = project(tmp_path / "mono", {"pyproject.toml": "[tool.ruff]\nline-length = 1\n"}) / "pkg"
    nested.mkdir()
    (nested / "pyproject.toml").write_text(deps)
    assert statuses(le.plan(nested)) == {}  # a parent folder's settings govern it


def test_black_with_no_settings_is_named(tmp_path: Path) -> None:
    root = project(tmp_path, {"pyproject.toml": '[project]\noptional-dependencies = {dev = ["black"]}\n'})
    assert statuses(le.plan(root)) == {"black": "manual"}


def test_init_on_a_vitest_project_with_prettier_and_pre_commit(tmp_path: Path) -> None:
    files = {
        "package.json": '{"devDependencies": {"vitest": "3", "prettier": "3"}}\n',
        ".pre-commit-config.yaml": "repos: []\n",
        "vitest.config.ts": "export default {};\n",
    }
    root = project(tmp_path, files)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    out = runner.invoke(app, ["init", "--path", str(root), "--no-plugin", "--no-ci", "--hosts", "none"])
    assert out.exit_code == 0, out.output
    assert "vitest" in (root / ".seamspec/config.toml").read_text(), "init should set up a vitest runner"
    assert (root / ".pre-commit-config.yaml").read_text().startswith("exclude: '^(\\.seamspec|tests/seamspec)/'")
    assert (root / ".prettierignore").read_text().splitlines()[1:] == [".seamspec/", "tests/seamspec/"]
    assert not [f for f in doctor.run(root).findings if f.check == "linters"]


@pytest.mark.parametrize(
    "files",
    [
        {"pyproject.toml": '[tool.pylint]\ndisable = ["C0114"]\nignore-paths = ["^build/.*"]\n'},
        {".pylintrc": "[MAIN]\ndisable = C0114\nignore-paths = ^build/.*  # generated build dir\n"},
    ],
)
def test_real_pylint_keeps_the_persons_exclusions_and_skips_seamspec(tmp_path: Path, files: dict[str, str]) -> None:
    root = project(tmp_path, {**files, "build/bad.py": "import os,sys\n", ".seamspec/tests/test_inv_1.py": LOCKED})
    run(root)
    out = subprocess.run([tool("pylint"), "--recursive=y", "."], cwd=root, capture_output=True, text=True)
    assert "test_inv_1" not in out.stdout and "Module bad" not in out.stdout, out.stdout


def test_real_black_with_an_empty_pattern(tmp_path: Path) -> None:
    root = project(tmp_path, {"pyproject.toml": '[tool.black]\nextend-exclude = ""\n', ".seamspec/t.py": LOCKED})
    run(root)
    subprocess.run([tool("black"), "."], cwd=root, capture_output=True, check=True)
    assert (root / ".seamspec/t.py").read_text() == LOCKED


PYLINT_A = "[tool.pylint.main]\nignore-paths = "


@pytest.mark.parametrize(
    ("name", "rel", "text", "status"),
    [
        ("flake8", ".flake8", "[flake8]\nextend-exclude = **/.*\n", "updated"),
        ("flake8", ".flake8", "[flake8]\nextend-exclude = **/.seamspec/**\n", "updated"),
        ("flake8", ".flake8", "[flake8]\nextend-exclude = ./.seamspec/\n", "covered"),
        ("flake8", ".flake8", "[flake8]\nextend-exclude = .*\n", "covered"),
        ("isort", ".isort.cfg", "[settings]\nskip_glob = .seamspec/\n", "added"),
        ("isort", ".isort.cfg", "[settings]\nskip_glob = ./.seamspec\n", "added"),
        ("isort", ".isort.cfg", "[settings]\nskip_glob = .seamspec/*\n", "covered"),
        ("isort", ".isort.cfg", "[settings]\nskip_glob = */.seamspec\n", "covered"),
        ("isort", "pyproject.toml", '[tool.isort]\nskip = ["/.seamspec"]\n', "added"),
        ("isort", "pyproject.toml", '[tool.isort]\nskip = ["./.seamspec/"]\n', "covered"),
        ("pylint", "pyproject.toml", f'{PYLINT_A}[""]\n', "updated"),
        ("pylint", "pyproject.toml", f'{PYLINT_A}["[.]seamspec/tests/"]\n', "updated"),
        ("pylint", "pyproject.toml", f'{PYLINT_A}["^\\\\.seamspec"]\n', "updated"),  # pylint turns `\\` into `/`
        ("pylint", "pyproject.toml", f'{PYLINT_A}"^build/.*, (.*/)?[.]seamspec/.*"\n', "covered"),
        ("pylint", "pyproject.toml", '[tool.pylint]\nignore = ".seamspec"\n'
         '[tool.pylint.main]\nignore = ["CVS"]\n', "added"),
        ("pylint", "pyproject.toml", '[tool.pylint.basic]\nignore = [".seamspec"]\n', "covered"),
        ("pylint", ".pylintrc", "[MAIN]\nignore=.seamspec\n[BASIC]\nignore=CVS\n", "added"),
        ("pylint", "setup.cfg", "[pylint.basic]\nignore=.seamspec\n", "covered"),
    ],
)  # fmt: skip
def test_covered_means_what_the_real_tool_does(tmp_path: Path, name: str, rel: str, text: str, status: str) -> None:
    """Gemini review I13-F08: each case is checked against the installed tool, before and after `init`."""
    root = project(tmp_path, {rel: text})
    (root / ".seamspec/tests").mkdir(parents=True, exist_ok=True)
    (root / ".seamspec/proposed/inv_1").mkdir(parents=True, exist_ok=True)
    for test in (".seamspec/tests/test_inv_1.py", ".seamspec/proposed/inv_1/test_inv_1.py"):
        (root / test).write_text("import sys\nimport os\n")
    command = {
        "flake8": [tool("flake8"), "."],
        "isort": [tool("isort"), "--check", "."],
        "pylint": [tool("pylint"), "--recursive=y", "--persistent=n", "--disable=all", "--enable=unused-import", "."],
    }[name]

    def checked() -> bool:
        out = subprocess.run(command, cwd=root, capture_output=True, text=True)
        return ".seamspec" in out.stdout + out.stderr

    assert checked() == (status != "covered")
    assert statuses(run(root)) == {name: status}
    assert not checked()


def test_pylint_ignore_paths_is_extended_in_the_section_that_counts(tmp_path: Path) -> None:
    """I13-F08: a later section replaces an earlier one, whatever its name, so `build/` must stay ignored."""
    for rel, text in (
        ("pyproject.toml", '[tool.pylint.main]\njobs = 1\n[tool.pylint.basic]\nignore-paths = ["^build/.*"]\n'),
        (".pylintrc", "[MAIN]\njobs=1\n[BASIC]\nignore-paths=^build/.*\n"),
    ):
        root = project(tmp_path / rel, {rel: text})
        assert statuses(run(root)) == {"pylint": "updated"}
        after = (root / rel).read_text()
        assert after.count("ignore-paths") == 1 and "^build/.*" in after and le.PYLINT_PATTERN in after


def test_a_root_key_can_follow_a_closed_block(tmp_path: Path) -> None:
    """I13-F09: only the place the key lands has to be outside the block; `#` inside a string isn't a comment."""
    block = "# swerepo:begin\nline-length = 120\n# swerepo:end\n"
    root = project(tmp_path, {"ruff.toml": f'{block}\ntarget-version = "py312"\n'})
    assert statuses(run(root)) == {"ruff": "added"}
    after = (root / "ruff.toml").read_text()
    assert after.startswith(block) and tomllib.loads(after)["extend-exclude"] == [".seamspec"]
    text = 'cache-dir = """\n# x"""\n[lint]\n'
    other = project(tmp_path / "b", {"ruff.toml": text})
    assert statuses(run(other)) == {"ruff": "added"}
    assert tomllib.loads((other / "ruff.toml").read_text())["cache-dir"] == "# x"


# --- Copilot's review of PR #130 --------------------------------------------------------------------------


def untouched(root: Path, runners: dict | None = None) -> dict[str, str]:
    """Statuses after init, having checked that no file changed."""
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    planned = run(root, runners)
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before
    assert all(i.line and i.why for i in planned.problems)
    return statuses(planned)


def js_runner(**settings: object) -> dict:
    return {"js": type("R", (), settings)()}


def test_a_runners_confirmed_settings_file_is_left_to_the_person(tmp_path: Path) -> None:
    root = project(tmp_path, {"pyproject.toml": "[tool.ruff]\nline-length = 100\n"})
    runners = {"pytest": RunnerCfg(cmd=["pytest"], filename="test_{id}.py", config_files=["./pyproject.toml"])}
    assert untouched(root, runners) == {"ruff": "manual"}
    assert "seamspec review" in le.plan(root, runners).items[0].why


def test_a_linked_settings_file_stays_a_link(tmp_path: Path) -> None:
    root = project(tmp_path, {"shared/ruff.toml": "line-length = 100\n"})
    (root / "ruff.toml").symlink_to("shared/ruff.toml")
    assert untouched(root) == {"ruff": "manual"}
    assert (root / "ruff.toml").is_symlink()


def test_one_file_that_cant_be_written_doesnt_stop_the_others(tmp_path: Path, monkeypatch, capsys) -> None:
    files = {"pyproject.toml": "[tool.ruff]\n", ".flake8": "[flake8]\n", ".prettierrc": "{}\n"}
    root = project(tmp_path, files)
    monkeypatch.setattr(cli, "load_config", lambda root: type("C", (), {"runners": {}})())
    real = le.atomic_write

    def write(path: Path, text: str, **kw: object) -> None:
        if path.name == ".flake8":
            raise PermissionError(13, "Permission denied")
        real(path, text, **kw)

    monkeypatch.setattr(le, "atomic_write", write)
    cli._init_lint(root)
    out = capsys.readouterr().out
    assert "added     pyproject.toml (ruff)" in out and "added     .prettierignore (prettier)" in out
    assert "not saved .flake8 (flake8)" in out and "couldn't write .flake8" in out
    assert (root / ".prettierignore").exists() and (root / ".flake8").read_text() == "[flake8]\n"


@pytest.mark.parametrize("value", ["ruff = false", 'black = "x"', "isort = 1"])
def test_a_tool_setting_that_isnt_a_table_is_reported(tmp_path: Path, value: str) -> None:
    root = project(tmp_path, {"pyproject.toml": f"[tool]\n{value}\n"})
    assert untouched(root) == {value.split()[0]: "manual"}


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("ruff.toml", 'extend-exclude = [\n  "a",\n# swerepo:begin\n  "b",\n]\n# swerepo:end\n'),
        (".prettierignore", "dist\n# swerepo:begin\nbuild\n"),
    ],
)
def test_a_list_that_reaches_into_a_marked_block_is_left_alone(tmp_path: Path, name: str, text: str) -> None:
    root = project(tmp_path, {name: text, **({".prettierrc": "{}\n"} if "prettier" in name else {})})
    assert list(untouched(root).values()) == ["manual"]


def test_an_ini_item_goes_before_a_block_inside_the_list(tmp_path: Path) -> None:
    block = "# swerepo:begin\n    b\n# swerepo:end\n"
    root = project(tmp_path, {".flake8": f"[flake8]\nextend-exclude =\n    a,\n{block}"})
    assert statuses(run(root)) == {"flake8": "updated"}
    assert (root / ".flake8").read_text() == f"[flake8]\nextend-exclude =\n    a,\n    .seamspec\n{block}"


def test_an_exclusion_inherited_from_default_isnt_replaced(tmp_path: Path) -> None:
    root = project(tmp_path, {".flake8": "[DEFAULT]\nextend-exclude = build\n\n[flake8]\nmax-line-length = 100\n"})
    assert untouched(root) == {"flake8": "manual"}


@pytest.mark.parametrize(
    ("name", "text"),
    [
        (".flake8", "[flake8]\nextend-exclude = test_inv_1.py\n"),
        (".flake8", "[flake8]\nextend-exclude = test_inv_*.py\n"),
        ("pyproject.toml", '[tool.isort]\nskip_glob = ["*/test_inv_*.py"]\n'),
        ("pyproject.toml", "[tool.black]\nextend-exclude = 'test_inv_'\n"),
        (".pylintrc", "[MAIN]\nignore-paths = .*test_inv_.*\n"),
    ],
)
def test_matching_the_tests_by_name_isnt_skipping_the_folder(tmp_path: Path, name: str, text: str) -> None:
    root = project(tmp_path, {name: text})
    assert list(statuses(run(root)).values())[0] in ("added", "updated")
    assert list(statuses(le.plan(root)).values()) == ["covered"]


def test_ruffs_extend_keeps_the_exclusions_it_inherits(tmp_path: Path) -> None:
    root = project(
        tmp_path,
        {
            "base.toml": 'extend-exclude = ["vendor"]\nexclude = ["old"]\n',
            "ruff.toml": 'extend = "base.toml"\n',
            **{f"{d}/a.py": "import os\n" for d in ("vendor", "old", "src", ".seamspec/tests")},
        },
    )
    check = [tool("ruff"), "check", "--no-cache", "--output-format", "concise", "."]

    def checked() -> set[str]:
        out = subprocess.run(check, cwd=root, capture_output=True, text=True).stdout
        return {line.split(":")[0] for line in out.splitlines() if "F401" in line}

    assert checked() == {"src/a.py", ".seamspec/tests/a.py"}
    assert statuses(run(root)) == {"ruff": "added"}
    assert checked() == {"src/a.py"}  # vendor and old are still left out


@pytest.mark.parametrize(
    "text",
    [
        "exclude: '\\.py$'\nrepos: []\n",
        "'exclude': '^vendor/'\nrepos: []\n",
        '"exclude": ^vendor/\nrepos: []\n',
        "{repos: [], exclude: ^vendor/}\n",
        "exclude: ^vendor/\n  |^build/\nrepos: []\n",
        "exclude: ^a/\nexclude: ^\\.seamspec/\nrepos: []\n",
    ],
)
def test_pre_commits_own_exclude_is_found_however_its_written(tmp_path: Path, text: str) -> None:
    assert untouched(project(tmp_path, {".pre-commit-config.yaml": text}), VITEST) == {"pre-commit": "manual"}


def test_a_quoted_exclude_that_covers_them_counts(tmp_path: Path) -> None:
    root = project(tmp_path, {".pre-commit-config.yaml": "\"exclude\": '^\\.seamspec/'\nrepos: []\n"})
    assert untouched(root) == {"pre-commit": "covered"}


@pytest.mark.parametrize(("name", "tool_name"), [(".prettierignore", "prettier"), (".flake8", "flake8")])
def test_a_file_that_cant_be_read_is_never_replaced(tmp_path: Path, name: str, tool_name: str) -> None:
    root = project(tmp_path, {".prettierrc": "{}\n"} if tool_name == "prettier" else {})
    (root / name).write_bytes(b"# caf\xe9\ndist\n")
    assert untouched(root) == {tool_name: "manual"}


def test_prettierignore_that_brings_proposed_tests_back_isnt_covered(tmp_path: Path) -> None:
    text = ".seamspec/**\n!.seamspec/proposed/\n!.seamspec/proposed/**\n"
    root = project(tmp_path, {".prettierrc": "{}\n", ".prettierignore": text})
    assert statuses(run(root)) == {"prettier": "updated"}
    assert (root / ".prettierignore").read_text().endswith("\n.seamspec/\n")
    assert statuses(le.plan(root)) == {"prettier": "covered"}


@pytest.mark.parametrize(
    ("name", "text", "status"),
    [
        ("eslint.config.js", 'export default [{files: [".seamspec/**"], rules: {}}];\n', "manual"),
        ("eslint.config.js", 'export default [{ignores: [".seamspec/"], rules: {semi: 2}}];\n', "manual"),
        ("eslint.config.js", '// {ignores: [".seamspec/"]}\nexport default [];\n', "manual"),
        ("eslint.config.js", 'export default [{ignores: [".seamspec/", "!.seamspec/tests/"]}];\n', "manual"),
        ("eslint.config.js", 'export default [{name: "x", ignores: ["dist/", "**/.seamspec/**"]}];\n', "covered"),
        ("eslint.config.js", 'const x = {ignores: [".seamspec/"]};\nexport default [];\n', "manual"),
        ("eslint.config.js", 'const c = [{ignores: [".seamspec/"]}];\nexport default c;\n', "covered"),
        ("eslint.config.js", 'const c = [];\nconst x = {ignores: [".seamspec/"]};\nexport default c;\n', "manual"),
        ("eslint.config.js", 'const c = []\nconst x = {ignores: [".seamspec/"]}\nexport default c\n', "manual"),
        ("eslint.config.js", 'const c = [\n  {ignores: [".seamspec/"]},\n]\nexport default c\n', "covered"),
        (".eslintrc.js", 'module.exports = {ignorePatterns: [".seamspec/"]};\n', "covered"),
        ("eslint.config.js", 'export default defineConfig([globalIgnores([".seamspec/"])]);\n', "covered"),
        (".eslintrc.json", '{"ignorePatterns": [".seamspec"], "rules": {}}\n', "covered"),
        ("biome.json", '{"files": {"includes": [".seamspec/**"]}}\n', "manual"),
        ("biome.jsonc", '{\n  // .seamspec is ours\n  "files": {}\n}\n', "manual"),
        ("biome.json", '{"files": {"includes": ["!.seamspec", "**"]}}\n', "manual"),
        ("biome.jsonc", '{\n  // ours\n  "files": {"includes": ["**", "!.seamspec"]},\n}\n', "covered"),
        ("biome.json", '{"files": {"ignore": [".seamspec/**"]}}\n', "covered"),
    ],
)
def test_eslint_and_biome_must_really_ignore_the_folder(tmp_path: Path, name: str, text: str, status: str) -> None:
    assert list(untouched(project(tmp_path, {name: text})).values()) == [status]


def test_tests_kept_beside_the_projects_own_are_excluded_by_name(tmp_path: Path) -> None:
    shared = js_runner(harness_dir="tests", filename="seamspec_{id}.test.ts")
    assert le.outside_harnesses(shared) == ["tests/seamspec_{id}.test.ts"]
    root = project(tmp_path, {".pre-commit-config.yaml": "repos: []\n", ".prettierrc": "{}\n"})
    run(root, shared)
    first = (root / ".pre-commit-config.yaml").read_text().splitlines()[0]
    pattern = re.compile(first.removeprefix("exclude: '").removesuffix("'"))
    ignore = pathspec.GitIgnoreSpec.from_lines((root / ".prettierignore").read_text().splitlines())
    for path, skipped in {
        "tests/seamspec_inv_1a2b3c4d.test.ts": True,
        ".seamspec/tests/x.py": True,
        "tests/app.test.ts": False,
        "tests/seamspec_inv_parser.test.ts": False,  # a project's own test, not a rule id
        "src/tests/seamspec_inv_1a2b3c4d.test.ts": False,
    }.items():
        assert bool(pattern.search(path)) == skipped and ignore.match_file(path) == skipped, path
    assert statuses(le.plan(root, shared)) == {"pre-commit": "covered", "prettier": "covered"}


# --- Copilot's second round -------------------------------------------------------------------------------


def test_a_regex_on_two_toml_lines_but_one_real_line_is_left_alone(tmp_path: Path) -> None:
    """A line break would switch black to verbose mode, where the space in the folder's name is ignored."""
    text = '[tool.black]\nextend-exclude = """\\\n^/generated files/"""\n'
    assert untouched(project(tmp_path, {"pyproject.toml": text})) == {"black": "manual"}


def test_a_quoted_toml_key_is_extended(tmp_path: Path) -> None:
    root = project(tmp_path, {"pyproject.toml": '[tool.ruff]\n"extend-exclude" = ["build"]\n'})
    assert statuses(run(root)) == {"ruff": "updated"}
    assert (root / "pyproject.toml").read_text() == '[tool.ruff]\n"extend-exclude" = ["build", ".seamspec"]\n'


def test_a_runners_settings_file_reached_through_a_link_is_left_alone(tmp_path: Path) -> None:
    root = project(tmp_path, {"pyproject.toml": "[tool.ruff]\n"})
    (root / "runner.toml").symlink_to("pyproject.toml")
    runners = {"pytest": RunnerCfg(cmd=["pytest"], filename="test_{id}.py", config_files=["runner.toml"])}
    assert untouched(root, runners) == {"ruff": "manual"}


def test_an_ignore_file_alone_means_prettier_is_used(tmp_path: Path) -> None:
    root = project(tmp_path, {".prettierignore": "dist\n"})
    assert statuses(run(root)) == {"prettier": "updated"}


@pytest.mark.parametrize("folder", ["seamspec-tests", "tests/team's-seamspec", "tests/[team]/seamspec", "a*b/seamspec",
                                    "#scratch/seamspec", "!scratch/seamspec"])  # fmt: skip
def test_folder_names_are_taken_literally(tmp_path: Path, folder: str) -> None:
    runners = js_runner(harness_dir=folder, filename="{id}.test.ts")
    root = project(tmp_path, {".pre-commit-config.yaml": "repos: []\n", ".prettierrc": "{}\n"})
    run(root, runners)
    first = (root / ".pre-commit-config.yaml").read_text().splitlines()[0]
    pattern = re.compile(le._yaml_scalar(first.removeprefix("exclude: ")) or "$x")
    ignore = pathspec.GitIgnoreSpec.from_lines((root / ".prettierignore").read_text().splitlines())
    rule = "/inv_1a2b3c4d.test.ts"
    for path, skipped in {
        folder + rule: True,
        f"packages/ui/{folder}{rule}": False,
        "tests/t/seamspec" + rule: False,
        "axb/seamspec" + rule: False,
    }.items():
        assert bool(pattern.search(path)) == skipped and ignore.match_file(path) == skipped, path
    assert statuses(le.plan(root, runners)) == {"pre-commit": "covered", "prettier": "covered"}


GATE_STEP = """repos:
  - repo: local
    hooks:
      - id: seamspec
        name: seamspec
        language: system
        entry: {entry}
        pass_filenames: false{extra}
      - id: other
        name: other
        language: system
        entry: "true"
        always_run: true
"""


@pytest.mark.parametrize("exclude", ["", "exclude: ^[.]seamspec/\n"])
def test_seamspecs_own_pre_commit_step_must_always_run(tmp_path: Path, exclude: str) -> None:
    text = exclude + GATE_STEP.format(entry="seamspec verify --all --gate", extra="")
    root = project(tmp_path, {".pre-commit-config.yaml": text})
    assert untouched(root) == {"pre-commit": "manual"}
    assert le.plan(root).items[0].line.startswith("`always_run: true` to the step that runs `seamspec verify`")
    fixed = exclude + GATE_STEP.format(entry="seamspec verify --all --gate", extra="\n        always_run: true  # yes")
    (root / ".pre-commit-config.yaml").write_text(fixed)
    assert statuses(run(root)) == {"pre-commit": "covered" if exclude else "added"}


def test_the_real_pre_commit_runs_the_gate_when_only_a_rule_changed(tmp_path: Path) -> None:
    """Why `always_run` matters: without it pre-commit skips the step, and a changed rule gets through."""
    bin_ = project(tmp_path / "bin", {"seamspec": "#!/bin/sh\necho GATE RAN\n"})
    (bin_ / "seamspec").chmod(0o755)
    env = {**os.environ, "PRE_COMMIT_HOME": str(tmp_path / "pc"), "PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}"}

    def commit_a_rule(name: str, extra: str) -> str:
        config = "exclude: '^[.]seamspec/'\n" + GATE_STEP.format(entry="seamspec verify --all --gate", extra=extra)
        root = project(tmp_path / name, {".pre-commit-config.yaml": config})
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(root)]
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-qm", "x"], check=True)
        project(tmp_path / name, {".seamspec/tests/test_inv_1a2b3c4d.py": LOCKED})
        subprocess.run([*git, "add", "-A"], check=True)
        out = subprocess.run(
            [tool("pre-commit"), "run", "--verbose"], cwd=root, env=env, capture_output=True, text=True
        )
        return out.stdout

    assert "GATE RAN" not in commit_a_rule("a", "")
    assert "GATE RAN" in commit_a_rule("b", "\n        always_run: true")


def test_a_config_above_the_project_is_reported_with_paths_from_there(tmp_path: Path) -> None:
    top = project(tmp_path, {".pre-commit-config.yaml": "repos: []\n", "services/api/x.py": ""})
    subprocess.run(["git", "init", "-q", str(top)], check=True)
    api = top / "services/api"
    assert untouched(api) == {"pre-commit": "manual"}
    item = le.plan(api).items[0]
    assert item.path == "../../.pre-commit-config.yaml" and "exclude: '^services/api/\\.seamspec/'" in item.line
    (top / ".pre-commit-config.yaml").write_text("exclude: '^services/api/\\.seamspec/'\nrepos: []\n")
    assert untouched(api) == {"pre-commit": "covered"}


# --- Copilot's third round --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "text", "added", "command"),
    [
        (".flake8", "[flake8]\nExtend-Exclude = build\n", ",.seamspec", ["flake8", "."]),
        (".isort.cfg", "[settings]\nExtend_Skip = build\n", ",.seamspec", ["isort", "--check", "."]),
        (".pylintrc", "[MAIN]\nIgnore-Paths = .*build.*\n", f",{le.PYLINT_PATTERN}", ["pylint", "--recursive=y", "."]),
    ],
)
def test_option_names_in_capitals_are_extended(
    tmp_path: Path, name: str, text: str, added: str, command: list[str]
) -> None:
    """All three read option names in any case; flake8 and pylint refuse a file that sets one twice."""
    code = {
        f"{d}/{f}.py": "import sys\nimport os\n" for d, f in (("src", "s"), ("build", "b"), (".seamspec/tests", "t"))
    }
    root = project(tmp_path, {name: text, **code})
    assert list(statuses(run(root)).values()) == ["updated"]
    assert (root / name).read_text() == text.rstrip("\n") + added + "\n"
    out = subprocess.run([tool(command[0]), *command[1:]], cwd=root, capture_output=True, text=True)
    said = out.stdout + out.stderr
    assert "s.py" in said and "b.py" not in said and "t.py" not in said, said


@pytest.mark.parametrize(
    "step",
    [
        "        entry: seamspec\n        args: [verify, --all, --gate]\n",
        "        entry: seamspec\n        args:\n          - verify\n          - --gate\n",
        "        entry: >-\n          seamspec\n          verify --all --gate\n",
        "        entry: uv run seamspec verify --gate\n        args:\n          - always_run: true\n",
    ],
)
def test_the_seamspec_step_is_found_however_its_written(tmp_path: Path, step: str) -> None:
    head = "repos:\n  - repo: local\n    hooks:\n      - id: rules\n        language: system\n"
    root = project(tmp_path, {".pre-commit-config.yaml": head + step})
    assert untouched(root) == {"pre-commit": "manual"} and "always_run" in le.plan(root).items[0].line
    (root / ".pre-commit-config.yaml").write_text(head + step + "        always_run: true\n")
    assert statuses(run(root)) == {"pre-commit": "added"}


def test_a_seamspec_step_in_a_form_that_cant_be_read_isnt_trusted(tmp_path: Path) -> None:
    flow = "repos:\n  - repo: local\n    hooks: [{id: x, entry: seamspec verify, always_run: true}]\n"
    assert untouched(project(tmp_path, {".pre-commit-config.yaml": flow})) == {"pre-commit": "manual"}
    other = "repos:\n  - repo: local\n    hooks:\n      - id: verify\n        exclude: ^[.]seamspec/\n"
    assert statuses(run(project(tmp_path / "b", {".pre-commit-config.yaml": other}))) == {"pre-commit": "added"}


def test_an_eslintignore_that_brings_files_back_wins(tmp_path: Path) -> None:
    files = {".eslintrc.json": '{"ignorePatterns": [".seamspec/"]}\n', ".eslintignore": "!.seamspec/tests/\n"}
    assert untouched(project(tmp_path, files)) == {"eslint": "manual"}


def test_mixed_line_endings_are_left_alone(tmp_path: Path) -> None:
    root = project(tmp_path, {})
    (root / "pyproject.toml").write_bytes(b"[tool.ruff]\r\nline-length = 100\n")
    assert untouched(root) == {"ruff": "manual"}
