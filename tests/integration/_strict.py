"""Turn integration-suite skips into failures when ``PIXIE_INTEGRATION_STRICT=1``.

The integration tests skip when a tool they need is missing or
``PIXIE_SKIP_INTEGRATION`` is set, which is right on a developer machine.
CI sets ``PIXIE_INTEGRATION_STRICT=1``, because there a skip means the
runner lost a tool and the job would otherwise pass without running the
test. tests/integration/conftest.py registers the hooks, so they cover
collection, setup, call and teardown of every test under
tests/integration/ and of no test elsewhere.
"""

from __future__ import annotations

import os
from collections.abc import Generator

import pytest

STRICT_ENV = "PIXIE_INTEGRATION_STRICT"


def _fail_skip(report: pytest.TestReport | pytest.CollectReport) -> None:
    if os.environ.get(STRICT_ENV) != "1" or not report.skipped or hasattr(report, "wasxfail"):
        return
    where = report.longrepr
    if isinstance(where, tuple):
        path, lineno, reason = where
        where = f"{path}:{lineno}: {reason}"
    report.outcome = "failed"
    report.longrepr = f"{where} (a failure because {STRICT_ENV}=1)"


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    _fail_skip(report)
    return report


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(
    collector: pytest.Collector,
) -> Generator[None, pytest.CollectReport, pytest.CollectReport]:
    report = yield
    _fail_skip(report)
    return report
