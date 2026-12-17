"""Fresh collection orchestration with edge-owned Component Readiness selection."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from . import component_readiness, prow
from .analyzer import (
    _correlate_cross_topology,
    _find_escalation_risks,
    _find_recurring_failures,
)
from .collectors import sippy, timing
from .collectors.release_controller import (
    collect as collect_payloads,
)
from .collectors.release_controller import (
    configured_stream_names,
    coverage_gaps,
    version_from_stream,
)
from .config import Config
from .job_health import collect_jobs_by_type, priority_sippy_findings, sippy_findings
from .models import (
    JobResult,
    JobType,
    MonitorReport,
    Regression,
    StreamReport,
    sort_versions,
)
from .report import generate_html, generate_json, patch_analysis_html
from .security import protect_logs, redact_data


@dataclass
class MonitorOutput:
    report: MonitorReport | None
    html_path: Path


def _setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-5s %(name)s — %(message)s",
        datefmt="%H:%M:%S",
    )


def _emit_job_section(label: str, jobs: list[dict]) -> None:
    """Print a labeled section of pipe-delimited job entries to stdout."""
    if not jobs:
        return
    print(f"{label}_JOBS_START")
    for j in jobs:
        prev = ";".join(j.get("previous_attempt_urls", []))
        print(f"{label}|{j['name']}|{j['prow_url']}|{j['topology']}|{j['version']}|{j['payload_tag']}|{prev}")
    print(f"{label}_JOBS_END")


def _emit_unavailable_section(report: MonitorReport) -> None:
    """Print releases and payloads without job results; nothing when complete.

    An empty payload tag means no payload data was collected for the release.
    """
    lines = []
    for stream in report.streams:
        if not stream.payloads:
            lines.append(f"UNAVAILABLE|{stream.version}|")
        lines.extend(f"UNAVAILABLE|{stream.version}|{p.tag}" for p in stream.unavailable_payloads)
    if not lines:
        return
    print("UNAVAILABLE_PAYLOADS_START")
    for line in lines:
        print(line)
    print("UNAVAILABLE_PAYLOADS_END")


def _record_coverage_gaps(stream_reports: list[StreamReport], data_errors: list[str]) -> list[str]:
    """Report missing Release Controller data instead of letting it read as healthy."""
    gaps = coverage_gaps(stream_reports)
    for gap in gaps:
        logging.getLogger(__name__).warning("Release Controller: %s", gap)
        data_errors.append(f"Release Controller: {gap}")
    return gaps


def _write_sippy_summary(
    html_path: Path, versions: list[str], results: dict[str, list[Regression]],
) -> None:
    """Write compact per-release counts for Slack; null means unavailable.

    Count every distinct job with a >50% relative drop and at least 3 runs,
    independently of the dashboard's five-job limit and payload failures.
    """
    counts = {
        version: len({r.test_name for r in results[version]
                      if r.current_runs >= 3 and r.severe_drop})
        if version in results else None
        for version in sort_versions(set(versions))
    }
    html_path.with_suffix(".sippy-summary.json").write_text(json.dumps(counts, indent=2))


def _latest_sippy_failure(finding: Regression) -> int:
    """Return the most recent failed Sippy run's timestamp in milliseconds."""
    runs = timing.fetch_job_runs(finding.test_name, finding.version)
    timestamps = (
        timing._parse_sippy_timestamp(run.get("timestamp"))
        for run in runs
        if isinstance(run, dict) and run.get("overall_result") in ("F", "f", "U", "I", "N", "n")
    )
    latest = max((timestamp for timestamp in timestamps if timestamp is not None), default=None)
    return int(latest.timestamp() * 1000) if latest else 0


@protect_logs(lambda *args, **kwargs: os.environ.get("CHAI_MCP_TOKEN", "").strip())
def collect_report(
    versions, output_path, export_json, verbose, skip_prow, skip_sippy, with_timing,
    payloads, merge_analysis_path,
):
    """Edge OCP CI Monitor — monitor OpenShift nightly payloads for edge topology failures."""
    _setup_logging(verbose)
    logger = logging.getLogger(__name__)

    # Build config
    config = Config()
    if payloads is not None:
        config.payloads_per_stream = payloads

    # Determine output path
    if not output_path:
        report_dir = Path(config.report_dir)
        date_str = datetime.now().strftime("%Y-%m-%d")
        output_path = str(report_dir / f"report-{date_str}.html")
    html_path = Path(output_path)

    # Explicit local import patches existing HTML without collecting data.
    if merge_analysis_path:
        if not html_path.exists():
            logger.error(f"HTML report not found: {html_path}")
            raise SystemExit(1)
        logger.info(f"Patching analysis from {merge_analysis_path} into {html_path}")
        patch_analysis_html(html_path, Path(merge_analysis_path))
        return MonitorOutput(None, html_path)

    # Deduplicate filename if it already exists
    if html_path.exists():
        ts = datetime.now().strftime("%H%M%S")
        html_path = html_path.with_stem(f"{html_path.stem}-{ts}")

    # Override versions if specified
    if versions:
        parsed = [v.strip() for v in versions.split(",") if v.strip()]
        if not parsed:
            logger.error("--versions provided but no valid versions found")
            raise SystemExit(1)
        invalid = [v for v in parsed if not re.match(r'^\d+\.\d+$', v)]
        if invalid:
            logger.error(f"Invalid version format: {', '.join(invalid)} (expected X.Y, e.g., 4.19)")
            raise SystemExit(1)
        config.versions = parsed

    logger.info("Starting Edge OCP CI Monitor")

    # Step 1: Resolve configured release streams
    logger.info("Step 1: Resolving configured release streams...")
    stream_names = configured_stream_names(config)
    active_versions = [version_from_stream(s) for s in stream_names]
    logger.info(f"  Versions: {active_versions}")

    sippy_regressions = {}
    # Step 2: Collect data in parallel — RC payloads, Sippy regressions, and
    # Component Readiness are all independent once the version list is known.
    logger.info("Step 2: Collecting data (RC payloads, Sippy, Component Readiness)...")
    data_errors = []
    timing_report = None
    with ThreadPoolExecutor(max_workers=4) as pool:
        rc_future = pool.submit(collect_payloads, config, stream_names)

        if not skip_sippy:
            sippy_future = pool.submit(sippy.collect, config, active_versions)
            cr_future = pool.submit(component_readiness.collect, config.versions if versions else None)

        if with_timing:
            cache_path = Path(config.report_dir) / "timing_cache.json"
            timing_future = pool.submit(
                timing.collect, config, active_versions, cache_path, days=7,
            )

        try:
            stream_reports = rc_future.result()
        except Exception as e:
            logger.exception("Release Controller collection failed")
            data_errors.append(f"Release Controller: {e}")
            stream_reports = [StreamReport(stream=s, version=version_from_stream(s)) for s in stream_names]

        coverage_incomplete = bool(_record_coverage_gaps(stream_reports, data_errors))

        if not skip_sippy:
            try:
                sippy_regressions = sippy_future.result()
                for version in active_versions:
                    if version not in sippy_regressions:
                        data_errors.append(f"Sippy: job health unavailable for {version}")
                for stream in stream_reports:
                    stream.regressions = sippy_regressions.get(stream.version, [])
            except Exception as e:
                logger.exception("Sippy collection failed")
                data_errors.append(f"Sippy: {e}")

            try:
                comp_regs, cr_errors = cr_future.result()
                data_errors.extend(f"Component Readiness: {error}" for error in cr_errors)
            except Exception as e:
                logger.exception("Component Readiness collection failed")
                data_errors.append(f"Component Readiness: {e}")
                comp_regs = []
        else:
            logger.info("  Skipping Sippy/Component Readiness (--skip-sippy)")
            comp_regs = []

        if with_timing:
            try:
                timing_report = timing_future.result()
            except Exception as e:
                logger.exception("Timing collection failed")
                data_errors.append(f"Timing: {e}")
        else:
            logger.info("  Skipping timing collection (use --with-timing to enable)")

    # Step 3: Enrich failing jobs with Prow data
    if skip_prow:
        logger.info("Step 3: Skipping Prow enrichment (--skip-prow)")
    else:
        artifact_jobs = [
            job for stream in stream_reports for payload in stream.payloads for job in payload.jobs
            if job.topology and ((job.result == JobResult.FAILURE and job.prow_url)
                                 or any(attempt.prow_url for attempt in job.previous_attempts))
        ]
        gcloud = shutil.which("gcloud") if artifact_jobs else None
        gsutil = shutil.which("gsutil") if artifact_jobs and not gcloud else None
        if artifact_jobs and (gcloud or gsutil):
            command = (gcloud, "storage", "cat") if gcloud else (gsutil, "cat")
            logger.info("Step 3: Fetching Prow artifacts using %s", " ".join(command))
            # gcloud storage supports one CLI invocation at a time.
            prow.enrich_failing_jobs(artifact_jobs, command=command, max_workers=1 if gcloud else 4)
        elif artifact_jobs:
            message = "Prow artifacts unavailable. Install the Google Cloud CLI or use --skip-prow."
            logger.warning("%s", message)
            data_errors.append(message)

    # Build report
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    report = MonitorReport(
        generated_at=now,
        streams=stream_reports,
        component_regressions=comp_regs,
        skip_prow=skip_prow,
        skip_sippy=skip_sippy,
        skip_timing=not with_timing,
        timing_report=timing_report,
        data_errors=data_errors,
        recurring_threshold=config.recurring_threshold,
        persistent_threshold=config.persistent_threshold,
        payloads_per_stream=config.payloads_per_stream,
    )

    selected_sippy = priority_sippy_findings(sippy_findings(report))[:5]
    if selected_sippy:
        with ThreadPoolExecutor(max_workers=len(selected_sippy)) as pool:
            for finding, timestamp in zip(selected_sippy, pool.map(_latest_sippy_failure, selected_sippy)):
                finding.latest_failure_ms = timestamp

    report = redact_data(report, os.environ.get("CHAI_MCP_TOKEN", "").strip())

    # Failure patterns remain data-driven; only Chai can recommend a bug.
    logger.info("Step 4: Analyzing failure patterns...")
    report.failure_counts = _find_recurring_failures(report.streams)
    for label, attribute, operation in (
        ("Escalation risk analysis", "escalation_risks", _find_escalation_risks),
        ("Cross-topology correlation", "cross_topology", _correlate_cross_topology),
    ):
        try:
            setattr(report, attribute, operation(report.streams, config))
        except Exception as e:
            logger.exception("%s failed", label)
            data_errors.append(f"{label}: {e}")

    # Generate HTML report
    generate_html(report, html_path)
    _write_sippy_summary(html_path, active_versions, sippy_regressions)

    # Optionally export full JSON
    if export_json:
        json_path = html_path.with_suffix(".json")
        generate_json(report, json_path)
        logger.info(f"JSON:   {json_path.resolve()}")

    # Summary
    total_edge_failures = sum(s.total_edge_failures for s in report.streams)
    total_regressions = sum(len(s.regressions) for s in report.streams)
    logger.info(f"Done. {total_edge_failures} edge failures, {total_regressions} regressions")
    if coverage_incomplete:
        logger.warning("Payload coverage incomplete: failure counts include only collected job results")
    logger.info(f"Report: {html_path.resolve()}")

    # Print job summaries to stdout for skill consumption
    _emit_job_section("BLOCKING", collect_jobs_by_type(report, JobType.BLOCKING))
    _emit_job_section("INFORMING", collect_jobs_by_type(report, JobType.INFORMING))
    _emit_unavailable_section(report)

    return MonitorOutput(report, html_path)

