"""`seamspec doctor`: is SeamSpec healthy here? (SPEC §15, §16.5)

Local checks: config, record schemas, integrity of LOCKED tests, runner config fingerprints,
approval provenance, the approval journal, the CLAUDE.md block, the git pre-commit hook, scopes
that match no files, hosts allowlisting SeamSpec commands (§12.4.3 rule 6), and a Claude Code
plugin that doesn't match the installed SeamSpec (§16.1).

`--ci` drops the machine-local checks (journal, hook) and compares the ledger with the base
branch: LOCKED rules may only move forward (to SUPERSEDED), never be edited, deleted or moved
back, and their tests may not change. It also builds the retirement summary, which never fails
and lists every status change, runner config change and new dead end for the human reviewer.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import adr, journal, runners
from .config import ConfigError, load_config
from .schemas import validation_errors
from .scope import matches
from .store import RecordError, Store
from .verifier import (
    FINGERPRINTS_REL,
    check_fingerprints,
    check_integrity,
    fingerprints_problem,
    parse_fingerprints,
    read_fingerprints,
)

LEDGER = {"invariants": "invariant", "dead_ends": "dead_end"}
FROZEN = journal.FROZEN  # fields of a LOCKED record that only a supersede may change (§16.5)
CRITICAL_MANY = 10  # more critical rules than this gets a warning


@dataclass
class Finding:
    level: str  # error | warning
    check: str
    message: str


@dataclass
class DoctorReport:
    findings: list[Finding] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)  # checks that ran
    summary: str | None = None  # --ci retirement summary (markdown)

    @property
    def ok(self) -> bool:
        return not any(f.level == "error" for f in self.findings)

    def add(self, level: str, check: str, message: str) -> None:
        self.findings.append(Finding(level, check, message))

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checks": self.checks,
            "findings": [vars(f) for f in self.findings],
            "summary": self.summary,
        }


def _git(root: Path, *args: str) -> str | None:
    try:
        out = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout if out.returncode == 0 else None


def _records_on_disk(root: Path, report: DoctorReport) -> dict[str, dict[str, Any]]:
    """Every ledger record that parses and passes its schema, by id. Problems are reported."""
    out: dict[str, dict[str, Any]] = {}
    for folder, schema in LEDGER.items():
        for path in sorted((root / ".seamspec" / folder).glob("*.json")):
            rel = path.relative_to(root).as_posix()
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                report.add("error", "schema", f"{rel}: not valid JSON ({exc})")
                continue
            errors = validation_errors(schema, data)
            if errors:
                report.add("error", "schema", f"{rel}: {errors[0]}")
                continue
            if data.get("id") != path.stem:
                report.add("error", "schema", f"{rel}: id {data.get('id')!r} doesn't match the file name")
                continue
            out[data["id"]] = data
    return out


def _records_at(root: Path, ref: str) -> dict[str, dict[str, Any]] | None:
    """Ledger records as committed at `ref`; None if the ref can't be read."""
    prefix = _git(root, "rev-parse", "--show-prefix")
    if prefix is None or _git(root, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}") is None:
        return None
    out: dict[str, dict[str, Any]] = {}
    for folder in LEDGER:
        listing = _git(root, "ls-tree", "-r", "--name-only", "--full-tree", ref, "--",
                       f"{prefix.strip()}.seamspec/{folder}/")  # fmt: skip
        for name in (listing or "").splitlines():
            if not name.endswith(".json"):
                continue
            shown = _git(root, "show", f"{ref}:{name}")
            try:
                data = json.loads(shown or "")
            except ValueError:
                continue
            if isinstance(data, dict) and isinstance(data.get("id"), str):
                out[data["id"]] = data
    return out


def _file_at(root: Path, ref: str, rel: str) -> str | None:
    prefix = (_git(root, "rev-parse", "--show-prefix") or "").strip()
    return _git(root, "show", f"{ref}:{prefix}{rel}")


def default_base() -> str:
    """The pull request's base branch on GitHub Actions, else the previous commit."""
    base = os.environ.get("GITHUB_BASE_REF")
    return f"origin/{base}" if base else "HEAD~1"


# --- checks ----------------------------------------------------------------------------------------


def _local_checks(root: Path, cfg: Any, records: dict[str, dict[str, Any]], report: DoctorReport) -> None:
    from ..installers import claude_plugin, directive, git_hooks, lint_exclusions

    report.checks += ["journal", "directive", "pre-commit hook", "allowlist", "machine path", "host files", "linters"]
    for item in lint_exclusions.plan(root, cfg.runners).items:  # ADR-20261201-7c4e
        if item.status in ("added", "updated"):
            report.add("warning", "linters", f"{item.tool} ({item.path}) doesn't skip SeamSpec's files, so it can "
                       f"reformat or flag a locked rule test: rerun `seamspec init`, or add {item.line}")  # fmt: skip
        elif item.status == "manual":
            report.add("warning", "linters", f"{item.tool} ({item.path}) may reformat or flag a locked rule test "
                       f"({item.why}): add {item.line}")  # fmt: skip
    try:
        for problem in journal.unjournaled_changes(Store(root)):
            report.add("error", "journal", problem)
    except RecordError:
        report.add("warning", "journal", "skipped: fix the broken record(s) above first")
    if (root / "CLAUDE.md").is_file() and directive.drift(root):
        foreign = len(directive.foreign_in(root))
        if foreign:  # init keeps them (ADR-20261011-b1c8): say so, or the owner hesitates to rerun it
            message = (
                f"{foreign} line{'s' if foreign != 1 else ''} inside the SeamSpec block in CLAUDE.md"
                f" {'were' if foreign != 1 else 'was'} not written by SeamSpec: rerun `seamspec init`,"
                " which keeps them (moved above the block) and updates the block"
            )
        else:
            message = "the SeamSpec block in CLAUDE.md is missing or outdated: rerun `seamspec init`"
        report.add("warning", "directive", message)
    agents = root / directive.AGENTS_FILE  # Cursor, VS Code, Antigravity (ADR-20261013-e8f3)
    if (
        agents.is_file()
        and directive.BEGIN_PREFIX in agents.read_text(encoding="utf-8")
        and directive.drift(root, directive.AGENTS_FILE)
    ):
        report.add(
            "warning", "directive", "the SeamSpec block in AGENTS.md is outdated: rerun `seamspec init --hosts …`"
        )
    if "pytest" in cfg.runners and (root / ".seamspec/pytest.ini").is_file():
        missing = [p for p in runners.project_pythonpath(root) if p not in runners.seamspec_pythonpath(root)]
        if missing:  # rule tests can't import what the project's own tests can (ADR-20261018-0b7d)
            report.add(
                "warning",
                "pytest path",
                f"your pytest settings add {', '.join(missing)} to the import path, but .seamspec/pytest.ini doesn't:"
                f" add {' '.join('../' + p for p in missing)} to its `pythonpath`,"
                " then confirm it in `seamspec review`",
            )
    stale = _antigravity_root(root)
    if stale:  # a clone in another folder: its tools would look in the wrong place (ADR-20261014-6c2d)
        report.add(
            "warning",
            "antigravity",
            f"Antigravity's SeamSpec server is set to {stale}, not this folder:"
            " rerun `seamspec init --hosts antigravity`",
        )
    from ..installers import hosts as host_installer

    for rel in host_installer.MACHINE_FILES.values():
        if (root / rel).is_file() and host_installer.tracked(root, rel):
            report.add("warning", "machine path", f"{rel} is committed but holds this machine's path:"
                       f" run `git rm --cached {rel}`, then `seamspec init --hosts antigravity`")  # fmt: skip
    for note in host_installer.drift_notes(root):  # an agent could soften the reviewer (ADR-20261105-9d3f)
        report.add("warning", "host files", note)
    hooks = _git(root, "rev-parse", "--git-path", "hooks")
    hook = (root / hooks.strip() / "pre-commit") if hooks else None
    text = hook.read_text(encoding="utf-8", errors="replace") if hook and hook.is_file() else ""
    folder = git_hooks.hook_folder(text)
    prefix = _git(root, "rev-parse", "--show-prefix")  # None: git can't say, so no folder comparison
    here = prefix.strip().rstrip("/") if prefix is not None else None
    if cfg.mode != "advisory" and hooks is not None and git_hooks.GATE not in text:
        report.add("warning", "pre-commit hook",
                   f"no git pre-commit hook runs `{git_hooks.GATE}` here: rerun `seamspec init`")  # fmt: skip
    elif cfg.mode != "advisory" and folder is not None and here is not None and folder != here:  # ADR-20261208-8c3d
        report.add("warning", "pre-commit hook",
                   f"the commit check runs SeamSpec for {git_hooks.where(folder)}, not this folder: the rules "
                   f"here are not checked at commit. {git_hooks.ONE_PER_REPO}")  # fmt: skip
    # SeamSpec's hook, for this folder, that no other worktree or repository relies on (R13-F03)
    if cfg.mode == "advisory" and here is not None and folder == here and git_hooks.shared_with(root, here) is None:
        report.add("warning", "pre-commit hook", "advisory mode, but SeamSpec's pre-commit hook is still installed "
                   "(it runs nothing in advisory mode): rerun `seamspec init` to remove it")  # fmt: skip
    report.checks.append("claude plugin")
    unchecked = claude_plugin.unchecked(root)
    if unchecked is not None:  # ✓ would say more than was checked (ADR-20261201-3f1a)
        report.add("warning", "claude plugin", f"couldn't check the Claude Code plugin: `claude plugin list` "
                   f"didn't answer ({unchecked}). Run it yourself, then rerun `seamspec doctor`")  # fmt: skip
    for item in claude_plugin.upgrades(root) if unchecked is None else []:
        report.add("warning", "claude plugin",
                   f"the plugin in {claude_plugin.SETTINGS[item.scope]} is at {item.pinned_ref or 'no tag'} "
                   f"(version {item.version}), not this SeamSpec's: run `seamspec init --plugin`")  # fmt: skip
    for failure in (
        claude_plugin.unresolved_failures(root) if unchecked is None else []
    ):  # init tried and failed (ADR-20261119-6b2e)
        upgrade, scope = failure["upgrade"], failure["scope"]
        commands = "; ".join(f"`{c}`" for c in claude_plugin.manual_commands(scope, upgrade=upgrade))
        report.add("warning", "claude plugin",
                   f"`seamspec init --plugin` couldn't {'move' if upgrade else 'install'} the Claude Code plugin"
                   f" ({scope} scope: {failure['message']}): run it again, or do it yourself: {commands}")  # fmt: skip
    for name in ("settings.json", "settings.local.json"):
        path = root / ".claude" / name
        try:
            allow = json.loads(path.read_text(encoding="utf-8")).get("permissions", {}).get("allow", [])
        except (OSError, ValueError, AttributeError):
            continue
        for rule in allow if isinstance(allow, list) else []:
            if isinstance(rule, str) and rule.replace(" ", "").startswith(("Bash(seamspec", "Bash(*")):
                report.add("warning", "allowlist", f".claude/{name} allows `{rule}`: proposed tests then run "
                           "without asking you (§12.4.3). That's your choice; just know it.")  # fmt: skip


def _ledger_checks(root: Path, cfg: Any, records: dict[str, dict[str, Any]], report: DoctorReport) -> None:
    from .store import Store

    report.checks += ["integrity", "runner config", "approval provenance", "scope", "mode"]
    if cfg.mode == "strict":  # strict always has CI and CODEOWNERS (§7.3)
        from ..installers import ci as ci_installer

        if not (root / ci_installer.WORKFLOW_REL).is_file():
            report.add("warning", "mode", f"strict mode without {ci_installer.WORKFLOW_REL}: rerun `seamspec init`")
        owners = _read(root / ci_installer.CODEOWNERS_REL) or ""
        if ci_installer.owners_block(owners) is None:
            report.add("warning", "mode", f"strict mode without the SeamSpec block in {ci_installer.CODEOWNERS_REL}")
        elif ci_installer.placeholder_left(owners):  # owner entries only, not the block's comment (#103)
            report.add("warning", "mode",
                       f"replace @your-team/leads in {ci_installer.CODEOWNERS_REL} with real reviewers")  # fmt: skip
    store = Store(root)
    tracked = (_git(root, "ls-files") or "").splitlines()
    for inv_id, data in sorted(records.items()):
        if not inv_id.startswith("inv_"):
            continue
        if data.get("status") == "LOCKED":
            if not data.get("approved_at") or not data.get("approved_by"):
                report.add("error", "approval provenance", f"{inv_id} is LOCKED without approved_at/approved_by")
            try:
                problem = check_integrity(root, store.get(inv_id))
            except Exception as exc:  # noqa: BLE001 - schema passed but the model refused it: report, don't crash
                problem = f"{inv_id}: can't be loaded ({exc})"
            if problem:
                report.add("error", "integrity", problem)
        if data.get("status") in ("LOCKED", "PROPOSED") and tracked:
            scope = data.get("scope", {}).get("paths", [])
            if scope and not any(matches(scope, f) for f in tracked):
                report.add("warning", "scope", f"{inv_id}: scope {scope} matches no tracked file (renamed or moved?)")
    for problem in check_fingerprints(root, cfg):
        report.add("error", "runner config", problem)
    critical = sum(
        1 for k, d in records.items() if k.startswith("inv_") and d.get("status") == "LOCKED" and d.get("critical")
    )
    if critical > CRITICAL_MANY:  # ADR-20261013-c1a9: a mark that covers everything means nothing
        report.add("warning", "critical",
                   f"{critical} locked rules are marked critical: the mark is meant for a few rules that must never be"
                   " missed (`seamspec critical <id> --off` clears one)")  # fmt: skip


def _forward_only(root: Path, base_ref: str, now: dict[str, dict[str, Any]], report: DoctorReport) -> dict | None:
    report.checks += ["forward-only", "harness protection"]
    base = _records_at(root, base_ref)
    if base is None:
        report.add("error", "forward-only", f"can't read {base_ref}: in CI, check out with `fetch-depth: 0`")
        return None
    for inv_id, before in sorted(base.items()):
        if not inv_id.startswith("inv_") or before.get("status") != "LOCKED":
            continue
        after = now.get(inv_id)
        if after is None:
            report.add("error", "forward-only", f"{inv_id} was LOCKED on {base_ref} and its record was deleted")
            continue
        status = after.get("status")
        if status == "SUPERSEDED":
            continue
        if status != "LOCKED":
            report.add("error", "forward-only", f"{inv_id} moved back from LOCKED to {status}")
            continue
        if before.get("critical") and not after.get("critical"):  # allowed, but a reviewer should see it
            report.add("warning", "critical", f"{inv_id} is no longer marked critical")
        changed = [f for f in FROZEN if before.get(f) != after.get(f)]
        if changed:
            report.add("error", "forward-only",
                       f"{inv_id} is LOCKED but its {', '.join(changed)} changed without a supersede")  # fmt: skip
        rel = before.get("verification", {}).get("harness_path")
        if rel and _file_at(root, base_ref, rel) != _read(root / rel):
            report.add("error", "harness protection", f"{inv_id}: its test {rel} changed without a supersede")
    return base


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _mode_at(root: Path, ref: str) -> str | None:
    import tomllib

    text = _file_at(root, ref, ".seamspec/config.toml")
    try:
        return str(tomllib.loads(text).get("mode", "enforced")) if text is not None else None
    except tomllib.TOMLDecodeError:
        return None


def retirement_summary(root: Path, base_ref: str, base: dict, now: dict, mode: str | None = None) -> str:
    """Never fails: everything a reviewer must see, even when each change is valid (§16.5)."""
    lines = [f"## SeamSpec: ledger changes against `{base_ref}`", ""]
    base_mode = _mode_at(root, base_ref)
    if mode and base_mode and base_mode != mode:
        lines += [f"**Mode changed: {base_mode} → {mode}**", ""]
    changes = []
    for rec_id in sorted(set(base) | set(now)):
        before = base.get(rec_id, {}).get("status", "(none)")
        after = now.get(rec_id, {}).get("status", "(deleted)")
        if before != after:
            title = (now.get(rec_id) or base.get(rec_id) or {}).get("title") or (
                (now.get(rec_id) or base.get(rec_id) or {}).get("approach", "")[:60]
            )
            changes.append(f"| `{rec_id}` | {title} | {before} → {after} |")
    lines += ["**Status changes**", ""]
    lines += ["| Record | What | Change |", "|---|---|---|", *changes] if changes else ["None."]
    lines += ["", "**Runner config changes** (`.seamspec/fingerprints.json`)", ""]
    unreadable = ["here"] if fingerprints_problem(root) else []
    old_prints: dict[str, str] = {}
    try:
        at_base = _file_at(root, base_ref, FINGERPRINTS_REL.as_posix())
        old_prints = {} if at_base is None else parse_fingerprints(at_base)
    except ValueError:
        unreadable.append(f"on {base_ref}")
    if unreadable:
        lines += [f"Can't be compared: the file can't be read {' and '.join(unreadable)}."]
    else:
        new_prints = read_fingerprints(root)
        changed_cfg = sorted(k for k in set(old_prints) | set(new_prints) if old_prints.get(k) != new_prints.get(k))
        lines += [f"- `{k}`" for k in changed_cfg] or ["None."]
    return "\n".join(lines) + "\n"


def _antigravity_root(root: Path) -> str | None:
    """The folder Antigravity's SeamSpec server is told to use, when it isn't this one."""
    try:
        data = json.loads((root / ".agents/mcp_config.json").read_text(encoding="utf-8"))
        env = data["mcpServers"]["seamspec"]["env"]
        set_to = env.get("SEAMSPEC_ROOT") if isinstance(env, dict) else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if not isinstance(set_to, str) or not set_to:
        return None
    return None if Path(set_to).resolve() == root.resolve() else set_to


def run(root: Path, ci: bool = False, base_ref: str | None = None) -> DoctorReport:
    report = DoctorReport()
    report.checks.append("config")
    try:
        cfg = load_config(root)
    except ConfigError as exc:
        report.add("error", "config", str(exc))
        return report
    report.checks.append("schema")
    records = _records_on_disk(root, report)
    _ledger_checks(root, cfg, records, report)
    report.checks.append("decisions")
    for problem in adr.load(Store(root))[1]:  # a warning: a decision enforces nothing (ADR-20261225-b4e7)
        report.add("warning", "decisions", f"{problem}. Repair the file, or restore it from git. If its rule was "
                   "rejected or retired meanwhile, set the decision's `status` to match")  # fmt: skip
    if ci:
        ref = base_ref or default_base()
        base = _forward_only(root, ref, records, report)
        if base is not None:
            report.summary = retirement_summary(root, ref, base, records, cfg.mode)
    else:
        _local_checks(root, cfg, records, report)
    return report


def write_step_summary(summary: str) -> bool:
    """Append to $GITHUB_STEP_SUMMARY when running on GitHub Actions."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return False
    with open(path, "a", encoding="utf-8") as f:
        f.write(summary)
    return True
