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
RELEASE = ROOT / ".github/workflows/publish-release.yml"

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
RELEASE_ARTIFACTS = {"dist", "pixie-usbboot-pc-x86_64", "pixie-live-env-image-x86_64"}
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
    expired: frozenset[str] = frozenset(),
) -> Any:
    """Return a fake ``gh api``.

    Each run is the tree its ``plan`` job recorded and a map of job names to
    conclusions. Every run has the release artifacts; those named in
    ``expired`` have expired. A path the fake does not know raises
    AssertionError, which ``plan`` does not catch.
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
        names = ["coverage-3.13", f"tested-tree-{tree}", *sorted(RELEASE_ARTIFACTS)]
        responses[f"{base}/artifacts?per_page=100"] = {
            "artifacts": [{"name": n, "expired": n in expired} for n in names]
        }

    def api(path: str) -> Any:
        if path not in responses:
            raise AssertionError(f"unexpected API path {path}")
        return responses[path]

    return api


def _plan(
    ci_plan: ModuleType, event: str, api: Any, message: str = "fix: a change\n\nbody"
) -> tuple[bool, bool]:
    env = {
        "GITHUB_REPOSITORY": REPO,
        "PR_NUMBER": "7",
        "MERGE_GROUP_HEAD_REF": QUEUE_REF,
        "MERGE_GROUP_HEAD_SHA": QUEUE_SHA,
        "MERGE_GROUP_HEAD_MESSAGE": message,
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


def test_a_release_pull_request_runs_every_job(ci_plan: ModuleType) -> None:
    env = {"GITHUB_REPOSITORY": REPO, "PR_NUMBER": "7", "RELEASE_VERSION": "1.2.3"}
    p = ci_plan.plan("pull_request", env, _api())
    assert (p.fast, p.long) == (True, True)
    env["RELEASE_VERSION"] = ""
    p = ci_plan.plan("pull_request", env, _api())
    assert (p.fast, p.long) == (True, False)


def test_a_dispatch_runs_every_job(ci_plan: ModuleType) -> None:
    assert _plan(ci_plan, "workflow_dispatch", _api()) == (True, True)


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


BUMP = "ver: bump to v1.2.3\n\nSigned-off-by: x"


def test_a_queue_run_of_a_release_fails_unless_a_run_tested_its_tree_with_every_job(
    ci_plan: ModuleType,
) -> None:
    api = _api(runs=(("t1", BOTH),))
    assert _plan(ci_plan, "merge_group", api, BUMP) == (False, False)
    for runs in ((("t1", FAST_ONLY),), (("t2", BOTH),), ()):
        with pytest.raises(ci_plan.ReleaseNotVerified, match="update the branch"):
            _plan(ci_plan, "merge_group", _api(runs=runs), BUMP)


def test_a_queue_run_of_a_release_fails_when_its_artifacts_expired(
    ci_plan: ModuleType,
) -> None:
    api = _api(runs=(("t1", BOTH),), expired=frozenset({"dist"}))
    with pytest.raises(ci_plan.ReleaseNotVerified, match="expired"):
        _plan(ci_plan, "merge_group", api, BUMP)
    # Without the release, expired artifacts do not matter.
    assert _plan(ci_plan, "merge_group", api) == (False, False)


def test_a_failed_lookup_fails_a_queue_run_of_a_release(ci_plan: ModuleType) -> None:
    def api(path: str) -> Any:
        raise subprocess.CalledProcessError(1, ["gh", "api", path])

    with pytest.raises(ci_plan.ReleaseNotVerified, match="lookup failed"):
        _plan(ci_plan, "merge_group", api, BUMP)


def test_a_queue_run_without_a_head_commit_message_fails(ci_plan: ModuleType) -> None:
    with pytest.raises(ci_plan.ReleaseNotVerified, match="no head commit message"):
        _plan(ci_plan, "merge_group", _api(runs=(("t1", BOTH),)), "")


def test_only_the_bump_subject_of_the_release_actions_is_a_release(
    ci_plan: ModuleType,
) -> None:
    # A commit the ready action does not take for a bump planned only the
    # fast jobs on its pull request, so the queue must not fail it.
    api = _api(runs=(("t1", FAST_ONLY),))
    for message in ("ver: bump to v1.2.3 again", "fix: ver: bump to v1.2.3", "ver: bump to v"):
        assert _plan(ci_plan, "merge_group", api, message) == (False, True)
    assert ci_plan.is_bump("ver: bump to v1.2.3")


def test_the_plan_command_fails_a_release_not_verified(
    ci_plan: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ci_plan, "gh_api", _api())
    for key, value in {
        "MERGE_GROUP_HEAD_MESSAGE": BUMP,
        "GITHUB_EVENT_NAME": "merge_group",
        "GITHUB_REPOSITORY": REPO,
        "MERGE_GROUP_HEAD_REF": QUEUE_REF,
        "MERGE_GROUP_HEAD_SHA": QUEUE_SHA,
        "GITHUB_OUTPUT": str(tmp_path / "out"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
    }.items():
        monkeypatch.setenv(key, value)
    assert ci_plan.main(["plan"]) == 1
    assert not (tmp_path / "out").exists()


def test_the_tested_command_checks_the_run_artifact(
    ci_plan: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ci_plan, "gh_api", _api(runs=(("t1", BOTH),)))
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    assert ci_plan.main(["tested", "0", "t1"]) == 0
    assert ci_plan.main(["tested", "0", "t2"]) == 1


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
        "MERGE_GROUP_HEAD_MESSAGE": "fix: a change",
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


def _workflow(path: Path = WORKFLOW) -> dict[Any, Any]:
    data = yaml.safe_load(path.read_text())
    assert isinstance(data, dict)
    return data


def _needs(job: dict[str, Any]) -> set[str]:
    needs = job.get("needs", [])
    return {needs} if isinstance(needs, str) else set(needs)


def test_the_workflow_runs_in_the_merge_queue_and_not_on_a_push_to_main() -> None:
    on = _workflow()[True]  # YAML 1.1 reads the key ``on`` as a boolean.
    assert set(on) == {"pull_request", "merge_group", "workflow_dispatch"}


def test_every_job_is_in_one_group() -> None:
    jobs = _workflow()["jobs"]
    assert set(jobs) == {"plan", "long-result", "ci-result"} | FAST_JOBS | LONG_JOBS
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


def test_a_release_pull_request_is_checked_before_the_plan() -> None:
    steps = _workflow()["jobs"]["plan"]["steps"]
    assert steps[0]["with"]["fetch-depth"] == 0
    ids = [step.get("id") for step in steps]
    ready = steps[ids.index("ready")]
    assert ready["uses"] == "refenv/gha-project-auto-release/ready@v1"
    assert ready["with"]["version-file"] == "pyproject.toml"
    assert ready["with"]["changelog"] == ""
    assert ready["if"] == "github.event_name == 'pull_request'"
    notes = next(step for step in steps if "release_notes.py" in step.get("run", ""))
    assert notes["if"] == "steps.ready.outputs.release == 'true'"
    plan = steps[ids.index("plan")]
    assert ids.index("ready") < ids.index("plan")
    assert plan["env"]["RELEASE_VERSION"] == "${{ steps.ready.outputs.version }}"
    message = "${{ github.event.merge_group.head_commit.message }}"
    assert plan["env"]["MERGE_GROUP_HEAD_MESSAGE"] == message


def _uploads() -> set[str]:
    names = set()
    for job in _workflow()["jobs"].values():
        for step in job["steps"]:
            if "upload-artifact" in step.get("uses", ""):
                names.add(step["with"]["name"])
    return names


def test_publish_release_runs_on_a_bump_on_main_only() -> None:
    release = _workflow(RELEASE)
    assert release[True] == {"push": {"branches": ["main"]}}
    assert "concurrency" not in release
    job = release["jobs"]["release"]
    assert job["if"] == "startsWith(github.event.head_commit.message, 'ver: bump to v')"
    assert job["concurrency"]["cancel-in-progress"] is False
    group = " ".join(job["concurrency"]["group"].split())
    assert group == (
        "${{ startsWith(github.event.head_commit.message, 'ver: bump to v') "
        "&& 'publish-release' || format('publish-release-{0}', github.run_id) }}"
    )


def test_publish_release_releases_only_after_checking_and_collecting() -> None:
    steps = _workflow(RELEASE)["jobs"]["release"]["steps"]

    def index(text: str) -> int:
        return next(i for i, step in enumerate(steps) if text in yaml.safe_dump(step))

    check = index("gha-project-auto-release/check@v1")
    tree = index("ci_plan.py tested")
    download = index("gh run download")
    release = index("gha-project-auto-release/release@v1")
    assert check < tree < download < release
    for i in (tree, download):
        assert steps[i]["env"]["RUN"] == (
            "${{ fromJSON(steps.check.outputs.runs || '{}')['cicd.yaml'] }}"
        )
    plan = _workflow()["jobs"]["plan"]["steps"]
    ready = next(step for step in plan if step.get("id") == "ready")
    assert steps[check]["with"]["version-pattern"] == ready["with"]["version-pattern"]
    assert steps[check]["with"]["version-file"] == ready["with"]["version-file"]


def test_publish_release_requires_the_result_jobs_of_the_pull_request_run(
    ci_plan: ModuleType,
) -> None:
    steps = _workflow(RELEASE)["jobs"]["release"]["steps"]
    check = next(step for step in steps if step.get("id") == "check")
    assert check["uses"] == "refenv/gha-project-auto-release/check@v1"
    assert check["with"]["workflows"] == "cicd.yaml"
    jobs = check["with"]["jobs"].split("\n")
    assert f"cicd.yaml: {ci_plan.RESULT_JOB}" in jobs
    assert f"cicd.yaml: {ci_plan.LONG_RESULT_JOB}" in jobs


def test_the_release_artifacts_are_those_publish_release_downloads(
    ci_plan: ModuleType,
) -> None:
    assert ci_plan.RELEASE_ARTIFACTS == RELEASE_ARTIFACTS


def test_publish_release_downloads_artifacts_that_cicd_uploads() -> None:
    text = RELEASE.read_text()
    downloaded = set(re.findall(r"gh run download .* --name (\S+)", text))
    assert downloaded == RELEASE_ARTIFACTS
    assert downloaded <= _uploads()


def test_publish_release_publishes_after_the_release() -> None:
    jobs = _workflow(RELEASE)["jobs"]
    assert set(jobs) == {"release", "publish-pypi", "publish-container"}
    assert jobs["publish-pypi"]["needs"] == jobs["publish-container"]["needs"] == "release"
    assert jobs["publish-pypi"]["environment"]["name"] == "pypi"
    assert jobs["publish-pypi"]["permissions"]["id-token"] == "write"
    assert jobs["release"]["outputs"]["run"] == (
        "${{ fromJSON(steps.check.outputs.runs || '{}')['cicd.yaml'] }}"
    )
    download = jobs["publish-pypi"]["steps"][0]
    assert download["env"]["RUN"] == "${{ needs.release.outputs.run }}"


@pytest.fixture(scope="module")
def release_notes() -> ModuleType:
    return _load("release_notes")


def _project(tmp_path: Path, changelog: str, locked: str) -> Path:
    (tmp_path / "CHANGELOG.md").write_text(changelog)
    (tmp_path / "uv.lock").write_text(
        f'[[package]]\nname = "other"\nversion = "9.9.9"\n\n'
        f'[[package]]\nname = "pixie-lab"\nversion = "{locked}"\n'
    )
    return tmp_path


CHANGELOG = """# Changelog

## [Unreleased]

## [1.2.30] - 2027-01-02

### Fixed

- Not this one.

## [1.2.3] - 2027-01-01

### Fixed

- The fix.

## [1.2.2] - 2026-12-01

- Older.
"""


def test_the_notes_hold_the_changelog_section_of_the_version(
    release_notes: ModuleType, tmp_path: Path
) -> None:
    notes = release_notes.notes(_project(tmp_path, CHANGELOG, "1.2.3"), "1.2.3")
    assert notes.startswith("### Fixed\n\n- The fix.\n\n## Distribution")
    assert "Not this one" not in notes and "Older" not in notes
    assert "`ghcr.io/refenv/pixie:1.2.3`" in notes


@pytest.mark.parametrize(
    ("version", "locked", "error"),
    [
        ("1.2.4", "1.2.4", "no '## [1.2.4] - <date>' section"),
        ("1.2.3", "1.2.2", "uv.lock gives pixie-lab 1.2.2, not 1.2.3"),
    ],
)
def test_the_notes_fail_on_a_version_file_without_the_version(
    release_notes: ModuleType, tmp_path: Path, version: str, locked: str, error: str
) -> None:
    with pytest.raises(SystemExit, match=re.escape(error)):
        release_notes.notes(_project(tmp_path, CHANGELOG, locked), version)


def test_the_current_version_has_release_notes(release_notes: ModuleType) -> None:
    m = re.search(r'^version = "([^"]+)"$', (ROOT / "pyproject.toml").read_text(), re.M)
    assert m
    assert "## Distribution" in release_notes.notes(ROOT, m.group(1))
