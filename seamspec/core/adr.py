"""Architecture Decision Records: Markdown with a small frontmatter block (SPEC §10.3).

Frontmatter values are written as JSON (valid YAML flow style), so no YAML library is needed:
`scopes: ["src/queue/**"]`, `supersedes: null`. Trailing ` # comments` are ignored,
so hand-written ADRs in the same format (e.g. docs/adr/) parse too.
"""

from __future__ import annotations

import io
import json
import re
import secrets
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Literal

from .store import Store, atomic_write

AdrStatus = Literal["PROPOSED", "ACCEPTED", "SUPERSEDED", "REJECTED"]
ADR_ID_RE = re.compile(r"^ADR-[0-9]{8}-[a-f0-9]{4}$")
NAME_RE = re.compile(r"(ADR-[0-9]{8}-[a-f0-9]{4})[-.]")
# What git leaves in a file with an unresolved merge. Not `=======`: it also underlines a Markdown heading.
CONFLICT = re.compile(r"^(<{7}|>{7}) ", re.MULTILINE)
FIELDS = ("id", "title", "status", "date", "scopes", "invariants", "supersedes", "superseded_by")


class AdrError(RuntimeError):
    pass


@dataclass
class Adr:
    id: str
    title: str
    status: AdrStatus
    date: str
    scopes: list[str] = field(default_factory=list)
    invariants: list[str] = field(default_factory=list)
    supersedes: str | None = None
    superseded_by: str | None = None
    body: str = ""
    path: Path | None = None


def slugify(title: str, max_len: int = 50) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return (slug[:max_len].rstrip("-")) or "decision"


def _folder(store: Store) -> Path:
    return store.base / "adrs"


def new_id(store: Store, today: date | None = None) -> str:
    stamp = (today or date.today()).strftime("%Y%m%d")
    while True:
        candidate = f"ADR-{stamp}-{secrets.token_hex(2)}"
        if path_for(store, candidate) is None:  # by file name: a damaged file keeps its id
            return candidate


def _render(adr: Adr) -> str:
    meta = {
        "id": adr.id,
        "title": adr.title,
        "status": adr.status,
        "date": adr.date,
        "scopes": adr.scopes,
        "invariants": adr.invariants,
        "supersedes": adr.supersedes,
        "superseded_by": adr.superseded_by,
    }
    lines = ["---"]
    for key in FIELDS:
        value = meta[key]
        plain = isinstance(value, str) and key in ("id", "status", "date")
        lines.append(f"{key}: {value if plain else json.dumps(value, ensure_ascii=False)}")
    lines.append("---")
    return "\n".join(lines) + "\n\n" + adr.body.strip() + "\n"


def _parse_value(raw: str):
    raw = raw.strip()
    if raw.startswith(('"', "[", "{", "null", "true", "false")):
        try:
            value, end = json.JSONDecoder().raw_decode(raw)
        except ValueError:
            pass
        else:
            if re.match(r"\s*$|\s+#", raw[end:]):  # nothing after it, or a comment
                return value
    return raw.split(" #", 1)[0].strip()


def parse(text: str, path: Path | None = None) -> Adr:
    text = text.removeprefix("\ufeff")  # the byte order mark some editors add
    if CONFLICT.search(text):
        raise AdrError(f"{path}: unresolved merge conflict")
    if not text.startswith("---\n"):
        raise AdrError(f"{path}: missing frontmatter")
    try:
        head, body = text[4:].split("\n---\n", 1)
    except ValueError as exc:
        raise AdrError(f"{path}: unterminated frontmatter") from exc
    meta = {}
    for line in head.splitlines():
        if ":" in line and not line.lstrip().startswith("#"):
            key, raw = line.split(":", 1)
            meta[key.strip()] = _parse_value(raw)
    missing = [k for k in ("id", "title", "status", "date") if not meta.get(k)]
    if missing:
        raise AdrError(f"{path}: frontmatter lacks {', '.join(missing)}")
    if not ADR_ID_RE.match(str(meta["id"])):
        raise AdrError(f"{path}: bad ADR id {meta['id']!r}")
    if meta["status"] not in ("PROPOSED", "ACCEPTED", "SUPERSEDED", "REJECTED"):
        raise AdrError(f"{path}: bad status {meta['status']!r}")
    for key in ("scopes", "invariants"):
        value = meta.setdefault(key, [])  # left out: none. Anything else is never taken for "none"
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise AdrError(f'{path}: {key} must be a list of strings on one line, like ["a", "b"] or []')
    return Adr(
        id=str(meta["id"]),
        title=str(meta["title"]),
        status=meta["status"],
        date=str(meta["date"]),
        scopes=meta["scopes"],
        invariants=meta["invariants"],
        supersedes=meta.get("supersedes") or None,
        superseded_by=meta.get("superseded_by") or None,
        body=body.strip(),
        path=path,
    )


def decode(data: bytes) -> str:
    """The text as `read_text` gives it: UTF-8, with any kind of line ending as a newline."""
    return io.TextIOWrapper(io.BytesIO(data), encoding="utf-8").read()


def read(store: Store, path: Path, data: bytes | None = None, same_id: list[str] | None = None) -> Adr:
    """The decision in the file `path`, or in `data` when the caller has read it already. AdrError naming the
    file, relative to the project, for anything that keeps it from being read, or that leaves open which
    decision it is: a decision is looked up by its file name, so that has to give the id inside, and only one
    file may have it (ADR-20261226-5d07). `same_id`: the files whose name gives this file's id, when the caller
    has listed the folder; otherwise it is listed here, as it is now."""
    rel = path.relative_to(store.root)
    try:
        record = parse(decode(path.read_bytes() if data is None else data), rel)
    except (OSError, UnicodeError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
        raise AdrError(f"{rel.as_posix()}: {reason}") from exc
    if not path.name.startswith(f"{record.id}-"):
        raise AdrError(f"{rel.as_posix()}: the id in it is {record.id}, so its name must start with `{record.id}-`")
    names = [p.name for p in _files(store, record.id)] if same_id is None else same_id
    if others := [name for name in names if name != path.name]:
        raise AdrError(
            f"{rel.as_posix()}: {', '.join(others)} has the same id. Delete one, or give it a new id in its name "
            "and in its text"
        )
    record.path = path
    return record


def load(store: Store) -> tuple[list[Adr], list[str]]:
    """The decisions that can be read, and one line for each file that can't. A damaged decision enforces
    nothing, so it doesn't stop a command, but a command that lists decisions names it (ADR-20261225-b4e7)."""
    records: list[Adr] = []
    problems: list[str] = []
    folder = _folder(store)
    paths = sorted(folder.glob("ADR-*.md")) if folder.is_dir() else []
    by_id: dict[str | None, list[str]] = {}  # the folder is listed once, not again for each decision
    for path in paths:
        by_id.setdefault(_id_in_name(path), []).append(path.name)
    for path in paths:
        try:
            records.append(read(store, path, same_id=by_id[_id_in_name(path)]))
        except AdrError as exc:
            problems.append(str(exc))
    return records, problems


def load_all(store: Store) -> list[Adr]:
    """The decisions that can be read; `load` also says which can't."""
    return load(store)[0]


def get(store: Store, adr_id: str) -> Adr:
    path = path_for(store, adr_id)
    if path is None:
        raise KeyError(adr_id)
    return read(store, path)


def path_for(store: Store, adr_id: str) -> Path | None:
    """The decision's file, readable or not; None when there is none. With several, `read` refuses each."""
    return next(iter(_files(store, adr_id)), None)


def _files(store: Store, adr_id: str) -> list[Path]:
    """The files whose name gives this id, one without a title after it (`<id>.md`) included."""
    if not ADR_ID_RE.match(adr_id):
        return []
    return sorted(p for p in _folder(store).glob(f"{adr_id}*.md") if _id_in_name(p) == adr_id)


def _id_in_name(path: Path) -> str | None:
    found = NAME_RE.match(path.name)
    return found[1] if found else None


def create(
    store: Store,
    title: str,
    context: str,
    decision: str,
    consequences: list[str],
    scopes: list[str],
    invariants: list[tuple[str, str]] | None = None,  # (id, assertion)
    status: AdrStatus = "PROPOSED",
    today: date | None = None,
) -> Adr:
    adr_id = new_id(store, today)
    inv_lines = "\n".join(f"* `{i}` — {a}" for i, a in (invariants or [])) or "None."
    cons_lines = "\n".join(f"* {c}" for c in consequences) or "None recorded."
    body = (
        f"# {adr_id}: {title}\n\n## Context\n{context.strip()}\n\n## Decision\n{decision.strip()}\n\n"
        f"## Enforced Invariants\n{inv_lines}\n\n## Consequences\n{cons_lines}"
    )
    adr = Adr(
        id=adr_id,
        title=title,
        status=status,
        date=(today or date.today()).isoformat(),
        scopes=scopes,
        invariants=[i for i, _ in (invariants or [])],
        body=CONFLICT.sub(r"    \g<0>", body),  # quoted in the text: indented, so it isn't taken for a real one
        path=_folder(store) / f"{adr_id}-{slugify(title)}.md",
    )
    assert adr.path is not None
    atomic_write(adr.path, _render(adr))
    return adr


def set_status(store: Store, adr_id: str, status: AdrStatus, superseded_by: str | None = None) -> Adr:
    with store.lock:
        adr = get(store, adr_id)
        if superseded_by is not None:
            adr.superseded_by = superseded_by
        return mark(store, adr, status)


def mark(store: Store, adr: Adr, status: AdrStatus) -> Adr:
    """Write this very record with its new status. A caller that checked a record passes it here, so the file
    isn't read a second time: it could have changed in between."""
    assert adr.path is not None
    with store.lock:
        adr.status = status
        atomic_write(adr.path, _render(adr))
    return adr


def summary(store: Store) -> str:
    """One line per ADR (MCP resource `seamspec://adrs`, §14.2)."""
    records, problems = load(store)
    lines = [f"{a.id}: {a.title} [{a.status}] (scopes: {', '.join(a.scopes) or '-'})" for a in records]
    lines += [f"Can't be read: {p}" for p in problems]
    return "\n".join(lines) or "No ADRs recorded."
