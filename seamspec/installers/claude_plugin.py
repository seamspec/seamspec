"""Install and enable the SeamSpec Claude Code plugin for one repository (SPEC §16.1).

Runs Claude Code's own CLI, never edits its settings files directly:

    claude plugin marketplace add <source> --scope local|project
    claude plugin install seamspec@seamspec --scope local|project

The source (ADR-20261023-7d41): a released SeamSpec takes the plugin from this repository on
GitHub, pinned to the tag of the installed version, so the plugin and the CLI always match. A
checkout (editable install) uses itself, so plugin edits apply at the next session.

`local` scope writes only `<repo>/.claude/settings.local.json` (this user, this repository).
`project` scope writes the committed `<repo>/.claude/settings.json`, so every teammate's Claude
Code offers the plugin once they trust the folder; only a published source can go there, never a
path on this machine.

An upgrade moves the pin (ADR-20261105-bf19): when a repository's settings pin the plugin to an older
tag, or its installed copy is an older version, `upgrades()` says so and `upgrade()` re-adds the
marketplace at the installed version's tag and updates the plugin. A checkout, a pin to some other
repository and a `user` scope install are left alone.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .. import __version__
from ..core.store import atomic_write
from .ci import REPOSITORY, released
from .scaffold import merge_gitignore

PLUGIN_ID = "seamspec@seamspec"
SCOPES = ("local", "project")
SETTINGS = {"local": ".claude/settings.local.json", "project": ".claude/settings.json"}
SETTINGS_LOCAL = SETTINGS["local"]
EXCLUDE = ".git/info/exclude"
SOURCE_ENV = "SEAMSPEC_PLUGIN_MARKETPLACE"  # any source `claude plugin marketplace add` takes (release rehearsal)
_GITHUB_SHORT = re.compile(r"[\w.-]+/[\w.-]+(#\S+)?")  # owner/repo[#ref]
TIMEOUT_SECONDS = 120


@dataclass
class PluginResult:
    status: str  # installed | upgraded | unchanged | skipped | failed
    message: str = ""
    gitignore: str | None = None  # what happened to .gitignore (created | updated | unchanged)
    scopes: tuple[str, ...] = ()  # failed only: the scopes it left without a working plugin
    settled: bool = True  # unchanged only: on, or turned off on purpose; an earlier failed install is over


def checkout() -> Path | None:
    """The checkout this CLI runs from, if it has the marketplace file (editable installs)."""
    root = Path(__file__).resolve().parents[2]
    return root if (root / ".claude-plugin" / "marketplace.json").is_file() else None


def release_source(version: str | None = None) -> str:
    """This repository on GitHub, pinned to the version's tag. HTTPS, so no GitHub SSH key is needed."""
    return f"{REPOSITORY}.git#v{__version__ if version is None else version}"


def marketplace_source() -> str | None:
    """Where Claude Code gets the plugin: $SEAMSPEC_PLUGIN_MARKETPLACE when set, else the checkout this
    CLI runs from, else (a released version) its tag on GitHub. None for an unreleased build installed
    without a checkout: there is no tag to pin to."""
    if os.environ.get(SOURCE_ENV, "").strip():
        return os.environ[SOURCE_ENV].strip()
    if (root := checkout()) is not None:
        return str(root)
    return release_source() if released() else None


def shareable(source: str) -> bool:
    """Can the source go into the committed settings file? A URL or `owner/repo` can; a path can't."""
    return source.startswith("https://") or (
        _GITHUB_SHORT.fullmatch(source) is not None and not Path(source.split("#")[0]).exists()
    )


def _pinned(source: str) -> tuple[str, str] | None:
    """(url, ref) when the source is a git URL pinned to a ref. Only those can fall behind."""
    url, _, ref = source.partition("#")
    return (url, ref) if "://" in url and ref else None


_NO_JSON = re.compile(r"unknown option ['\"]?--json")
_PLAIN = set()  # `claude plugin` subcommands that ran without --json (an older Claude Code, ADR-20261119-6b2e)


def _claude(root: Path, *args: str) -> tuple[bool, str]:
    """Run `claude plugin ...`; (ok, message from its --json result line or its output). An older Claude
    Code (2.1.153) has no `--json` on some subcommands: then the command runs again without it, and the
    caller confirms the result through `claude plugin list --json`, which those versions have."""
    try:
        out = subprocess.run(
            ["claude", "plugin", *args, "--json"],
            cwd=root, capture_output=True, text=True, timeout=TIMEOUT_SECONDS,
        )  # fmt: skip
        if out.returncode != 0 and _NO_JSON.search(f"{out.stderr}\n{out.stdout}"):
            _PLAIN.add(" ".join(args[:2]))
            out = subprocess.run(
                ["claude", "plugin", *args],
                cwd=root, capture_output=True, text=True, timeout=TIMEOUT_SECONDS,
            )  # fmt: skip
            lines = [ln.strip() for ln in f"{out.stdout}\n{out.stderr}".splitlines() if ln.strip()]
            return out.returncode == 0, (lines[-1] if lines else f"exit code {out.returncode}")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    text = (out.stdout or "").strip()
    try:
        result = json.loads(text.splitlines()[-1]) if text else {}
    except json.JSONDecodeError:
        result = {}
    ok = out.returncode == 0 and result.get("outcome", "ok") == "ok"
    message = str(result.get("message") or (out.stderr or text).strip())
    return ok, message


PLUGIN_NAME = PLUGIN_ID.split("@")[0]


def _ours(entry: object) -> bool:
    """SeamSpec's plugin, from any marketplace: a development one added from a checkout under another name
    counts too (ADR-20261201-3f1a)."""
    return isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"].split("@")[0] == PLUGIN_NAME


def _listed(root: Path) -> tuple[list[dict] | None, str]:
    """SeamSpec's entries from `claude plugin list --json`, enabled or not, from any marketplace, for any
    project; (None, why) when Claude Code doesn't answer."""
    try:
        out = subprocess.run(
            ["claude", "plugin", "list", "--json"], cwd=root, capture_output=True, text=True, timeout=TIMEOUT_SECONDS
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)
    if out.returncode != 0:
        lines = [ln.strip() for ln in f"{out.stderr}\n{out.stdout}".splitlines() if ln.strip()]
        return None, lines[-1] if lines else f"exit code {out.returncode}"
    try:
        plugins = json.loads(out.stdout)
    except json.JSONDecodeError:
        return None, "its output isn't JSON"
    if not isinstance(plugins, list):
        return None, "its output isn't a list"
    return [p for p in plugins if _ours(p)], ""


def _resolved(path: str | Path | None) -> Path | None:
    try:
        return Path(path).resolve() if path else None
    except (OSError, RuntimeError):  # e.g. a loop of links in some other project's path
        return None


def _here(entry: dict, root: Path) -> bool:
    """Was it installed for this very folder?"""
    path = _resolved(entry.get("projectPath"))
    return path is not None and path == _resolved(root)


def _main_worktree(root: Path) -> Path | None:
    """The main worktree of the repository `root` is in. Claude Code keeps `local` settings there for every
    linked worktree, and ignores a linked worktree's own (checked with 2.1.296)."""
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True, text=True, timeout=TIMEOUT_SECONDS,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return None
    common = Path(out.stdout.strip())
    return _resolved(common.parent) if out.returncode == 0 and common.name == ".git" else None


def _settings_files(root: Path, scope: str) -> list[Path]:
    """Where Claude Code reads this repository's settings for the scope; a later file wins. In a linked
    worktree the `local` ones are its own, then the main worktree's (2.1.296 writes only there)."""
    main = _main_worktree(root) if scope == "local" else None
    return [root / SETTINGS[scope]] + ([main / SETTINGS[scope]] if main not in (None, _resolved(root)) else [])


def _switch(path: Path, plugin: str | None = None) -> dict[str, bool]:
    """The SeamSpec plugins (or just `plugin`) that a Claude Code settings file turns on or off. Read only."""
    try:
        enabled = json.loads(path.read_text(encoding="utf-8")).get("enabledPlugins")
    except (OSError, ValueError, AttributeError):
        return {}
    found = {str(k): bool(v) for k, v in enabled.items()} if isinstance(enabled, dict) else {}
    return {k: v for k, v in found.items() if (k == plugin if plugin else k.split("@")[0] == PLUGIN_NAME)}


def _reports_effect(entry: dict) -> bool:
    """Newer Claude Code (2.1.296) says `projectEnabled`, and its `enabled` is the result for the folder it ran
    in, whichever scope or folder the entry is for. Before that, `enabled` is only the entry's own."""
    return isinstance(entry.get("projectEnabled"), bool)


def _for_team(entry: dict, root: Path) -> bool:
    """Do the committed settings turn it on for everyone here?"""
    if _reports_effect(entry):
        return entry["projectEnabled"]
    return bool(entry.get("enabled")) and entry.get("scope") == "project" and _here(entry, root)


def _applying(entries: list[dict], root: Path) -> list[dict]:
    """The entries that count for this repository, on or off: this folder's and the user's first."""
    main = _main_worktree(root) if any(_reports_effect(e) for e in entries) else None
    own, shared = [], []
    for e in entries:
        if e.get("scope") == "user" or _here(e, root):
            own.append(e)
        elif not _reports_effect(e):
            continue
        elif main is not None and e.get("scope") == "local" and _here(e, main):
            shared.append(e)  # this is a linked worktree of the folder it was installed for
        elif e["projectEnabled"]:  # the committed settings reuse another folder's copy
            shared.append({**e, "scope": "project"})
        elif e.get("enabled"):
            shared.append(e)
    return own + shared


def enabled_here(root: Path, scope: str = "local") -> bool:
    """Is the plugin already enabled for this repository, from any marketplace? For `local`, at any
    scope: it is on for this user. For `project`, only in the committed settings: on for this user
    alone, the team still lacks it (#97)."""
    entries = _applying(_listed(root)[0] or [], root)
    return any(_for_team(e, root) if scope == "project" else e.get("enabled") for e in entries)


def commands(source: str, scope: str = "local") -> list[tuple[str, ...]]:
    """The `claude plugin` invocations `enable()` runs, for showing them before asking."""
    return [("marketplace", "add", source, "--scope", scope), ("install", PLUGIN_ID, "--scope", scope)]


def upgrade_commands(source: str, scope: str = "local") -> list[tuple[str, ...]]:
    """The `claude plugin` invocations `upgrade()` runs: re-adding at the new tag moves the pin."""
    return [("marketplace", "add", source, "--scope", scope), ("update", PLUGIN_ID, "--scope", scope)]


@dataclass
class Upgrade:
    """An install in this repository that doesn't match the installed SeamSpec."""

    scope: str  # local | project
    pinned_ref: str  # the ref its settings pin now
    version: str  # the plugin version installed now
    source: str  # where it should come from


def _settings_pin(root: Path, scope: str) -> tuple[str, str] | None:
    """(url, ref) this repository's settings pin the marketplace to, if it is a git source. Read only:
    changes always go through Claude Code's own CLI."""
    for path in reversed(_settings_files(root, scope)):
        try:
            settings = json.loads(path.read_text(encoding="utf-8"))
            source = settings["extraKnownMarketplaces"][PLUGIN_ID.split("@")[1]]["source"]
            return (source["url"], source.get("ref") or "") if source["source"] == "git" else None
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None


def upgrades(root: Path) -> list[Upgrade]:
    """Installs in this repository that are behind the installed SeamSpec, or ahead of it. Empty for a
    checkout, for a pin to another repository, for a `user` scope install, and without `claude`."""
    root = root.resolve()
    source = marketplace_source()
    target = _pinned(source) if source else None
    if source is None or target is None or shutil.which("claude") is None:
        return []
    pins = {scope: _settings_pin(root, scope) for scope in SCOPES}
    pins = {scope: pin for scope, pin in pins.items() if pin is not None and pin[0] == target[0]}
    if not pins:  # nothing of ours to move: no need to run `claude`
        return []
    # $SEAMSPEC_PLUGIN_MARKETPLACE can point anywhere, so only its ref says what it should be.
    version = None if os.environ.get(SOURCE_ENV, "").strip() else __version__
    found = []
    for scope in pins:
        entry = _installed(root, scope)
        if entry is None:
            continue
        if pins[scope][1] != target[1] or (version is not None and entry.get("version") != version):
            found.append(Upgrade(scope, pins[scope][1], str(entry.get("version")), source))
    return found


def _installed(root: Path, scope: str) -> dict | None:
    """The `seamspec@seamspec` that Claude Code updates at this scope from this folder, if it is on: for the
    team, whatever this person's own settings say (Copilot, PR #131)."""
    folders = [root] + ([m] if scope == "local" and (m := _main_worktree(root)) is not None else [])
    entries = [e for e in _listed(root)[0] or [] if e["id"] == PLUGIN_ID and e.get("scope") == scope]
    entries = [e for e in entries if (_for_team(e, root) if scope == "project" else e.get("enabled"))]
    return next((e for folder in folders for e in entries if _here(e, folder)), None)


def _not_confirmed(root: Path, item: Upgrade) -> str | None:
    """Why this install can't be shown to match now, or None. Needs positive evidence: a failed
    `claude plugin list` must not read as "nothing left to move"."""
    entry = _installed(root, item.scope)
    if entry is None:
        return f"{item.scope} scope: `claude plugin list` doesn't show it"
    if _settings_pin(root, item.scope) != _pinned(item.source):
        return f"{item.scope} scope: {SETTINGS[item.scope]} doesn't pin {item.source}"
    if not os.environ.get(SOURCE_ENV, "").strip() and entry.get("version") != __version__:
        return f"{item.scope} scope: still version {entry.get('version')}"
    return None


def upgrade(root: Path, pending: list[Upgrade]) -> PluginResult:
    """Run the `upgrade_commands()` (after the human said yes), then check what is installed now."""
    root = root.resolve()
    for at, item in enumerate(pending):
        for args in upgrade_commands(item.source, item.scope):
            ok, message = _claude(root, *args)
            if not ok:
                failed = f"`claude plugin {' '.join(args)}` failed: {message}"
                # earlier scopes whose commands said ok but can't be confirmed, this one, and those not reached
                unconfirmed = tuple(done.scope for done in pending[:at] if _not_confirmed(root, done))
                left = unconfirmed + tuple(later.scope for later in pending[at:])
                return PluginResult("failed", failed, _ignore_local_settings(root), left)
    problems = [(item.scope, problem) for item in pending if (problem := _not_confirmed(root, item))]
    if problems:
        message = f"{PLUGIN_ID} didn't move, or SeamSpec can't confirm it: {'; '.join(p for _, p in problems)}"
        return PluginResult("failed", message, _ignore_local_settings(root), tuple(s for s, _ in problems))
    wanted = pending[0].source.partition("#")[2]
    scopes = " and ".join(SETTINGS[item.scope] for item in pending)
    return PluginResult("upgraded", f"{PLUGIN_ID} moved to {wanted}, in {scopes}", _ignore_local_settings(root))


def _ignore_local_settings(root: Path) -> str | None:
    """`.claude/settings.local.json` holds this machine's checkout path: never commit it. Only when
    the file exists, so a manual install, or an install that failed halfway, is covered too."""
    if not (root / SETTINGS_LOCAL).exists():
        return None
    return merge_gitignore(root, (SETTINGS_LOCAL,), "SeamSpec: Claude Code plugin enabled on this machine only")


def ignore_main_settings(root: Path) -> str | None:
    """The same for the main worktree's file, which Claude Code writes from a linked one (or from a project in
    a subfolder): a line saying what was done, or None when git ignores it already. That folder's `.gitignore`
    may belong to another branch, so git's own exclude file gets it: every worktree shares it and nobody
    commits it. A `!` line in a `.gitignore` beats that file, so the result is checked."""
    main = _main_worktree(root)
    if main is None or main == _resolved(root) or not (main / SETTINGS_LOCAL).exists():
        return None

    def ignored() -> bool:
        check = ["git", "-C", str(main), "check-ignore", "-q", "--no-index", SETTINGS_LOCAL]
        return subprocess.run(check, capture_output=True).returncode != 1  # 1: not ignored; above: can't tell

    if ignored():
        return None
    path = main / EXCLUDE
    old = path.read_text(encoding="utf-8") if path.is_file() else ""
    if SETTINGS_LOCAL not in old.splitlines():
        path.parent.mkdir(exist_ok=True)
        atomic_write(path, old + ("" if not old or old.endswith("\n") else "\n") + SETTINGS_LOCAL + "\n")
        if ignored():
            return f"updated   {EXCLUDE} ({SETTINGS_LOCAL}, in the main worktree)"
    return (f"by hand   {main / '.gitignore'}: add {SETTINGS_LOCAL} at the end. It holds settings for this machine "
            "only, and a line starting with `!` there keeps git from ignoring it")  # fmt: skip


def precheck(root: Path, scope: str = "local") -> PluginResult | None:
    """Why there is nothing to install (skipped / unchanged), or None when `enable()` can run."""
    root = root.resolve()
    if shutil.which("claude") is None:
        return PluginResult("skipped", "Claude Code CLI (`claude`) not found on PATH")
    source = marketplace_source()
    if source is None:
        return PluginResult(
            "skipped",
            f"this SeamSpec ({__version__}) is an unreleased build, so there is no published plugin to match "
            "it; install SeamSpec from a checkout (`uv tool install --force --editable <path-to-seamspec-repo>`)",
        )
    if scope == "project" and not shareable(source):
        return PluginResult(
            "skipped",
            f"the plugin comes from a folder on this machine ({source}), which can't go into the committed "
            f"{SETTINGS['project']}; it can be turned on for you only (`--plugin-scope local`)",
        )
    found = survey(root, fresh=True)
    team = scope == "project"
    on = [e for e in found.here if (_for_team(e, root) if team else e.get("enabled"))]
    if on:
        entry = on[0]
        who = "everyone in " if team else ""
        at = f"project scope{_version(entry)}" if team else _where(entry)
        message = f"{entry['id']} is already enabled for {who}this repository ({at}); nothing to do"
        return PluginResult("unchanged", message + _update_hint(entry), _ignore_local_settings(root))
    off = [e for e in found.entries or [] if _off_for_team(e, root)] if team else found.here
    if off:  # installed and turned off: a second copy would run beside it once someone turns it back on
        entry = off[0]
        at = f"project scope{_version(entry)}" if team else _where(entry)
        turn_on = f"claude plugin enable {entry['id']} --scope {'project' if team else _turn_on_scope(entry, root)}"
        message = f"{entry['id']} is installed for this repository ({at}) but turned off; `{turn_on}`"
        on_purpose = _turned_off(entry, root, ("project",) if team else SCOPES)
        return PluginResult("unchanged", message + " turns it on", _ignore_local_settings(root), settled=on_purpose)
    if team:  # the committed file alone decides, whatever this person's own settings say
        settings = [SETTINGS["project"]] if any(_switch(root / SETTINGS["project"]).values()) else []
    else:
        settings = found.settings
    if found.entries is None and settings:
        message = (f"{PLUGIN_NAME} is enabled in {', '.join(settings)} (`claude plugin list` didn't answer: "
                   f"{found.why}); nothing to do")  # fmt: skip
        return PluginResult("unchanged", message, _ignore_local_settings(root), settled=False)
    return None


def _off_for_team(entry: dict, root: Path) -> bool:
    if _reports_effect(entry):
        return _switch(root / SETTINGS["project"], entry["id"]).get(entry["id"]) is False
    return entry.get("scope") == "project" and _here(entry, root) and not entry.get("enabled")


def _turned_off(entry: dict, root: Path, scopes: tuple[str, ...] = SCOPES) -> bool:
    """Does one of this repository's settings files say off, rather than not mention the plugin?"""
    for scope in scopes:
        said: dict[str, bool] = {}
        for path in _settings_files(root, scope):
            said |= _switch(path, entry["id"])
        if said.get(entry["id"]) is False:
            return True
    return False


def _turn_on_scope(entry: dict, root: Path) -> str:
    """The scope to turn it back on at. The narrowest settings file wins, so turning it on at the scope it was
    installed for fails when another one turns it off. For one person that is `local`, even when the committed
    settings turn it off: they are the team's."""
    return "local" if _turned_off(entry, root) else entry.get("scope") or "local"


@dataclass
class Survey:
    """What Claude Code says about SeamSpec's plugin on this machine (ADR-20261201-3f1a)."""

    entries: list[dict] | None  # every SeamSpec entry `claude plugin list` shows; None = it didn't answer
    why: str = ""  # why it didn't answer
    here: list[dict] = field(default_factory=list)  # entries that apply here: user scope, or this repository
    elsewhere: int = 0  # other folders it's installed for
    settings: list[str] = field(default_factory=list)  # fallback: settings files that enable one here


_SURVEYS: dict[str, Survey] = {}


def survey(root: Path, fresh: bool = False) -> Survey:
    """`claude plugin list`, read for this repository; Claude Code's settings files when it doesn't answer.
    Remembered per repository for this process, so the question after `precheck()` doesn't run it again."""
    key = str(root.resolve())
    if not fresh and key in _SURVEYS:
        return _SURVEYS[key]
    entries, why = _listed(root)
    found = Survey(entries, why)
    if entries is not None:
        found.here = _applying(entries, root)
        on = any(e.get("enabled") for e in found.here)
        folders = {_resolved(e.get("projectPath")) for e in entries if e.get("scope") in SCOPES}
        found.elsewhere = 0 if on else len(folders - {None, _resolved(root)})
    else:
        found.settings = _settings_enabling(root)
    _SURVEYS[key] = found
    return found


def _settings_enabling(root: Path) -> list[str]:
    """Claude Code settings files that turn a SeamSpec plugin on here: the user's, this repository's
    committed one and its local one, each overriding the one before."""
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    files = [("your user settings", config / "settings.json")]
    files += [(SETTINGS[scope], path) for scope in ("project", "local") for path in _settings_files(root, scope)]
    on: dict[str, list[str]] = {}
    for label, path in files:
        for plugin, enabled in _switch(path).items():
            on[plugin] = [*on.get(plugin, []), label] if enabled else []
    named = {label for labels in on.values() for label in labels}
    return [label for label in dict.fromkeys(label for label, _ in files) if label in named]


def unchecked(root: Path) -> str | None:
    """Why `doctor` can't say whether the plugin that is on here matches: Claude Code's error. None when it
    answers, when nothing turns the plugin on here, or without `claude` (another host's user)."""
    if shutil.which("claude") is None or not _settings_enabling(root):
        return None
    entries, why = _listed(root)
    return why if entries is None else None


def _version(entry: dict) -> str:
    return f", v{entry['version']}" if entry.get("version") else ""


def _where(entry: dict) -> str:
    return f"{entry.get('scope') or 'unknown'} scope{_version(entry)}"


def _older(version: object, than: str) -> bool:
    """Is `version` an older release than `than`? False whenever either isn't a plain x.y.z."""
    parts = [re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", str(v)) for v in (version, than)]
    if not all(parts):
        return False
    a, b = (tuple(int(x) for x in m.groups()) for m in parts)  # type: ignore[union-attr]
    return a < b


def _update_hint(entry: dict) -> str:
    """How to update an older copy that `init` didn't move (it runs `upgrades()` first): a user-scope install
    covers every project on the machine, another marketplace is the person's own, and one with no pin in this
    repository's settings follows a marketplace added elsewhere (ADR-20261105-bf19)."""
    if not _older(entry.get("version"), __version__):
        return ""
    if entry["id"] == PLUGIN_ID and released():
        scope = entry.get("scope") or "user"
        steps = "; ".join(f"`claude plugin {' '.join(a)}`" for a in upgrade_commands(release_source(), scope))
        return f". This SeamSpec is {__version__}: update it with {steps}"
    return f". This SeamSpec is {__version__}: update it from the marketplace you installed it from"


def question_context(root: Path) -> tuple[str | None, bool]:
    """(a line to show before the install question, its default answer), from `survey()`."""
    found = survey(root)
    if found.entries is None:
        return (
            f"SeamSpec couldn't tell whether the plugin is already on here (`claude plugin list` didn't answer: "
            f"{found.why}). If it is, answer no: a second copy would run its checks twice.",
            False,
        )
    if other := beside(root):
        return other, False
    if on := next((e for e in found.here if e.get("enabled")), None):  # asked about the team only
        return f"It is already on here for you ({_where(on)}). Yes turns it on for everyone in this repository.", True
    if found.elsewhere:
        n = found.elsewhere
        return (
            f"The SeamSpec plugin is installed on this machine for {n} other folder{'s' if n != 1 else ''}, "
            "but not for this one. Yes turns it on here too.",
            True,
        )
    return None, True


def beside(root: Path) -> str | None:
    """A warning when a SeamSpec plugin from another marketplace is on here: Claude Code would run both."""
    found = survey(root)
    entry = next((e for e in found.here if e.get("enabled") and e["id"] != PLUGIN_ID), None)
    if entry is None:
        return None
    # `local` turns it off here whatever turns it on, and leaves the person's other projects alone
    off = f"claude plugin disable {entry['id']} --scope local"
    return (f"{entry['id']} is already on here ({_where(entry)}). {PLUGIN_ID} would run beside it on this machine, so "
            f"SeamSpec's checks would run twice, until you turn that one off: `{off}`")  # fmt: skip


def enable(root: Path, scope: str = "local") -> PluginResult:
    """Run the `commands()` (after `precheck()` returned None and the human said yes)."""
    root = root.resolve()
    source = marketplace_source()
    if source is None:
        return PluginResult("skipped", "no published plugin or SeamSpec checkout to install it from")
    _PLAIN.clear()
    for args in commands(source, scope):
        ok, message = _claude(root, *args)
        if not ok:
            failed = f"`claude plugin {' '.join(args)}` failed: {message}"
            return PluginResult("failed", failed, _ignore_local_settings(root), (scope,))  # `add` may have written it
    if _PLAIN and not enabled_here(root, scope):  # no --json result to trust: ask Claude Code what's installed
        failed = (f"`claude plugin` ran without --json (an older Claude Code), but `claude plugin list` doesn't "
                  f"show {PLUGIN_ID} enabled here")  # fmt: skip
        return PluginResult("failed", failed, _ignore_local_settings(root), (scope,))
    if scope == "project":
        message = f"{PLUGIN_ID} enabled for everyone in this repository, in {SETTINGS['project']} (commit it)"
    else:
        message = f"{PLUGIN_ID} enabled for this repository only, in {SETTINGS_LOCAL}"
    return PluginResult("installed", message, _ignore_local_settings(root))


FAILURE_REL = Path(".seamspec/.local/plugin_install.json")  # this machine's failed installs (ADR-20261119-6b2e)


def manual_commands(scope: str = "local", *, upgrade: bool = False) -> list[str]:
    """The install (or, for an `upgrade`, the move to this version) as a person types it: no --json, which
    some Claude Code versions don't accept, and each argument quoted for a shell (a folder may have spaces)."""
    source = marketplace_source() or release_source()
    build = upgrade_commands if upgrade else commands
    return ["claude plugin " + " ".join(shlex.quote(arg) for arg in args) for args in build(source, scope)]


def _failures(root: Path) -> dict[str, dict]:
    try:
        data = json.loads((root / FAILURE_REL).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or not isinstance(data.get("failures"), dict):
        return {}
    return {scope: item for scope, item in data["failures"].items() if scope in SCOPES and isinstance(item, dict)}


def remember(root: Path, result: PluginResult, scopes: tuple[str, ...], *, upgrade: bool = False) -> None:
    """Record a failed install or upgrade for `doctor`, per scope; forget a scope once an install or
    upgrade there worked. `scopes` are the ones this run tried; a failure names the ones it left behind."""
    path = root / FAILURE_REL
    failures = _failures(root)
    if result.status == "failed":
        for scope in result.scopes or scopes:
            failures[scope] = {"message": result.message, "upgrade": upgrade, "version": __version__}
    elif result.status in ("installed", "upgraded") or (result.status == "unchanged" and result.settled):
        for scope in scopes:
            failures.pop(scope, None)
    else:
        return
    if failures:
        if path.parent.is_dir():
            path.write_text(json.dumps({"failures": failures}, indent=2) + "\n", encoding="utf-8")
    else:
        path.unlink(missing_ok=True)


def unresolved_failures(root: Path) -> list[dict]:
    """Each recorded failure whose scope still has no enabled plugin here, as {scope, message, upgrade}."""
    found = []
    for scope, item in sorted(_failures(root).items()):
        if not enabled_here(root, scope):
            found.append({"scope": scope, "message": item.get("message"), "upgrade": bool(item.get("upgrade"))})
    return found


def install(root: Path, scope: str = "local") -> PluginResult:
    """`upgrade()` if the install at this scope is out of date, else `precheck()` then `enable()`, for
    callers that already have the human's yes."""
    pending = [item for item in upgrades(root) if item.scope == scope]
    return upgrade(root, pending) if pending else precheck(root, scope) or enable(root, scope)
