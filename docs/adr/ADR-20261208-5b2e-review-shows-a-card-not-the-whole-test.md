---
id: ADR-20261208-5b2e
title: seamspec review shows a card and the test's checks, not the whole test
status: ACCEPTED
date: 2026-12-08
scopes: ["seamspec/review.py", "seamspec/cli.py", "seamspec/core/testview.py"]
invariants: []
supersedes: null
superseded_by: null
---

# ADR-20261208-5b2e: seamspec review shows a card and the test's checks, not the whole test

## Context

ADR-20261011-8013 made `seamspec review` show each rule as a summary, then the test's check lines, then the whole test. It kept the whole test on screen because of SPEC §12.4.3 rule 4: approving is consent to run that code automatically from then on, so the person should see it before the approve key. "Hide it behind a view key" was rejected then.

After testing SeamSpec widely on their own projects (2026-12), the owner found the whole test to be the main friction in review: 60 to 100 lines per rule, several rules per review, when the part they judge is the card and the check lines. They asked for the card and a pointer to the file, shipped at once as 0.1.3.

## Decision

1. **The card, the checks, a pointer.** Each rule shows its card (title, rule, where, why), then `Test: <n> lines · <n> checks (runner: <name>)` and `For entire test script refer to: <path>`, then the warnings, then *"What this test checks"*. The test code isn't printed. This applies everywhere the card appears: `seamspec review` (proposed rules, both sides of a supersede request), `seamspec approve` and `seamspec supersede`.
2. **Three safeguards** (the owner's choice, 2026-12-08):
   - *"What this test checks"* stays: it is short and it is what the reviewer judges.
   - Warnings stay (no checks found, a long test, network or other-program imports). **A test that uses network or other-program modules or calls** (`testview.PY_OUTSIDE` and `os.system`-style calls; `JS_OUTSIDE`, a dynamic `import()` or `require()` whose target isn't a plain string, a bare `fetch(` or `new WebSocket`) **is always shown in full**, with the reason on the heading line, and so is **a test with no recognized checks** or **a Python test that couldn't be parsed**, where the check list can't stand in for the code (Gemini review R13-F01): that is the case where the code itself is what to read before it runs on every commit.
   - `--full` on `seamspec review`, `approve` and `supersede` prints every test in full, as before.

   *Amended by ADR-20270101-7c32:* the whole test is printed only with `--full`; the card says RED, YELLOW or GREEN and why.

   *Amended by ADR-20261208-e4a1:* a test that reaches outside now shows the lines that do so on its card; the whole test is printed only when those lines can't all be listed.
3. **Decisions** get the same treatment: title, where, and `For the entire decision refer to: <path>`; `--full` prints the text.
4. **Unchanged:** dead ends (four short lines; the reason is shown in full on purpose, since it is what the reviewer judges), runner config changes (the exact commands that will run, shown in full), red-green, and chat dialogs (§11.5, off by default), which keep the full test because a dialog has no file to point to.
5. **§12.4.3 rule 4 changes** from "shows the full harness before the approve keypress" to: approval follows a screen that names the test file, lists its checks and warnings, and prints the code when it reaches outside the project, when the check list can't stand in for it, or when the person asks for it. Approval is still consent to future runs; the person consents with the file one command away, as they do for the project's own code.

**Alternatives considered:**
- **A view key inside review** (`[v]iew test`). Keeps the person in the flow, but makes every prompt longer and was the option ADR-20261011-8013 rejected; `--full` covers the person who wants it every time.
- **A setting in `config.toml`** for the default. Not now: a committed setting would choose for every teammate. Revisit if people ask.
- **Shorten only long tests.** Rejected: a 30-line test is still most of the screen, and the owner's friction was every rule.

## Enforced Invariants

None yet. Candidate once merged: "seamspec review lists a proposed test's checks and names its file before the approve prompt, and prints the whole test when it uses network or other-program modules or calls, or has no recognized checks".

## Consequences

- A review of several rules fits on one or two screens.
- A person can approve a test without reading its code. The check list, the warnings and red-green are what stand between them and a weak or harmful test; the network/subprocess case still forces the code on screen.
- **The trigger is a reading aid, not a sandbox.** It reads imports and a few calls with `ast` (Python) or patterns (JavaScript); a test written to hide what it does can get past it. It catches the ordinary ways a test reaches outside; red-green, `/seamspec:explain` (which reads the whole file), `--full` and the person cover the rest. Rarer ways around it are follow-ups, not blockers (Copilot rounds on PR #125).
- Supersedes ADR-20261011-8013 item 4 ("the full test, easier to read") for the terminal; the rest of that ADR stands.
