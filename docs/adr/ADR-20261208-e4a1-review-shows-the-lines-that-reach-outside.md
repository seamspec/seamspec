---
id: ADR-20261208-e4a1
title: A test that reaches outside shows those lines on its card, not the whole test
status: ACCEPTED
date: 2026-12-08
scopes: ["seamspec/core/testview.py", "seamspec/review.py"]
invariants: []
supersedes: null
superseded_by: null
---

# A test that reaches outside shows those lines on its card, not the whole test

## Context

ADR-20261208-5b2e (0.1.3) made `seamspec review` show a card instead of each whole test. It kept three safeguards. One of them printed the whole test whenever the test used network or other-program modules or calls (`subprocess`, `socket`, `os.system`, `child_process`, `fetch`, …).

The owner tried 0.1.3 on another of their projects the same day. All 10 proposed tests imported `subprocess`, so all 10 were printed whole (47 to 482 lines each), and the card never appeared. They used `subprocess` only to set up a temporary git repository (`git init`, `add`, `commit`), plus one `cargo generate-lockfile --offline` and one `uv lock --offline`. Any project whose tests build a git repository hits this on every rule. SeamSpec's own tests are one.

The safeguard is there so the person sees what a test runs outside the project before approving it. That part is a few lines. The setup around those lines is not what they need to read.

## Decision

*Amended by ADR-20270101-7c32:* when the lines can't all be listed, the card says RED and why instead of printing the whole test.

- **The card shows the lines that reach outside.** Under the checks, `Lines that use <names> (the whole test: the file above, or --full):` lists, with line numbers:
  - each import of such a module;
  - each direct call to it, over all its lines (a multi-line `subprocess.run(…)` or `fetch(…)` is shown whole);
  - pytest: each call to a function or method in the test file that makes such a call, so `_git(root, "clone", …)` is listed and not only the `subprocess.run(["git", *args])` inside `_git`.
- **At most 40 lines are listed.** Past that, the card says how many more use it and points to the file and `--full`.
- **The whole test is still printed when a list of lines could leave out the one that matters.** The lines are listed only if *every* use is a direct call that is over when it returns (`subprocess.run`, `os.system`, `requests.get`, `execSync`, `fetch`, …: listed by module in `_PY_DIRECT` and `_JS_DIRECT`, so `webbrowser.get`, which returns a browser to use later, isn't one). Naming a constant, an exception or a result type is fine. Anything else prints the whole test:
  - an alias (`sh = os.system`), a `*` import, or the module or one of its functions passed to something else;
  - an object used again later (`Popen`, `httpx.Client`, `requests.Session`, a socket, Node's `exec` / `spawn`, `new WebSocket`);
  - a helper that is renamed, passed on, or written as a `lambda`;
  - vitest: a call that isn't at the top level or directly in a `test`, `describe`, `before…`/`after…` or `expect` callback (it may be in a function called from elsewhere, and callers can't be told by pattern), an import assigned in a way the patterns don't read, a dynamic import whose target can't be read, or a `/` that may be a regex the scan misread;
  - also, as before, a Python file that can't be parsed and a test with no recognised checks.
- **What counts as reaching outside is unchanged** (`PY_OUTSIDE`, `JS_OUTSIDE`, the globals, dynamic imports). One gap is closed: `run = os.popen` (a reference to an `os` run function that isn't called right away) now counts, and so does `const send = fetch`. Before, only a call did.

Alternatives:
- Treat `git` (or a list of programs) as safe. Rejected: a git command can run hooks and aliases, and a fixed list of trusted programs is easy to get wrong.
- A per-project setting marking `subprocess` as expected. Rejected: a new setting to know about, and an agent could add to it quietly.
- Follow aliases and objects through the test and list their uses too. Rejected after the peer review (R14) found several forms the first version missed: each new form is another place to miss one, while printing the whole test can't hide anything.
- Keep printing the whole test. Rejected: on projects like that one the card never appears, which undoes ADR-20261208-5b2e.

## Enforced Invariants

None new.

## Consequences

- That project's proposed tests show a few such lines each instead of the whole test.
- Tests built on a client or session object are printed whole, as in 0.1.3.
- The person sees which programs a test runs and with which arguments as written. A value built elsewhere in the test (a `GIT = [...]` list, say) is named but not expanded: the file and `--full` are one step away. Like the rest of the trigger, this is a reading aid, not a sandbox (ADR-20261208-5b2e).
- SPEC §12.4.3 rule 4 and §15.1 change to match; amends safeguard 2 of ADR-20261208-5b2e.
