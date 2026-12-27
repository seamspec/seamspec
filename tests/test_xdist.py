"""A project may run its rule tests in parallel with pytest-xdist: `-n` in `[runners.pytest] cmd`
(ADR-20261225-9e41). Real pytest, real workers."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from seamspec.core import verifier
from seamspec.core.config import load_config

from .test_verifier import FAIL, PASS
from .verify_helpers import write_locked

WORKERS = '"-n", "2", '


def run_in_parallel(root: Path, workers: str = WORKERS) -> None:
    config = root / ".seamspec/config.toml"
    text = config.read_text()
    assert text.count('"--continue-on-collection-errors", ') == 1
    config.write_text(
        text.replace('"--continue-on-collection-errors", ', '"--continue-on-collection-errors", ' + workers)
    )


@pytest.mark.parametrize("workers", [WORKERS, WORKERS + '"--dist", "loadfile", '])
def test_every_outcome_is_attributed_to_its_own_rule(py_repo: Path, workers: str) -> None:
    """Workers send their results to one report: each rule still passes, fails or counts as empty on its own,
    and no result is made up for a rule whose worker died."""
    run_in_parallel(py_repo, workers)
    cfg = load_config(py_repo)
    codes = {
        "inv_0000000a": PASS + "\n\ndef test_worker():\n    import os\n    assert os.environ['PYTEST_XDIST_WORKER']\n",
        "inv_0000000b": FAIL,
        "inv_0000000c": "import does_not_exist\n\ndef test_x():\n    pass\n",
        "inv_0000000d": "import pytest\n\n@pytest.mark.skip\ndef test_s():\n    pass\n",
        "inv_0000000e": "x = 1\n",
        "inv_0000000f": "import os\n\ndef test_dies():\n    os._exit(3)\n",
    }
    rules = [write_locked(py_repo, cfg, inv_id, code) for inv_id, code in codes.items()]
    report = verifier.run(py_repo, cfg, rules)
    assert not report.passed and set(report.failing_ids) == set(codes) - {"inv_0000000a"}, report.to_dict()


def test_a_run_over_its_time_limit_leaves_no_worker_behind(py_repo: Path) -> None:
    run_in_parallel(py_repo)
    config = py_repo / ".seamspec/config.toml"
    config.write_text(config.read_text().replace("timeout_seconds = 120", "timeout_seconds = 5"))
    cfg = load_config(py_repo)
    pid = py_repo / "pid"
    code = (
        "import os, time\n\ndef test_hangs():\n"
        f"    open({str(pid)!r}, 'w').write(str(os.getpid()))\n    time.sleep(60)\n"
    )
    report = verifier.run(py_repo, cfg, [write_locked(py_repo, cfg, "inv_0000000a", code)])
    assert not report.passed and report.results[0].timed_out
    worker = int(pid.read_text())
    for _ in range(100):  # killed; the system may take a moment to clear it away
        try:
            os.kill(worker, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail("the worker was still running")
