"""Run pytest, and run the tests that failed once more.

The merge queue removes a pull request whose required check fails, and
re-running the failed job does not put it back in the queue. A test that
fails once and passes on the retry therefore passes the job, and the job
summary lists it with a warning so the flaky test stays visible.

Usage: ``python .github/scripts/pytest_retry.py [pytest arguments]``, from the
pytest rootdir. The retry passes the same arguments with ``--last-failed``
and ``--no-cov``, so coverage comes from the first run only; check a coverage
floor in a separate step with ``coverage report --fail-under``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

LASTFAILED = Path(".pytest_cache/v/cache/lastfailed")


def _pytest(args: list[str]) -> int:
    return subprocess.run([sys.executable, "-m", "pytest", *args]).returncode


def _summary(lines: list[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as out:
            out.write("\n".join(lines) + "\n")


def main(args: list[str]) -> int:
    LASTFAILED.unlink(missing_ok=True)
    rc = _pytest(args)
    if rc != pytest.ExitCode.TESTS_FAILED:
        # A collection error or an interrupted session also records failed
        # tests, but the tests after them never ran; retrying the recorded
        # ones would pass the run without them.
        return rc
    failed = sorted(json.loads(LASTFAILED.read_text()))
    retry_rc = _pytest([*args, "--last-failed", "--last-failed-no-failures", "none", "--no-cov"])
    outcome = "passed on the retry" if retry_rc == 0 else "failed again"
    lines = [f"### pytest retried {len(failed)} failed tests; they {outcome}", ""]
    lines += [f"* `{nodeid}`" for nodeid in failed]
    _summary(lines)
    for nodeid in failed:
        print(f"::warning title=pytest retry::{nodeid} failed and was retried; {outcome}")
    return retry_rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
