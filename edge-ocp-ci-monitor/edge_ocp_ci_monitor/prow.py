"""Prow artifact enrichment using the storage command selected by the Edge monitor."""

from __future__ import annotations

import logging
import re
import subprocess
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed

from .models import FailingTest, JobResult, JobRun, PreviousAttempt

logger = logging.getLogger(__name__)

# Maximum length for error messages in the report.
MAX_ERROR_LENGTH = 500


def _prow_url_to_gcs_path(prow_url: str) -> str | None:
    """Convert a Prow view URL to a GCS path.

    Example:
        https://prow.ci.openshift.org/view/gs/test-platform-results/logs/periodic-.../ID
        -> gs://test-platform-results/logs/periodic-.../ID
    """
    match = re.search(r"/view/gs/(.+)", prow_url)
    if not match:
        return None
    return f"gs://{match.group(1)}"


def _truncate(text: str, max_len: int = MAX_ERROR_LENGTH) -> str:
    if len(text) <= max_len:
        return text
    return text[:max_len] + "... [truncated]"


def _parse_junit(xml_content: str) -> list[FailingTest]:
    """Parse junit XML and extract failing test cases."""
    tests = []
    try:
        root = ET.fromstring(xml_content)
        for testcase in root.iter("testcase"):
            failure = testcase.find("failure")
            if failure is not None:
                name = testcase.get("name", "")
                error_msg = failure.get("message", "") or (failure.text or "")
                # Clean up XML-escaped content
                error_msg = error_msg.replace("&#xA;", "\n").replace("&#34;", '"')
                duration = float(testcase.get("time", "0") or "0")
                tests.append(FailingTest(
                    name=name,
                    error_message=_truncate(error_msg),
                    duration_seconds=duration,
                ))
    except ET.ParseError as e:
        logger.warning(f"Failed to parse junit XML: {e}")
    return tests


def _extract_error_summary(failing_tests: list[FailingTest]) -> str:
    """Create a brief error summary from failing tests."""
    if not failing_tests:
        return ""

    # Filter out gather/observer steps — focus on the actual test/setup failure
    meaningful = [
        t for t in failing_tests
        if not any(kw in t.name.lower() for kw in ["gather", "observer", "resource-watch"])
    ]
    if not meaningful:
        meaningful = failing_tests[:1]

    summaries = []
    for t in meaningful[:3]:
        # Extract the step name
        step_match = re.search(r"(\S+)\s+container test$", t.name)
        step_name = step_match.group(1) if step_match else t.name
        # First meaningful line of error
        first_line = ""
        for line in t.error_message.split("\n"):
            line = line.strip()
            if line and not line.startswith("E0") and not line.startswith("{"):
                first_line = line[:120]
                break
        if first_line:
            summaries.append(f"{step_name}: {first_line}")
        else:
            summaries.append(step_name)

    return "; ".join(summaries)


def _enrich_run(run: JobRun | PreviousAttempt, command: tuple[str, ...]) -> None:
    path = _prow_url_to_gcs_path(run.prow_url)
    if not path:
        return
    artifact = f"{path}/artifacts/junit_operator.xml"
    try:
        result = subprocess.run([*command, artifact], check=False, capture_output=True, text=True, timeout=30)
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        logger.debug("Failed to fetch %s: %s", artifact, exc)
        return
    if result.returncode:
        logger.debug("%s failed for %s: %s", " ".join(command), artifact, result.stderr)
        return
    tests = _parse_junit(result.stdout) if result.stdout else []
    if tests:
        run.failing_tests = tests
        run.error_summary = _extract_error_summary(tests)


def enrich_failing_jobs(jobs: list[JobRun], *, command: tuple[str, ...], max_workers: int) -> None:
    """Enrich failing jobs and previous attempts, isolating failures per run."""
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {}
        for job in jobs:
            if job.result == JobResult.FAILURE and job.prow_url:
                futures[pool.submit(_enrich_run, job, command)] = job.prow_url
            for attempt in job.previous_attempts:
                if attempt.prow_url:
                    futures[pool.submit(_enrich_run, attempt, command)] = attempt.prow_url
        for future in as_completed(futures):
            try:
                future.result()
            except Exception:
                logger.exception("Failed to enrich %s", futures[future])
