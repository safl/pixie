"""The cicd job plan for pull requests and the merge queue, the result checks,
the pytest retry, and the workflow wiring those scripts depend on."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / ".github/scripts"
WORKFLOW = ROOT / ".github/workflows/cicd.yaml"

# The sdist ships src/ and tests/ only; these checks need the checkout.
pytestmark = pytest.mark.skipif(not SCRIPTS.is_dir(), reason="needs the git checkout")

FAST_JOBS = {"test", "integration", "build-container", "build-wheel"}
LONG_JOBS = {
    "build-media",
    "build-live-env-image",
    "test-pxe",
    "test-pxe-nbdboot",
    "test-pxe-live-env-modes",
    "verify-usbboot",
}
REPO = "owner/repo"
QUEUE_SHA = "a" * 40
HEAD_SHA = "b" * 40
QUEUE_REF = f"refs/heads/gh-readonly-queue/main/pr-7-{'c' * 40}"


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def ci_plan() -> ModuleType:
    return _load("ci_plan")


def _api(
    *,
    labels: tuple[str, ...] = (),
    queue_tree: str = "t1",
    runs: tuple[tuple[str, dict[str, str]], ...] = (),
) -> Any:
    """Return a fake ``gh api``.

    Each run is the tree its ``plan`` job recorded and a map of job names to
    conclusions. A path the fake does not know raises AssertionError, which
    ``plan`` does not catch.
    """
    responses: dict[str, Any] = {
        f"repos/{REPO}/pulls/7": {
            "labels": [{"name": n} for n in labels],
            "head": {"sha": HEAD_SHA},
        },
        f"repos/{REPO}/git/commits/{QUEUE_SHA}": {"tree": {"sha": queue_tree}},
        f"repos/{REPO}/actions/workflows/cicd.yaml/runs"
        f"?head_sha={HEAD_SHA}&event=pull_request&per_page=100": {
            "workflow_runs": [{"id": i} for i in range(len(runs))]
        },
    }
    for i, (tree, jobs) in enumerate(runs):
        base = f"repos/{REPO}/actions/runs/{i}"
        responses[f"{base}/jobs?per_page=100"] = {
            "jobs": [{"name": n, "conclusion": c} for n, c in jobs.items()]
        }
        for other in ("t1", "t2"):
            # Every pull request run also uploads coverage artifacts.
            artifacts = [{"name": "coverage-3.13"}, {"name": f"tested-tree-{tree}"}]
            responses[f"{base}/artifacts?name=tested-tree-{other}"] = {"artifacts": artifacts}

    def api(path: str) -> Any:
        if path not in responses:
            raise AssertionError(f"unexpected API path {path}")
        return responses[path]

    return api


def _plan(ci_plan: ModuleType, event: str, api: Any) -> tuple[bool, bool]:
    env = {
        "GITHUB_REPOSITORY": REPO,
        "PR_NUMBER": "7",
        "MERGE_GROUP_HEAD_REF": QUEUE_REF,
        "MERGE_GROUP_HEAD_SHA": QUEUE_SHA,
    }
    p = ci_plan.plan(event, env, api)
    return p.fast, p.long


def test_queue_pr_number_reads_the_merge_queue_branch(ci_plan: ModuleType) -> None:
    assert ci_plan.queue_pr_number(QUEUE_REF) == 7
    assert ci_plan.queue_pr_number(f"gh-readonly-queue/release/1.x/pr-12-{'d' * 40}") == 12
    with pytest.raises(ValueError):
        ci_plan.queue_pr_number("refs/heads/main")


def test_a_pull_request_runs_the_long_jobs_only_with_the_gate_label(ci_plan: ModuleType) -> None:
    assert _plan(ci_plan, "pull_request", _api()) == (True, False)
    assert _plan(ci_plan, "pull_request", _api(labels=("bug",))) == (True, False)
    assert _plan(ci_plan, "pull_request", _api(labels=("gate:now",))) == (True, True)


@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
def test_a_tag_push_or_dispatch_runs_every_job(ci_plan: ModuleType, event: str) -> None:
    assert _plan(ci_plan, event, _api()) == (True, True)


FAST_ONLY = {"ci-result": "success", "long-result": "skipped"}
BOTH = {"ci-result": "success", "long-result": "success"}


def test_a_queue_commit_runs_every_job_when_no_run_tested_its_tree(ci_plan: ModuleType) -> None:
    # A run of the same head that merged it into an older base tested
    # another tree.
    api = _api(queue_tree="t1", runs=(("t2", BOTH),))
    assert _plan(ci_plan, "merge_group", api) == (True, True)


def test_a_queue_commit_skips_the_groups_a_passing_run_of_its_tree_ran(
    ci_plan: ModuleType,
) -> None:
    assert _plan(ci_plan, "merge_group", _api(runs=(("t1", FAST_ONLY),))) == (False, True)
    assert _plan(ci_plan, "merge_group", _api(runs=(("t1", BOTH),))) == (False, False)
    runs = (("t1", FAST_ONLY), ("t2", BOTH))
    assert _plan(ci_plan, "merge_group", _api(runs=runs)) == (False, True)
    runs = (("t1", FAST_ONLY), ("t1", BOTH))
    assert _plan(ci_plan, "merge_group", _api(runs=runs)) == (False, False)


def test_a_queue_commit_runs_every_job_without_a_passing_run(ci_plan: ModuleType) -> None:
    failed = {"ci-result": "failure", "long-result": "success"}
    assert _plan(ci_plan, "merge_group", _api(runs=(("t1", failed),))) == (True, True)
    assert _plan(ci_plan, "merge_group", _api()) == (True, True)


@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
def test_a_failed_lookup_runs_every_job(ci_plan: ModuleType, event: str) -> None:
    def api(path: str) -> Any:
        raise subprocess.CalledProcessError(1, ["gh", "api", path])

    assert _plan(ci_plan, event, api) == (True, True)


def test_an_unknown_queue_branch_name_runs_every_job(ci_plan: ModuleType) -> None:
    env = {
        "GITHUB_REPOSITORY": REPO,
        "MERGE_GROUP_HEAD_REF": "refs/heads/some-other-name",
        "MERGE_GROUP_HEAD_SHA": QUEUE_SHA,
    }
    p = ci_plan.plan("merge_group", env, _api(runs=(("t1", BOTH),)))
    assert (p.fast, p.long) == (True, True)


def test_check_results(ci_plan: ModuleType) -> None:
    needs = {
        "plan": {"result": "success"},
        "test": {"result": "skipped"},
        "long-result": {"result": "skipped"},
    }
    assert ci_plan.check_results(needs, ["plan"]) == []
    assert ci_plan.check_results(needs, ["plan", "test"]) == ["test: skipped, expected success"]
    assert ci_plan.check_results(needs, ["build-wheel"]) == [
        "build-wheel: missing, expected success"
    ]
    needs["long-result"] = {"result": "failure"}
    assert ci_plan.check_results(needs, ["plan"]) == ["long-result: failure"]
    needs["long-result"] = {"result": "cancelled"}
    assert ci_plan.check_results(needs, ["plan"]) == ["long-result: cancelled"]


def _result(args: list[str], needs: dict[str, str]) -> int:
    env = {"NEEDS": json.dumps({k: {"result": v} for k, v in needs.items()})}
    cmd = [sys.executable, str(SCRIPTS / "ci_plan.py"), "result", *args]
    return subprocess.run(cmd, env=env, capture_output=True).returncode


def test_the_result_command_exit_status() -> None:
    assert _result(["--require", "a"], {"a": "success", "b": "skipped"}) == 0
    assert _result(["--require", "a", "--require", "b"], {"a": "success", "b": "skipped"}) == 1
    assert _result(["--require-all"], {"a": "success", "b": "success"}) == 0
    assert _result(["--require-all"], {"a": "success", "b": "skipped"}) == 1


def test_the_plan_command_writes_the_step_outputs(tmp_path: Path) -> None:
    out, summary = tmp_path / "out", tmp_path / "summary"
    env = {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_OUTPUT": str(out),
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    cmd = [sys.executable, str(SCRIPTS / "ci_plan.py"), "plan"]
    subprocess.run(cmd, env=env, check=True, capture_output=True)
    assert out.read_text() == "fast=true\nlong=true\n"
    assert "Long jobs: run" in summary.read_text()


FLAKY = """
from pathlib import Path

def test_flaky():
    marker = Path("ran-once")
    if not marker.exists():
        marker.write_text("")
        raise AssertionError("first run")

def test_broken():
    assert {broken} is False

def test_passing():
    with open("passing-runs", "a") as f:
        f.write("x")
"""


def _retry(tmp_path: Path, *args: str, broken: bool = False) -> tuple[int, str]:
    (tmp_path / "test_project.py").write_text(FLAKY.replace("{broken}", str(broken)))
    summary = tmp_path / "summary"
    env = {"GITHUB_STEP_SUMMARY": str(summary), "PATH": "/usr/bin:/bin"}
    cmd = [sys.executable, str(SCRIPTS / "pytest_retry.py"), *args]
    rc = subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True).returncode
    return rc, summary.read_text() if summary.exists() else ""


def test_a_test_that_passes_on_the_retry_passes_and_is_listed(tmp_path: Path) -> None:
    rc, summary = _retry(tmp_path)
    assert rc == 0
    assert "retried 1 failed tests; they passed on the retry" in summary
    assert "`test_project.py::test_flaky`" in summary
    assert (tmp_path / "passing-runs").read_text() == "x"


def test_a_test_that_fails_twice_fails_the_run(tmp_path: Path) -> None:
    rc, summary = _retry(tmp_path, broken=True)
    assert rc == 1
    assert "retried 2 failed tests; they failed again" in summary
    assert "`test_project.py::test_broken`" in summary


def test_the_retry_keeps_the_selection_arguments(tmp_path: Path) -> None:
    # The integration job selects its tests against the addopts marker
    # filter; a retry without those arguments deselects the failed test.
    (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers = slow\naddopts = -m 'not slow'\n")
    (tmp_path / "conftest.py").write_text(
        "import pytest\n\n"
        "def pytest_collection_modifyitems(items):\n"
        "    for item in items:\n"
        "        item.add_marker(pytest.mark.slow)\n"
    )
    rc, summary = _retry(tmp_path, "-m", "slow", "-o", "addopts=")
    assert rc == 0
    assert "`test_project.py::test_flaky`" in summary


def test_a_collection_error_is_not_retried(tmp_path: Path) -> None:
    # The import fails on the first run only; the other module's test never
    # ran, so a retry of the recorded module alone would pass the run.
    (tmp_path / "test_import.py").write_text(
        "from pathlib import Path\n"
        "if not Path('imported').exists():\n"
        "    Path('imported').write_text('')\n"
        "    raise ImportError('first run')\n"
    )
    rc, summary = _retry(tmp_path, broken=True)
    assert rc == 2
    assert summary == ""


def test_an_interrupted_session_is_not_retried(tmp_path: Path) -> None:
    (tmp_path / "conftest.py").write_text(
        "import pytest\n\n"
        "def pytest_runtest_logreport(report):\n"
        "    if report.failed:\n"
        "        pytest.exit('abort after the first failure', returncode=2)\n"
    )
    rc, summary = _retry(tmp_path, broken=True)
    assert rc == 2
    assert summary == ""


def test_a_usage_error_is_not_retried(tmp_path: Path) -> None:
    rc, summary = _retry(tmp_path, "--no-such-option")
    assert rc == 4
    assert summary == ""


def test_the_summary_lists_only_the_tests_that_failed_in_this_run(tmp_path: Path) -> None:
    # pytest keeps the entries of tests a session did not run.
    (tmp_path / ".pytest_cache/v/cache").mkdir(parents=True)
    (tmp_path / ".pytest_cache/v/cache/lastfailed").write_text('{"test_gone.py::test": true}')
    rc, summary = _retry(tmp_path)
    assert rc == 0
    assert "retried 1 failed tests" in summary
    assert "test_gone.py" not in summary


def _workflow() -> dict[Any, Any]:
    data = yaml.safe_load(WORKFLOW.read_text())
    assert isinstance(data, dict)
    return data


def _needs(job: dict[str, Any]) -> set[str]:
    needs = job.get("needs", [])
    return {needs} if isinstance(needs, str) else set(needs)


def test_the_workflow_runs_in_the_merge_queue_and_not_on_a_push_to_main() -> None:
    on = _workflow()[True]  # YAML 1.1 reads the key ``on`` as a boolean.
    assert "merge_group" in on and "pull_request" in on
    assert on["push"] == {"tags": ["v*"]}


def test_every_job_is_in_one_group() -> None:
    jobs = _workflow()["jobs"]
    publish = {name for name in jobs if name.startswith("publish-")}
    assert set(jobs) == {"plan", "long-result", "ci-result"} | FAST_JOBS | LONG_JOBS | publish
    for name in FAST_JOBS:
        assert "plan" in _needs(jobs[name]), name
        assert jobs[name]["if"] == "needs.plan.outputs.fast == 'true'", name
    for name in LONG_JOBS:
        assert "plan" in _needs(jobs[name]), name
        assert "needs.plan.outputs.long == 'true'" in jobs[name]["if"], name
        assert "!failure()" in jobs[name]["if"], name


def test_the_result_jobs_cover_every_group(ci_plan: ModuleType) -> None:
    jobs = _workflow()["jobs"]
    assert jobs["long-result"]["name"] == ci_plan.LONG_RESULT_JOB
    assert _needs(jobs["long-result"]) == {"plan"} | LONG_JOBS
    result = jobs["ci-result"]
    assert result["name"] == ci_plan.RESULT_JOB
    assert result["if"] == "${{ always() }}"
    assert _needs(result) == {"plan", "long-result"} | FAST_JOBS
    env = result["steps"][-1]["env"]
    required = re.findall(r"--require ([a-z-]+)", env["FAST"])
    assert set(required) == FAST_JOBS
    assert re.findall(r"--require ([a-z-]+)", env["LONG"]) == ["long-result"]


def test_the_test_job_checks_the_coverage_floor_after_pytest() -> None:
    steps = [step.get("run", "") for step in _workflow()["jobs"]["test"]["steps"]]
    pytest_step = next(i for i, run in enumerate(steps) if "pytest_retry.py" in run)
    floor = [i for i, run in enumerate(steps) if "coverage report --fail-under=55" in run]
    assert floor and floor[0] > pytest_step


def test_a_pull_request_run_records_its_tested_tree() -> None:
    steps = _workflow()["jobs"]["plan"]["steps"]
    tree = next(step for step in steps if step.get("id") == "tree")
    assert "git rev-parse 'HEAD^{tree}'" in tree["run"]
    upload = next(step for step in steps if "upload-artifact" in step.get("uses", ""))
    assert upload["with"]["name"] == "tested-tree-${{ steps.tree.outputs.tree }}"
    assert upload["with"]["overwrite"] is True
    assert tree["if"] == upload["if"] == "github.event_name == 'pull_request'"
    assert tree["continue-on-error"] is upload["continue-on-error"] is True


def test_the_publish_jobs_need_every_job_and_run_only_on_tags() -> None:
    jobs = _workflow()["jobs"]
    publish = [name for name in jobs if name.startswith("publish-")]
    assert len(publish) == 3
    for name in publish:
        assert _needs(jobs[name]) >= FAST_JOBS | LONG_JOBS, name
        assert jobs[name]["if"] == "startsWith(github.ref, 'refs/tags/v')", name
