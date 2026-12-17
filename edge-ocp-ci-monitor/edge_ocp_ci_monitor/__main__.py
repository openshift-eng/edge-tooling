"""Command-line entry point for Edge OCP CI Monitor."""

from __future__ import annotations

import asyncio
import logging
import os
import webbrowser

import click

from .analysis import AnalysisResult, Settings, analyze_targets, build_targets
from .collection import collect_report
from .report import generate_html, generate_json, merge_analysis_data
from .security import protect_logs

logger = logging.getLogger("edge_ocp_ci_monitor")


@click.command(name="edge-ocp-ci-monitor")
@click.option("--versions", help="Override versions, comma-separated (e.g., '4.18,4.19')")
@click.option("--output", "output_path", type=click.Path(), help="Output HTML file path")
@click.option("--json", "export_json", is_flag=True, help="Also export full report data as JSON")
@click.option("--open", "open_browser", is_flag=True, help="Open report in browser after generation")
@click.option("--verbose", is_flag=True, help="Enable verbose logging")
@click.option("--skip-prow", is_flag=True, help="Skip Prow artifact fetching (faster, less detail)")
@click.option("--skip-sippy", is_flag=True, help="Skip Sippy regression and Component Readiness checks")
@click.option("--with-timing", is_flag=True, help="Include install/upgrade timing insights (disabled by default)")
@click.option("--payloads", type=click.IntRange(min=1, max=10),
              help="Number of payloads to analyze per stream (1-10, default 5)")
@click.option("--merge-analysis", "merge_analysis_path", type=click.Path(exists=True),
              help="Patch externally supplied analysis JSON into an existing HTML report.")
@click.pass_context
@protect_logs(lambda *args, **kwargs: os.environ.get("CHAI_MCP_TOKEN", "").strip())
def main(ctx, **options):
    """Edge OCP CI Monitor: the payload dashboard enriched through Chai MCP.

    Reads CHAI_MCP_URL and CHAI_MCP_TOKEN from the environment. Missing
    configuration or unavailable AI produces a dashboard with a warning.
    """
    open_browser = options.pop("open_browser", False)
    output = ctx.invoke(collect_report, **options)
    if output.report is None:
        # Explicit --merge-analysis is a local operation, never a new AI run.
        if open_browser:
            webbrowser.open(output.html_path.resolve().as_uri())
        return

    # Do not expose SDK request details even when collector --verbose is used.
    for name in ("fastmcp", "httpx", "httpcore", "httpx2", "httpcore2", "mcp"):
        logging.getLogger(name).setLevel(logging.WARNING)

    settings, warnings = Settings.from_environment()
    for stream in output.report.streams:
        for payload in stream.payloads:
            for job in payload.jobs:
                job.deep_analysis = None
        for finding in stream.regressions:
            finding.deep_analysis = None
    targets = build_targets(output.report)

    def save_report(partial: AnalysisResult, *, in_progress: bool = False) -> None:
        merge_analysis_data(output.report, partial.data)
        current_warnings = partial.dashboard_warnings
        if in_progress and partial.completed < partial.requested:
            current_warnings.append(
                f"Chai analysis is in progress ({partial.completed}/{partial.requested} targets completed). "
                "Validated results have been saved; remaining requests may still be running."
            )
        generate_html(output.report, output.html_path, ai_warnings=current_warnings)
        if options.get("export_json"):
            generate_json(output.report, output.html_path.with_suffix(".json"))

    if settings is None:
        analysis = AnalysisResult(
            warnings=warnings, reasons=warnings.copy(),
            requested=len(targets["blocking_jobs"]) + len(targets["sippy_jobs"]),
        )
    else:
        analysis = asyncio.run(analyze_targets(
            targets, settings, on_update=lambda partial: save_report(partial, in_progress=True),
        ))

    for warning in analysis.warnings:
        logger.warning("Chai AI analysis: %s", warning)
    save_report(analysis)
    reasons = "; ".join(f"{reason} (x{count})" for reason, count in analysis.reason_counts.items())
    logger.info("Chai analysis: %s (%d/%d targets)%s", analysis.status, analysis.completed,
                analysis.requested, f". Reason(s): {reasons}" if reasons else "")
    logger.info("Report: %s", output.html_path.resolve())
    if open_browser:
        webbrowser.open(output.html_path.resolve().as_uri())


if __name__ == "__main__":
    main()
