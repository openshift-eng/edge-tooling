#!/usr/bin/env python3
"""Periodic jobs a component's CI doctor lists in its report but never analyzes.

Shared across components: doctor-helper.sh prepare runs this file from its own
resolved location, before it selects failed jobs for download and analysis.

A hidden job keeps only the metadata Prow already returned (job name, latest
status, finish time and run link) and the reason its rule gives. Its artifacts
are not downloaded and it is not analyzed. Job counts, pass rates and health
checks never include it. The HTML report lists it only when "Show hidden jobs"
is checked.

Usage (doctor-helper.sh prepare):

    <periodic jobs JSON> | hidden_jobs.py --component C \\
        --visible-out release-<R>-status.json --hidden-out release-<R>-hidden.json
"""

import argparse
import json
import sys
from dataclasses import dataclass


@dataclass(frozen=True)
class HiddenJobRule:
    """Hide jobs of job_type whose names start with the literal prefix."""

    prefix: str
    reason: str
    job_type: str = "periodic"

    def matches(self, job):
        name = job.get("job")
        return (job.get("type") == self.job_type
                and isinstance(name, str) and name.startswith(self.prefix))


# Per component, each rule names the jobs to hide and the reason the report
# shows for skipping their analysis. Components without an entry hide nothing.
HIDDEN_JOB_RULES = {
    "microshift": (
        HiddenJobRule(
            prefix="periodic-ci-openshift-operator-framework-olm",
            reason="Defined in the openshift/operator-framework-olm CI configuration, not MicroShift's.",
        ),
        HiddenJobRule(
            prefix="aggregator-periodic-ci-openshift-microshift-",
            reason="Aggregates the results of other periodic runs.",
        ),
    ),
}

# Prow fields a hidden job keeps: name, latest status, finish time and run link.
HIDDEN_JOB_FIELDS = ("job", "status", "finished", "url")


def hidden_reason(component, job):
    """Return the reason the component hides this job, or None to keep it."""
    if not isinstance(job, dict):
        return None
    for rule in HIDDEN_JOB_RULES.get(component, ()):
        if rule.matches(job):
            return rule.reason
    return None


def split_jobs(component, jobs):
    """Split jobs into (visible, hidden).

    Visible jobs are returned unchanged and in order. Each hidden job keeps
    only the HIDDEN_JOB_FIELDS it has, plus the reason from its rule.
    """
    visible, hidden = [], []
    for job in jobs:
        reason = hidden_reason(component, job)
        if reason is None:
            visible.append(job)
            continue
        entry = {field: job[field] for field in HIDDEN_JOB_FIELDS if field in job}
        entry["reason"] = reason
        hidden.append(entry)
    return visible, hidden


def _write_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Split a JSON array of Prow jobs from stdin into the jobs "
                    "to analyze and the jobs the component hides.")
    parser.add_argument("--component", required=True)
    parser.add_argument("--visible-out", required=True,
                        help="Write the jobs to count and analyze here")
    parser.add_argument("--hidden-out", required=True,
                        help="Write the hidden jobs' metadata and reasons here")
    args = parser.parse_args(argv)

    try:
        jobs = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        parser.error(f"stdin is not valid JSON: {exc}")
    if not isinstance(jobs, list):
        parser.error("stdin must be a JSON array of jobs")
    visible, hidden = split_jobs(args.component, jobs)
    _write_json(args.visible_out, visible)
    _write_json(args.hidden_out, hidden)


if __name__ == "__main__":
    main()
