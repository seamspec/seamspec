---
id: ADR-20261231-b544
title: One theme per release after 0.1.5; 0.2.0 is more test tools
status: ACCEPTED
date: 2026-12-31
scopes: ["docs/SPEC.md", "docs/PROGRESS.md"]
invariants: []
supersedes: null
superseded_by: null
---

# One theme per release after 0.1.5; 0.2.0 is more test tools

## Context

ADR-20261107-dbf9 put four things in 0.2.0: presets, rules from a notes file, the OpenSpec importer and the remaining host work. Monorepo support was added on 2026-12-08 (ADR-20261208-8c3d). Together that is months of work before anyone who uses Go or jest gets anything.

On 2026-12-31 the owner decided that 0.2.0 is about Go, jest, Rust and `custom`, that OpenSpec is a release of its own, and the order below.

## Decision

| Release | What is in it |
|---|---|
| **0.2.0** | Go, jest, Rust, `custom`, and a warning when changed code could end or fake a test run |
| **0.3.0** | Monorepos: rules per service, one commit check and one CI workflow |
| **0.4.0** | Rules from an existing notes file |
| **0.5.0** | The OpenSpec importer |
| Later | The remaining host work, and the smaller items of the old 0.2 list |

- **The warning** was added by the owner the same day. Code that copies Go's own result format and then exits is counted as a pass, and so can be code that writes a false report in any language, since it runs inside the test program. The warning points a reviewer to such code; it never blocks.
- **Monorepos come second:** the owner has met the need several times, and Go and Rust repositories often have one module per service, which 0.2.0 doesn't cover.
- **OpenSpec is on its own:** it depends on another project's file format and helps only the people who use it.

This amends the 0.2.0 order of ADR-20261107-dbf9. The content of each item is unchanged.

## Enforced Invariants

None.

## Consequences

- A Go or Rust project has to have its module at the top of the repository until 0.3.0, or be set up in the module's own folder (one per repository).
- Work that isn't in a release's theme waits for its release, except fixes, which ship as patches.
