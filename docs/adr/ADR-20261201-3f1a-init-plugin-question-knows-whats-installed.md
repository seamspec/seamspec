---
id: ADR-20261201-3f1a
title: init's plugin question knows what is already installed
status: ACCEPTED
date: 2026-12-01
scopes: ["seamspec/installers/claude_plugin.py", "seamspec/core/doctor.py", "seamspec/cli.py"]
invariants: []
supersedes: null
superseded_by: null
---

# ADR-20261201-3f1a: init's plugin question knows what is already installed

## Context

Setting SeamSpec up on one of the owner's projects (2026-12-01, the owner's laptop, Claude Code 2.1.296), `seamspec init` asked *"Install the SeamSpec plugin for Claude Code in this repository?"* and the owner read it as a bug: the plugin was already installed. Checked on the machine: `claude plugin list --json` showed the plugin enabled at `local` scope for six other folders and at `project` scope for one, no `user` scope install, and nothing for that project (no `.claude/` folder). So the question was right, but it didn't say why it was asking, and Claude Code lists the plugin as installed.

Reading the code turned up real gaps beside the wording:

- only `seamspec@seamspec` counted: a plugin installed from a development marketplace under another name (`seamspec@<name>`) was invisible, and `init` would offer a second copy;
- when `claude plugin list` failed or timed out, that read as "not installed", and the question defaulted to yes;
- an install turned off here wasn't counted, so `init` offered another one;
- "already enabled" didn't say the scope or version, and an older `user`-scope copy, which `init` deliberately doesn't move (ADR-20261105-bf19), got no hint.

## Decision

1. **Any SeamSpec plugin counts:** an entry whose id is `seamspec@<any marketplace>`. Moving an out-of-date install (`upgrades()`) still only handles `seamspec@seamspec`, pinned by this repository's settings.
2. **Already on here** (this repository at any scope, or `user` scope): no question. One line: *"seamspec@seamspec is already enabled for this repository (user scope, v0.1.2); nothing to do"*. For an older copy of `seamspec@seamspec` that `init` didn't move (a `user`-scope one, or one with no pin in this repository's settings), a released SeamSpec adds the `claude plugin marketplace add …` and `claude plugin update …` commands for its scope; another marketplace is told to update from where it came from.
3. **Installed here but turned off:** no question, no second copy; the line gives `claude plugin enable <id> --scope <scope>`. The scope is `local` when this repository's settings turn it off (the narrowest file wins, and the committed one is the team's), else the scope it was installed for.
4. **Installed only for other folders:** the question stays (default yes), with a line before it: *"The SeamSpec plugin is installed on this machine for N other folders, but not for this one. Yes turns it on here too."*
5. **Can't tell:** when `claude plugin list` doesn't answer, Claude Code's settings files are read (`enabledPlugins` in the user's `settings.json` under `$CLAUDE_CONFIG_DIR` or `~/.claude`, then this repository's `.claude/settings.json` and `.claude/settings.local.json`, each overriding the one before; for the team, only `.claude/settings.json`). If one enables a SeamSpec plugin, it is reported as above. Otherwise the question says SeamSpec couldn't tell, with Claude Code's error, and **defaults to no**.
6. **`doctor` says when it couldn't check.** It printed `✓ claude plugin` when `claude plugin list` failed. When Claude Code's settings turn a SeamSpec plugin on here and `claude` is installed but doesn't answer, it warns with Claude Code's error. No warning without `claude`, or when nothing turns the plugin on.
   A failed install stays on record for `doctor` until the plugin is on, or a settings file turns it off: a settings file read because the list failed doesn't prove it works.
7. **What Claude Code's list means** (checked with 2.1.296; Gemini's review R15). `enabled` is the result for the folder the command runs in, not the entry's own scope, and `projectEnabled` says what the committed settings do. So:
   - an entry installed for another folder counts here when it is `enabled` here: a second clone whose committed settings turn the plugin on already runs it;
   - a linked git worktree uses the main worktree's `.claude/settings.local.json`; its own counts only for what the main one doesn't mention. So an install there is this repository's too, and is moved from either. Claude Code writes that file in the main worktree, so when git doesn't ignore it there, `init` adds it to `.git/info/exclude`, which all worktrees share and nobody commits (or says what to add by hand, when a `!` line in a `.gitignore` there wins);
   - whether the plugin is on for the team is `projectEnabled`, never this person's result, also when deciding whether the team's version is out of date.

   A Claude Code that doesn't report `projectEnabled` is read as before: only entries for this folder or the user.
8. **For the team, a copy from another marketplace** (`--plugin-scope project` when `seamspec@<other>` is on here): Claude Code would run both, so the question says so, gives the command to turn the other one off here (`--scope local`, which leaves the person's other projects alone), and defaults to no; with `--plugin` the same line is printed and the install goes ahead, as asked.
9. **Unchanged:** `--plugin` installs or moves on request; `--no-plugin` and no terminal without a flag call nothing (locked rule `inv_486142b7`); a missing `claude` is reported in one line and nothing is asked, since nothing could be installed.

**Alternatives considered:**
- **Ask nothing when the plugin is on anywhere on the machine.** Wrong for that project: the plugin was off there, and its hooks and tools were missing from Claude Code sessions in that folder.
- **Keep the question when Claude Code is missing** (as the request suggested, defaulting to no). Nothing could be installed without `claude`, so a question would only add a step; the existing one-line note stays.

## Enforced Invariants

None yet. Candidate: "`seamspec init` never runs `claude plugin install` when `claude plugin list` shows a SeamSpec plugin enabled for this repository or at user scope, unless `--plugin` asks for another scope".

## Consequences

- Setting up a repository where the plugin already works asks one question fewer and says what it found.
- A failed `claude plugin list` no longer leads to a second install by pressing Enter.
- `claude plugin list` runs once per `init` (the result is kept for the question).
