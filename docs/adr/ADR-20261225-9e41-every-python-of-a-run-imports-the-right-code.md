---
id: ADR-20261225-9e41
title: Every Python of a check imports the code being checked, xdist workers included
status: ACCEPTED
date: 2026-12-27
scopes: ["seamspec/core/venvcopy.py", "seamspec/core/redgreen.py", "seamspec/core/snapshot.py", "tests/test_venvcopy.py", "tests/test_xdist.py"]
invariants: []
supersedes: null
superseded_by: null
---

# Every Python of a check imports the code being checked, xdist workers included

## Context

All the approved rules of a runner run in one command, bounded by `verify.timeout_seconds`. On one of the owner's projects two heavy rules took that run past its limit (2026-12-04), and adding pytest-xdist (`-n auto`) to `[runners.pytest] cmd` fixed it. SeamSpec had never been tested that way. Attribution, empty and skipped rules, broken imports, a dying worker and the time limit work with xdist as they are. One thing didn't.

Red-green runs a proposed test on the last commit's code, and the commit check runs the approved ones on the staged code, in a temporary copy of the project that uses the project's virtualenv. An editable install in it (`uv sync` makes one) points at the files on disk. So the runner was started from a copy of its start script that moved the import paths first (ADR-20261011-3c7e, ADR-20261014-3b1e). That covers one process: pytest itself. Every other Python loaded the editable install again and imported the files on disk:

- xdist's workers, when the editable install is an import hook (setuptools, for layouts a path can't express);
- any Python a rule test starts: `sys.executable`, `python`, or the project's own command. This was listed as a known limit in ADR-20261011-3c7e, for red-green; the commit check inherited it without saying so.

Broken staged code, fixed on disk only, then passed the commit check, and red-green answered "passes on HEAD too" for code the last commit doesn't have. Reproduced with SeamSpec 0.1.3, `uv` and a real `git commit`.

A first version handed the redirect to xdist's workers as a pytest plugin. Gemini's review found four ways around it (TMPDIR inside the repository, `pytest-3`, a plugin named in `addopts`, a wrapper that starts another pytest), and it did nothing for the second group.

## Decision

1. **The copy gets a stand-in for the virtualenv** (`venvcopy`), made for each check and removed with the copy. Its `bin/` links the same Python and holds the same commands, started by that link. Its `site-packages` holds one `.pth` file, which Python runs whenever it starts: it adds the real `site-packages`, then moves every import path inside the repository to the copy. Everything else in it is a link. The project's own virtualenv is only read. Every other virtualenv on the runner's `PATH` (an activated one, the one of a pytest installed as a tool) gets one too, in the same place on `PATH`.
2. **`PATH` stays the only variable SeamSpec sets** (`inv_4b4f5ea7`): the stand-in's `bin/` goes first on it. A Python started by its full path or with an empty environment is covered as well, since the paths are in the virtualenv, not in the environment.
3. **Proof is only accepted from a run that is covered.** With an editable install, a run counts when its start script runs the tests in its own process (it imports pytest or coverage), that process really ran in the stand-in, and no virtualenv the run can reach on `PATH` or in the copy is left without one. Anything else (a wrapper or tool that starts pytest elsewhere, a system without a stand-in) isn't trusted: the commit check refuses, red-green answers "n/a".
4. **A run on the last commit that left no report is "n/a"**, not "fails without your change".
5. **Parallel runs are the project's choice.** `init` doesn't add `-n`: the project may not have xdist, and tests that share a file or a port can fail at random when run side by side. The guide says how to turn it on. pytest-xdist is a dev dependency of SeamSpec, so its own suite runs real workers.

**Alternatives considered:** `PYTHONPATH` with a `sitecustomize` (breaks the "only PATH" rule, and is lost when a test sets its own environment); patching `subprocess` in the first process (changes what the tests run, and misses other ways of starting a program); a full second virtualenv (slow, needs an installer).

## Enforced Invariants

None new.

## Consequences

- Making the stand-in takes about 0.01 s for this repository's virtualenv.
- With an editable install, a runner started through a tool such as `poetry run pytest` is refused by the commit check when the files on disk differ from the staged ones. Some were wrongly trusted before. `pytest` as the command works.
- Changing `cmd` changes what a clone trusts, so everyone on the project runs `seamspec trust` once.
- **Not covered:** a test that names the project's folder on disk itself, or its virtualenv there (by its full path, or a tool that reads `VIRTUAL_ENV` from an activated shell); editable installs made with the `editables` import hook (hatchling, for some layouts); conda environments; Windows, where an editable install still fails closed. CI isn't affected: a fresh checkout has nothing unstaged.
- Not tried: xdist workers on other machines (`--tx ssh=…`).
