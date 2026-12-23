---
id: ADR-20261201-7c4e
title: init keeps the project's linters and formatters out of SeamSpec's files
status: ACCEPTED
date: 2026-12-01
scopes: ["seamspec/installers/lint_exclusions.py", "seamspec/cli.py", "seamspec/core/doctor.py"]
invariants: []
supersedes: null
superseded_by: null
---

# ADR-20261201-7c4e: init keeps the project's linters and formatters out of SeamSpec's files

## Context

A locked rule test is hashed when a person approves it. Any later edit, whitespace included, is tampering: the commit check refuses it until a person supersedes the rule. ADR-20261013-c3f7 hit this in SeamSpec's own repository (ruff reached `.seamspec/tests/`) and noted that every project that lints its whole tree would meet it.

It happened again on 2026-12-01, while SWERepo set SeamSpec up on an established Python repository: its CI ran `ruff check .` and `ruff format --check .`, which reach `.seamspec/tests/`, and a `ruff format .` by a person or an agent would rewrite locked tests. Nothing in `seamspec init` prevented it.

Checked with the real tools (ruff 0.16, black 26.10, isort 9.0, flake8 7.5, pylint 4.1, pre-commit 4.7):

- With default settings, all five Python tools reach `.seamspec/` when run on the whole tree.
- With the exclusions below, none of them does, and they still check the project's own code.
- **Named files are different.** ruff, black, isort and flake8 apply their own excludes only to folders they walk; a file named on the command line is checked anyway (ruff and black only with `force-exclude`). pre-commit hands hooks file names, so a tool's own exclusion doesn't protect a commit. pre-commit's top-level `exclude:` does: with it, no hook receives the locked test.

## Decision

1. **`seamspec init` excludes SeamSpec's files in every linter and formatter the project configures**, on every run (setting up or refreshing). It is not a question: the owner decided it is a condition for SeamSpec to work, and a question invites a wrong answer. Each change is written, then printed (file, tool, what was written; `not saved` if writing that file failed; the others are still written), and the person sees it again in their diff.
2. **Which file and which key.** The file each tool actually reads (ruff: `.ruff.toml`, `ruff.toml`, then `[tool.ruff]`; isort: `.isort.cfg`, `[tool.isort]`, `setup.cfg`, `tox.ini`; flake8: `setup.cfg`, `tox.ini`, `.flake8`; pylint: `pylintrc`, `.pylintrc`, `[tool.pylint]` and its sections, `setup.cfg`, `tox.ini`; black: `[tool.black]`), and the additive option, so the project's own exclusions are never replaced: ruff `extend-exclude` (ruff adds it to the ones a file named in `extend` sets), black `extend-exclude` (a regex: `|^/\.seamspec/` is appended), isort `extend_skip`, flake8 `extend-exclude`, pylint `ignore-paths` (`(.*/)?[.]seamspec/.*`, no backslash, because pylint reads the pattern as both a POSIX and a Windows path). pylint reads options straight under `[tool.pylint]` as well as in its sections, and one replaces the other: an existing `ignore-paths` is extended where it is, and a new one goes beside the other options, never into a new section that would hide them. A tool only listed as a dependency, with no settings, isn't edited: creating `[tool.ruff]` or `[tool.black]` would stop ruff reading a parent folder's settings and both reading the person's own. `init` and `doctor` say what to add instead (for ruff, only when no folder above has settings).
3. **Edit as little as possible, and prove it.** One key right under the table header, or one list item (on its own line when the list has one item per line, and before an inline comment, which pylint strips). No TOML or ini library rewrites the file: the edit is made as text, then the result is parsed again and must equal the old settings plus exactly that value. If it doesn't, or the file doesn't parse, nothing is written and `init` says what to add by hand. Each file keeps its line endings. A setting that already covers the whole `.seamspec` folder, read as the tool reads it, is left alone, so a second `init` changes nothing. Read as the tool reads it means: black skips a path only on a non-empty match; pylint drops inline comments, flake8 and isort don't; a string where ruff wants a list covers nothing. Errors here are false greens, the one mistake this check must not make (peer review I13, round 1). Matching rule tests by name (`test_inv_*.py`) isn't covering the folder: the check also tries names no such pattern would match. An exclusion a section inherits (ini `[DEFAULT]`) is never replaced by a new one.
4. **Another tool's marked block is never edited** (`# <name>:begin` … `# <name>:end`, e.g. SWERepo's ruff settings in `pyproject.toml`), checked where the new text would go: a root key in `ruff.toml` goes above a block that holds the first table, and a TOML list that reaches into a block is left alone. Three more kinds of file are left to the person, with what to add: a symlink (writing would replace it with a copy of a shared file), one that mixes line endings, and a runner's `config_files` (a person confirms their fingerprint in `seamspec review`). If the block already excludes `.seamspec`, nothing changes; if it doesn't, `init` names it for the person.
5. **pre-commit:** a top-level `exclude: '^\.seamspec/'` is added when the file has none (with the JavaScript runners' harness folders when there are any, e.g. `^(\.seamspec|tests/seamspec)/`). An existing `exclude:` is found with or without quotes around the key, read (a one-line scalar, YAML escapes and a trailing comment included) and never rewritten: changing someone's regex is how a config breaks. If it doesn't cover the folders, or the file's top level isn't plain keys, `init` and `doctor` say what to add. A runner that keeps rule tests in a folder whose name doesn't contain `seamspec` (`tests/`) has only those files excluded (`inv_` and 8 hex digits, in each tool's syntax): the project's own tests may be beside them. The config is the one at the top of the git repository, with paths from there; one above the project is reported, never edited.
   **SeamSpec's own step must always run.** pre-commit skips a step left with no files, so with this exclusion a commit that changes only `.seamspec/` would skip a `seamspec verify` step, and a changed locked rule would get through. `init` asks for `always_run: true` on that step, and doesn't add the exclusion until it is there. A step counts as SeamSpec's when it has both words, `seamspec` and `verify`, wherever they are; one that runs SeamSpec through a script of the project's own can't be seen.
6. **JavaScript** (the owner chose to include it): when prettier is configured (an existing `.prettierignore` counts), `.prettierignore` gets `.seamspec/` and each JavaScript runner's harness folder (`tests/seamspec/`), created if missing; a folder counts as skipped only when everything in it is, by the lines after the last `!`. A file that exists but can't be read as UTF-8 is never replaced. eslint and biome configs are code or JSON SeamSpec shouldn't rewrite: `init` and `doctor` name what to ignore, and stop once the setting that ignores files, written as a list of strings, has every entry (eslint: an object with only `ignores`, `globalIgnores([…])`, `ignorePatterns` or `.eslintignore`; biome: `!` entries last in `files.includes`, or `files.ignore`). Naming the folder elsewhere, or in a comment, doesn't count. In a JavaScript config, only what the exported config sets counts. A config that builds its ignores in code keeps the warning, even if it works.
7. **`seamspec doctor`** reports every configured tool that doesn't skip SeamSpec's files, with the line to add.
8. **No new dependency:** `tomllib` and `configparser` from the standard library check the edits, and `pathspec` (already a dependency) reads `.prettierignore`. black, isort, flake8, pylint and pre-commit are added to the dev dependencies so the tests run the real tools.
9. **Release:** 0.1.4 (0.1.3 went out first with the review card), before 0.2.0, because SWERepo depends on it.

**Alternatives considered:**
- **Ask first.** Rejected by the owner: the answer is always yes, and Enter on a "no" default would leave a repository that fails its own CI.
- **`tomlkit` to edit TOML.** Keeps formatting well, but a new runtime dependency for one feature, and it still needs a check that nothing else changed. A text edit plus a parse check is smaller and fails safe.
- **Add `force-exclude = true` for ruff and black,** so named files are skipped too. It changes how the person's other excludes behave on named files; pre-commit's `exclude:` covers the case that matters without that.
- **Rewrite an existing pre-commit `exclude:` regex** (e.g. wrap it as `(?:old)|^\.seamspec/`). A verbose or anchored regex can change meaning; reported instead.

## Enforced Invariants

None yet. Candidate once merged: "after `seamspec init`, `ruff format .` and `ruff check .` in a project with `[tool.ruff]` never touch `.seamspec/`".

## Consequences

- A project that lints or formats its whole tree no longer fails CI on rule tests or rewrites them, from the first `init`.
- `init` now edits files it didn't create (`pyproject.toml`, `setup.cfg`, `.pre-commit-config.yaml`, …). Each edit is one line or one item, printed, and checked by parsing.
- Running a tool on a single named file inside `.seamspec/` (by hand, or an editor's format-on-save) still reaches it; SeamSpec's edit hook and the commit check remain the guard there.
- *Already covered* is decided by each tool's own matching rules, not one shared rule: they differ (flake8 makes `**/.seamspec` absolute, isort matches `skip_glob` as written, pylint reads patterns as Windows paths and lets a later section replace an earlier one). The tests check each case against the installed tool.
- Tools configured only through code (eslint, prettier's JS configs for ignore paths) or not detected (type checkers; a linter with no settings that `pyproject.toml` doesn't list as a dependency) are outside this change.
