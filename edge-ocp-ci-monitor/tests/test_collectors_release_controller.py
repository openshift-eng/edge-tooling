"""Tests for edge_ocp_ci_monitor.collectors.release_controller."""

from unittest.mock import MagicMock, patch

import pytest
import requests
from edge_ocp_ci_monitor.collectors import release_controller as rc
from edge_ocp_ci_monitor.models import (
    JobResult,
    JobType,
    Payload,
    PayloadStatus,
    StreamReport,
)
from urllib3.exceptions import EmptyPoolError


class TestStreamName:
    def test_stream_name(self):
        assert rc._stream_name("4.19") == "4.19.0-0.nightly"

    def test_stream_name_major(self):
        assert rc._stream_name("5.0") == "5.0.0-0.nightly"


class TestParseJobResult:
    def test_succeeded(self):
        assert rc._parse_job_result("Succeeded") == JobResult.SUCCESS

    def test_failed(self):
        assert rc._parse_job_result("Failed") == JobResult.FAILURE

    def test_pending(self):
        assert rc._parse_job_result("Pending") == JobResult.PENDING

    def test_triggered(self):
        assert rc._parse_job_result("Triggered") == JobResult.PENDING

    def test_unknown(self):
        assert rc._parse_job_result("SomethingElse") == JobResult.UNKNOWN

    def test_case_insensitive(self):
        assert rc._parse_job_result("SUCCEEDED") == JobResult.SUCCESS
        assert rc._parse_job_result("failed") == JobResult.FAILURE


class TestParsePhase:
    def test_accepted(self):
        assert rc._parse_phase("Accepted") == PayloadStatus.ACCEPTED

    def test_rejected(self):
        assert rc._parse_phase("Rejected") == PayloadStatus.REJECTED

    def test_pending(self):
        assert rc._parse_phase("Ready") == PayloadStatus.PENDING

    def test_case_insensitive(self):
        assert rc._parse_phase("ACCEPTED") == PayloadStatus.ACCEPTED


class TestParseJobs:
    def test_filters_by_topology(self, config):
        jobs_dict = {
            "periodic-sno-test": {"url": "https://prow/1", "state": "Failed"},
            "periodic-aws-test": {"url": "https://prow/2", "state": "Succeeded"},
        }
        result = rc._parse_jobs(jobs_dict, JobType.BLOCKING, config)
        assert len(result) == 1
        assert result[0].name == "periodic-sno-test"
        assert result[0].result == JobResult.FAILURE
        assert result[0].job_type == JobType.BLOCKING
        assert result[0].topology == "SNO"

    def test_empty_dict(self, config):
        assert rc._parse_jobs({}, JobType.BLOCKING, config) == []

    def test_multiple_topologies(self, config):
        jobs_dict = {
            "periodic-sno-test": {"url": "https://prow/1", "state": "Failed"},
            "periodic-arbiter-test": {"url": "https://prow/2", "state": "Succeeded"},
        }
        result = rc._parse_jobs(jobs_dict, JobType.INFORMING, config)
        assert len(result) == 2
        topologies = {j.topology for j in result}
        assert topologies == {"SNO", "TNA"}

    def test_parses_retries_and_previous_attempts(self, config):
        jobs_dict = {
            "periodic-sno-test": {
                "url": "https://prow/2",
                "state": "Failed",
                "retries": 1,
                "previousAttemptURLs": ["https://prow/1"],
            },
        }
        result = rc._parse_jobs(jobs_dict, JobType.BLOCKING, config)
        assert len(result) == 1
        job = result[0]
        assert job.retries == 1
        assert len(job.previous_attempts) == 1
        assert job.previous_attempts[0].prow_url == "https://prow/1"
        assert job.previous_attempts[0].result == JobResult.FAILURE

    def test_no_retry_fields_defaults(self, config):
        jobs_dict = {
            "periodic-sno-test": {"url": "https://prow/1", "state": "Succeeded"},
        }
        result = rc._parse_jobs(jobs_dict, JobType.BLOCKING, config)
        assert result[0].retries == 0
        assert result[0].previous_attempts == []

    def test_multiple_previous_attempts(self, config):
        jobs_dict = {
            "periodic-sno-test": {
                "url": "https://prow/3",
                "state": "Succeeded",
                "retries": 2,
                "previousAttemptURLs": ["https://prow/1", "https://prow/2"],
            },
        }
        result = rc._parse_jobs(jobs_dict, JobType.BLOCKING, config)
        job = result[0]
        assert job.retries == 2
        assert len(job.previous_attempts) == 2
        assert job.previous_attempts[0].prow_url == "https://prow/1"
        assert job.previous_attempts[1].prow_url == "https://prow/2"


    def test_retries_null_defaults_to_zero(self, config):
        jobs_dict = {
            "periodic-sno-test": {"url": "https://prow/1", "state": "Succeeded", "retries": None},
        }
        result = rc._parse_jobs(jobs_dict, JobType.BLOCKING, config)
        assert result[0].retries == 0

    def test_retries_non_int_defaults_to_zero(self, config):
        jobs_dict = {
            "periodic-sno-test": {"url": "https://prow/1", "state": "Succeeded", "retries": "bad"},
        }
        result = rc._parse_jobs(jobs_dict, JobType.BLOCKING, config)
        assert result[0].retries == 0

    def test_previous_attempts_null_defaults_to_empty(self, config):
        jobs_dict = {
            "periodic-sno-test": {
                "url": "https://prow/1", "state": "Succeeded",
                "previousAttemptURLs": None,
            },
        }
        result = rc._parse_jobs(jobs_dict, JobType.BLOCKING, config)
        assert result[0].previous_attempts == []

    def test_previous_attempts_non_list_defaults_to_empty(self, config):
        jobs_dict = {
            "periodic-sno-test": {
                "url": "https://prow/1", "state": "Succeeded",
                "previousAttemptURLs": "not-a-list",
            },
        }
        result = rc._parse_jobs(jobs_dict, JobType.BLOCKING, config)
        assert result[0].previous_attempts == []

    def test_previous_attempts_filters_null_entries(self, config):
        jobs_dict = {
            "periodic-sno-test": {
                "url": "https://prow/2", "state": "Failed",
                "retries": 2,
                "previousAttemptURLs": [None, "https://prow/1", ""],
            },
        }
        result = rc._parse_jobs(jobs_dict, JobType.BLOCKING, config)
        assert len(result[0].previous_attempts) == 1
        assert result[0].previous_attempts[0].prow_url == "https://prow/1"


class TestConfiguredStreamNames:
    def test_configured_stream_names(self, config):
        config.versions = ["4.18", "4.19"]
        streams = rc.configured_stream_names(config)
        assert streams == ["4.18.0-0.nightly", "4.19.0-0.nightly"]


class TestFetchTags:
    @patch.object(rc, "_session")
    def test_fetch_tags_success(self, mock_session):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "tags": [
                {"name": "tag1", "phase": "Accepted"},
                {"name": "tag2", "phase": "Rejected"},
                {"name": "tag3", "phase": "Ready"},
                {"name": "tag4", "phase": "Accepted"},
            ]
        }
        mock_resp.raise_for_status = MagicMock()
        mock_session.get.return_value = mock_resp

        tags = rc.fetch_tags("4.19.0-0.nightly", limit=3)
        assert len(tags) == 3
        assert tags[2]["name"] == "tag4"

    @patch.object(rc, "_session")
    def test_fetch_tags_skips_non_terminal(self, mock_session):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "tags": [
                {"name": "tag1", "phase": "Ready"},
                {"name": "tag2", "phase": "Pending"},
                {"name": "tag3", "phase": "Accepted"},
            ]
        }
        mock_resp.raise_for_status = MagicMock()
        mock_session.get.return_value = mock_resp

        tags = rc.fetch_tags("4.19.0-0.nightly", limit=5)
        assert len(tags) == 1
        assert tags[0]["name"] == "tag3"

    @patch.object(rc, "_session")
    def test_fetch_tags_http_error(self, mock_session):
        mock_session.get.side_effect = requests.RequestException("timeout")
        tags = rc.fetch_tags("4.19.0-0.nightly")
        assert tags == []


class TestFetchReleaseDetail:
    @patch.object(rc, "_session")
    def test_success(self, mock_session):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {"results": {"blockingJobs": {}}}
        mock_resp.raise_for_status = MagicMock()
        mock_session.get.return_value = mock_resp

        result = rc.fetch_release_detail("stream", "tag")
        assert result == {"results": {"blockingJobs": {}}}

    @patch.object(rc, "_session")
    def test_http_error(self, mock_session):
        mock_session.get.side_effect = requests.RequestException("fail")
        assert rc.fetch_release_detail("stream", "tag") is None


class TestFetchPayload:
    @patch.object(rc, "fetch_release_detail")
    def test_builds_payload(self, mock_detail, config):
        mock_detail.return_value = {
            "results": {
                "blockingJobs": {
                    "periodic-sno-test": {"url": "https://prow/1", "state": "Failed"},
                },
                "informingJobs": {},
            }
        }
        tag_data = {"name": "4.19.0-0.nightly-2026-03-25-085944", "phase": "Rejected"}
        payload = rc.fetch_payload("4.19.0-0.nightly", tag_data, config)

        assert payload.tag == "4.19.0-0.nightly-2026-03-25-085944"
        assert payload.version == "4.19"
        assert payload.status == PayloadStatus.REJECTED
        assert len(payload.jobs) == 1
        assert payload.jobs[0].topology == "SNO"

    @patch.object(rc, "fetch_release_detail")
    def test_no_detail(self, mock_detail, config):
        mock_detail.return_value = None
        tag_data = {"name": "tag1", "phase": "Accepted"}
        payload = rc.fetch_payload("4.19.0-0.nightly", tag_data, config)
        assert payload.jobs == []
        assert payload.job_data_available is False
        assert payload.status == PayloadStatus.ACCEPTED

    @patch.object(rc, "_session")
    def test_server_error_after_retries_marks_job_data_unavailable(self, mock_session, config):
        # The retrying adapter raises RetryError once repeated 500 responses exhaust its budget.
        mock_session.get.side_effect = requests.exceptions.RetryError("too many 500 error responses")
        payload = rc.fetch_payload("4.19.0-0.nightly", {"name": "tag1", "phase": "Rejected"}, config)
        assert payload.jobs == []
        assert payload.job_data_available is False
        assert payload.status == PayloadStatus.REJECTED

    @pytest.mark.parametrize("detail", [{}, {"results": None}, {"results": []}, ["unexpected"]])
    @patch.object(rc, "fetch_release_detail")
    def test_detail_without_results_marks_job_data_unavailable(self, mock_detail, config, detail):
        mock_detail.return_value = detail
        payload = rc.fetch_payload("4.19.0-0.nightly", {"name": "tag1", "phase": "Accepted"}, config)
        assert payload.job_data_available is False

    @pytest.mark.parametrize("results", [
        {},
        {"blockingJobs": {}, "informingJobs": {}},
        {"blockingJobs": {"periodic-aws-test": {"url": "https://prow/1", "state": "Failed"}}},
    ])
    @patch.object(rc, "fetch_release_detail")
    def test_valid_results_without_edge_jobs_stay_available(self, mock_detail, config, results):
        mock_detail.return_value = {"results": results}
        payload = rc.fetch_payload("4.19.0-0.nightly", {"name": "tag1", "phase": "Accepted"}, config)
        assert payload.jobs == []
        assert payload.job_data_available is True


class TestCollectStream:
    @patch.object(rc, "fetch_payload")
    @patch.object(rc, "fetch_tags")
    def test_collect_stream(self, mock_tags, mock_payload, config):
        mock_tags.return_value = [
            {"name": "tag1", "phase": "Rejected"},
            {"name": "tag2", "phase": "Accepted"},
        ]

        from edge_ocp_ci_monitor.models import Payload, PayloadStatus

        def make_payload(stream, tag_data, cfg):
            return Payload(
                tag=tag_data["name"], stream=stream, version="4.19",
                status=PayloadStatus.ACCEPTED, jobs=[],
            )

        mock_payload.side_effect = make_payload
        report = rc._collect_stream("4.19.0-0.nightly", config)

        assert report.version == "4.19"
        assert len(report.payloads) == 2

    @patch.object(rc, "fetch_tags")
    def test_collect_stream_no_tags(self, mock_tags, config):
        mock_tags.return_value = []
        report = rc._collect_stream("4.19.0-0.nightly", config)
        assert report.payloads == []

    @patch.object(rc, "fetch_payload")
    @patch.object(rc, "fetch_tags")
    def test_collect_stream_handles_individual_failure(self, mock_tags, mock_payload, config):
        mock_tags.return_value = [
            {"name": "tag1", "phase": "Rejected"},
            {"name": "tag2", "phase": "Accepted"},
        ]

        from edge_ocp_ci_monitor.models import Payload, PayloadStatus

        call_count = 0

        def side_effect(stream, tag_data, cfg):
            nonlocal call_count
            call_count += 1
            if tag_data["name"] == "tag1":
                raise RuntimeError("fetch failed")
            return Payload(tag="tag2", stream=stream, version="4.19",
                           status=PayloadStatus.ACCEPTED, jobs=[])

        mock_payload.side_effect = side_effect
        report = rc._collect_stream("4.19.0-0.nightly", config)
        # tag1 failed: kept, marked unavailable, and tag2 is still collected
        assert [p.tag for p in report.payloads] == ["tag1", "tag2"]
        assert report.payloads[0].job_data_available is False
        assert report.payloads[0].status == PayloadStatus.REJECTED
        assert report.payloads[1].job_data_available is True

    @patch.object(rc, "fetch_release_detail")
    @patch.object(rc, "fetch_tags")
    def test_partial_detail_failure_preserves_collected_results(self, mock_tags, mock_detail, config):
        mock_tags.return_value = [
            {"name": "tag1", "phase": "Rejected"},
            {"name": "tag2", "phase": "Rejected"},
        ]
        details = {
            "tag1": None,
            "tag2": {"results": {"blockingJobs": {
                "periodic-sno-test": {"url": "https://prow/2", "state": "Failed"},
            }}},
        }
        mock_detail.side_effect = lambda stream, tag: details[tag]
        report = rc._collect_stream("4.19.0-0.nightly", config)
        assert [p.tag for p in report.payloads] == ["tag1", "tag2"]
        assert [p.tag for p in report.unavailable_payloads] == ["tag1"]
        assert [j.name for j in report.payloads[1].failing_edge_jobs] == ["periodic-sno-test"]
        assert report.total_blocking_edge_failures == 1


class TestCollect:
    def test_release_requests_wait_when_connection_pool_is_full(self):
        adapter = rc._session.get_adapter(rc.BASE_URL)
        pool = adapter.poolmanager.connection_from_url(rc.BASE_URL)
        connections = [pool._get_conn(timeout=0) for _ in range(pool.pool.maxsize)]
        try:
            with pytest.raises(EmptyPoolError):
                pool._get_conn(timeout=0)
        finally:
            for connection in connections:
                pool._put_conn(connection)

    @patch.object(rc, "_collect_stream")
    def test_collect_preserves_order(self, mock_collect, config):
        config.versions = ["4.18", "4.19"]

        def make_report(stream, cfg):
            version = stream.split(".0-0.nightly")[0]
            return StreamReport(stream=stream, version=version, payloads=[])

        mock_collect.side_effect = make_report
        reports = rc.collect(config)
        assert [r.version for r in reports] == ["4.18", "4.19"]

    @patch.object(rc, "_collect_stream")
    def test_collect_handles_stream_failure(self, mock_collect, config):
        config.versions = ["4.18", "4.19"]

        def side_effect(stream, cfg):
            if "4.18" in stream:
                raise RuntimeError("stream failed")
            return StreamReport(stream=stream, version="4.19", payloads=[])

        mock_collect.side_effect = side_effect
        reports = rc.collect(config)
        assert len(reports) == 2
        # Failed stream should still appear as empty
        assert reports[0].payloads == []
        assert reports[1].version == "4.19"

    @patch.object(rc, "_collect_stream")
    def test_collect_caps_thread_pool(self, mock_collect, config):
        config.versions = [f"4.{i}" for i in range(20)]
        mock_collect.side_effect = lambda s, c: StreamReport(stream=s, version="", payloads=[])
        # Should not crash with many versions — pool capped at 10
        reports = rc.collect(config)
        assert len(reports) == 20


class TestCoverageGaps:
    @staticmethod
    def _stream(version, *availability):
        return StreamReport(
            stream=f"{version}.0-0.nightly", version=version,
            payloads=[
                Payload(tag=f"{version}-tag{i}", stream="", version=version,
                        status=PayloadStatus.ACCEPTED, job_data_available=available)
                for i, available in enumerate(availability, 1)
            ],
        )

    def test_valid_empty_results_are_not_gaps(self):
        assert rc.coverage_gaps([self._stream("4.19", True, True)]) == []

    def test_partial_failure(self):
        assert rc.coverage_gaps([self._stream("4.19", True, False, True)]) == [
            "Job results unavailable for 1 of 3 payloads in 4.19: 4.19-tag2",
        ]

    def test_total_failure_and_empty_streams(self):
        gaps = rc.coverage_gaps([
            self._stream("4.19", False),
            self._stream("4.20"),
            self._stream("4.21", False, False),
        ])
        assert gaps == [
            "No terminal payload data for 4.20",
            "Job results unavailable for 1 of 1 payload in 4.19: 4.19-tag1",
            "Job results unavailable for 2 of 2 payloads in 4.21: 4.21-tag1, 4.21-tag2",
        ]
