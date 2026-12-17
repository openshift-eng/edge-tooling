"""Select payload failures and Sippy findings for reports and investigations."""

from .models import JobResult, JobType, MonitorReport, Regression


def collect_jobs_by_type(report: MonitorReport, job_type: JobType) -> list[dict]:
    """Collect edge job failures of a given type from the report."""
    jobs = []
    for stream in report.streams:
        for payload in stream.payloads:
            for j in payload.jobs:
                if j.result == JobResult.FAILURE and j.job_type == job_type:
                    jobs.append({
                        "name": j.name,
                        "prow_url": j.prow_url,
                        "topology": j.topology or "",
                        "version": stream.version,
                        "payload_tag": payload.tag,
                        "previous_attempt_urls": [pa.prow_url for pa in j.previous_attempts],
                    })
    return jobs


def sippy_findings(report: MonitorReport) -> list[Regression]:
    """Return one observation per job/release, with its release populated."""
    findings = {}
    for stream in report.streams:
        for regression in stream.regressions:
            if not regression.version:
                regression.version = stream.version
            findings[regression.analysis_key] = regression
    return list(findings.values())


def priority_sippy_findings(findings: list[Regression]) -> list[Regression]:
    """Rank qualifying jobs; callers apply the same five-job limit."""
    return sorted(
        (r for r in findings if r.needs_attention),
        key=lambda r: (
            r.sample_pass_rate,
            r.relative_change if r.relative_change is not None else 0,
            r.version, r.test_name,
        ),
    )
