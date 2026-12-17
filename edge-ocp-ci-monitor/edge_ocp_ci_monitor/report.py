"""Render dashboard HTML and export report data."""

from __future__ import annotations

import json
import logging
import os
import re
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from jinja2 import Environment, FileSystemLoader
from markupsafe import escape

from .analysis import build_targets
from .analysis_cards import (
    _jira_links,
    _render_analysis_card,
    _safe_attempt_analyses,
    _safe_urls,
    patch_analysis_cards,
    remove_jira_draft_links,
)
from .jira import AGENT_ISSUE_LABEL, suggested_bugs
from .job_health import sippy_findings
from .models import AttemptAnalysis, DeepAnalysis, JobType, MonitorReport
from .report_context import _build_template_context
from .security import protect_logs, redact_data

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).parent / "templates"


def _js_attr(value):
    """Escape a value for use inside an HTML-attribute JavaScript context.

    Produces a JSON-quoted string (JS-safe) with double quotes HTML-escaped
    to &quot; so it nests safely inside onclick="..." attributes.
    """
    return escape(json.dumps(str(value)))


_JINJA_ENV = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=True,
    # A checkpoint can run long after the Python renderer was loaded.
    auto_reload=False,
)
_JINJA_ENV.filters["js_attr"] = _js_attr
_JINJA_ENV.filters["safe_attempts"] = _safe_attempt_analyses
_JINJA_ENV.filters["jira_links"] = _jira_links


def _overview_blocking(all_failing: list[dict]) -> list[tuple[int, dict]]:
    """Select recurring blockers and keep the latest row's full report index."""
    counts = Counter()
    latest = {}
    for index, item in enumerate(all_failing, 1):
        job = item["job"]
        if job.job_type != JobType.BLOCKING:
            continue
        key = (item["version"], job.name)
        counts[key] += 1
        if key not in latest or item["date"] > latest[key][1]["date"]:
            latest[key] = (index, item)
    worst = sorted(latest, key=lambda key: (counts[key], latest[key][1]["date"]), reverse=True)[:5]
    return sorted((latest[key] for key in worst), key=lambda row: row[1]["date"], reverse=True)


@protect_logs(lambda *args, **kwargs: os.environ.get("CHAI_MCP_TOKEN", "").strip())
def generate_html(
    report: MonitorReport, output_path: Path | None = None, *, ai_warnings: list[str] | None = None,
) -> str:
    """Render Chai's template overrides with the existing dashboard data and assets."""
    report = redact_data(report, os.environ.get("CHAI_MCP_TOKEN", "").strip())
    context = _build_template_context(report)
    context["component_readiness_incomplete"] = any(
        error.startswith("Component Readiness:") for error in report.data_errors
    )
    context["overview_blocking"] = _overview_blocking(context["all_failing"])
    context["overview_sippy"] = sorted(context["priority_sippy"], key=lambda finding: finding.latest_failure_ms,
                                       reverse=True)
    jira_drafts_by_target = {}
    for bug in report.suggested_bugs:
        if _safe_urls([bug.create_url]):
            for key in bug.analysis_keys or [f"prow:{bug.prow_url}"]:
                jira_drafts_by_target.setdefault(key, []).append({"title": bug.title, "url": bug.create_url})
    context["jira_drafts_by_target"] = jira_drafts_by_target
    context["sippy_analysis_cards"] = {
        finding.analysis_key: _render_analysis_card(
            asdict(finding.deep_analysis), job_name=finding.test_name,
            jira_drafts=jira_drafts_by_target.get(f"sippy:{finding.analysis_key}", []),
        )
        for finding in context["priority_sippy"] if finding.deep_analysis
    }
    blocking_jobs = [item["job"] for item in context["all_failing"] if item["job"].job_type == JobType.BLOCKING]
    prow_status = dict.fromkeys((job.prow_url for job in blocking_jobs), True)
    prow_status.update({job.prow_url: False for job in blocking_jobs if not job.deep_analysis})
    context["analysis_status"] = {
        "by_prow_url": prow_status,
        "by_sippy_job": {finding.analysis_key: bool(finding.deep_analysis) for finding in context["priority_sippy"]},
    }
    context.update(
        css="\n".join(path.read_text() for path in (
            TEMPLATES_DIR / "styles.css", TEMPLATES_DIR / "jira_drafts.css", TEMPLATES_DIR / "dashboard.css",
        )),
        js="\n".join(path.read_text() for path in (
            TEMPLATES_DIR / "scripts.js", TEMPLATES_DIR / "jira_drafts.js", TEMPLATES_DIR / "dashboard.js",
        )),
        ai_warnings=redact_data(ai_warnings or [], os.environ.get("CHAI_MCP_TOKEN", "").strip()),
        jira_draft_label=AGENT_ISSUE_LABEL,
    )
    rendered = _JINJA_ENV.get_template("dashboard.html").render(**context)
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(rendered)
        logger.info("Report written to %s", output_path)
    return rendered


@protect_logs(lambda *args, **kwargs: os.environ.get("CHAI_MCP_TOKEN", "").strip())
def generate_json(report: MonitorReport, output_path: Path) -> None:
    """Export report data as JSON for external consumption."""
    report = redact_data(report, os.environ.get("CHAI_MCP_TOKEN", "").strip())
    data = {
        "generated_at": report.generated_at,
        "streams": [],
        "suggested_bugs": [asdict(b) for b in report.suggested_bugs],
        "component_regressions": [asdict(cr) for cr in report.component_regressions],
        "failure_counts": report.failure_counts,
        "escalation_risks": [asdict(er) for er in report.escalation_risks],
        "cross_topology": report.cross_topology,
        "recurring_threshold": report.recurring_threshold,
        "persistent_threshold": report.persistent_threshold,
    }

    for stream in report.streams:
        stream_data = {
            "stream": stream.stream,
            "version": stream.version,
            "total_edge_failures": stream.total_edge_failures,
            "payloads": [],
            "regressions": [asdict(r) for r in stream.regressions],
        }
        for payload in stream.payloads:
            payload_data = {
                "tag": payload.tag,
                "status": payload.status.value,
                "url": payload.url,
                "job_data_available": payload.job_data_available,
                "edge_jobs": [],
            }
            for j in payload.jobs:
                payload_data["edge_jobs"].append({
                    "name": j.name,
                    "result": j.result.value,
                    "job_type": j.job_type.value,
                    "topology": j.topology,
                    "prow_url": j.prow_url,
                    "error_summary": j.error_summary,
                    "failing_tests": [
                        {"name": t.name, "error": t.error_message}
                        for t in j.failing_tests
                    ],
                    "deep_analysis": asdict(j.deep_analysis) if j.deep_analysis else None,
                    "retries": j.retries,
                    "previous_attempts": [
                        {
                            "prow_url": pa.prow_url,
                            "result": pa.result.value,
                            "failing_tests": [
                                {"name": t.name, "error": t.error_message}
                                for t in pa.failing_tests
                            ],
                            "error_summary": pa.error_summary,
                        }
                        for pa in j.previous_attempts
                    ],
                })
            stream_data["payloads"].append(payload_data)
        data["streams"].append(stream_data)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(data, indent=2))
    logger.info(f"JSON data written to {output_path}")


def _build_deep_analysis(da_raw: dict) -> DeepAnalysis:
    """Build a DeepAnalysis from a raw dict, sanitizing URLs."""
    return DeepAnalysis(
        root_cause=da_raw.get("root_cause", ""),
        failure_type=da_raw.get("failure_type", ""),
        impact=da_raw.get("impact", ""),
        suspect_prs=_safe_urls(da_raw.get("suspect_prs", [])),
        recommendation=da_raw.get("recommendation", ""),
        same_root_cause=da_raw.get("same_root_cause", True),
        attempt_analyses=[
            AttemptAnalysis(
                prow_url=aa["prow_url"],
                root_cause=aa.get("root_cause", ""),
                failure_type=aa.get("failure_type", ""),
            )
            for aa in da_raw.get("attempt_analyses", [])
            if aa.get("prow_url")
        ],
    )


def merge_analysis_data(report: MonitorReport, data: dict) -> None:
    """Merge validated in-memory results without creating an analysis sidecar."""
    by_url = data.get("by_prow_url", {})
    by_sippy_job = data.get("by_sippy_job", {})
    for stream in report.streams:
        for payload in stream.payloads:
            for job in payload.jobs:
                if job.prow_url in by_url:
                    job.deep_analysis = _build_deep_analysis(by_url[job.prow_url])
    for finding in sippy_findings(report):
        if finding.analysis_key in by_sippy_job:
            finding.deep_analysis = _build_deep_analysis(by_sippy_job[finding.analysis_key])
    # Rebuild from cumulative decisions, so a later batch finding an existing
    # bug can retract an earlier draft instead of leaving a stale suggestion.
    report.suggested_bugs = suggested_bugs(build_targets(report), data)


@protect_logs(lambda *args, **kwargs: os.environ.get("CHAI_MCP_TOKEN", "").strip())
def patch_analysis_html(html_path: Path, analysis_path: Path) -> None:
    """Insert or replace keyed analysis cards using the edge-owned renderer."""
    content = patch_analysis_cards(html_path, analysis_path)
    if content is None:
        return
    content = content.replace(
        '<span style="color:var(--green)">● AI-enriched via Claude</span>',
        '<span style="color:var(--green)">● AI-enriched via Chai</span>',
    )
    # HTML-only imports have no fresh targets or validated Jira decisions.
    # Remove all draft actions, including cards for jobs absent from this import.
    content = remove_jira_draft_links(content)
    content = re.sub(r'<div class="inline-create-bug">.*?</div>', "", content, flags=re.DOTALL)
    start = content.find("<!-- Suggested Bugs -->")
    end = content.find('</div><!-- /tab-payload-health -->', start)
    if start >= 0 and end >= 0:
        content = content[:start] + content[end:]
    content = re.sub(
        r'<section id="section-suggested-bugs"[^>]*>.*?</section>', "", content, flags=re.DOTALL,
    )
    html_path.write_text(content)
