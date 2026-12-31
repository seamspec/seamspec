---
id: ADR-20261230-a708
title: The source package is a pax archive, built with uv 0.14.0
status: ACCEPTED
date: 2026-12-30
scopes: ["pyproject.toml", ".github/workflows/tests.yml", ".github/workflows/release.yml", "tests/test_packaging.py"]
invariants: []
supersedes: null
superseded_by: null
---

# The source package is a pax archive, built with uv 0.14.0

## Context

PyPI accepted 0.1.4 and e-mailed a warning: the source package uses GNU-style tar headers, and later PyPI will accept only the pax format for new uploads. Files already there stay valid. PyPI has given no date (pypi/warehouse#21012).

SeamSpec was built with uv 0.9.28, pinned by ADR-20261026-d67b, which planned an upgrade in a PR of its own after 0.1.0. uv writes the pax format since 0.13.0.

## Decision

1. **CI and the release use uv 0.14.0, and `[build-system]` asks for `uv_build>=0.14.0,<0.15.0`.** The bound decides the package's contents: any other uv downloads that `uv_build`. uv 0.9.28 and 0.14.0 now build the same wheel.
2. **Tests keep this from slipping back.** One reads the source package's headers and fails on anything but pax; one fails if the `uv_build` bound doesn't match the uv pin (0.14 with 0.14).
3. **`pyproject.toml.orig` is allowed in the source package.** `uv_build` 0.12.0 and later rewrite `pyproject.toml` in TOML 1.0 for older tools and keep the original beside it. This is the extra file that stopped the first public CI run (#96).
4. **The packaging tests build both packages from the checkout**, then check that the source package builds the same wheel. A plain `uv build` makes the wheel from the source package, and uv 0.9.28 can't read a pax one, so the tests would have failed for anyone with an older uv.

Compared with the published 0.1.4: the wheel has the same files and code (only its `WHEEL` and `RECORD` differ); the source package gains `pyproject.toml.orig`, and its `pyproject.toml` is the rewritten one.

**Alternatives considered:**
- *Stay on uv 0.9.28 until PyPI sets a date.* The refusal would then come in the middle of a release.
- *Ask every contributor for uv 0.14.0 (`required-version`).* Not needed: with the tests changed, older versions work. ADR-20261026-d67b turned it down for the same reason.

## Enforced Invariants

None. `tests/test_packaging.py` checks the format and the contents.

## Consequences

- uv 0.9.28 can't install SeamSpec from the new source package. It installs the wheel, which is what `uv tool install seamspec` gets, so this affects only someone who asks for source builds (`--no-binary`) with an old uv.
- On a machine with uv 0.9.28, run `uv build --sdist --wheel`, not `uv build`.
- The next upgrade moves the pins and the `uv_build` bound together.
