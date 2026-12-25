"""SeamSpec for Cursor, VS Code (Copilot) and Antigravity (SPEC §16.2–§16.4, ADR-20261013-e8f3).

Everything is a project file, written by `seamspec init --hosts …`, merged into what is already
there and never overwriting a value someone else set:

- **Rules:** the SeamSpec block in `AGENTS.md`, which all three read (worded for them: their command
  names, no reviewer).
- **Tools:** SeamSpec's MCP server in the host's project MCP config.
- **Hooks:** session start (the rules in force, new BRAINDUMP notes) and stop (the locked rules run;
  a failure sends the agent back to fix it or ask), through `seamspec hook <host> <event>`.
- **Commands:** `/seamspec-<name>`, rendered from the same templates as the Claude Code skills.

Edit-time context and ledger protection need each host's tool names, which its documentation doesn't
list; the commit gate and CI protect the ledger on every host.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core import commands
from ..core.config import ConfigError, VerifyCfg, load_config
from ..core.store import atomic_write
from . import directive
from .scaffold import merge_gitignore

HOSTS = commands.OTHER_HOSTS
NAMES = {"cursor": "Cursor", "vscode": "VS Code (Copilot)", "antigravity": "Antigravity"}
MARKERS = {"cursor": ".cursor", "vscode": ".vscode", "antigravity": ".agents"}  # a host's folder: it's in use
# Antigravity's MCP config holds this machine's path, so it stays out of git (ADR-20261105-844f).
MACHINE_FILES = {"antigravity": ".agents/mcp_config.json"}
MCP_SERVER = {"command": "seamspec", "args": ["mcp"]}
# What a person has to do in the tool itself; SeamSpec can't, and mustn't, do it for them (ADR-20261016-2d9a).
SETUP_NOTES = {
    "cursor": (
        "Cursor: switch SeamSpec's server on once (Cursor Settings → MCP / Tools, or Cmd+Shift+P → `MCP`):"
        " Cursor leaves a project's servers off until you do. Its hooks need nothing.",
    ),
    "vscode": (
        "VS Code: start SeamSpec's server once (Command Palette → `MCP: List Servers` → seamspec → Start).",
        "VS Code with Copilot Business or Enterprise: an org admin must enable the Copilot policies"
        ' "Editor preview features" (hooks) and "MCP servers in Copilot"; both are off by default.',
    ),
}
STOP_TIMEOUT = 300  # seconds; the Stop check finishes well inside it (§16.1)


@dataclass
class Change:
    path: str
    status: str  # created | updated | unchanged | kept (yours) | skipped (…)


def detect(root: Path) -> list[str]:
    """Hosts whose project folder exists here, or for Antigravity `.agent` (its older name) or a
    `GEMINI.md`, which a project can have before Antigravity makes its folder (dogfooding, 2026-11-04).
    Gemini CLI reads `GEMINI.md` too; a wrong guess costs one question that defaults to yes."""
    found = [h for h in HOSTS if (root / MARKERS[h]).is_dir()]
    if "antigravity" not in found and ((root / ".agent").is_dir() or (root / "GEMINI.md").is_file()):
        found.append("antigravity")
    return found


def tracked(root: Path, rel: str) -> bool:
    """Is the file committed (in git's index)? False outside git or when git can't say."""
    try:
        out = subprocess.run(["git", "ls-files", "--error-unmatch", rel], cwd=root, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return out.returncode == 0


def ignore_machine_files(root: Path, host: str) -> list[Change]:
    """Keep the host's machine-specific file out of git. An ignore line doesn't untrack a file that
    is already committed, so that case gets the command to run, not a change made for the person."""
    rel = MACHINE_FILES.get(host)
    if rel is None:
        return []
    changes = [Change(".gitignore", merge_gitignore(root, (rel,), "SeamSpec: holds this machine's path"))]
    if tracked(root, rel):
        changes.append(Change(rel, f"committed: it holds this machine's path, so run `git rm --cached {rel}`"))
    return changes


def _hook(host: str, event: str) -> str:
    return f"seamspec hook {host} {event}"


def mcp_entry(host: str, root: Path | None = None) -> tuple[str, list[str], dict[str, Any]]:
    """(file, path of keys to the server, the server's config).

    Antigravity starts MCP servers outside the project (in `/`) and fails on the server's question
    "which folders are open?" (`roots/list`), so every tool call ended in "unexpected end of JSON
    input" (hands-on test, 2026-10-14). Its config gets the project's absolute path instead: it has
    no `${workspaceFolder}`, and a rerun of `init` in another clone rewrites it (ADR-20261014-6c2d)."""
    if host == "vscode":
        server = {"type": "stdio", **MCP_SERVER, "env": {"SEAMSPEC_ROOT": "${workspaceFolder}"}}
        return ".vscode/mcp.json", ["servers", "seamspec"], server
    if host == "cursor":
        return ".cursor/mcp.json", ["mcpServers", "seamspec"], dict(MCP_SERVER)
    server = dict(MCP_SERVER)
    if root is not None:
        server["env"] = {"SEAMSPEC_ROOT": str(root.resolve())}
    return ".agents/mcp_config.json", ["mcpServers", "seamspec"], server


def _loop_limit(root: Path) -> int:
    """How often Cursor lets the Stop check send the agent back: the project's `verify.max_stop_retries`.
    SeamSpec keeps its own count, so this only has to be high enough. At least 1, since a retry budget of 0
    never sends anything back anyway."""
    try:
        return max(1, load_config(root).verify.max_stop_retries)
    except (OSError, ConfigError):  # not set up yet, or a broken config, which `init` and `doctor` report
        return VerifyCfg().max_stop_retries


def hook_entries(host: str, root: Path) -> tuple[str, dict[str, Any]]:
    """(file, the structure SeamSpec adds to it)."""
    if host == "cursor":
        return ".cursor/hooks.json", {"version": 1, "hooks": {
            "sessionStart": [{"command": _hook(host, "session-start")}],
            "stop": [{"command": _hook(host, "stop"), "timeout": STOP_TIMEOUT, "loop_limit": _loop_limit(root)}],
        }}  # fmt: skip
    if host == "vscode":
        # `version` and `timeoutSec` make the same file load in the Copilot agent (VS Code's Copilot
        # sessions, the Copilot CLI), which rejects a hook file without a version (ADR-20261016-2d9a).
        return ".github/hooks/seamspec.json", {"version": 1, "hooks": {
            "SessionStart": [{"type": "command", "command": _hook(host, "session-start"), "timeout": 30,
                              "timeoutSec": 30}],
            "Stop": [{"type": "command", "command": _hook(host, "stop"), "timeout": STOP_TIMEOUT,
                      "timeoutSec": STOP_TIMEOUT}],
        }}  # fmt: skip
    return ".agents/hooks.json", {"seamspec": {
        "SessionStart": [{"type": "command", "command": _hook(host, "session-start"), "timeout": 30}],
        "Stop": [{"type": "command", "command": _hook(host, "stop"), "timeout": STOP_TIMEOUT}],
    }}  # fmt: skip


def _read_json(path: Path) -> dict[str, Any] | None:
    """The file's JSON object, {} when it doesn't exist, None when it can't be read safely."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(root: Path, rel: str, before: dict[str, Any], after: dict[str, Any], existed: bool) -> Change:
    if after == before:
        return Change(rel, "unchanged")
    atomic_write(root / rel, json.dumps(after, indent=2) + "\n")
    return Change(rel, "updated" if existed else "created")


def install_mcp(root: Path, host: str) -> Change:
    rel, keys, server = mcp_entry(host, root)
    data = _read_json(root / rel)
    if data is None:
        return Change(rel, "skipped (not a JSON object: add SeamSpec's server by hand)")
    before = json.loads(json.dumps(data))
    servers = data.setdefault(keys[0], {})
    if not isinstance(servers, dict):
        return Change(rel, f"skipped ({keys[0]} is not an object)")
    present = servers.get(keys[1])
    if present is None:
        servers[keys[1]] = server
    elif present != server:
        if not _ours(present):
            return Change(rel, "kept (yours)")
        # SeamSpec's own entry: bring its project folder up to date, keep anything else in it.
        if "env" in server:
            env = present.setdefault("env", {})
            if not isinstance(env, dict):
                return Change(rel, "kept (yours)")
            env.update(server["env"])
    return _write_json(root, rel, before, data, (root / rel).is_file())


def _ours(entry: Any) -> bool:
    """An entry that starts SeamSpec's server the way `init` writes it."""
    return (
        isinstance(entry, dict)
        and entry.get("command") == MCP_SERVER["command"]
        and entry.get("args") == MCP_SERVER["args"]
    )


def install_hooks(root: Path, host: str) -> Change:
    """Add SeamSpec's hook entries. An entry already running `seamspec hook <host> <event>` is left as
    it is, so a hand-tuned timeout survives a rerun; anyone else's hooks are never touched. Only a Cursor
    `loop_limit` below the project's `verify.max_stop_retries` is raised to it: it would cut retries short.
    0 is kept: SeamSpec never wrote it, so someone turned Cursor's follow-ups off."""
    rel, ours = hook_entries(host, root)
    data = _read_json(root / rel)
    if data is None:
        return Change(rel, "skipped (not a JSON object: add SeamSpec's hooks by hand)")
    before = json.loads(json.dumps(data))
    if host == "antigravity":
        group = data.setdefault("seamspec", {})
        target, wanted = group, ours["seamspec"]
    else:
        if host in ("cursor", "vscode"):
            data.setdefault("version", 1)
        target, wanted = data.setdefault("hooks", {}), ours["hooks"]
    if not isinstance(target, dict):
        return Change(rel, "skipped (unexpected structure: add SeamSpec's hooks by hand)")
    for event, entries in wanted.items():
        present = target.setdefault(event, [])
        if not isinstance(present, list):
            return Change(rel, f"skipped ({event} is not a list)")
        for entry in entries:
            mine = [e for e in present if isinstance(e, dict) and e.get("command") == entry["command"]]
            if not mine:
                present.append(entry)
            for e in mine:  # an older SeamSpec entry gains fields added since, keeping hand-tuned values
                for key, value in entry.items():
                    if key == "timeoutSec":
                        value = e.get("timeout", value)
                    e.setdefault(key, value)
                    if key == "loop_limit" and type(e[key]) is int and 0 < e[key] < value:
                        e[key] = value
    return _write_json(root, rel, before, data, (root / rel).is_file())


def install_commands(root: Path, host: str) -> list[Change]:
    """Generated files, owned by SeamSpec (`seamspec-` prefix): rewritten to match this version."""
    out = []
    for name in commands.commands_for(host):
        rel = commands.HOST_FILES[host].format(name=name)
        text = commands.render(name, host)
        path = root / rel
        old = path.read_text(encoding="utf-8") if path.is_file() else None
        if old == text:
            out.append(Change(rel, "unchanged"))
            continue
        atomic_write(path, text)
        out.append(Change(rel, "created" if old is None else "updated"))
    return out


def install_agents(root: Path, host: str) -> list[Change]:
    """SeamSpec's reviewer as the host's own read-only agent, where one can be made (ADR-20261015-4f7b)."""
    if host not in commands.AGENT_FILES:
        return []
    out = []
    for name in commands.V01_AGENTS:
        rel = commands.AGENT_FILES[host].format(name=name)
        text = commands.render_agent(name, host)
        path = root / rel
        old = path.read_text(encoding="utf-8") if path.is_file() else None
        if old == text:
            out.append(Change(rel, "unchanged"))
            continue
        atomic_write(path, text)
        out.append(Change(rel, "created" if old is None else "updated"))
    return out


def generated(host: str) -> dict[str, str]:
    """Every file SeamSpec writes for `host` whole, by path: its commands or skills and its reviewer."""
    out = {commands.HOST_FILES[host].format(name=n): commands.render(n, host) for n in commands.commands_for(host)}
    if host in commands.AGENT_FILES:
        out |= {commands.AGENT_FILES[host].format(name=n): commands.render_agent(n, host) for n in commands.V01_AGENTS}
    return out


def _staged_texts(root: Path, rels: list[str]) -> dict[str, str]:
    """The given files as git's index has them, i.e. as the next commit records them. Files not in the
    index aren't part of the commit and are left out. Raises OSError or SubprocessError if git fails."""
    listed = subprocess.run(["git", "-C", str(root), "ls-files", "--cached", "-z", "--", *rels],
                            capture_output=True, timeout=10, check=True)  # fmt: skip
    wanted = set(rels)  # a pathspec also matches files below a folder that replaced one (Copilot, #115)
    out = {}
    for rel in filter(wanted.__contains__, listed.stdout.decode("utf-8", errors="replace").split("\0")):
        shown = subprocess.run(
            ["git", "-C", str(root), "show", f":./{rel}"], capture_output=True, timeout=10, check=True
        )
        out[rel] = shown.stdout.decode("utf-8", errors="replace")
    return out


def drifted(root: Path, host: str, staged: bool = False) -> tuple[list[str], list[str]]:
    """SeamSpec's files for `host` that exist here but differ from what this version writes: edited by
    hand or by an agent, or written by another version (ADR-20261105-9d3f). `staged`: compare what the
    next commit records instead of the files on disk (Copilot on #115). Returns (changed, unreadable):
    a file that can't be read is reported, never raised, since this check only ever warns."""
    expected = generated(host)
    present: dict[str, str] = {}
    unreadable: list[str] = []
    if staged:
        try:
            present = _staged_texts(root, list(expected))
        except (OSError, subprocess.SubprocessError) as exc:
            unreadable.append(f"the staged files ({exc})")
    else:
        for rel in expected:
            path = root / rel
            try:
                if path.is_file():
                    present[rel] = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                unreadable.append(f"{rel} ({exc.strerror or exc})")
    return [rel for rel, text in present.items() if text != expected[rel]], unreadable


def drift_notes(root: Path, staged: bool = False) -> list[str]:
    """One line per host whose SeamSpec files changed, for `doctor` (files on disk) and the commit check
    (`staged`: what the commit records). Never raises."""
    out = []
    for host in HOSTS:
        changed, unreadable = drifted(root, host, staged)
        if changed:
            shown = ", ".join(changed[:3]) + (f" and {len(changed) - 3} more" if len(changed) > 3 else "")
            out.append(
                f"{shown} {'differs' if len(changed) == 1 else 'differ'} from what this SeamSpec writes (edited, or"
                f" from another version): check the diff, then rerun `seamspec init --hosts {host}`"
            )
        for what in unreadable:
            tool = "files for other tools" if what.startswith("the staged files") else f"{NAMES[host]} files"
            out.append(f"can't read {what}, so SeamSpec can't tell whether its {tool} were changed")
    return list(dict.fromkeys(out))


def install(root: Path, host: str) -> list[Change]:
    """Set SeamSpec up for one host. Safe to rerun."""
    if host not in HOSTS:
        raise ValueError(f"unknown host {host!r}; choose from {', '.join(HOSTS)}")
    status, kept = directive.install_keeping(root, directive.AGENTS_FILE)
    changes = [
        Change(directive.AGENTS_FILE, status + (f", kept {len(kept)} line(s) of yours above it" if kept else ""))
    ]
    changes += [install_mcp(root, host), *ignore_machine_files(root, host), install_hooks(root, host)]
    changes += install_commands(root, host)
    changes += install_agents(root, host)
    return changes
