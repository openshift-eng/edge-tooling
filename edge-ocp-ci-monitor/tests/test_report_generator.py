"""Tests for report context, dashboard rendering, and JSON exports."""

import json

import pytest
from edge_ocp_ci_monitor.analysis_cards import _safe_urls
from edge_ocp_ci_monitor.models import (
    ComponentRegression,
    DeepAnalysis,
    EscalationRisk,
    JobResult,
    JobRun,
    JobType,
    MonitorReport,
    Payload,
    PayloadStatus,
    PreviousAttempt,
    Regression,
    StreamReport,
    SuggestedBug,
    TimingReport,
    TimingRun,
)
from edge_ocp_ci_monitor.report import generate_html, generate_json
from edge_ocp_ci_monitor.report_context import _build_template_context, _extract_date


class TestExtractDate:
    def test_standard_tag(self):
        assert _extract_date("4.19.0-0.nightly-2026-03-25-085944") == "2026-03-25 08:59:44"

    def test_no_match(self):
        assert _extract_date("random-string") == ""

    def test_partial_match(self):
        assert _extract_date("2026-03-25") == ""


class TestSafeUrls:
    def test_allows_https(self):
        urls = ["https://github.com/org/repo/pull/1"]
        assert _safe_urls(urls) == urls

    def test_blocks_javascript(self):
        urls = ["javascript:alert(1)"]
        assert _safe_urls(urls) == []

    def test_blocks_http(self):
        urls = ["http://example.com"]
        assert _safe_urls(urls) == []

    def test_blocks_empty_netloc(self):
        urls = ["https://"]
        assert _safe_urls(urls) == []

    def test_mixed(self):
        urls = [
            "https://github.com/pr/1",
            "javascript:void(0)",
            "https://bugzilla.redhat.com/123",
        ]
        assert _safe_urls(urls) == [
            "https://github.com/pr/1",
            "https://bugzilla.redhat.com/123",
        ]


class TestBuildTemplateContext:
    def test_basic_context(self, sample_report):
        ctx = _build_template_context(sample_report)
        assert ctx["report"] is sample_report
        assert len(ctx["all_failing"]) == 1
        assert "4.19" in ctx["versions"]
        assert "SNO" in ctx["topologies"]

    def test_blocking_sorted_first(self):
        blocking = JobRun("b", "url", JobResult.FAILURE, JobType.BLOCKING, "SNO")
        informing = JobRun("i", "url", JobResult.FAILURE, JobType.INFORMING, "SNO")
        payload = Payload("t", "s", "4.19", PayloadStatus.REJECTED, jobs=[informing, blocking])
        stream = StreamReport("s", "4.19", payloads=[payload])
        report = MonitorReport(generated_at="now", streams=[stream])

        ctx = _build_template_context(report)
        assert ctx["all_failing"][0]["job"].job_type == JobType.BLOCKING

    def test_empty_report(self):
        report = MonitorReport(generated_at="now")
        ctx = _build_template_context(report)
        assert ctx["all_failing"] == []
        assert ctx["versions"] == []
        assert ctx["topologies"] == []
        assert ctx["affected_topologies"] == []

    @pytest.mark.parametrize("payload_topology,sippy_topologies,expected", [
        ("SNO", ["TNF"], ["SNO", "TNF"]),
        (None, ["TNF"], ["TNF"]),
        ("SNO", ["SNO", "", "TNF"], ["SNO", "TNF"]),
    ])
    def test_affected_topologies_include_sippy_without_changing_failure_filters(
        self, payload_topology, sippy_topologies, expected,
    ):
        jobs = [JobRun("payload-job", "https://prow/1", JobResult.FAILURE,
                       JobType.BLOCKING, payload_topology)] if payload_topology else []
        payload = Payload("t", "s", "5.1", PayloadStatus.REJECTED, jobs=jobs)
        regressions = [Regression(f"sippy-job-{i}", str(i), "", "", 80, 0,
                                  topology=topology, current_runs=3)
                       for i, topology in enumerate(sippy_topologies)]
        report = MonitorReport(streams=[StreamReport("s", "5.1", payloads=[payload],
                                                     regressions=regressions)])
        context = _build_template_context(report)
        assert context["affected_topologies"] == expected
        assert context["topologies"] == ([payload_topology] if payload_topology else [])
        html = generate_html(report)
        badges = html.split('<div class="fs-situation-topos">')[1].split('</div>')[0]
        for topology in expected:
            assert badges.count(f'>{topology}</span>') == 1
        for topology in set(sippy_topologies) - {payload_topology, ""}:
            assert f'data-group="topology" data-value="{topology}"' not in html

    def test_regressions_sorted_by_relative_change(self):
        r1 = Regression("t1", "id1", "c1", "", basis_pass_rate=100, sample_pass_rate=60, version="4.19")
        r2 = Regression("t2", "id2", "c2", "", basis_pass_rate=40, sample_pass_rate=20, version="4.19")
        stream = StreamReport("s", "4.19", regressions=[r1, r2])
        report = MonitorReport(generated_at="now", streams=[stream])

        ctx = _build_template_context(report)
        # r2 has a larger relative drop (50% vs 40%) despite a smaller point drop.
        assert ctx["all_regressions"][0].test_name == "t2"


class TestFailureCountsContext:
    def test_context_includes_failure_counts(self):
        job = JobRun("j", "url", JobResult.FAILURE, JobType.BLOCKING, "SNO")
        payload = Payload("t", "s", "4.19", PayloadStatus.REJECTED, jobs=[job])
        stream = StreamReport("s", "4.19", payloads=[payload])
        report = MonitorReport(
            generated_at="now",
            streams=[stream],
            failure_counts={"j": 3, "k": 1},
        )
        ctx = _build_template_context(report)
        assert ctx["failure_counts"] == {"j": 3, "k": 1}
        assert ctx["recurring_threshold"] == 2
        assert ctx["persistent_threshold"] == 3

class TestGenerateHtml:
    def test_generates_html(self, sample_report):
        html = generate_html(sample_report)
        assert "Edge OCP CI Monitor" in html
        assert "4.19" in html

    def test_writes_to_file(self, sample_report, tmp_path):
        out = tmp_path / "report.html"
        generate_html(sample_report, out)
        assert out.exists()
        content = out.read_text()
        assert "Edge OCP CI Monitor" in content

    def test_creates_parent_dirs(self, sample_report, tmp_path):
        out = tmp_path / "sub" / "dir" / "report.html"
        generate_html(sample_report, out)
        assert out.exists()

    def test_theme_toggle_present(self, sample_report):
        """The dashboard ships a theme toggle button, a no-flash bootstrap
        script that honors localStorage + system preference, and a light
        palette so the toggle has something to switch to."""
        html = generate_html(sample_report)
        # Toggle control in the header
        assert 'id="theme-toggle"' in html
        # No-flash bootstrap: resolve theme before body renders
        assert "localStorage.getItem('theme')" in html
        assert "prefers-color-scheme: dark" in html
        # Light palette exists to switch into
        assert '[data-theme="light"]' in html


class TestGenerateJson:
    def test_generates_json(self, sample_report, tmp_path):
        out = tmp_path / "report.json"
        generate_json(sample_report, out)
        assert out.exists()

        data = json.loads(out.read_text())
        assert data["generated_at"] == "2026-03-25 12:00 UTC"
        assert len(data["streams"]) == 1
        assert data["streams"][0]["version"] == "4.19"

    def test_json_contains_jobs(self, sample_report, tmp_path):
        out = tmp_path / "report.json"
        generate_json(sample_report, out)
        data = json.loads(out.read_text())

        payloads = data["streams"][0]["payloads"]
        assert len(payloads) == 1
        jobs = payloads[0]["edge_jobs"]
        assert len(jobs) == 2

    def test_json_with_deep_analysis(self, tmp_path):
        da = DeepAnalysis(root_cause="DNS", failure_type="Infra",
                          impact="All", recommendation="Fix DNS",
                          suspect_prs=["https://github.com/pr/1"])
        job = JobRun("j", "url", JobResult.FAILURE, JobType.BLOCKING,
                     "SNO", deep_analysis=da)
        payload = Payload("t", "s", "4.19", PayloadStatus.REJECTED, jobs=[job])
        stream = StreamReport("s", "4.19", payloads=[payload])
        report = MonitorReport(generated_at="now", streams=[stream])

        out = tmp_path / "report.json"
        generate_json(report, out)
        data = json.loads(out.read_text())

        job_data = data["streams"][0]["payloads"][0]["edge_jobs"][0]
        assert job_data["deep_analysis"]["root_cause"] == "DNS"

    def test_json_with_suggested_bugs(self, tmp_path):
        bug = SuggestedBug(title="Bug", description="desc",
                           job_name="j", topology="SNO",
                           versions=["4.19"], failing_tests=["t1"])
        report = MonitorReport(generated_at="now", suggested_bugs=[bug])

        out = tmp_path / "report.json"
        generate_json(report, out)
        data = json.loads(out.read_text())

        assert len(data["suggested_bugs"]) == 1
        assert data["suggested_bugs"][0]["title"] == "Bug"


class TestCrComparisonsContext:
    def test_context_includes_cr_comparisons(self):
        cr_sno = ComponentRegression(
            component="c1", test_name="t1", test_suite="s",
            test_id="id1", capability="", version="4.22",
            comparison="SNO",
        )
        cr_tnf = ComponentRegression(
            component="c2", test_name="t2", test_suite="s",
            test_id="id2", capability="", version="4.22",
            comparison="TNF",
        )
        report = MonitorReport(
            generated_at="now",
            streams=[],
            component_regressions=[cr_sno, cr_tnf],
        )
        ctx = _build_template_context(report)
        assert ctx["cr_comparisons"] == ["SNO", "TNF"]


class TestEscalationRisksContext:
    def test_context_includes_escalation_risks(self):
        er = EscalationRisk(
            job_name="j1", topology="SNO", version="4.19",
            consecutive_failures=3, prow_url="https://prow/j1",
        )
        job = JobRun("j1", "url", JobResult.FAILURE, JobType.INFORMING, "SNO")
        payload = Payload("t", "s", "4.19", PayloadStatus.REJECTED, jobs=[job])
        stream = StreamReport("s", "4.19", payloads=[payload])
        report = MonitorReport(
            generated_at="now",
            streams=[stream],
            escalation_risks=[er],
        )
        ctx = _build_template_context(report)
        assert ctx["escalation_risks"] == [er]
        assert "j1" in ctx["escalation_risk_jobs"]


class TestCrossTopologyContext:
    def test_context_includes_cross_topology(self):
        job = JobRun("j1", "url", JobResult.FAILURE, JobType.BLOCKING, "SNO")
        payload = Payload("t", "s", "4.19", PayloadStatus.REJECTED, jobs=[job])
        stream = StreamReport("s", "4.19", payloads=[payload])
        report = MonitorReport(
            generated_at="now",
            streams=[stream],
            cross_topology={"j1": ["TNA"]},
        )
        ctx = _build_template_context(report)
        assert ctx["cross_topology"] == {"j1": ["TNA"]}


class TestRetriedSuccessesContext:
    def test_retried_success_in_context(self):
        pa = PreviousAttempt(prow_url="https://prow/1", result=JobResult.FAILURE)
        job = JobRun("j1", "https://prow/2", JobResult.SUCCESS, JobType.BLOCKING,
                     "SNO", retries=1, previous_attempts=[pa])
        payload = Payload("t", "s", "4.19", PayloadStatus.ACCEPTED, jobs=[job])
        stream = StreamReport("s", "4.19", payloads=[payload])
        report = MonitorReport(generated_at="now", streams=[stream])

        ctx = _build_template_context(report)
        assert len(ctx["retried_successes"]) == 1
        assert ctx["retried_successes"][0]["job"].name == "j1"
        assert ctx["retried_successes"][0]["version"] == "4.19"

    def test_retried_success_not_in_all_failing(self):
        pa = PreviousAttempt(prow_url="https://prow/1", result=JobResult.FAILURE)
        job = JobRun("j1", "https://prow/2", JobResult.SUCCESS, JobType.BLOCKING,
                     "SNO", retries=1, previous_attempts=[pa])
        payload = Payload("t", "s", "4.19", PayloadStatus.ACCEPTED, jobs=[job])
        stream = StreamReport("s", "4.19", payloads=[payload])
        report = MonitorReport(generated_at="now", streams=[stream])

        ctx = _build_template_context(report)
        assert ctx["all_failing"] == []

    def test_no_retried_success_when_no_retries(self):
        job = JobRun("j1", "url", JobResult.SUCCESS, JobType.BLOCKING, "SNO")
        payload = Payload("t", "s", "4.19", PayloadStatus.ACCEPTED, jobs=[job])
        stream = StreamReport("s", "4.19", payloads=[payload])
        report = MonitorReport(generated_at="now", streams=[stream])

        ctx = _build_template_context(report)
        assert ctx["retried_successes"] == []

    def test_retried_failure_not_in_retried_successes(self):
        pa = PreviousAttempt(prow_url="https://prow/1", result=JobResult.FAILURE)
        job = JobRun("j1", "https://prow/2", JobResult.FAILURE, JobType.BLOCKING,
                     "SNO", retries=1, previous_attempts=[pa])
        payload = Payload("t", "s", "4.19", PayloadStatus.REJECTED, jobs=[job])
        stream = StreamReport("s", "4.19", payloads=[payload])
        report = MonitorReport(generated_at="now", streams=[stream])

        ctx = _build_template_context(report)
        assert ctx["retried_successes"] == []
        assert len(ctx["all_failing"]) == 1

    def test_retried_success_deduped_across_payloads(self):
        pa = PreviousAttempt(prow_url="https://prow/1", result=JobResult.FAILURE)
        job1 = JobRun("j1", "https://prow/2", JobResult.SUCCESS, JobType.BLOCKING,
                      "SNO", retries=1, previous_attempts=[pa])
        job2 = JobRun("j1", "https://prow/3", JobResult.SUCCESS, JobType.BLOCKING,
                      "SNO", retries=1, previous_attempts=[pa])
        p1 = Payload("t1", "s", "4.19", PayloadStatus.ACCEPTED, jobs=[job1])
        p2 = Payload("t2", "s", "4.19", PayloadStatus.ACCEPTED, jobs=[job2])
        stream = StreamReport("s", "4.19", payloads=[p1, p2])
        report = MonitorReport(generated_at="now", streams=[stream])

        ctx = _build_template_context(report)
        assert len(ctx["retried_successes"]) == 1


class TestRetryJsonRoundTrip:
    def test_json_contains_retry_fields(self, tmp_path):
        pa = PreviousAttempt(prow_url="https://prow/1", result=JobResult.FAILURE)
        job = JobRun("j", "https://prow/2", JobResult.SUCCESS, JobType.BLOCKING,
                     "SNO", retries=1, previous_attempts=[pa])
        payload = Payload("t", "s", "4.19", PayloadStatus.ACCEPTED, jobs=[job])
        stream = StreamReport("s", "4.19", payloads=[payload])
        report = MonitorReport(generated_at="now", streams=[stream])

        out = tmp_path / "report.json"
        generate_json(report, out)
        data = json.loads(out.read_text())

        job_data = data["streams"][0]["payloads"][0]["edge_jobs"][0]
        assert job_data["retries"] == 1
        assert len(job_data["previous_attempts"]) == 1
        assert job_data["previous_attempts"][0]["prow_url"] == "https://prow/1"
        assert job_data["previous_attempts"][0]["result"] == "F"


class TestTimingUnavailableContext:
    def test_false_when_timing_not_requested(self):
        report = MonitorReport(generated_at="now", skip_timing=True)
        ctx = _build_template_context(report)
        assert ctx["timing_unavailable"] is False

    def test_false_when_timing_succeeded(self):
        report = MonitorReport(
            generated_at="now",
            skip_timing=False,
            timing_report=TimingReport(
                last_updated="2026-07-15T07:00:00Z",
                runs={"1": TimingRun(
                    "job1", "TNA", "4.22", "2026-07-15T06:00:00Z",
                    3600, "S", "install",
                )},
            ),
        )
        ctx = _build_template_context(report)
        assert ctx["timing_unavailable"] is False

    def test_true_when_timing_report_is_none(self):
        report = MonitorReport(
            generated_at="now",
            skip_timing=False,
            timing_report=None,
        )
        ctx = _build_template_context(report)
        assert ctx["timing_unavailable"] is True

    def test_true_when_timing_report_has_no_runs(self):
        report = MonitorReport(
            generated_at="now",
            skip_timing=False,
            timing_report=TimingReport(runs={}),
        )
        ctx = _build_template_context(report)
        assert ctx["timing_unavailable"] is True

    def test_banner_in_html_when_unavailable(self):
        report = MonitorReport(
            generated_at="now",
            skip_timing=False,
            timing_report=None,
            data_errors=["Timing: Connection timed out"],
        )
        html = generate_html(report)
        assert "Timing insights unavailable" in html
        assert "Connection timed out" in html

    def test_no_banner_in_html_when_timing_succeeded(self):
        report = MonitorReport(
            generated_at="now",
            skip_timing=False,
            timing_report=TimingReport(
                last_updated="2026-07-15T07:00:00Z",
                runs={"1": TimingRun(
                    "job1", "TNA", "4.22", "2026-07-15T06:00:00Z",
                    3600, "S", "install",
                )},
            ),
        )
        html = generate_html(report)
        assert "Timing insights unavailable" not in html


class TestStreamViewsContext:
    def test_stream_views_populated(self):
        b_job = JobRun("b1", "url", JobResult.FAILURE, JobType.BLOCKING, "SNO")
        i_job = JobRun("i1", "url", JobResult.FAILURE, JobType.INFORMING, "TNA")
        p1 = Payload("t1", "s", "4.19", PayloadStatus.REJECTED, jobs=[b_job])
        p2 = Payload("t2", "s", "4.19", PayloadStatus.ACCEPTED, jobs=[i_job])
        stream = StreamReport("s", "4.19", payloads=[p1, p2])
        report = MonitorReport(generated_at="now", streams=[stream])

        ctx = _build_template_context(report)
        assert len(ctx["stream_views"]) == 1
        sv = ctx["stream_views"][0]
        assert sv["stream"] is stream
        assert sv["affected_topologies"] == ["SNO", "TNA"]
        assert isinstance(sv["recent_fails"], float)
        assert isinstance(sv["older_fails"], float)
        assert isinstance(sv["trend_signal"], int)

    def test_equal_rate_across_uneven_split_is_stable(self):
        """5 payloads (newest-first) each fail the same blocking job once.
        The 2-vs-3 recent/older split must not skew a flat failure rate
        into a false 'improving' signal."""
        payloads = [
            Payload(f"t{i}", "s", "4.22", PayloadStatus.REJECTED,
                    jobs=[JobRun("b1", "url", JobResult.FAILURE, JobType.BLOCKING, "SNO")])
            for i in range(5)
        ]
        stream = StreamReport("s", "4.22", payloads=payloads)
        report = MonitorReport(generated_at="now", streams=[stream])

        ctx = _build_template_context(report)
        sv = ctx["stream_views"][0]
        assert sv["recent_fails"] == sv["older_fails"]
        assert sv["trend_signal"] >= 2

    def test_single_informing_failure_below_trend_signal_threshold(self):
        """A lone informing-job failure shouldn't register enough signal
        to justify a directional (worsening/improving) trend arrow."""
        payloads = [
            Payload("t0", "s", "4.23", PayloadStatus.ACCEPTED,
                    jobs=[JobRun("i1", "url", JobResult.FAILURE, JobType.INFORMING, "TNA")]),
        ] + [
            Payload(f"t{i}", "s", "4.23", PayloadStatus.ACCEPTED, jobs=[])
            for i in range(1, 5)
        ]
        stream = StreamReport("s", "4.23", payloads=payloads)
        report = MonitorReport(generated_at="now", streams=[stream])

        ctx = _build_template_context(report)
        sv = ctx["stream_views"][0]
        assert sv["trend_signal"] < 2

    def test_empty_payloads_no_zero_division(self):
        """A stream with no payloads yet (e.g. no terminal tags) must not
        raise ZeroDivisionError computing the trend rates."""
        stream = StreamReport("s", "4.19", payloads=[])
        report = MonitorReport(generated_at="now", streams=[stream])

        ctx = _build_template_context(report)
        sv = ctx["stream_views"][0]
        assert sv["recent_fails"] == 0.0
        assert sv["older_fails"] == 0.0
        assert sv["trend_signal"] == 0

    def test_mid_never_zero_for_single_payload(self):
        """A single-payload stream must not divide by zero computing the
        recent-half rate."""
        p = Payload("t0", "s", "4.19", PayloadStatus.ACCEPTED,
                    jobs=[JobRun("b1", "url", JobResult.FAILURE, JobType.BLOCKING, "SNO")])
        stream = StreamReport("s", "4.19", payloads=[p])
        report = MonitorReport(generated_at="now", streams=[stream])

        ctx = _build_template_context(report)
        sv = ctx["stream_views"][0]
        assert sv["recent_fails"] == 3.0
        assert sv["older_fails"] == 0.0

    def test_blocking_and_informing_counts(self):
        b_job = JobRun("b1", "url", JobResult.FAILURE, JobType.BLOCKING, "SNO")
        b_job2 = JobRun("b1", "url2", JobResult.FAILURE, JobType.BLOCKING, "SNO")
        i_job = JobRun("i1", "url", JobResult.FAILURE, JobType.INFORMING, "TNA")
        p = Payload("t", "s", "4.19", PayloadStatus.REJECTED, jobs=[b_job, b_job2, i_job])
        stream = StreamReport("s", "4.19", payloads=[p])
        report = MonitorReport(generated_at="now", streams=[stream])

        ctx = _build_template_context(report)
        assert ctx["blocking_failures"] == 2
        assert ctx["informing_failures"] == 1
        assert len(ctx["blocking_jobs_list"]) == 1
        assert ctx["blocking_jobs_list"][0]["job"].name == "b1"

    def test_total_and_rejected_payloads(self):
        p1 = Payload("t1", "s", "4.19", PayloadStatus.REJECTED)
        p2 = Payload("t2", "s", "4.19", PayloadStatus.ACCEPTED)
        p3 = Payload("t3", "s2", "4.20", PayloadStatus.REJECTED)
        s1 = StreamReport("s", "4.19", payloads=[p1, p2])
        s2 = StreamReport("s2", "4.20", payloads=[p3])
        report = MonitorReport(generated_at="now", streams=[s1, s2])

        ctx = _build_template_context(report)
        assert ctx["total_payloads"] == 3
        assert ctx["rejected_payloads"] == 2


class TestReleaseControllerCoverage:
    """Unavailable job results must never render as passing payloads."""

    @staticmethod
    def _report(*payloads, extra_streams=()):
        return MonitorReport(generated_at="now", streams=[
            StreamReport("s", "4.19", payloads=list(payloads)), *extra_streams,
        ])

    @staticmethod
    def _payload(tag, *jobs, available=True, status=PayloadStatus.ACCEPTED):
        return Payload(tag, "s", "4.19", status, jobs=list(jobs), job_data_available=available)

    def test_valid_empty_results_are_healthy(self):
        report = self._report(self._payload("t1"), self._payload("t2"))
        ctx = _build_template_context(report)
        assert ctx["stream_views"][0]["status"] == "healthy"
        assert ctx["payload_data_available"] is True
        assert ctx["payload_data_incomplete"] is False
        assert ctx["payload_coverage_note"] == ""
        html = generate_html(report)
        assert "All edge jobs are passing across all monitored payloads" in html
        assert "No blocking failures found" in html
        assert "timeline-dot edge-unavailable" not in html
        assert "Payload coverage is incomplete" not in html
        assert "job results unavailable" not in html.lower()

    def test_partial_failure_is_incomplete(self):
        report = self._report(self._payload("t1", available=False), self._payload("t2"))
        ctx = _build_template_context(report)
        view = ctx["stream_views"][0]
        assert (view["status"], view["unavailable_count"]) == ("incomplete", 1)
        assert ctx["payload_data_available"] is True
        assert ctx["payload_data_incomplete"] is True
        assert "job results are unavailable for 1 payload" in ctx["payload_coverage_note"]
        html = generate_html(report)
        assert 'class="health-status incomplete"' in html
        assert "Job results unavailable for 1 of 2 payloads" in html
        assert "timeline-dot edge-unavailable" in html
        assert "&#9675;</span> job results unavailable" in html
        assert "No failing edge jobs found in available payload data." in html
        assert "Payload data incomplete" in html
        assert "All edge jobs are passing across all monitored payloads" not in html
        assert "No blocking failures found" not in html

    def test_total_failure_is_unavailable(self):
        report = self._report(
            self._payload("t1", available=False, status=PayloadStatus.REJECTED),
            self._payload("t2", available=False),
        )
        ctx = _build_template_context(report)
        assert ctx["stream_views"][0]["status"] == "unavailable"
        assert ctx["payload_data_available"] is False
        html = generate_html(report)
        assert 'class="health-status unavailable"' in html
        assert 'title="No job results collected"' in html
        assert "Payload data unavailable" in html
        assert "No failing edge jobs found across monitored payloads." not in html
        assert "Rejected for non-edge reasons" not in html
        assert "All edge jobs passing" not in html
        assert "All edge jobs are passing across all monitored payloads" not in html
        assert "No blocking failures found" not in html

    def test_no_streams_are_unavailable(self):
        report = MonitorReport(generated_at="now", streams=[])
        ctx = _build_template_context(report)
        assert ctx["payload_data_incomplete"] is True
        assert ctx["payload_coverage_note"] == (
            "Payload data is unavailable, so edge job results were not checked."
        )
        html = generate_html(report)
        assert "Payload data unavailable" in html
        assert "All edge jobs are passing across all monitored payloads" not in html

    def test_release_without_payloads_is_unavailable(self):
        report = MonitorReport(generated_at="now", streams=[StreamReport("s", "4.19")])
        ctx = _build_template_context(report)
        assert ctx["payload_coverage_note"] == (
            "Payload coverage is incomplete: payload data is unavailable for 4.19. Counts and statuses "
            "include only collected job results; unavailable results are not counted as passing."
        )
        html = generate_html(report)
        assert 'class="health-status unavailable"' in html
        assert 'title="No job results collected"' in html
        assert "All edge jobs are passing across all monitored payloads" not in html
        # No payload dot is drawn, so the legend does not describe one.
        assert "&#9675;</span> job results unavailable" not in html

    def test_coverage_note_combines_payload_and_release_gaps(self):
        report = self._report(
            self._payload("t1", available=False), self._payload("t2", available=False),
            extra_streams=[StreamReport("s2", "4.20")],
        )
        assert _build_template_context(report)["payload_coverage_note"] == (
            "Payload coverage is incomplete: job results are unavailable for 2 payloads and payload "
            "data is unavailable for 4.20. Counts and statuses include only collected job results; "
            "unavailable results are not counted as passing."
        )

    def test_failures_stay_visible_when_other_payloads_are_unavailable(self):
        failing = JobRun("b1", "https://prow/1", JobResult.FAILURE, JobType.BLOCKING, "SNO")
        report = self._report(
            self._payload("t1", failing, status=PayloadStatus.REJECTED),
            self._payload("t2", available=False),
        )
        ctx = _build_template_context(report)
        assert ctx["stream_views"][0]["status"] == "critical"
        assert ctx["blocking_failures"] == 1
        assert ctx["payload_data_incomplete"] is True
        html = generate_html(report)
        assert 'class="health-status critical clickable"' in html
        assert "Payload coverage is incomplete" in html

    def test_status_tooltip_counts_payloads(self):
        html = generate_html(self._report(self._payload("t1", available=False)))
        assert 'title="Job results unavailable for 1 of 1 payload"' in html

    def test_trend_ignores_unavailable_payloads(self):
        failing = JobRun("b1", "https://prow/1", JobResult.FAILURE, JobType.BLOCKING, "SNO")
        # Newest payloads lack job data; they must not read as an improvement.
        report = self._report(
            self._payload("t1", available=False),
            self._payload("t2", available=False),
            self._payload("t3", failing),
            self._payload("t4", failing),
        )
        view = _build_template_context(report)["stream_views"][0]
        assert view["recent_fails"] == view["older_fails"] == 3.0

def _trend_cell(html):
    """Return the first release row's Trend cell markup."""
    return html.split('<div class="health-trend">', 1)[1].split("</div>", 1)[0]


class TestTrendComparison:
    """A trend needs observed job results in both the recent and older halves."""

    @staticmethod
    def _payload(tag, failing=False, available=True):
        jobs = [JobRun("b1", "https://prow/1", JobResult.FAILURE, JobType.BLOCKING, "SNO")] if failing else []
        return Payload(tag, "s", "4.19", PayloadStatus.REJECTED, jobs=jobs, job_data_available=available)

    def _render(self, *payloads):
        report = MonitorReport(generated_at="now", streams=[StreamReport("s", "4.19", payloads=list(payloads))])
        return _build_template_context(report)["stream_views"][0], _trend_cell(generate_html(report))

    @pytest.mark.parametrize("payloads", [
        # One collected payload among unavailable ones: the older half has no observed results.
        lambda p: [p("t1", failing=True), p("t2", available=False), p("t3", available=False)],
        lambda p: [p("t1", available=False), p("t2", failing=True)],
        # A single-payload stream has no older half either.
        lambda p: [p("t1", failing=True)],
    ])
    def test_missing_comparison_group_is_insufficient_data(self, payloads):
        view, cell = self._render(*payloads(self._payload))
        assert view["trend_comparable"] is False
        assert "insufficient data" in cell
        for misleading in ("worsening", "improving", "stable", "&#9660;", "&#9650;", "0.0 older"):
            assert misleading not in cell

    @pytest.mark.parametrize("payloads,label,title", [
        # A real zero on an observed older payload still supports a worsening trend.
        (lambda p: [p("t1", failing=True), p("t2")], "worsening", "3.0 recent vs 0.0 older"),
        (lambda p: [p("t1"), p("t2", failing=True)], "improving", "0.0 recent vs 3.0 older"),
        (lambda p: [p("t1", failing=True), p("t2", failing=True)], "stable", "3.0 in each half"),
        # Unavailable payloads are skipped; both halves still have observed results.
        (lambda p: [p("t1", failing=True), p("t2", available=False), p("t3")], "worsening",
         "3.0 recent vs 0.0 older"),
    ])
    def test_observed_groups_keep_directional_trend(self, payloads, label, title):
        view, cell = self._render(*payloads(self._payload))
        assert view["trend_comparable"] is True
        assert f"trend-indicator {label}" in cell
        assert title in cell
        assert "insufficient data" not in cell

    def test_no_failures_keeps_existing_indicator(self):
        view, cell = self._render(self._payload("t1"), self._payload("t2", available=False))
        assert view["trend_comparable"] is False
        assert 'title="No failures in collected job results"' in cell
        assert "insufficient data" not in cell
