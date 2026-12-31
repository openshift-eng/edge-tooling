"""Render the same job-level evidence as JSON and a terminal summary."""

import json

DISPLAY_NAMES = {"microshift": "MicroShift", "lvm-operator": "LVMS"}


def canonical_json(report):
    return json.dumps(report, indent=2, ensure_ascii=False, sort_keys=True) + "\n"


def render_summary(report):
    stats = report["statistics"]
    window = report["window"]
    lines = [
        f"Flake Hunter — {DISPLAY_NAMES[report['component']]} ({report['repo']})",
        f"Merge window: {window['start']} .. {window['end']} ({window['days']} days)",
        f"Status: {report['status']}",
        f"Merged PRs scanned: {stats['merged_prs']}",
        f"Presubmit attempts: {stats['presubmit_attempts']} "
        f"({stats['failed_attempts']} failed, {stats['aborted_attempts']} aborted, "
        f"{stats['unfinished_attempts']} unfinished, "
        f"{stats['unknown_attempts']} unknown)",
        f"Collection errors: {stats['collection_errors']}",
        "",
        f"Failed presubmit runs: {stats['failed_runs']}"
        + (" (history incomplete)" if report["status"] != "complete" else ""),
        f"Repeated job failures: {stats['repeated_jobs']}",
    ]
    if report["repeated_jobs"]:
        lines.append("A repeated job failure is a recurrence indicator, not a confirmed flake; "
                     "infrastructure failures can be included.")
    for suspect in report["repeated_jobs"]:
        lines.extend([
            "",
            f"PR #{suspect['pr']} — {suspect['job']}",
            f"  Commit: {suspect['commit']} · {suspect['failure_count']} failed runs",
            *(f"  FAIL {run['url']}" for run in suspect["failed_runs"]),
        ])
    return "\n".join(lines) + "\n"


def write_outputs(output_dir, report, flakes_path=None, *, snapshot_path=None):
    flakes_path = flakes_path or output_dir / "flakes.json"
    summary_path = flakes_path.with_name("summary.txt")
    if flakes_path == summary_path:
        raise ValueError("--output cannot be named summary.txt")
    if snapshot_path is not None:
        for path in (flakes_path, summary_path):
            if (path.resolve() == snapshot_path.resolve()
                    or (path.exists() and snapshot_path.exists() and path.samefile(snapshot_path))):
                raise ValueError(f"output would overwrite the history snapshot: {path}")
    if (flakes_path.resolve() == summary_path.resolve()
            or (flakes_path.exists() and summary_path.exists() and flakes_path.samefile(summary_path))):
        raise ValueError("the JSON report and text summary must be different files")
    flakes_path.parent.mkdir(parents=True, exist_ok=True)
    flakes_path.write_text(canonical_json(report), encoding="utf-8")
    summary_path.write_text(render_summary(report), encoding="utf-8")
    return flakes_path, summary_path
