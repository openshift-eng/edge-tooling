"""End-to-end CLI coverage for Release Controller job-result gaps (offline)."""

import json
import logging
from unittest.mock import MagicMock

import pytest
import requests
from click.testing import CliRunner
from edge_ocp_ci_monitor import __main__ as cli
from edge_ocp_ci_monitor import collection
from edge_ocp_ci_monitor.collectors import release_controller as rc
from edge_ocp_ci_monitor.models import Regression

TAG1 = "4.19.0-0.nightly-2026-12-02-000000"
TAG2 = "4.19.0-0.nightly-2026-12-01-000000"
SNO_FAILURE = {"results": {"blockingJobs": {
    "periodic-ci-example-e2e-sno": {"url": "https://prow.example/sno/1", "state": "Failed"},
}}}
NON_EDGE_ONLY = {"results": {"blockingJobs": {
    "periodic-ci-example-e2e-aws": {"url": "https://prow.example/aws/1", "state": "Succeeded"},
}}}
COVERAGE_WARNING = "Payload coverage incomplete: failure counts include only collected job results"


def fake_session(details):
    """Serve synthetic tags and details; a None detail exhausts retries like repeated 500s."""
    def get(url, timeout=None):
        response = MagicMock()
        if url.endswith("/tags"):
            response.json.return_value = {"tags": [{"name": tag, "phase": "Accepted"} for tag in details]}
        elif (detail := details[url.rsplit("/", 1)[1]]) is None:
            raise requests.exceptions.RetryError("too many 500 error responses")
        else:
            response.json.return_value = detail
        return response
    return MagicMock(get=get)


@pytest.fixture(autouse=True)
def disable_chai(monkeypatch):
    monkeypatch.delenv("CHAI_MCP_URL", raising=False)
    monkeypatch.delenv("CHAI_MCP_TOKEN", raising=False)


def run(tmp_path, *arguments):
    out = tmp_path / "report.html"
    result = CliRunner().invoke(cli.main, [
        "--versions", "4.19", "--payloads", "2", "--skip-prow", "--json", "--output", str(out), *arguments,
    ])
    assert result.exit_code == 0, result.output
    return result.stdout, out


@pytest.fixture
def sippy_finding(monkeypatch):
    """One severe Sippy drop, so the Slack summary has a nonzero count to preserve."""
    finding = Regression("periodic-ci-example-e2e-sno", "", "", "", 90, 20, version="4.19",
                         topology="SNO", current_runs=5)
    monkeypatch.setattr(collection.sippy, "collect", lambda config, versions: {"4.19": [finding]})
    monkeypatch.setattr(collection.component_readiness, "collect", lambda versions: ([], []))
    monkeypatch.setattr(collection.timing, "fetch_job_runs", lambda *args: [])


def test_partial_detail_failure_keeps_results_and_reports_gap(tmp_path, monkeypatch, caplog, sippy_finding):
    monkeypatch.setattr(rc, "_session", fake_session({TAG1: None, TAG2: SNO_FAILURE}))
    with caplog.at_level(logging.INFO):
        stdout, out = run(tmp_path)
    assert stdout.splitlines() == [
        "BLOCKING_JOBS_START",
        f"BLOCKING|periodic-ci-example-e2e-sno|https://prow.example/sno/1|SNO|4.19|{TAG2}|",
        "BLOCKING_JOBS_END",
        "UNAVAILABLE_PAYLOADS_START",
        f"UNAVAILABLE|4.19|{TAG1}",
        "UNAVAILABLE_PAYLOADS_END",
    ]
    assert COVERAGE_WARNING in caplog.text
    html = out.read_text()
    assert f"Release Controller: Job results unavailable for 1 of 2 payloads in 4.19: {TAG1}" in html
    assert "Payload coverage is incomplete" in html
    assert 'class="health-status critical clickable"' in html
    # One collected payload cannot establish a trend against an unobserved older half.
    trend = html.split('<div class="health-trend">', 1)[1].split("</div>", 1)[0]
    assert "insufficient data" in trend
    assert "worsening" not in trend and "0.0 older" not in trend
    data = json.loads(out.with_suffix(".json").read_text())
    assert [p["job_data_available"] for p in data["streams"][0]["payloads"]] == [False, True]
    assert data["streams"][0]["total_edge_failures"] == 1
    # The Slack summary contract is unchanged: Sippy counts are not nulled by payload gaps.
    assert json.loads(out.with_suffix(".sippy-summary.json").read_text()) == {"4.19": 1}


def test_total_detail_failure_is_unavailable_not_healthy(tmp_path, monkeypatch):
    monkeypatch.setattr(rc, "_session", fake_session({TAG1: None, TAG2: None}))
    stdout, out = run(tmp_path, "--skip-sippy")
    assert stdout.splitlines() == [
        "UNAVAILABLE_PAYLOADS_START",
        f"UNAVAILABLE|4.19|{TAG1}",
        f"UNAVAILABLE|4.19|{TAG2}",
        "UNAVAILABLE_PAYLOADS_END",
    ]
    html = out.read_text()
    assert "Release Controller: Job results unavailable for 2 of 2 payloads in 4.19" in html
    assert 'class="health-status unavailable"' in html
    assert 'title="No job results collected"' in html
    assert "Payload data unavailable" in html
    assert "No failing edge jobs found across monitored payloads." not in html
    assert "All edge jobs are passing across all monitored payloads" not in html
    assert "No blocking failures found" not in html


def test_collector_crash_reports_every_release_unavailable(tmp_path, monkeypatch, caplog):
    def crash(config, streams):
        raise RuntimeError("synthetic collector failure")

    monkeypatch.setattr(collection, "collect_payloads", crash)
    with caplog.at_level(logging.INFO):
        stdout, out = run(tmp_path, "--skip-sippy")
    assert stdout.splitlines() == [
        "UNAVAILABLE_PAYLOADS_START",
        "UNAVAILABLE|4.19|",
        "UNAVAILABLE_PAYLOADS_END",
    ]
    assert COVERAGE_WARNING in caplog.text
    html = out.read_text()
    assert "Release Controller: synthetic collector failure" in html
    assert "Release Controller: No terminal payload data for 4.19" in html
    assert 'class="health-status unavailable"' in html
    assert "All edge jobs are passing across all monitored payloads" not in html


@pytest.mark.parametrize("details", [
    {TAG1: NON_EDGE_ONLY, TAG2: {"results": {}}},
    {TAG1: {"results": {"blockingJobs": {}, "informingJobs": {}}}, TAG2: NON_EDGE_ONLY},
])
def test_valid_results_without_edge_jobs_remain_healthy(tmp_path, monkeypatch, caplog, details):
    monkeypatch.setattr(rc, "_session", fake_session(details))
    with caplog.at_level(logging.INFO):
        stdout, out = run(tmp_path, "--skip-sippy")
    assert stdout == ""
    assert COVERAGE_WARNING not in caplog.text
    html = out.read_text()
    assert "Release Controller:" not in html
    assert "Payload coverage is incomplete" not in html
    assert 'class="health-status healthy"' in html
    assert "All edge jobs are passing across all monitored payloads" in html
    data = json.loads(out.with_suffix(".json").read_text())
    assert all(p["job_data_available"] for p in data["streams"][0]["payloads"])
