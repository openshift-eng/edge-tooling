"""Identify recurring failures, unstable jobs, and cross-topology correlations."""

from __future__ import annotations

import re
from collections import defaultdict

from .collectors.sippy import job_analysis_url
from .config import Config
from .models import EscalationRisk, JobResult, JobType, StreamReport


def _find_recurring_failures(streams: list[StreamReport]) -> dict[str, int]:
    """Count how many payloads each edge job has failed in."""
    failure_counts: dict[str, int] = defaultdict(int)
    for stream in streams:
        for payload in stream.payloads:
            for job in payload.failing_edge_jobs:
                failure_counts[job.name] += 1
    return dict(failure_counts)


def _find_escalation_risks(
    streams: list[StreamReport],
    config: Config,
) -> list[EscalationRisk]:
    """Find informing jobs with consecutive recent failures (unstable jobs).

    Iterates payloads from newest to oldest per stream. Counts consecutive
    failures starting from the most recent payload. A job that is absent
    from a payload breaks the streak. Payloads without job results are
    skipped because the job's result there is unknown.
    """
    risks: list[EscalationRisk] = []
    for stream in streams:
        # Payloads are stored newest-first (collectors.release_controller
        # sorts them that way, matching StreamReport.latest_payload), so no
        # reversal is needed to walk from most-recent to oldest.
        newest_first_payloads = stream.payloads

        # Collect all unique informing job names seen in this stream
        informing_jobs: dict[str, str] = {}  # name -> topology
        for payload in stream.payloads:
            for job in payload.jobs:
                if job.job_type == JobType.INFORMING and job.topology:
                    informing_jobs[job.name] = job.topology

        for job_name, topology in informing_jobs.items():
            consecutive = 0
            latest_prow_url = ""
            latest_failure_seen = False
            streak_runs: list[dict] = []
            for payload in newest_first_payloads:
                if not payload.job_data_available:
                    continue
                job_in_payload = None
                for job in payload.jobs:
                    if job.name == job_name:
                        job_in_payload = job
                        break
                if job_in_payload is None:
                    break
                if job_in_payload.result == JobResult.FAILURE:
                    consecutive += 1
                    streak_runs.append({
                        "payload_tag": payload.tag,
                        "prow_url": job_in_payload.prow_url,
                    })
                    if not latest_failure_seen:
                        latest_prow_url = job_in_payload.prow_url
                        latest_failure_seen = True
                else:
                    break

            if consecutive >= config.escalation_threshold:
                risks.append(EscalationRisk(
                    job_name=job_name,
                    topology=topology,
                    version=stream.version,
                    consecutive_failures=consecutive,
                    prow_url=latest_prow_url,
                    triage_url=job_analysis_url(stream.version, job_name),
                    failing_runs=streak_runs,
                ))

    return risks


def _normalize_job_name(name: str, config: Config) -> str:
    """Normalize a job name by replacing topology-specific patterns with a placeholder.

    Uses the topology patterns from config to identify and replace topology
    markers. This groups jobs that differ only in their topology segment.
    """
    result = name
    name_lower = name.lower()
    for topo in config.topologies:
        if any(p in name_lower for p in topo.exclude_patterns):
            continue
        for pattern in topo.job_patterns:
            replaced = re.sub(
                rf'(?:^|(?<=[-_])){re.escape(pattern)}(?=[-_]|$)',
                '__TOPO__',
                result,
                flags=re.IGNORECASE,
            )
            if replaced != result:
                return replaced
    return result


def _correlate_cross_topology(
    streams: list[StreamReport],
    config: Config,
) -> dict[str, list[str]]:
    """Find jobs that fail across multiple topologies within the same version.

    Returns dict mapping job_name -> list of other topologies with the same
    base failure. Only includes jobs where 2+ topologies share the failure.
    """
    cross: dict[str, list[str]] = {}

    for stream in streams:
        # Collect all unique failing edge jobs in this stream (version)
        failing_jobs: dict[str, str] = {}  # job_name -> topology
        for payload in stream.payloads:
            for job in payload.failing_edge_jobs:
                if job.name not in failing_jobs and job.topology:
                    failing_jobs[job.name] = job.topology

        # Group by normalized name
        groups: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for job_name, topology in failing_jobs.items():
            normalized = _normalize_job_name(job_name, config)
            groups[normalized].append((job_name, topology))

        # For groups with 2+ different topologies, map each job to others
        for normalized, members in groups.items():
            unique_topos = {topo for _, topo in members}
            if len(unique_topos) < 2:
                continue
            for job_name, topology in members:
                other_topos = sorted(
                    t for t in unique_topos if t != topology
                )
                if other_topos:
                    cross[job_name] = other_topos

    return cross
