"""Failed-run inventory and repeated-job counting for merged PRs."""

from collections import defaultdict

from . import FAILURE_THRESHOLD, PROW_VIEW


def unique_attempts(attempts):
    """Deduplicate build metadata; conflicting records cannot count as failures."""
    runs = defaultdict(set)
    for attempt in attempts:
        key = attempt["pr"], attempt["job"], attempt["build_id"]
        runs[key].add((attempt["result"], attempt.get("commit"), attempt.get("base_commit")))
    for (pr, job, build_id), observations in sorted(runs.items()):
        result, commit, base = next(iter(observations)) if len(observations) == 1 else ("UNKNOWN", None, None)
        yield {"pr": pr, "job": job, "build_id": build_id, "result": result, "commit": commit,
               **({"base_commit": base} if base else {})}


def failed_runs(repo, attempts):
    """Every distinct failed Prow run on a merged PR, isolated or repeated."""
    slug = repo.replace("/", "_")
    runs = []
    for attempt in attempts:
        if attempt["result"] != "FAILURE":
            continue
        pr, job, build = attempt["pr"], attempt["job"], attempt["build_id"]
        runs.append({
            "pr": pr,
            "pr_url": f"https://github.com/{repo}/pull/{pr}",
            "job": job,
            # A confirmed failure with unattributable commit metadata is
            # still investigation evidence; None marks the gap.
            "commit": attempt.get("commit"),
            **({"base_commit": attempt["base_commit"]} if attempt.get("base_commit") else {}),
            "build_id": build,
            "url": f"{PROW_VIEW}/pr-logs/pull/{slug}/{pr}/{job}/{build}",
        })
    return sorted(runs, key=lambda r: (r["pr"], r["job"], int(r["build_id"])))


def repeated_jobs(repo, attempts):
    """Jobs that failed at least FAILURE_THRESHOLD times on one PR and commit.

    Reported as a recurrence indicator only; it never gates which failed
    runs are investigated.
    """
    groups = defaultdict(set)
    for attempt in attempts:
        if attempt["result"] == "FAILURE" and attempt.get("commit"):
            key = attempt["pr"], attempt["commit"], attempt["job"]
            groups[key].add(attempt["build_id"])

    repeated = []
    slug = repo.replace("/", "_")
    for (pr, commit, job), builds in groups.items():
        if len(builds) < FAILURE_THRESHOLD:
            continue
        repeated.append({
            "pr": pr,
            "pr_url": f"https://github.com/{repo}/pull/{pr}",
            "commit": commit,
            "job": job,
            "failure_count": len(builds),
            "failed_runs": [
                {"build_id": build, "url": f"{PROW_VIEW}/pr-logs/pull/{slug}/{pr}/{job}/{build}"}
                for build in sorted(builds, key=int)
            ],
        })
    return sorted(repeated, key=lambda s: (-s["failure_count"], s["pr"], s["commit"], s["job"]))
