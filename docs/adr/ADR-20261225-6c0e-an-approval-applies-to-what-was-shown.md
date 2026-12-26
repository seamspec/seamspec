---
id: ADR-20261225-6c0e
title: A decision in the terminal applies only to what the person was shown
status: ACCEPTED
date: 2026-12-25
scopes: ["seamspec/core/lifecycle.py", "seamspec/review.py", "seamspec/cli.py", "seamspec/chat_review.py"]
invariants: []
supersedes: null
superseded_by: null
---

# A decision in the terminal applies only to what the person was shown

## Context

`seamspec review` shows a rule's card and waits for a key. The answer was then applied to whatever was on disk by that time. If the test was edited, or the proposal replaced, while the person was reading, approving locked code they never saw. A probe confirmed it for `seamspec review`; `seamspec approve`, and approving a replacement as part of a supersede request, read the files the same way. The agent usually keeps working while a person reviews, so this needs no bad intent: improving a proposed test (`propose_invariant(replace_id=…)`) at the wrong moment is enough.

Its neighbors had the same gap. Approving a rule also accepts the decision linked to it (`adr_draft`), which no card mentioned. An agent's newer supersede request replaces the older one, so a person who agreed to *swap* a rule could retire it with no replacement. And a proposed decision could be edited before it was accepted.

The chat review already checks this (§11.5: an answer applies only to what was shown), but by comparing the dialog's text, which leaves out a rule's tags, its linked decision and the end of a long origin. The runner config is covered (`confirm_config`, ADR-20261005-b7e2).

## Decision

1. **What was shown travels with the answer.** `review.show_invariant` returns `lifecycle.Shown`: the record, and the hash of the test file bytes the card was made from (read once, for both). For a supersede, the request is added to it. For a proposed rule with a linked decision, the hash of the decision's file is part of it, and **the card names the decision** with its title and file (*"accepted with this rule"*; its text with `--full`, and always in a chat dialog and in the reviewer's material).
2. **`lifecycle.approve` and `supersede` refuse if any of it changed**, removal included. For an approval, the hash is compared after the test has moved to where it will run and before it runs, so a test that changed before that is neither locked nor run, and one edited while it runs isn't locked (ADR-20261223-119f). A linked decision is compared again just before it is accepted, since the test may have run for minutes, and the text that was compared is the text that is written. The rule stays proposed (or locked), the newer version stays where it is, and the message says to review it again.
3. **Accepting a proposed decision** works the same way: the decision as shown is compared under `store.lock`, and that very record is written.
4. **A red-green result is only shown for the test the person saw**, in both reviews: a test that changed before or during the run gets no result, both runs (working tree and `HEAD`) are of the bytes that were shown, and the chat review drops a result once its rule changes.
5. **When the request, the old rule or its test changed, the replacement isn't locked either**: they are one decision (ADR-20261013-7c2e). `approve(replaces=…)` compares the old rule and its request again after the replacement's test ran, as it locks. `supersede` checks and writes under `store.lock`, and every writer of requests holds it too.
6. **The chat review compares the whole of it**, not only the dialog's text, and passes it on, so a change between its check and the approval is refused as well.
7. **Each item is read again right before it is shown.** The list is made when the review starts, and the agent may improve an item the person hasn't reached: it is shown as it is now, or named as no longer waiting.
8. **`shown` is optional in `lifecycle`**, for scripts and tests that have no reader. A test checks that every call inside SeamSpec passes it.

Rejecting a proposal, declining a request and rejecting a decision aren't checked: they never put anything in force, and the agent can propose again.

Alternatives:
- Showing the new version at once, as the chat review does. Rejected for now: the review is one pass over a list, and running it again shows the item as it is.
- Holding `store.lock` while the person reads. Rejected: every other SeamSpec command would wait, and a direct edit of the file doesn't take the lock.

## Enforced Invariants

None new.

## Consequences

- Editing a proposed test yourself while its card is open means running `seamspec review` again before you can approve it.
- A test edited in the moment between the comparison and the runner loading it does run; it isn't locked. Any copy on disk could be edited the same way, by a program that could as well run the code itself.
- Files a test imports aren't covered. The runner's own config files are (`confirm_config`).
