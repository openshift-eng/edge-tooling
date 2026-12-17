"""Build the dashboard template context from collected CI data."""

import re

from .job_health import priority_sippy_findings, sippy_findings
from .models import JobResult, JobType, MonitorReport, PayloadStatus, sort_versions
from .timing_section import render_timing_section

_TAG_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})-(\d{2})(\d{2})(\d{2})$")


def _extract_date(tag: str) -> str:
    """Extract date and time from a payload tag like '4.19.0-0.nightly-2026-03-25-085944'."""
    m = _TAG_DATE_RE.search(tag)
    if not m:
        return ""
    return f"{m.group(1)} {m.group(2)}:{m.group(3)}:{m.group(4)}"


def _payload_coverage_note(report: MonitorReport) -> str:
    """Explain Release Controller gaps so zero failures never implies full coverage."""
    if not report.streams:
        return "Payload data is unavailable, so edge job results were not checked."
    missing_payloads = sum(len(stream.unavailable_payloads) for stream in report.streams)
    missing_releases = [stream.version for stream in report.streams if not stream.payloads]
    if not missing_payloads and not missing_releases:
        return ""
    parts = []
    if missing_payloads:
        parts.append(f"job results are unavailable for {missing_payloads} "
                     f"payload{'s' if missing_payloads != 1 else ''}")
    if missing_releases:
        parts.append(f"payload data is unavailable for {', '.join(missing_releases)}")
    return (f"Payload coverage is incomplete: {' and '.join(parts)}. Counts and statuses include "
            "only collected job results; unavailable results are not counted as passing.")


def _build_template_context(report: MonitorReport) -> dict:
    """Build the Jinja2 template context from a MonitorReport."""
    # Collect all failing edge jobs with their context
    all_failing = []
    for stream in report.streams:
        for payload in stream.payloads:
            for job in payload.failing_edge_jobs:
                item = {
                    "job": job,
                    "version": stream.version,
                    "payload_tag": payload.tag,
                    "payload_url": payload.url,
                    "date": _extract_date(payload.tag),
                }
                all_failing.append(item)

    # Sort: blocking first, then escalation-risk (unstable), then the rest
    escalation_risk_names = {er.job_name for er in report.escalation_risks}

    def _fail_sort_key(x):
        if x["job"].job_type == JobType.BLOCKING:
            return 0
        if x["job"].name in escalation_risk_names:
            return 1
        return 2

    all_failing.sort(key=_fail_sort_key)

    # Build blocking job summaries and findings-summary counts in one pass
    blocking_failures = 0
    informing_failures = 0
    blocking_jobs_seen: set[str] = set()
    blocking_jobs_list: list[dict] = []
    for item in all_failing:
        if item["job"].job_type == JobType.BLOCKING:
            blocking_failures += 1
            name = item["job"].name
            if name not in blocking_jobs_seen:
                blocking_jobs_seen.add(name)
                blocking_jobs_list.append(item)
        elif item["job"].job_type == JobType.INFORMING:
            informing_failures += 1

    total_payloads = sum(len(stream.payloads) for stream in report.streams)
    rejected_payloads = sum(
        1 for stream in report.streams for p in stream.payloads
        if p.status == PayloadStatus.REJECTED
    )

    # Collect blocking jobs that succeeded only after retry (flaky passes)
    retried_successes = []
    retried_seen = set()
    for stream in report.streams:
        for payload in stream.payloads:
            for job in payload.jobs:
                if (job.job_type == JobType.BLOCKING
                        and job.result == JobResult.SUCCESS
                        and job.retries > 0
                        and job.name not in retried_seen):
                    retried_seen.add(job.name)
                    retried_successes.append({
                        "job": job,
                        "version": stream.version,
                        "payload_tag": payload.tag,
                        "payload_url": payload.url,
                    })

    all_regressions = sippy_findings(report)
    priority_sippy = priority_sippy_findings(all_regressions)
    all_regressions.sort(
        key=lambda r: r.relative_change if r.relative_change is not None else float("inf"),
    )
    priority_keys = {r.analysis_key for r in priority_sippy[:5]}

    # Per-stream views: affected topologies + trend
    stream_views = []
    for stream in report.streams:
        affected = sorted({
            j.topology for p in stream.payloads for j in p.failing_edge_jobs if j.topology
        })

        # Trend is a per-payload failure rate (not a raw count) so an uneven
        # recent/older split (e.g. 2 vs 3 payloads) can't tip the label on
        # its own. Blocking failures are weighted 3x informing ones since
        # they're what actually reject a payload. trend_signal gates whether
        # an arrow is shown at all, so a single low-severity blip renders as
        # stable rather than a false worsening/improving signal.
        # Payloads without job results are unknown, not passing, so they are
        # excluded from the trend. A direction also needs observed results in
        # both halves; an empty half is not a zero-failure baseline.
        available = [p for p in stream.payloads if p.job_data_available]
        mid = max(len(available) // 2, 1)
        recent, older = available[:mid], available[mid:]

        def _weighted(ps):
            return sum(3 * len(p.blocking_edge_failures) + len(p.informing_edge_failures) for p in ps)

        recent_fails = _weighted(recent) / len(recent) if recent else 0.0
        older_fails = _weighted(older) / len(older) if older else 0.0
        trend_signal = _weighted(available)

        if not available:
            status = "unavailable"
        elif stream.total_blocking_edge_failures:
            status = "critical"
        elif stream.total_informing_edge_failures:
            status = "warning"
        elif len(available) < len(stream.payloads):
            status = "incomplete"
        else:
            status = "healthy"

        stream_views.append({
            "stream": stream,
            "affected_topologies": affected,
            "recent_fails": recent_fails,
            "older_fails": older_fails,
            "trend_signal": trend_signal,
            "trend_comparable": bool(recent and older),
            "status": status,
            "unavailable_count": len(stream.payloads) - len(available),
        })

    # Unique topology names and versions for filters
    topologies = sorted({
        job["job"].topology for job in all_failing if job["job"].topology
    })
    affected_topologies = sorted(set(topologies) | {
        r.topology for r in all_regressions if r.topology
    })
    versions = sort_versions({stream.version for stream in report.streams})

    # Generate timing HTML if available
    timing_html = ""
    if report.timing_report and not report.skip_timing:
        timing_html = render_timing_section(report.timing_report)
    timing_unavailable = not report.skip_timing and not timing_html
    timing_errors = [e for e in report.data_errors if e.startswith("Timing:")] if timing_unavailable else []

    payload_coverage_note = _payload_coverage_note(report)

    return {
        "report": report,
        "payload_data_available": any(
            p.job_data_available for stream in report.streams for p in stream.payloads
        ),
        "payload_data_incomplete": bool(payload_coverage_note),
        "payload_coverage_note": payload_coverage_note,
        "all_failing": all_failing,
        "priority_sippy": priority_sippy[:5],
        "sippy_analysis_ids": {
            r.analysis_key: f"sippy-row-{index}"
            for index, r in enumerate(all_regressions, 1) if r.analysis_key in priority_keys
        },
        "all_regressions": all_regressions,
        "component_regressions": sorted(
            report.component_regressions,
            key=lambda cr: cr.sample_pass_rate - cr.base_pass_rate,
        ),
        "cr_platforms": sorted({
            cr.variants.get("Platform", "") for cr in report.component_regressions
            if cr.variants.get("Platform")
        }),
        "cr_versions": sort_versions({
            cr.version for cr in report.component_regressions
        }),
        "cr_comparisons": sorted({
            cr.comparison for cr in report.component_regressions
            if cr.comparison
        }),
        "topologies": topologies,
        "affected_topologies": affected_topologies,
        "versions": versions,
        "reg_topologies": sorted({
            r.topology for r in all_regressions if r.topology
        }),
        "reg_versions": sort_versions({
            r.version for r in all_regressions if r.version
        }),
        "timing_html": timing_html,
        "timing_unavailable": timing_unavailable,
        "timing_errors": timing_errors,
        "failure_counts": report.failure_counts,
        "recurring_threshold": report.recurring_threshold,
        "persistent_threshold": report.persistent_threshold,
        "escalation_risks": report.escalation_risks,
        "escalation_risk_jobs": {er.job_name for er in report.escalation_risks},
        "escalation_risk_by_job": {er.job_name: er for er in report.escalation_risks},
        "cross_topology": report.cross_topology,
        "retried_successes": retried_successes,
        "stream_views": stream_views,
        "blocking_failures": blocking_failures,
        "informing_failures": informing_failures,
        "blocking_jobs_list": blocking_jobs_list,
        "total_payloads": total_payloads,
        "rejected_payloads": rejected_payloads,
    }
