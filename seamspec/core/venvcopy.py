"""A stand-in for the project's virtualenv in a temporary copy of the project (SPEC §11.4, §16.4).

Red-green runs a test on the last commit's code, and the commit check on the staged code, in a copy of the
project. The packages come from the real virtualenv, but an editable install in it points at the files on
disk. Python loads those paths at start-up, so they have to be moved at start-up, in every process: pytest,
its xdist workers, and any Python a test starts itself. No environment variable may say so (`inv_4b4f5ea7`).

So the copy gets a small virtualenv of its own. Its `bin/` runs the same Python and the same commands, its
`site-packages` holds one `.pth` file that adds the real `site-packages` and then moves the import paths, and
everything else in it is a link to the real one (ADR-20261225-9e41)."""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Sequence
from pathlib import Path

from .hashing import sha256_text

VENVS = (".venv", "venv")
ORIGIN = "seamspec-origin"  # in a stand-in: the path of the virtualenv it stands in for
SHEBANG_MAX = 127  # what every system still reads of a `#!` line
VERSION = re.compile(r"^version(?:_info)?\s*=\s*(\d+\.\d+)", re.MULTILINE)
QUOTED = re.compile(r"['\"$`\\\n]")  # can't stand in the quoted path of a start script
PYTHON = re.compile(r"/[^'\"\n]*?/bin/python[0-9.]*(?=['\"\s]|$)")

# Moves every import path inside the repository to the same place in the copy: sys.path entries (a `.pth`
# editable install, PYTHONPATH) and the tables of import-hook editable installs (`__editable__*` modules).
# Left alone: the interpreter's own folders, since a virtualenv usually sits inside the repository, and `keep`:
# the real virtualenv, and the temporary folder, which is inside the repository when TMPDIR is.
REDIRECT = """\
def _redirect():
    import os, sys
    src, dst, here = {src!r}, {dst!r}, {here!r}
    own = [sys.prefix, sys.base_prefix, sys.exec_prefix, dst, here, *{keep!r}]
    own = [os.path.normcase(os.path.realpath(p)) for p in own]
    inside = os.path.normcase(src)
    def move(path):
        if not isinstance(path, str) or not path:
            return path
        real = os.path.realpath(path)
        key = os.path.normcase(real)
        if any(key == o or key.startswith(o + os.sep) for o in own):
            return path
        if key == inside or key.startswith(inside + os.sep):
            return dst + real[len(src):]
        return path
    sys.path[:] = [move(p) for p in sys.path]
    for name, module in list(sys.modules.items()):
        if name.startswith("__editable__"):
            for attr in ("MAPPING", "NAMESPACES"):
                table = getattr(module, attr, None)
                if isinstance(table, dict):
                    for k, v in list(table.items()):
                        table[k] = [move(x) for x in v] if isinstance(v, list) else move(v)
    sys.path_importer_cache.clear()
    for marker, prefix in {markers!r}:
        if prefix and os.path.realpath(sys.prefix) != prefix:
            continue
        try:
            open(os.path.join(here, marker), "w").close()
        except OSError:
            pass
_redirect()
del _redirect
"""


def redirect(
    src: Path, dst: Path, here: Path, markers: Sequence[tuple[str, str]] = (), keep: Sequence[Path] = ()
) -> str:
    """Python code that moves the import paths of the process it runs in from `src` to `dst`, then writes the
    files `markers` in `here` as proof: (name, the `sys.prefix` the process must have, or "" for any)."""
    return REDIRECT.format(
        src=os.path.realpath(src),
        dst=os.path.realpath(dst),
        here=os.path.realpath(here),
        markers=tuple(markers),
        keep=[os.path.realpath(p) for p in keep],
    )


def link_or_copy(root: Path, copy_root: Path, names: Sequence[str], shims: Path, src: Path, dst: Path) -> None:
    """Give the project's copy its installed packages: a stand-in for a virtualenv, a link to anything else."""
    for name in names:
        real, link = root / name, copy_root / name
        if not real.exists() or link.exists():
            continue
        stand_in = _stand_in(Path(os.path.realpath(real)), shims, src, dst) if name in VENVS else None
        link.symlink_to(stand_in or real.resolve(), target_is_directory=True)


def for_command(script: Path, shims: Path, src: Path, dst: Path) -> tuple[Path, Path] | None:
    """The virtualenv a command belongs to, and its stand-in (made if there is none yet)."""
    for path in (script, Path(os.path.realpath(script))):  # the second: a link to the command, as pipx makes
        if (found := _venv_of(path.parent)) is not None:
            return _with_stand_in(found, shims, src, dst)
    return None


def on_path(path: str, base: Path, shims: Path, src: Path, dst: Path) -> tuple[list[str], bool]:
    """`path` (a PATH value; relative entries start at `base`) with each virtualenv's `bin/` replaced by its
    stand-in's, up to the last one replaced: put ahead of `path`, every command is found where it was. False when
    one of them has no stand-in."""
    entries, last, complete = [], 0, True
    for entry in path.split(os.pathsep):
        found = _venv_of(base / entry) if entry else None
        if found is not None and not (found / ORIGIN).is_file():
            if (made := _with_stand_in(found, shims, src, dst)) is None:
                complete = False
            else:
                entry, last = str(made[1] / "bin"), len(entries) + 1
        entries.append(entry)
    return entries[:last], complete


def linked_without_stand_in(copy_root: Path) -> bool:
    """Does the copy have a virtualenv that isn't a stand-in?"""
    found = [copy_root / name for name in VENVS]
    return any((v / "pyvenv.cfg").is_file() and not (v / ORIGIN).is_file() for v in found)


def _venv_of(folder: Path) -> Path | None:
    """The virtualenv (resolved) whose `bin/` is `folder`."""
    venv = folder.parent
    return Path(os.path.realpath(venv)) if folder.name == "bin" and (venv / "pyvenv.cfg").is_file() else None


def _with_stand_in(venv: Path, shims: Path, src: Path, dst: Path) -> tuple[Path, Path] | None:
    if (venv / ORIGIN).is_file():
        return Path((venv / ORIGIN).read_text(encoding="utf-8")), venv
    stand_in = _stand_in(venv, shims, src, dst)
    return (venv, stand_in) if stand_in else None


def _sites(real: Path) -> list[Path]:
    """The `site-packages` of the virtualenv's own Python. A folder of an older Python can be left behind by an
    upgrade in place, and `lib64` can be a folder of its own, with the compiled packages."""
    found = [p for p in (real / "lib").glob("python*/site-packages") if p.is_dir()]
    version = VERSION.search((real / "pyvenv.cfg").read_text(encoding="utf-8"))
    own = [p for p in found if version and p.parent.name in (f"python{version[1]}", f"python{version[1]}t")]
    found = own or found
    if len(found) != 1:
        return []
    compiled = real / "lib64" / found[0].relative_to(real / "lib")
    return [*found, compiled] if compiled.is_dir() and not compiled.samefile(found[0]) else found


def _stand_in(real: Path, shims: Path, src: Path, dst: Path) -> Path | None:
    """The stand-in for the virtualenv `real` (a resolved path), next to `shims`. None when `real` isn't laid out
    as expected or a file can't be made: a run that uses `real` then proves nothing."""
    copy = Path(os.path.realpath(shims.parent)) / f"venv-{sha256_text(str(real))[:8]}"
    if copy.is_dir():
        return copy
    if os.name != "posix" or QUOTED.search(str(copy)):
        return None
    try:
        sites = _sites(real)
        if not sites:
            return None
        copy.mkdir(parents=True)
        for entry in real.iterdir():
            if entry.name == "pyvenv.cfg":
                shutil.copyfile(entry, copy / entry.name)
            elif entry.name not in ("bin", "lib", "lib64"):
                (copy / entry.name).symlink_to(entry)
        site = copy / sites[0].relative_to(real)
        site.mkdir(parents=True)
        shims.mkdir(parents=True, exist_ok=True)
        code = copy / "seamspec-paths.py"
        first = "import site\n" + "".join(f"site.addsitedir({str(s)!r})\n" for s in sites)
        code.write_text(first + redirect(src, dst, shims, keep=[real]), encoding="utf-8")
        # One line that starts with `import`: Python runs it while it starts, in every process.
        run = f"exec(compile(open({str(code)!r}, encoding='utf-8').read(), {str(code)!r}, 'exec'), {{}})"
        (site / "seamspec-paths.pth").write_text(f"import sys; {run}\n", encoding="utf-8")
        (copy / "bin").mkdir()
        for entry in (real / "bin").iterdir():
            _command(entry, copy / "bin" / entry.name, real, copy)
        (copy / ORIGIN).write_text(str(real), encoding="utf-8")
    except (OSError, UnicodeError):
        shutil.rmtree(copy, ignore_errors=True)
        return None
    return copy


def _command(entry: Path, target: Path, real: Path, copy: Path) -> None:
    """A script started by the virtualenv's Python is started by the stand-in's; `activate` turns the stand-in on;
    anything else, Python itself included, is a link."""
    if not entry.is_file():
        return
    activate = entry.name.startswith("activate")
    with entry.open("rb") as f:
        if not activate and f.read(2) != b"#!":
            target.symlink_to(entry)
            return
    # Only the first lines are text for certain: a zipapp is a `#!` line followed by a zip file.
    lines = entry.read_bytes().decode("utf-8", "surrogateescape").splitlines(keepends=True)
    if activate:
        lines = [line.replace(str(real), str(copy)) for line in lines]
    else:

        def ours(found: re.Match[str]) -> str:
            python = Path(found[0])
            same = os.path.realpath(python.parent.parent) == str(real)
            return str(copy / "bin" / python.name) if same else found[0]

        started = PYTHON.match(lines[0], 2)
        if started and ours(started) != started[0]:
            python, options, rest = ours(started), lines[0][started.end() :].strip(), lines[1:]
            header = f"#!{python} {options}".rstrip() + "\n"
            if len(header) > SHEBANG_MAX or re.search(r"\s", python):  # as installers do: `#!` can't hold these
                header = f"#!/bin/sh\n'''exec' '{python}' {options} \"$0\" \"$@\"\n' '''\n"
            if rest and rest[0].startswith("PK"):  # a zip's offsets count from the start of the file: never shorter
                header += "\n" * (len(lines[0].encode()) - len(header.encode()))
            lines = [header, *rest]
        else:
            lines[:3] = [PYTHON.sub(ours, line) for line in lines[:3]]
    target.write_bytes("".join(lines).encode("utf-8", "surrogateescape"))
    shutil.copymode(entry, target)
