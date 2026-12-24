---
id: ADR-20261223-119f
title: An interrupted approval is undone, and messages say what was really checked
status: ACCEPTED
date: 2026-12-23
scopes: ["seamspec/core/lifecycle.py", "seamspec/core/verifier.py", "seamspec/core/doctor.py", "seamspec/installers/hosts.py", "seamspec/cli.py"]
invariants: []
supersedes: null
superseded_by: null
---

# An interrupted approval is undone, and messages say what was really checked

## Context

A peer review of the code on `main` (2026-12-02) and the 0.1.3 rehearsal found five small faults. None let a broken rule through; each crashed, got stuck, or said more than had been checked.

- **Ctrl-C while approving** left the rule's test in the harness folder. The next `seamspec approve` said it "already exists". The test also kept running: a runner has its own session (§12.4), so the terminal's Ctrl-C never reaches it.
- **An unreadable `.seamspec/fingerprints.json`** (typically merge conflict markers) ended `verify` and `doctor` in a traceback.
- **`seamspec status` said "last verify passed"** after a run that covered only some rules, or none (`verify --changed` with no matching rule).
- **Cursor's `loop_limit` was always 3**, although the spec (§16.3) says it follows `verify.max_stop_retries`.
- **`init` said "not a git repository"** for a project in a subfolder of one.

## Decision

1. **A failed or interrupted approval is undone, whatever the reason.** The test goes back to `proposed/`, and the record, its linked decision and the fingerprints are restored, so approving again works. This covers a failing test, Ctrl-C, and an error while writing (a full disk). It can't cover a killed process or a closed terminal window.
2. **Interrupting SeamSpec stops the running test** and everything it started.
3. **Unreadable fingerprints confirm nothing.** Verification fails, as before, with one line that names the file, the reason and what to do. `seamspec review` shows the runner config again and writes a good file once a person confirms it. The CI summary says the change can't be compared.
4. **`last_verify.json` records `checked` and `locked`**, and `status` shows them: `passed (3 of 15 rules)`, `nothing to check (0 of 15 rules)`, `ran out of time (2 of 15 rules)`. `checked` leaves out rules whose runner timed out, couldn't start, or failed without its report: SeamSpec can't say which of them ran. A file from an older version is shown as before.
5. **Cursor's `loop_limit` is `verify.max_stop_retries`, and at least 1.** Rerunning `init` raises a lower number to the setting and leaves a higher one, `0` or `null` alone (SeamSpec never wrote `0`, so a person did). SeamSpec keeps its own count, so a higher number does no harm and a lower one cuts retries short.
6. **`init` asks git** whether the folder is inside a work tree, as its first question already does.

Alternatives:
- Treating unreadable fingerprints as a missing file, without a message. Rejected: every runner config file would be reported as changed, which sends the reader to the wrong file.
- Rewriting `loop_limit` to the setting every time. Rejected: `init` keeps values people tuned by hand, and a higher limit changes nothing.

## Enforced Invariants

None new.

## Consequences

- After changing `verify.max_stop_retries`, Cursor users rerun `seamspec init --hosts cursor`.
- `verifier.save_last` takes the number of locked rules, so a new caller has to say how many there are.
