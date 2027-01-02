# Changelog

All notable changes to SeamSpec are listed here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Before 1.0, a minor version (0.2, 0.3) may change how things work; the changelog says when it does.

## [Unreleased]

### Added
- **Go projects.** `seamspec init` in a folder with a `go.mod` sets up `go test`: each rule is one test in a package of its own, under `internal/seamspec/`. Everything works as it does for Python and TypeScript: the review card, the check that a test fails without the change, the commit check on the staged code, and CI. An existing setup is kept as it is; `init` prints the lines to add to `.seamspec/config.toml`. Needs the Go module at the top of the folder you run `init` in; several modules in one repository come later.
- `seamspec verify --proposed` refuses a Go test that `gofmt` would change, and shows the difference: once a test is locked, formatting it would count as tampering.

### Changed
- **`seamspec review` no longer prints a whole test, unless you ask with `--full`.** Each proposed rule now says how much attention its test needs, in color and in words, with the reasons: **RED** (read the test file first: it can use the network, no checks were found, or SeamSpec can't list everything it might run), **YELLOW** (take a look: it runs other programs, and those lines are on the card, or it is longer than 200 lines) or **GREEN** (none of these signs; it doesn't mean the test is good). The level is repeated right above the question.
- More libraries count as network use or other programs: cloud, SSH, mail, database and AI clients, and `asyncio`'s functions that open connections or start programs.
- A test counts as long from 200 lines, not 80.
- In strict mode, the CODEOWNERS block names only the rule tests, not the whole folder, when a runner keeps them in a folder that isn't SeamSpec's own (only possible with a `harness_dir` you wrote yourself).
- `seamspec review` says to commit the folder of the rule tests too when it is outside `.seamspec/` (`tests/seamspec/`, `internal/seamspec/`).
- A test in a language SeamSpec can't read is RED in `seamspec review`.

### Fixed
- A test that imports `urllib.parse`, `http.HTTPStatus`, `requests.exceptions` or only types is no longer taken for one that uses the network.
- A rule's title or test can't draw over the review card with line breaks or terminal control codes.
- In a project with an editable Python install (`uv sync`, `pip install -e`), *"Fails without your change"* said *COULDN'T TELL* for every vitest rule. Vitest starts no Python, so the check can answer.
- In such a project, with the virtualenv activated, a vitest rule whose test starts Python itself was checked against the files on disk instead of the staged ones. It now uses the staged files, like a pytest rule. A runner that is a script in the repository itself (`./check`) counts as one that may start Python: stage all your changes when the commit check asks for it.

## [0.1.5] - 2026-12-31

One important fix: code that ended the test run early could pass every rule. Please upgrade if you use pytest.

### Upgrading
- `uv tool upgrade seamspec` (or `uv tool install seamspec@latest` if you installed a pinned version), then rerun `seamspec init` in each project (add `--hosts …` if you use Cursor, VS Code or Antigravity): it offers to move the Claude Code plugin to 0.1.5. Commit what it changes. Restart Claude Code, or run `/reload-plugins`.
- If you added the CI workflow, change `seamspec==0.1.4` to `seamspec==0.1.5` in `.github/workflows/seamspec.yml`: `init` keeps an existing workflow as it is, and CI has the same gap until you do.
- Then run `seamspec verify --all` once in each project.

### Fixed
- **Code that ends the test process no longer passes every rule.** When code under test stopped the whole run with exit code 0 (for example `os._exit(0)`), pytest wrote no report and SeamSpec took the exit code for a pass: `seamspec verify`, the commit check and CI let the change through, whatever the rules said. This was so in every release up to 0.1.4. A run without its report now fails, and rules that don't touch that code are still told apart. The same goes for a run cut short by `pytest.exit(returncode=0)` after one of a rule's tests had passed, and for a hand-written `go test -json` command whose output stops halfway. `sys.exit(0)` was already caught. If you wrote your own `cmd` for a runner with `report = "junit"`, it must contain `{report}`; the message says so when it doesn't.
- A test run that stopped without its results (an option pytest doesn't know, vitest not installed) no longer comes with the advice to fix a regression or supersede the rule: no check failed.

### Changed
- **The source package on PyPI uses the pax archive format**, which PyPI will require for new uploads. Installing SeamSpec is unchanged: `uv tool install seamspec` and `pip install seamspec` take the wheel. Building it from the source package (`--no-binary`) needs a newer uv than 0.9.28.

## [0.1.4] - 2026-12-28

The commit check and approvals close gaps, `init` works better with your linters and the Claude Code plugin, and the review screen stays short for more tests.

### Upgrading
- `uv tool upgrade seamspec` (or `uv tool install seamspec@latest` if you installed a pinned version), then rerun `seamspec init` in each project (add `--hosts …` if you use Cursor, VS Code or Antigravity). It keeps your linters out of SeamSpec's files and offers to move the Claude Code plugin to 0.1.4. Commit what it changes. Restart Claude Code, or run `/reload-plugins`.
- If you added the CI workflow, change `seamspec==0.1.3` to `seamspec==0.1.4` in `.github/workflows/seamspec.yml`: `init` keeps an existing workflow as it is.
- If the pytest command in `.seamspec/config.toml` starts through another tool (such as `poetry run pytest`) and your project is installed in editable mode, a commit is now refused while the files on disk differ from the staged ones. Use `pytest` itself as the command, then run `seamspec trust`.

### Changed
- **A test that runs other programs or uses the network no longer fills the review screen.** In 0.1.3, `seamspec review` printed such a test in full, so in a project whose tests set up a git repository with `subprocess`, every rule was printed whole. The card now lists just the lines that use `subprocess` (or `socket`, `os.system`, `child_process`, `fetch`, …), with their line numbers; `--full` still prints everything. The whole test is still printed when those lines can't all be listed (an alias, or a client, session or process object used again later), when no checks were recognised, or when a Python test can't be read.
- **Rule tests can run in parallel with pytest-xdist.** The getting-started guide says how.

### Fixed
- **The commit check tests the staged code in every process.** In a project with an editable install (`uv sync` makes one), a rule test that started Python itself, for example by running the project's own command, imported the files on disk instead of the staged ones. A commit that broke the rule could pass, and the review could say a new test "passes on HEAD too". The same happened in pytest-xdist workers for some layouts. Runners that start pytest through another tool (`poetry run pytest`) are now refused here instead of trusted; use `pytest` itself as the command.
- **Approving applies only to what you were shown.** In the terminal, if a proposed rule or its test changed while you were reading its card, `seamspec review` and `seamspec approve` locked the new version, which you hadn't seen. They now refuse, don't run the changed test, and ask you to review it again. The same goes for retiring a rule when the agent's request changed, and for accepting a proposed decision. The chat review already refused most such changes; it now covers the parts a dialog leaves out too. An item the agent changed before you reached it is shown as it is now.
- **`seamspec init` keeps your linters and formatters out of SeamSpec's files.** A locked rule test is hashed, so when `ruff format .` (or black, isort, flake8, pylint, a pre-commit hook or prettier) reformatted or flagged one, CI failed or the next commit was refused as tampering. `init` now adds `.seamspec` to each of those tools the project configures, using the option that adds to your own exclusions (`extend-exclude`, `extend_skip`, `ignore-paths`, a top-level pre-commit `exclude:`, `.prettierignore`), changing one line or one list item and printing it. A file it can't edit safely, a linked file, a settings file your test runner's fingerprint covers, settings inside another tool's marked block, eslint, biome, and ruff or black listed as a dependency with no settings yet are listed with what to add by hand, and `seamspec doctor` reports any that still reach SeamSpec's files. If you run SeamSpec's check through pre-commit, give that step `always_run: true`: `init` asks for it, since pre-commit otherwise skips the step when a commit changes only `.seamspec/`.
- **`seamspec init` no longer offers a second copy of the Claude Code plugin.** A SeamSpec plugin from any marketplace (a development one included) that is already on for this repository, or for your user, is reported in one line with its scope and version, and `init` doesn't ask. One that is installed but turned off is reported with the command to turn it on. A linked git worktree, or a clone whose committed settings turn the plugin on, counts as having it. When the plugin is installed only for other folders, `init` says so before asking, since Claude Code lists it as installed. When SeamSpec can't tell (`claude plugin list` fails and the settings files don't say), the question defaults to no. An older copy that `init` doesn't move itself gets the commands to update it.
- **`seamspec doctor` says when it couldn't check the plugin.** It showed `✓ claude plugin` even when `claude plugin list` failed.
- **A rule's card names the decision that is accepted with it.** Approving a rule also accepts the decision record linked to it, and the review never said so. The card now shows its title and file (`--full` prints it).
- **One damaged decision file no longer stops SeamSpec.** A file in `.seamspec/adrs/` with merge conflict markers, the wrong encoding or no read permission ended `seamspec status` and `seamspec review` in a traceback, and made the agent's proposals and `get_constraints` fail. The rest now works as usual, the file is named with the reason, and `seamspec doctor` warns about it. Rejecting or retiring a rule whose decision is damaged finishes, and says the decision wasn't marked. In a decision you wrote by hand, `scopes` and `invariants` must be lists on one line (`["src/**"]`, `[]`) or left out; other forms were silently read as something else and are now reported. So is a decision whose file name doesn't start with its id, or whose id another file has too (a copy, for example): `status` counted it as waiting, but `review` couldn't find it. An unreadable decision that isn't in git yet no longer blocks commits.
- **Pressing Ctrl-C while a rule is being approved no longer leaves it stuck.** The test stayed in the harness folder, so the next `seamspec approve` said it "already exists", and it kept running in the background. The approval is now undone and the test is stopped. An approval that can't be written (a full disk) is undone too, and one is refused if the rule, its test or the runner config changed while the test ran.
- **A `.seamspec/fingerprints.json` with merge conflict markers no longer crashes `seamspec verify` and `doctor`.** They name the file and say how to repair it; `seamspec review` can write it again after you confirm the runner config.
- **`seamspec status` says how many rules the last verify covered**, for example `passed (3 of 15 rules)`. It said `passed` even when no rule had been checked.
- **Cursor follows `verify.max_stop_retries`.** Its hook always stopped after 3 rounds. Rerun `seamspec init --hosts cursor` if you raised the setting.
- **`seamspec init` in a subfolder of a repository no longer says "not a git repository".**

## [0.1.3] - 2026-12-08

A shorter review screen, and the commit check stays with the folder that set it up.

### Upgrading
- `uv tool upgrade seamspec` (or `uv tool install seamspec@latest` if you installed a pinned version), then rerun `seamspec init` in each project (add `--hosts …` if you use Cursor, VS Code or Antigravity). It offers to move the Claude Code plugin to 0.1.3, whose reviewer agent knows about the new card. Restart Claude Code, or run `/reload-plugins`.
- If you added the CI workflow, change `seamspec==0.1.2` to `seamspec==0.1.3` in `.github/workflows/seamspec.yml`: `init` keeps an existing workflow as it is.
- `seamspec review` no longer prints each test in full. Add `--full` (also on `approve` and `supersede`) for the old screen.

### Changed
- **`seamspec review` shows a short card for each rule instead of the whole test.** Each rule shows its title, rule, where it applies and why, then `Test: <n> lines · <n> checks`, *"For entire test script refer to: <path>"*, any warnings, and the lines the test checks. A test that uses the network or runs other programs, or one whose checks SeamSpec can't list, is still printed in full (the heading says why), and `seamspec review --full` (also on `approve` and `supersede`) prints every test as before. Proposed decisions point to their file the same way; `--full` prints the text.

### Fixed
- **`seamspec init` in a second folder no longer takes over the commit check.** A git repository has one pre-commit hook. In a repository with a `.seamspec/` in two folders (for example `services/web` and `services/api`), `init` in the second folder replaced the first folder's hook, so the first folder's rules were no longer checked at commit, and switching a folder to advisory deleted it. Switching to advisory in one git worktree also deleted the hook every other worktree of the repository shares. `init` now leaves another folder's hook as it is and says the rules in this folder aren't checked at commit, and advisory mode keeps a hook another worktree still uses. `seamspec doctor` warns the same. SeamSpec supports one `.seamspec/` per repository for now: put it at the repository root and scope each rule to its folder (e.g. `services/web/**`). Full monorepo support is planned for 0.2.
- **`seamspec init` says when it adds the `BRAINDUMP.md` line to `.gitignore`.** It printed `unchanged .gitignore`, then added the line.

## [0.1.2] - 2026-11-21

Fixes the Claude Code plugin install on older Claude Code versions.

### Upgrading
- `uv tool upgrade seamspec` (or `uv tool install seamspec@latest` if you installed a pinned version), then rerun `seamspec init` in each project (add `--hosts …` if you use Cursor, VS Code or Antigravity). It offers to move the Claude Code plugin to 0.1.2. Restart Claude Code, or run `/reload-plugins`.
- If you added the CI workflow, change `seamspec==0.1.1` to `seamspec==0.1.2` in `.github/workflows/seamspec.yml`: `init` keeps an existing workflow as it is.

### Fixed
- **The Claude Code plugin installs on older Claude Code versions.** Claude Code 2.1.153 rejects the `--json` option SeamSpec passed to `claude plugin marketplace add`, so `seamspec init --plugin` failed. SeamSpec now retries without it and checks the result with `claude plugin list`.
- **`seamspec doctor` notices a failed plugin install.** When `init` couldn't install the plugin, `doctor` now warns, with the commands to run by hand, until the plugin is enabled here (for a team-wide install, at project scope). If moving the plugin to a new version fails and the old one is still enabled, `doctor` keeps reporting that the plugin doesn't match. In both cases `init` prints the commands to run by hand, with a path that has spaces quoted, so they can be pasted as they are.

## [0.1.1] - 2026-11-07

Fixes from using 0.1.0 on a real project.

### Upgrading
- `uv tool upgrade seamspec`, then rerun `seamspec init` in each project (add `--hosts …` if you use Cursor, VS Code or Antigravity). It offers to move the Claude Code plugin to the new version and refreshes SeamSpec's block in `CLAUDE.md` and `AGENTS.md` and its files for other tools. Restart Claude Code, or run `/reload-plugins`.
- If you added the CI workflow, change `seamspec==0.1.0` to `seamspec==0.1.1` in `.github/workflows/seamspec.yml`: `init` keeps an existing workflow as it is.

### Fixed
- **Upgrades reach the Claude Code plugin.** After `uv tool upgrade seamspec`, `seamspec init` offers to move the plugin to the new version's tag and update it (`--plugin` does it without asking), and `seamspec doctor` warns when the plugin doesn't match.
- **Antigravity is offered for a `GEMINI.md`.** `seamspec init` now offers to set up Antigravity when a project has a `GEMINI.md` but no `.agents` folder yet.
- **Antigravity's MCP config stays out of git.** `.agents/mcp_config.json` holds this machine's path, so `init` adds it to `.gitignore`. If it was already committed, `init` and `doctor` say to run `git rm --cached .agents/mcp_config.json`. After cloning, run `seamspec init --hosts antigravity`.
- **An error isn't reported as a regression.** When a rule's test stops with an error before or around its checks (a missing package, a broken import or fixture) and no check actually failed, `seamspec verify`, the commit check and the agent's stop message now say so, instead of "Fix the regression, or supersede the rule". The commit is still blocked.
- **Hand edits to a locked rule are caught locally.** The stop and commit checks and `seamspec doctor` now compare a locked rule's title, scope, test details and approval with the last commit, not just its status. Before, only CI caught them.
- **The reviewer's verdict matches its own findings.** `/seamspec:explain` (and `/seamspec-explain`) could list real gaps in a rule and still end with "looks sound to approve". Its "My read" now says "ask for changes first", naming the change, whenever it found part of the promise untested, a test that would pass with the promise broken, or code that doesn't match the rule. Rerun `seamspec init --hosts ...` to update the reviewer in Antigravity, VS Code and Cursor.

### Added
- **A warning before a personal email goes into a rule.** Approving records your git identity in the rule, which is committed and can't be edited. When that identity uses a personal address (Gmail, Outlook, iCloud and similar), `init`, `seamspec review`, `seamspec approve` and the chat review now say so first, so you can switch to a noreply address.
- **`init` asks before setting up a folder that isn't a git repository.** Run from the wrong folder (say, the one that holds your projects), it now names the projects inside it and asks "Set SeamSpec up here anyway?" before writing anything; no is the default. Without a terminal, such a folder is refused.
- **The reviewer's instructions are guarded.** In Claude Code, agents can no longer edit the reviewer and `/seamspec-*` command files that `init --hosts` writes for Cursor, VS Code and Antigravity. In every tool, `seamspec doctor` and each commit now warn when one of those files was changed or is from another version, and say to rerun `seamspec init --hosts <tool>`.
- **Agents record design decisions.** The SeamSpec block in `CLAUDE.md` and `AGENTS.md` and `/seamspec:checkpoint` now say when to call `propose_decision`: a settled design choice that shapes future work on some files (deferring a feature, choosing an algorithm, a module boundary) and isn't a test or a failed attempt. Before, agents rarely recorded any. Rerun `seamspec init` to update the block.

## [0.1.0] - 2026-10-27

The first release.

### Rules
- **Rules are tests.** Each rule is a plain sentence plus a focused pytest or vitest test, kept in `.seamspec/` and committed with your code. Approving one locks it by hash, so it can't be quietly edited, skipped or emptied.
- **Captured by the agent, approved by you.** The agent proposes rules from what you say and from what it builds (`propose_invariant`), and logs approaches that failed (`log_dead_end`) and decisions (`propose_decision`). Nothing is enforced until a person approves it.
- **`seamspec review`** shows each item with its test in full and checks that the test **fails without the change** (red-green), saying when a "yes" only means the code is new. `/seamspec:explain` has a separate, read-only reviewer agent explain each item first.
- **Changed on purpose:** a rule is replaced through a supersede request you approve; the replacement is locked before the old rule is retired, and nothing is deleted.

### Enforcement
- **When the agent finishes a task:** a stop hook runs the locked rules and sends the agent back with the failing rule and line.
- **Before every commit:** a git pre-commit check that tests exactly what the commit records (the staged files), with a short message naming each broken rule.
- **In CI:** `seamspec init --ci` adds a GitHub Actions workflow running `seamspec doctor --ci` and `seamspec verify --all --ci`.
- **Modes:** `advisory`, `enforced` (the default) and `strict` (adds a CODEOWNERS block; `init` keeps the reviewers you name).

### Agents and editors
- **Claude Code:** a plugin with the hooks, the MCP server and the `/seamspec:*` skills, from this repository at the release's tag; for you only, or for everyone in the repository (`--plugin-scope project`).
- **Cursor, VS Code (Copilot) and Antigravity:** `seamspec init --hosts cursor,vscode,antigravity` sets up their MCP server, hooks and commands.
- **The protocol** in `CLAUDE.md` / `AGENTS.md` tells the agent when to read rules, propose them and log dead ends; `init` keeps lines you wrote inside its block.
- **MCP tools:** `get_constraints`, `propose_invariant`, `log_dead_end`, `propose_decision`, `request_supersede`, `braindump_pending` and more.

### Notes and the spec
- **`BRAINDUMP.md`:** jot notes; the agent sorts them into proposed rules, decisions, dead ends or ideas (`/seamspec:drain`). Secrets are redacted from what it records. Rules whose code doesn't exist yet are kept as *planned* and shown to the agent.
- **`seamspec spec`:** one readable document of every approved rule, generated from the ledger; `--check` fails when a committed copy is out of date.

### Commands
`init`, `review`, `status`, `verify`, `context`, `drain`, `spec`, `doctor`, `trust`, `mcp`, and more; see `seamspec --help`.

### Known limits
- Test runners: pytest and vitest only.
- Tested on Linux and macOS, Python 3.11 to 3.14. Windows isn't tested.
- An upgrade doesn't yet move the Claude Code plugin to the new version's tag; that comes before 0.1.1.

[0.1.4]: https://github.com/seamspec/seamspec/releases/tag/v0.1.4
[0.1.3]: https://github.com/seamspec/seamspec/releases/tag/v0.1.3
[0.1.2]: https://github.com/seamspec/seamspec/releases/tag/v0.1.2
[0.1.1]: https://github.com/seamspec/seamspec/releases/tag/v0.1.1
[0.1.0]: https://github.com/seamspec/seamspec/releases/tag/v0.1.0
