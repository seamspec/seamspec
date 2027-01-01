---
id: ADR-20261231-d99f
title: The Go runner, and what the first new language changed
status: ACCEPTED
date: 2026-12-31
scopes: ["seamspec/core/runners.py", "seamspec/core/reports.py", "seamspec/core/testview.py", "seamspec/core/verifier.py", "seamspec/core/redgreen.py", "seamspec/core/formatting.py", "seamspec/installers/**"]
invariants: []
supersedes: null
superseded_by: null
---

# The Go runner, and what the first new language changed

## Context

Go is the first runner after pytest and vitest. The plan went through a peer review (R21), and every claim about Go below was checked with Go 1.27.4. SPEC §12A had the design; it left open several ways a broken rule could pass, and code in many places assumed that a test is Python unless its runner is called `vitest`.

## Decision

**What counts as a pass**

1. `go test` runs with `-count=1`. Go repeats an earlier pass when nothing it knows of changed, and it can't see a file that a test reads through another program.
2. Only tests without subtests count. Go reports a test whose subtests were all skipped as passed. Of a fuzz test, only its inputs count: without one, Go never calls the check and says it passed (R23-F01). Every test in the rule's file must also have started: code under test runs in the same program and can set `-test.run` itself, and Go doesn't report what that leaves out (R23-F08).
3. A rule's test must be alone in its folder. Go compiles every file there into one package, and an extra file can choose which tests run (`flag.Set("test.run", …)` in an `init`): the rule's own test then never runs, and Go says `ok`. Folders are refused too: Go reads a fuzz test's inputs from `testdata/fuzz`, which no hash covers and no card shows (R23-F07). Hidden files like `.DS_Store` are allowed, unless the test has a `//go:embed`, which can name them.
4. An event cut off in the middle of its line means the run was cut short. Every other line that isn't an event is the go command's own text.

**What a person reads**

5. The block for a failing rule (§12A.4) is read from Go's own events: the lines Go marks as errors, a panic with the line of the rule's test that led to it, or the compiler's messages. A build error is an error, not a failed check.
6. Red-green calls a test that doesn't compile on the last commit *new code*: nothing ran there, so nothing was shown about behavior.
7. The review card shows each `t.Error` after the `if` it stands under. The message alone doesn't say what is checked.
8. `verify --proposed` refuses a test that `gofmt` would change, and the card warns. `gofmt` can't be told to skip a file, and a locked test that is reformatted is refused as tampering. SeamSpec doesn't format it itself (ADR-20261225-6c0e).

**Groundwork for the next languages**

9. A rule test's language is its file's ending, never the runner's name. No new setting is needed, so existing clones stay trusted after an upgrade.
10. A runner is known not to start Python only by the program that really runs (`go` outside the repository), not by its name or language (R21-F04). A version manager's shell script called `go` counts as Go: it can't be checked further, and refusing it would stop the commit check for everyone who uses asdf or goenv. A Python that a Go or JavaScript *test* starts is a different matter: it gets the same virtualenv stand-in as pytest's (Copilot on #145). Red-green uses the same rule as the commit check, so it can answer for Go and vitest rules in a project with an editable Python install (R23-F02).
11. The folders where Go keeps modules and its build cache are passed on to test runs, since they aren't always under `HOME`. `GOFLAGS` isn't: it can change what is tested. It can also be saved with `go env -w`, in a file that dropping variables doesn't reach, so the preset sets `GOFLAGS=-count=1` (R23-F05). An empty value doesn't work: Go then reads the saved one.
12. CODEOWNERS and pre-commit's `exclude:` cover rule tests of every language, and name only the rule tests when the folder is the project's own (R21-F07).
13. `init` on an existing setup prints the table to add for a language the config has no runner for. It doesn't edit `config.toml`: its commands are what a person trusted.

**Alternatives considered:**
- *A `kind` setting for each runner* (the reviewed plan). The file's ending already says it, and a new setting would have needed an exception in the trust check.
- *One Go package for all rules.* Faster to build, but one test that doesn't compile would fail every rule.
- *Formatting the test at approval.* It would lock something the person wasn't shown.

## Enforced Invariants

None yet. Candidates for the owner to approve: a test that never ran doesn't pass; a rule's test is alone in its folder.

## Consequences

- A Go rule test with a helper file or test data beside it isn't possible; the rule has to be one file. A fuzz test's inputs go in `f.Add`.
- Code under test can still leave out a single *subtest* (`-test.skip=TestSum/one`): its name exists only while the test runs, so SeamSpec can't know it is missing. That is part of the honest limit in SPEC §12.2, like a forged result.
- A `cmd` with its own `-run` fails every rule it leaves a test out of.
- A Go test whose only subtest is skipped on one system fails there, even if the test around it checked something.
- Go doesn't report which test started another. Of parallel subtests named like `a` and `a/b`, `a` may be taken for one that only holds others; its pass then doesn't count. That can fail a rule whose other subtests are all skipped, never pass one.
- A project whose tests need flags saved in `GOFLAGS`, such as `-tags`, puts them in the runner's `cmd`.
- `go test ./...` runs locked rules too, as with vitest (§12A.5).
- Several Go modules in one repository wait for 0.3.0 (ADR-20261231-b544).
