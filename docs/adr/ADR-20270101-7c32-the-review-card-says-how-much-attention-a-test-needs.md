---
id: ADR-20270101-7c32
title: The review card says how much attention a test needs, and never prints the test on its own
status: ACCEPTED
date: 2027-01-01
scopes: ["seamspec/core/testview.py", "seamspec/review.py", "seamspec/chat_review.py"]
invariants: []
supersedes: null
superseded_by: null
---

# The review card says how much attention a test needs, and never prints the test on its own

## Context

`seamspec review` shows a card instead of each test (ADR-20261208-5b2e), with the lines that use the network or other programs (ADR-20261208-e4a1). One safeguard still printed the whole test: when those lines couldn't all be listed, when no checks were found, or when the file couldn't be read.

On one of the owner's projects (2027-01-01) that printed 712 lines. Two things were wrong:

- **A false alarm.** The test had `from urllib.parse import parse_qsl, unquote`. SeamSpec looked only at `urllib` and took it for network use, though `urllib.parse` only splits and decodes text.
- **Printing didn't help.** Nobody reads 712 lines going by in a terminal, and they pushed the 12 checks off the screen. The test is on disk from the moment it is proposed, and an editor is a better place to read it.

The owner asked for the file to be named instead, and for a color that says how much care a test needs, with the reason.

## Decision

- **The whole test is printed only with `--full`.** The card names the file, as before.
- **Each proposed rule gets a level,** the worst of its reasons. The word is always printed; the color is added in a terminal that shows colors.

  | Level | When |
  |---|---|
  | **RED** · read the test file before you approve it | it can use the network; it loads code SeamSpec can't see (`ctypes`, a dynamic `import()`); it runs other programs in a way whose lines can't all be listed, or on more than the 40 lines the card shows; no checks were found; the file can't be parsed, or is in a language SeamSpec can't read |
  | **YELLOW** · take a look before you approve | it can run other programs and every line that does is on the card; it is longer than 200 lines; it isn't formatted (Go) |
  | **GREEN** · nothing found | none of these |

- **Every reason is listed, and built from what was found:** the module or call and its line, such as *"can use the network (requests, line 3)"*.
- **The level is said again right above the question,** with the file's path when it is RED. It is advice: it never blocks an approval.
- **GREEN doesn't say "safe".** It says *"nothing found: no network use or other programs (common signs only)"*. A test that deletes files is green, and so is one that checks the wrong thing.
- **Only what can do something counts.** Parts that hold or read data don't: `urllib.parse`, `http.HTTPStatus`, `requests.exceptions`, `STATUS_CODES` of Node's `http`, type-only imports, and a project's own `from .requests import …`. Reaching the rest of the module through such an import still counts (`import urllib.parse`, then `urllib.request.urlopen(…)`).
- **The lists are longer:** mail, SSH, cloud, database and AI clients, browsers, program runners, and `asyncio`'s functions that open connections or start programs. `importlib.import_module` and `__import__` count when they load one of the listed modules, or a module that isn't named in the code (as `import()` already did for TypeScript), under any name they are imported as.
- **A long test is one over 200 lines** (it was 80). Of 121 rule tests in the owner's projects, 76 are over 80 lines and 18 over 200. A level that is nearly always yellow tells nobody anything.
- **Text the agent wrote can't draw over the card.** Titles, rules, the files a rule covers, the reason of a request and the result of the red-green run are each shown on one line, a decision's text stands behind a bar (`│`), and control characters and text-direction marks are replaced in everything the card takes from the agent. Otherwise a title with a line break could show a level of its own, and an escape code could erase the real one.
- **A locked rule shown to be retired has no level:** nothing of it gets approved.
- The chat dialog shows the same level and reasons, above the whole test it already shows. The reviewer's brief lists the same reasons.

Alternatives:
- Only fix `urllib.parse` and keep printing. Rejected: the next test that can't be listed fills the screen again.
- RED for every test that runs other programs. Rejected: most such tests set up a temporary git repository (30 of 37 on one project), and a red that is nearly always there stops being read.
- Ask for a second confirmation on RED. Not now: a person who ignores a red line will press `y` too.

## Enforced Invariants

None new. Candidate once merged: "the review card of a proposed rule whose test can use the network says RED and why, on the card and again at the question, and the test isn't printed unless `--full` is given".

## Consequences

- No card fills the screen, whatever the test.
- A person can approve a RED rule without opening its test. The line above the question is what stands between them and that. What they approve is still what was shown: the file's hash is compared when they answer (ADR-20261225-6c0e).
- Like the lists before it, this is a reading aid and not a sandbox. A module that isn't listed, or a test written to hide what it does, can be GREEN.
- **Go tests that use `os/exec` or `net/http` are always RED.** `exec.Command` returns a command to run later, so the lines aren't listed for Go.
- Amends ADR-20261208-5b2e (item 2) and ADR-20261208-e4a1 (when the whole test is printed).
