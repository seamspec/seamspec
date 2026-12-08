---
id: ADR-20261208-8c3d
title: init never replaces or removes the commit check another folder relies on
status: ACCEPTED
date: 2026-12-08
scopes: ["seamspec/installers/git_hooks.py", "seamspec/installers/scaffold.py", "seamspec/core/doctor.py"]
invariants: []
supersedes: null
superseded_by: null
---

# init never replaces or removes the commit check another folder relies on

## Context

A git repository has one pre-commit hook. SeamSpec's hook runs `seamspec verify --all --gate` in one folder: the repository root, or the subfolder that holds `.seamspec/` (it starts with `cd "$(git rev-parse --show-toplevel)/<folder>"`, §16.4).

The owner asked whether SeamSpec supports a monorepo with `services/web` and `services/api`, each with its own `.seamspec/`. In 0.1.2:

- `seamspec init` in `services/api` after `services/web` **replaced** the hook. It treats any hook it wrote as its own to update, so `services/web`'s rules quietly stopped being checked at commit.
- `seamspec doctor` in `services/web` still showed ✓. It only checked that some hook runs the gate, not for which folder.
- Switching `services/api` to advisory **deleted** the hook that `services/web` relied on.

Full monorepo support (one hook and one CI workflow for every service, hooks that find the project from the edited file) is planned for 0.2. This ADR covers only the small safety fix for 0.1.3.

## Decision

- **`install_pre_commit` leaves another folder's hook as it is.** If SeamSpec's hook runs SeamSpec for a different folder, `init` keeps it and reports `manual`. The message says the rules here aren't checked at commit, and that SeamSpec supports one project per repository for now: one `.seamspec/` at the root, with each rule scoped to its folder (e.g. `services/web/**`).
- **`uninstall_pre_commit` (advisory) removes only this folder's hook, and only when nothing else relies on it.** Another folder's hook is left in place, and `init` says so. So is a hook that another **git worktree** of the repository still needs: every worktree shares one hooks folder, so the hook stays while another worktree's project in the same folder is set up and not advisory. An unreadable config counts as needing it, and so does a config deleted on disk but still in that worktree's `HEAD`, since the hook blocks committing the deletion. If git can't list the worktrees (`git worktree list --porcelain -z`), the hook stays. A hooks folder **outside the repository** (`core.hooksPath` pointing elsewhere) may serve other repositories, so it is left too. If git can't say which folder this is, or where the hooks are, nothing is removed (Gemini review R13-F02, R13-F03).
- **`doctor` names the folder.** Outside advisory, when SeamSpec's hook runs for another folder, it warns that the rules here aren't checked at commit. Its warning that advisory mode still has SeamSpec's hook only fires for this folder's hook, and not when another worktree or repository relies on it. If git can't say which folder this is, `doctor` makes no folder comparison.
- `git_hooks.hook_folder(text)` reads the folder from the hook's `cd` line: `""` means the repository root, and None means the hook isn't SeamSpec's. The repository root and a subfolder count as different folders.

Alternatives:
- One hook that runs every folder's gate in turn. Rejected for 0.1.3: that is the 0.2 monorepo design (a workspace file listing the projects), and doing it half now would need migrating later.
- Refusing `init` in a second folder. Rejected: the rest of `init` (config, agent setup, CI) is still useful, and the edit and Stop hooks still work in that folder.

## Enforced Invariants

None new.

## Consequences

- In a repository with two SeamSpec folders, the first folder keeps its commit check. `init` and `doctor` in the second say plainly that its rules aren't checked at commit. Before, the second silently took the check over.
- A single-project repository sees no change.
- Monorepos remain unsupported until 0.2; the message points to the supported layout (one `.seamspec/` at the root).
