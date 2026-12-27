---
id: ADR-20261226-5d07
title: A decision's file name gives its id, and only one file has it
status: ACCEPTED
date: 2026-12-26
scopes: ["seamspec/core/adr.py", "seamspec/core/lifecycle.py", "seamspec/core/snapshot.py", "seamspec/review.py"]
invariants: []
supersedes: null
superseded_by: null
---

# A decision's file name gives its id, and only one file has it

## Context

ADR-20261225-b4e7 made a decision file that can't be read a reported problem that stops nothing else. Gemini's review of it, done after the merge, found three things it missed.

Listing decisions read the id inside each file; looking one up went by the file name. When a person copied a decision and forgot to change its id, edited the id, or left the title out of the name, the two disagreed: `status` counted a decision as waiting that `review` then couldn't find, on every run, and `doctor` reported nothing. When two files had the same id in their names, approving a rule accepted whichever file came first in the folder, and said nothing about the other.

The commit check copies `.seamspec/` from disk, decisions included, so an untracked decision file without read permission, or a broken link, blocked the commit although no test run reads decisions. A byte order mark, which some editors add when saving, was reported as "missing frontmatter".

## Decision

1. **`adr.read` is the one way to read a decision** (`load`, `get`, the rule's card and the approval itself). It also refuses a file whose name doesn't start with the id inside it and a `-`, and every file whose id another file's name gives too. Neither of two such files is picked: SeamSpec can't know which one is meant. They are reported like any damaged decision, and a rule linked to one isn't approved.
2. **`<id>.md`, without a title,** counts as that decision's file, so it is reported and its id isn't given out again.
3. **A decision that couldn't be shown counts as not shown.** The rule's card then has neither its title nor its text, so if the decision is repaired while the person reads the card, the approval is refused and the rule has to be reviewed again, even when the file itself didn't change (its double was deleted). While the decision can't be read, the approval is refused before the rule's test runs.
4. **The commit check doesn't copy decisions from disk.** Its copy has them as they are staged.
5. **A byte order mark at the start of a decision is ignored.**

## Enforced Invariants

None new.

## Consequences

- A decision written by hand under another kind of name is now reported by `doctor` and left out until it is renamed. Files SeamSpec writes always match.
- Copying a decision without changing the id in its name takes the original out of the lists as well, by name, until one of the two is fixed.
- A *tracked* decision that can't be read still stops a commit: git can't compare or add it either.
- A rule whose decision file is gone, or renamed to another id, can still be approved, as before: there is no decision to accept.
