"""Read and match applied OpenShift Prow overrides, never PR commands alone."""

import datetime
import json
import re
from collections import defaultdict

from . import PROW_VIEW

BOT = "openshift-ci[bot]"
APPLIED = re.compile(r"^Overridden by ([A-Za-z0-9_-]+)(?:\s|$)")
CANCELLED = "Override cancelled by "


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else None
    except ValueError:
        return None


def read_statuses(repo, sha, runner):
    response = runner(["gh", "api", "--paginate", "--slurp",
                       f"repos/{repo}/commits/{sha}/statuses?per_page=100"],
                      capture_output=True, text=True, timeout=60)
    if response.returncode:
        raise ValueError(response.stderr.strip() or "could not read GitHub status history")
    pages = json.loads(response.stdout)
    if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
        raise ValueError("expected pages of GitHub commit statuses")
    return [row for page in pages for row in page if isinstance(row, dict)]


def comment_url(repo, pr, url):
    return bool(re.fullmatch(rf"https://github\.com/{re.escape(repo)}/pull/{pr}#issuecomment-[0-9]+", url))


def job_url(repo, pr, job, url):
    prefix = f"{PROW_VIEW}/pr-logs/pull/{repo.replace('/', '_')}/{pr}/{job}/"
    return bool(re.fullmatch(re.escape(prefix) + r"[0-9]{1,30}", url))


def match(repo, statuses, failures, merged_at):
    """Bind an override to a completed failure, not an earlier failed retry."""
    jobs = defaultdict(list)
    for run in failures:
        jobs[run["context"]].append(run)
    events = defaultdict(list)
    for status in statuses:
        creator = status.get("creator")
        when = timestamp(status.get("created_at"))
        context = status.get("context")
        if (not isinstance(creator, dict) or creator.get("login") != BOT or not when
                or when > merged_at or not isinstance(context, str) or context not in jobs):
            continue
        desc = status.get("description") or ""
        url = status.get("target_url") or ""
        event_id = status.get("id")
        if not isinstance(desc, str) or not isinstance(url, str) or type(event_id) is not int:
            continue
        state = status.get("state")
        if state in ("pending", "success", "failure", "error"):
            events[context].append((when, event_id, state, desc, url))

    results = {}
    for context, entries in events.items():
        # A commit can be shared by multiple PRs. Only accept a target that
        # identifies this PR, and only match the exact Prow context.
        by_job = defaultdict(list)
        for run in jobs[context]:
            by_job[(run["pr"], run["job"])].append(run)
        for (pr, job), runs in by_job.items():
            active = {}
            unambiguous = sum(other == pr for other, _ in by_job) == 1
            by_build = {run["build_id"]: run for run in runs}
            timeline = [entry for entry in sorted(entries) if not entry[4]
                        or comment_url(repo, pr, entry[4]) or job_url(repo, pr, job, entry[4])]
            latest = None
            for index, (when, event_id, state, desc, url) in enumerate(timeline):
                comment = comment_url(repo, pr, url)
                if state == "failure" and desc.startswith(CANCELLED) and url:
                    active.clear()
                    latest = None
                    continue
                if state != "success" or not APPLIED.match(desc):
                    if not comment:
                        latest = (state, url)
                    continue
                target = url
                if comment and unambiguous:
                    # Prow may emit a comment-linked status followed by a
                    # build-linked status (or the pair can arrive reversed).
                    neighbors = timeline[max(0, index - 1):index] + timeline[index + 1:index + 2]
                    paired = next((other[4] for other in neighbors
                                   if other[2:4] == (state, desc)
                                   and abs((other[0] - when).total_seconds()) <= 5
                                   and job_url(repo, pr, job, other[4])), None)
                    target = paired or (latest[1] if latest and latest[0] == "failure" else "")
                elif job_url(repo, pr, job, url):
                    latest = ("override", url)
                run = by_build.get(target.rsplit("/", 1)[-1]) if job_url(repo, pr, job, target) else None
                if not run or timestamp(run["completed_at"]) > when:
                    continue
                key = pr, job, run["build_id"]
                if key not in active or comment:
                    active[key] = {"url": url, "status_id": event_id, "applied_at": when.isoformat(),
                                   "context": context}
            results.update(active)
    return [{"pr": pr, "job": job, "build_id": build, **event}
            for (pr, job, build), event in sorted(results.items())]
