---
id: ADR-20261223-119f
title: An interrupted approval is undone, and messages say what was really checked
status: ACCEPTED
date: 2026-12-23
scopes: ["seamspec/core/lifecycle.py", "seamspec/core/journal.py", "seamspec/core/store.py", "seamspec/core/verifier.py", "seamspec/core/doctor.py", "seamspec/installers/hosts.py", "seamspec/cli.py"]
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

1. **A failed or interrupted approval is undone, whatever the reason.** The test goes back to `proposed/`, and nothing else has changed, so approving again works. This covers a failing test, Ctrl-C, and a file that can't be read or written (a full disk). It can't cover a killed process, a closed terminal window, or a second Ctrl-C during the undo itself.
   - While the test runs, which can take minutes, only the test file has moved. The fingerprints, the decision, the journal and the record are written afterwards, in one short step that holds the ledger's file lock. Every other writer of those files takes the same lock, so the undo can't touch another reviewer's work.
   - The record is written last, because it is what locks the rule: before it, everything is undone, the journal entry included; after it, the rule is approved.
   - If the record, the test file or the runner config changed while the test ran, the approval is refused: only the code that ran is locked. If the proposal was replaced (`propose_invariant(replace_id=…)`), new test code alone included, the replacement stays and the older test that was running is deleted.
   - A replacement is written under the same lock, and refused if the rule was decided or changed since it was read: it can't turn a rule that was just locked back into a proposal.
   - What can't be put back is named, with the move to make by hand.
2. **Interrupting SeamSpec stops the running test** and everything it started.
3. **Unreadable fingerprints confirm nothing.** Verification fails, as before, with one line that names the file, the reason and what to do. `seamspec review` shows the runner config again and writes a good file once a person confirms it. The CI summary says the change can't be compared.
4. **`last_verify.json` records `checked` and `locked`**, and `status` shows them: `passed (3 of 15 rules)`, `nothing to check (0 of 15 rules)`, `ran out of time (2 of 15 rules)`. `checked` leaves out rules whose runner timed out, couldn't start, or failed without its report: SeamSpec can't say which of them ran. A file from an older version is shown as before.
5. **Cursor's `loop_limit` is `verify.max_stop_retries`, and at least 1.** Rerunning `init` raises a lower number to the setting and leaves a higher one, `0` or `null` alone (SeamSpec never wrote `0`, so a person did). SeamSpec keeps its own count, so a higher number does no harm and a lower one cuts retries short.
6. **`init` asks git** whether the folder is inside a work tree, as its first question already does.

Alternatives:
- Treating unreadable fingerprints as a missing file, without a message. Rejected: every runner config file would be reported as changed, which sends the reader to the wrong file.
- Copying the files before the test runs and restoring them on failure (the first version of this change). Rejected in review: it could overwrite what another review confirmed in the meantime, and it left the journal out.
- Holding the lock while the test runs. Rejected: every other SeamSpec command that writes would wait, or give up after 10 seconds.
- Rewriting `loop_limit` to the setting every time. Rejected: `init` keeps values people tuned by hand, and a higher limit changes nothing.

## Enforced Invariants

None new.

## Consequences

- After changing `verify.max_stop_retries`, Cursor users rerun `seamspec init --hosts cursor`.
- `verifier.save_last` takes the number of locked rules, so a new caller has to say how many there are.
