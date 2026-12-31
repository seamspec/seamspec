---
id: ADR-20261230-a872
title: A run without its report is not a pass, whatever its exit code
status: ACCEPTED
date: 2026-12-30
scopes: ["seamspec/core/verifier.py", "seamspec/core/reports.py", "seamspec/core/failtext.py"]
invariants: []
supersedes: null
superseded_by: null
---

# A run without its report is not a pass, whatever its exit code

## Context

SPEC §12.2 says a rule passes only if at least one of its tests ran and passed. The verifier reads that from the runner's report. When the report was missing it went by the exit code, for every kind of runner.

Gemini's review of the presets plan (R21-F01) pointed at that line for Rust. It turned out to matter for pytest in every release up to 0.1.4: code under test that ends the process with exit code 0 (`os._exit(0)`, or `os.execv` into another program) stops pytest before it writes its report. `seamspec verify --all` then said that all rules passed, and the commit went through. One such call hid every rule in the group, not only the one that ran it.

It is unlikely by accident. `sys.exit(0)`, the common way to stop, is caught by pytest. But an agent could use it to get past every rule at once.

`pytest.exit(returncode=0)` was a second way, found in the review of this fix (R22-F01). It leaves a report of the tests that ran before it, so a rule with one passing test counted as passed though its other tests never ran, and a later rule was blamed. pytest writes the test it stopped in as a `<testcase>` without a name. Stopped while a test is torn down, the report shows nothing; only pytest's output says so (`!!! _pytest.outcomes.Exit: ... !!!`).

## Decision

1. **Only `report = "none"` goes by the exit code.** A runner with `report = "junit"` or `"go-test-json"` that leaves no usable report fails. A report with a `<testcase>` that has no `name` (an empty one is a test named `""`), or from a run whose output has pytest's `Exit` line, is not usable.
2. **The rules are still told apart.** A failed group without a report is rerun one rule at a time, as before (§12A.4), so a rule that doesn't touch that code passes.
3. **The message says what happened:** *"no test is known to have passed: the runner stopped without a complete report"*. When a `junit` runner's `cmd` and `env` don't contain `{report}`, it says to add it.
4. **Red-green answers "couldn't tell"** when the last commit's code does this. It used to say the test passes on HEAD.
5. **It isn't called a regression.** No check failed, so the advice is the one for tests that couldn't run (ADR-20261105-0576), not "fix the regression or supersede the rule". A rule that timed out when rerun alone is said to have timed out (R22-F02).

**Alternatives considered:**
- *Look for `os._exit` in the code.* There are many ways to end a process; the missing report covers them all.
- *Leave it as part of the "honest limit" (§12.2).* That limit is about code that detects a test run. Here SeamSpec claimed a result it didn't have.
- *Go only by the unnamed `<testcase>`.* It misses an exit during teardown.

## Enforced Invariants

None yet; a rule for this is a candidate for the owner to approve.

## Consequences

- A project whose own `junit` command never wrote a report passed without being checked. It now fails, with the reason.
- Code can still write a false report itself, or hide pytest's `Exit` line; that stays under the honest limit.
- A test whose code prints a line that looks like pytest's `Exit` line fails: the safe side.
- The jest, Go, Rust and `custom` presets build on this: each report format must say that a test ran.
