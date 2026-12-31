"""Turn a saved Prow history into a deterministic report."""

from collections import Counter

from . import FAILURE_THRESHOLD, SCHEMA_VERSION, matcher


def analyze(snapshot):
    window = snapshot["window"]
    prs = {pr["number"] for pr in snapshot["prs"]
           if window["start"] <= pr["merged_at"] < window["end"]}
    attempts = list(matcher.unique_attempts(
        attempt for attempt in snapshot["attempts"] if attempt["pr"] in prs))
    counts = Counter(attempt["result"] for attempt in attempts)
    errors = snapshot["errors"]
    if any(error["op"] == "discover_prs" for error in errors):
        status = "unavailable"
    elif errors or counts["UNKNOWN"]:
        status = "partial"
    else:
        status = "complete"
    failures = matcher.failed_runs(snapshot["repo"], attempts)
    repeated = matcher.repeated_jobs(snapshot["repo"], attempts)
    heads = {pr["number"]: pr["head_commit"] for pr in snapshot["prs"] if pr.get("head_commit")}
    failed_revisions = {(r["pr"], r["job"], sha) for r in failures
                        for sha in (r.get("commit"), heads.get(r["pr"])) if sha}
    return {
        "schema_version": SCHEMA_VERSION,
        "component": snapshot["component"],
        "repo": snapshot["repo"],
        "window": window,
        "status": status,
        "failure_threshold": FAILURE_THRESHOLD,
        "statistics": {
            "merged_prs": len(prs),
            "presubmit_attempts": len(attempts),
            "failed_attempts": counts["FAILURE"],
            "unattributed_failures": sum(1 for run in failures if run["commit"] is None),
            "aborted_attempts": counts["ABORTED"],
            "unfinished_attempts": counts["UNFINISHED"],
            "unknown_attempts": counts["UNKNOWN"],
            "collection_errors": len(errors),
            "failed_runs": len(failures),
            "repeated_jobs": len(repeated),
        },
        "failed_runs": failures,
        "pr_heads": {str(pr): sha for pr, sha in sorted(heads.items()) if pr in prs},
        "comparison_runs": [a for a in attempts if a["result"] == "SUCCESS"
                            and (a["pr"], a["job"], a["commit"]) in failed_revisions],
        "overrides": snapshot.get("overrides", []),
        # Recurrence indicator only; every failed run above is investigated.
        "repeated_jobs": repeated,
    }
