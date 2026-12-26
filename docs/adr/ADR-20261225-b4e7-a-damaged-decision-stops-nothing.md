---
id: ADR-20261225-b4e7
title: A decision file that can't be read is reported and stops nothing else
status: ACCEPTED
date: 2026-12-25
scopes: ["seamspec/core/adr.py", "seamspec/core/lifecycle.py", "seamspec/core/doctor.py", "seamspec/review.py", "seamspec/chat_review.py", "seamspec/brief.py", "seamspec/mcp_server.py", "seamspec/cli.py"]
invariants: []
supersedes: null
superseded_by: null
---

# A decision file that can't be read is reported and stops nothing else

## Context

Decision records are Markdown files, so people edit them by hand and merges leave conflict markers in them. `adr.load_all` raised on the first file it couldn't read. Because so much counts or lists decisions, one damaged file ended `seamspec status` and `seamspec review` in a traceback, and made the agent's `propose_invariant`, `propose_decision` and `get_constraints` fail: the agent could no longer see the locked rules. `seamspec doctor`, where someone would look for the cause, reported nothing. Rejecting or retiring a rule whose linked decision was damaged saved the rule's new status and then ended in a traceback.

A damaged *rule* record still stops these commands (§19.4): a rule that can't be read can't be enforced. A decision enforces nothing.

## Decision

1. **`adr.load(store)`** returns the decisions that can be read and one line per file that can't (its path in the project and the reason: permissions, encoding, conflict markers, broken frontmatter). `adr.get` raises `AdrError` for all of these.
2. **Whatever lists decisions names the damaged file**, so nothing goes missing silently: `status` (`unreadable_decisions` in `--json`), `review`, `get_constraints` and the reviewer's material (`unreadable_decisions`, only when there are any), and the `seamspec://adrs` resource.
3. **`doctor` warns about it**, with `--ci` too. A warning, not an error: nothing is unenforced, and upgrading SeamSpec shouldn't turn a green CI red over it.
4. **Rejecting or retiring a rule succeeds** and says that its decision wasn't marked, and which status to set by hand once the file is repaired; `doctor` repeats that step. Approving a rule with a damaged linked decision is still refused (ADR-20261223-119f), since approving accepts that decision.

What counts as damaged, besides a file that can't be opened or parsed:

- **An unresolved merge conflict anywhere in the file**, its text included: a line starting with `<<<<<<< ` or `>>>>>>> `. A decision proposed with such a line in its text gets it indented, so it isn't taken for a conflict.
- **`scopes` or `invariants` that isn't a list of strings on one line.** A bare string was read as a list of its letters, and `false`, `null`, a blank value or a YAML list over several lines as none, which would let a decision linked to a rule be accepted on its own. Leaving the key out still means none. A comment after the value is fine.

## Enforced Invariants

None new.

## Consequences

- A damaged proposed decision doesn't count toward `proposals.max_pending` until it is repaired.
- SeamSpec never repairs or deletes the file: a person restores it from git or edits it.
