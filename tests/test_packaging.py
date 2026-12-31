"""What PyPI would receive (release rehearsal, 2026-10-24): the built wheel and sdist carry the licence and
every file of the package, and nothing from outside it (notes, benchmark results, the plugin). Since 0.1.0
(ADR-20261027-5e17): one version everywhere, and a README whose links work on pypi.org. Since 0.1.4
(ADR-20261230-a708): the sdist is a pax archive, the only format PyPI will keep accepting."""

from __future__ import annotations

import gzip
import json
import re
import shutil
import subprocess
import tarfile
import tomllib
import zipfile
from pathlib import Path

import pytest

from seamspec import __version__
from seamspec.installers import ci

ROOT = Path(__file__).resolve().parents[1]


def _build(source: Path, out: Path, *kinds: str) -> None:
    subprocess.run(["uv", "build", "-q", *kinds, "--out-dir", str(out), str(source)], check=True, capture_output=True)


@pytest.fixture(scope="module")
def dist(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Both packages, each built from the checkout: a plain `uv build` makes the wheel from the sdist, and uv
    0.9.28 can't read a pax sdist (ADR-20261230-a708)."""
    if shutil.which("uv") is None:
        pytest.skip("uv not installed")
    out = tmp_path_factory.mktemp("dist")
    _build(ROOT, out, "--sdist", "--wheel")
    return out


@pytest.fixture(scope="module")
def built(dist: Path) -> tuple[set[str], set[str]]:
    wheel = set(zipfile.ZipFile(next(dist.glob("*.whl"))).namelist())
    with tarfile.open(next(dist.glob("*.tar.gz"))) as sdist:
        source = {name.split("/", 1)[1] for name in sdist.getnames() if "/" in name}
    return wheel, source


def test_both_carry_the_licence(built: tuple[set[str], set[str]]) -> None:
    wheel, source = built
    assert any(name.endswith(".dist-info/licenses/LICENSE") for name in wheel)
    assert "LICENSE" in source


def test_the_wheel_has_every_package_file(built: tuple[set[str], set[str]]) -> None:
    tracked = subprocess.run(["git", "ls-files", "seamspec"], cwd=ROOT, capture_output=True, text=True).stdout.split()
    assert tracked and not set(tracked) - built[0]  # templates, schemas, known directive lines


def test_the_sdist_has_nothing_from_outside_the_package(built: tuple[set[str], set[str]]) -> None:
    top = {name.split("/")[0] for name in built[1]}
    # uv_build rewrites pyproject.toml for older tools and keeps ours beside it as pyproject.toml.orig
    assert top <= {"seamspec", "README.md", "LICENSE", "pyproject.toml", "pyproject.toml.orig", "PKG-INFO"}, top


def test_the_sdist_is_a_pax_archive(dist: Path) -> None:
    """PyPI warned about 0.1.4's GNU-style headers and will refuse them in new uploads. Read from the bytes:
    Python's tarfile opens either format without saying which it is."""
    data = gzip.decompress(next(dist.glob("*.tar.gz")).read_bytes())
    at, kinds = 0, set()
    while data[at : at + 512].strip(b"\0"):
        header = data[at : at + 512]
        assert header[257:265] == b"ustar\x0000", header[:100]  # GNU writes b"ustar  \0", V7 nothing
        kinds.add(header[156:157])
        at += 512 + (int(header[124:136].strip(b"\0 ") or b"0", 8) + 511) // 512 * 512
    assert kinds and kinds <= {b"0", b"5", b"x", b"g"}, kinds  # files, folders and pax records, nothing else


def test_the_sdist_builds_the_same_wheel(dist: Path, tmp_path: Path) -> None:
    """The release builds its wheel from the sdist, so the sdist must hold everything the wheel needs."""
    with tarfile.open(next(dist.glob("*.tar.gz"))) as sdist:
        sdist.extractall(tmp_path / "src", filter="data")
    _build(next((tmp_path / "src").iterdir()), tmp_path / "out", "--wheel")
    ours, theirs = (zipfile.ZipFile(next(d.glob("*.whl"))) for d in (dist, tmp_path / "out"))
    assert {n: ours.read(n) for n in ours.namelist()} == {n: theirs.read(n) for n in theirs.namelist()}


def test_one_version_everywhere() -> None:
    """The package, the CLI and the plugin say the same version. A release also has a changelog entry."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]["version"]
    plugin = json.loads((ROOT / "seamspec-plugin/.claude-plugin/plugin.json").read_text("utf-8"))["version"]
    assert pyproject == __version__
    if ci.released():  # the release workflow refuses a tag without a dated entry; catch it before tagging
        assert plugin == __version__
        heading = rf"^## \[{re.escape(__version__)}\] - \d{{4}}-\d{{2}}-\d{{2}}$"
        assert re.search(heading, (ROOT / "CHANGELOG.md").read_text("utf-8"), re.MULTILINE)


def test_the_release_is_built_with_the_uv_the_tests_use() -> None:
    """ADR-20261026-d67b: a newer uv builds a different package, so the upload uses the tests' pin.
    The `uv_build` bound decides what is built, so it moves with the pin (ADR-20261230-a708)."""
    pins = {
        name: set(re.findall(r'^\s+version: "([^"]+)"', (ROOT / ".github/workflows" / name).read_text("utf-8"), re.M))
        for name in ("tests.yml", "release.yml")
    }
    assert len(pins["tests.yml"]) == 1 and pins["release.yml"] == pins["tests.yml"], pins
    major, minor, _ = (int(part) for part in next(iter(pins["tests.yml"])).split("."))
    requires = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["build-system"]["requires"]
    assert requires == [f"uv_build>={major}.{minor}.0,<{major}.{minor + 1}.0"]


def test_readme_links_work_on_pypi() -> None:
    """PyPI shows the README without the repository around it, so a relative link leads nowhere."""
    targets = re.findall(r"\]\(([^)\s]+)\)", (ROOT / "README.md").read_text("utf-8"))
    assert targets and [t for t in targets if not t.startswith(("https://", "#"))] == []
