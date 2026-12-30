"""Decide which cicd jobs a workflow run executes, and check their results.

The cicd workflow splits its jobs in two groups. The fast group runs on every
pull request. The long group, the media builds and the QEMU chain tests, runs
in the merge queue, on manual dispatch, on a pull request that carries the
``gate:now`` label, and on a release pull request, since publish-release.yml
takes the release's assets from that pull request's run.

``plan`` writes ``fast=`` and ``long=`` to ``$GITHUB_OUTPUT``. A pull request
run tests the pull request merged into its base, and its ``plan`` job uploads
an artifact named ``tested-tree-<tree>`` for the tree of that merge. A merge
queue run skips a group when a passing pull request run of the same pull
request head tested the queue commit's tree and ran the group. When a lookup
fails, every job runs. A queue run of a release pull request fails instead,
when a lookup fails or no passing pull request run tested its tree with every
job and still has the release artifacts, since publish-release.yml releases
only from such a run.

``tested RUN TREE`` exits non-zero unless run RUN uploaded the artifact for
TREE; publish-release.yml uses it on the run it releases from.

``result`` reads ``toJSON(needs)`` from ``$NEEDS`` and exits non-zero unless
every job named with ``--require`` succeeded and no other job failed or was
cancelled.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

GATE_LABEL = "gate:now"
WORKFLOW = "cicd.yaml"
RESULT_JOB = "ci-result"
LONG_RESULT_JOB = "long-result"

# The subject that the refenv release actions take for a version bump.
BUMP_SUBJECT = re.compile(r"^ver: bump to v(\S+)$")
# The artifacts that publish-release.yml downloads from the run it releases.
RELEASE_ARTIFACTS = frozenset({"dist", "pixie-usbboot-pc-x86_64", "pixie-live-env-image-x86_64"})

Api = Callable[[str], Any]


class ReleaseNotVerified(Exception):
    """A queue run of a release pull request has no pull request run to release from."""


@dataclass(frozen=True)
class Plan:
    fast: bool
    long: bool
    reason: str


def gh_api(path: str) -> Any:
    out = subprocess.run(["gh", "api", path], check=True, capture_output=True, text=True)
    return json.loads(out.stdout)


def queue_pr_number(head_ref: str) -> int:
    """Return the pull request number in a merge queue branch name.

    GitHub names the branch ``gh-readonly-queue/<base>/pr-<number>-<sha>``.
    """
    m = re.search(r"(?:^|/)gh-readonly-queue/.+/pr-(\d+)-[0-9a-f]{40}$", head_ref)
    if not m:
        raise ValueError(f"not a merge queue branch: {head_ref!r}")
    return int(m.group(1))


def run_tested(api: Api, repo: str, run_id: int | str, tree: str) -> bool:
    """Return whether the run uploaded the ``tested-tree-<tree>`` artifact."""
    name = f"tested-tree-{tree}"
    artifacts = api(f"repos/{repo}/actions/runs/{run_id}/artifacts?name={name}")["artifacts"]
    return any(artifact["name"] == name for artifact in artifacts)


def is_bump(message: str) -> bool:
    return bool(BUMP_SUBJECT.match(message.split("\n", 1)[0]))


def has_release_artifacts(api: Api, repo: str, run_id: int | str) -> bool:
    artifacts = api(f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100")["artifacts"]
    live = {artifact["name"] for artifact in artifacts if not artifact["expired"]}
    return live >= RELEASE_ARTIFACTS


def verified_groups(api: Api, repo: str, head: str, tree: str) -> tuple[bool, bool, list[int]]:
    """Return whether a passing pull request run tested ``tree`` and ran (fast, long).

    Only runs of the pull request head ``head`` are searched. A run counts
    when it uploaded the ``tested-tree-<tree>`` artifact and its ``ci-result``
    job succeeded; its long group counts when its ``long-result`` job
    succeeded as well. The third value lists the runs that ran both.
    """
    runs = api(
        f"repos/{repo}/actions/workflows/{WORKFLOW}/runs"
        f"?head_sha={head}&event=pull_request&per_page=100"
    )["workflow_runs"]
    fast = long = False
    both = []
    for run in runs:
        if not run_tested(api, repo, run["id"], tree):
            continue
        jobs = api(f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100")["jobs"]
        passed = {job["name"] for job in jobs if job["conclusion"] == "success"}
        if RESULT_JOB in passed:
            fast = True
            if LONG_RESULT_JOB in passed:
                long = True
                both.append(int(run["id"]))
    return fast, long, both


def plan(event: str, env: dict[str, str], api: Api) -> Plan:
    # From the event, not the API, so that a failed lookup cannot hide a release.
    message = env.get("MERGE_GROUP_HEAD_MESSAGE", "")
    if event == "merge_group" and not message:
        # Every queue commit has a message; without it the release check is off.
        raise ReleaseNotVerified("the merge_group event gave no head commit message")
    release = event == "merge_group" and is_bump(message)
    try:
        return _plan(event, env, api, release)
    except (subprocess.CalledProcessError, ValueError, KeyError, TypeError) as exc:
        if release:
            raise ReleaseNotVerified(
                f"a lookup failed ({exc!r}); remove the pull request from the queue "
                "and add it again"
            ) from exc
        # The lookups only decide what to skip; a failed lookup must not
        # fail the required check and remove the pull request from the queue.
        return Plan(True, True, f"a lookup failed ({exc!r}), so every job runs")


def _plan(event: str, env: dict[str, str], api: Api, release: bool) -> Plan:
    repo = env["GITHUB_REPOSITORY"]
    if event == "pull_request":
        version = env.get("RELEASE_VERSION", "")
        if version:
            return Plan(True, True, f"the pull request releases v{version}")
        # Read the labels now, not from the event payload: a re-run reuses
        # the payload of the original run, from before the label was added.
        pr = api(f"repos/{repo}/pulls/{env['PR_NUMBER']}")
        labels = {label["name"] for label in pr["labels"]}
        if GATE_LABEL in labels:
            return Plan(True, True, f"the pull request has the {GATE_LABEL} label")
        return Plan(True, False, f"the pull request has no {GATE_LABEL} label")
    if event == "merge_group":
        number = queue_pr_number(env["MERGE_GROUP_HEAD_REF"])
        head = str(api(f"repos/{repo}/pulls/{number}")["head"]["sha"])
        queue = env["MERGE_GROUP_HEAD_SHA"]
        tree = str(api(f"repos/{repo}/git/commits/{queue}")["tree"]["sha"])
        fast, long, both = verified_groups(api, repo, head, tree)
        if release and not both:
            raise ReleaseNotVerified(
                f"no passing run of #{number} tested the queue commit's tree {tree} with "
                "every job; main moved since its last run, so update the branch"
            )
        if release and not any(has_release_artifacts(api, repo, run) for run in both):
            raise ReleaseNotVerified(
                f"the artifacts of the runs {both} of #{number} that publish-release.yml "
                "releases from have expired; push to the branch to run it again"
            )
        return Plan(
            not fast,
            not long,
            f"a passing run of #{number} head {head} tested the queue commit's tree "
            f"{tree} with the fast jobs: {fast}, with the long jobs: {long}",
        )
    return Plan(True, True, f"a {event} run executes every job")


def check_results(needs: dict[str, Any], require: list[str]) -> list[str]:
    """Return one line per job whose result fails the run."""
    problems = []
    for name in require:
        result = needs.get(name, {}).get("result", "missing")
        if result != "success":
            problems.append(f"{name}: {result}, expected success")
    for name, need in sorted(needs.items()):
        if name not in require and need["result"] not in ("success", "skipped"):
            problems.append(f"{name}: {need['result']}")
    return problems


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Plan cicd jobs and check their results.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("plan")
    result = sub.add_parser("result")
    result.add_argument("--require", action="append", default=[])
    result.add_argument("--require-all", action="store_true")
    tested = sub.add_parser("tested", help="exit 1 unless the run tested the tree")
    tested.add_argument("run")
    tested.add_argument("tree")
    args = parser.parse_args(argv)

    if args.command == "tested":
        if run_tested(gh_api, os.environ["GITHUB_REPOSITORY"], args.run, args.tree):
            return 0
        print(f"::error::run {args.run} did not test tree {args.tree}")
        return 1

    if args.command == "plan":
        try:
            p = plan(os.environ["GITHUB_EVENT_NAME"], dict(os.environ), gh_api)
        except ReleaseNotVerified as exc:
            print(f"::error title=Release pull request not verified::{exc}")
            return 1
        print(f"fast={str(p.fast).lower()} long={str(p.long).lower()}: {p.reason}")
        with open(os.environ["GITHUB_OUTPUT"], "a") as out:
            out.write(f"fast={str(p.fast).lower()}\nlong={str(p.long).lower()}\n")
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
            summary.write(
                f"Fast jobs: {'run' if p.fast else 'skip'}. "
                f"Long jobs: {'run' if p.long else 'skip'}. Because {p.reason}.\n"
            )
        return 0

    needs = json.loads(os.environ["NEEDS"])
    require = sorted(needs) if args.require_all else args.require
    problems = check_results(needs, require)
    for line in problems:
        print(line)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
