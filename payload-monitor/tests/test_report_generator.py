"""Tests for payload_monitor.report.generator."""

import json

import pytest

from payload_monitor.models import (
    AttemptAnalysis,
    ComponentRegression,
    DeepAnalysis,
    EscalationRisk,
    FailingTest,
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
from payload_monitor.report.generator import (
    _build_template_context,
    _extract_date,
    _load_json,
    _render_analysis_card,
    _safe_dataclass_init,
    _safe_urls,
    generate_html,
    generate_json,
    load_json,
    merge_analysis,
    patch_analysis_html,
)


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

class TestRenderAnalysisCard:
    def test_basic_card(self):
        da = {
            "root_cause": "DNS failure",
            "failure_type": "Infrastructure",
            "impact": "All SNO jobs affected",
            "suspect_prs": ["https://github.com/org/repo/pull/123"],
            "recommendation": "Check DNS config",
        }
        html = _render_analysis_card(da)
        assert "DNS failure" in html
        assert "Infrastructure" in html
        assert "https://github.com/org/repo/pull/123" in html
        assert "Check DNS config" in html
        assert "deep-analysis-card" in html

    def test_no_suspect_prs(self):
        da = {"root_cause": "x", "failure_type": "y", "impact": "z",
              "suspect_prs": [], "recommendation": "r"}
        html = _render_analysis_card(da)
        assert "Suspect PRs" not in html

    def test_html_escapes_content(self):
        da = {"root_cause": '<script>alert("xss")</script>',
              "failure_type": "", "impact": "", "suspect_prs": [],
              "recommendation": ""}
        html = _render_analysis_card(da)
        assert "<script>" not in html
        assert "&lt;script&gt;" in html

    def test_unsafe_urls_filtered(self):
        da = {"root_cause": "x", "failure_type": "y", "impact": "z",
              "suspect_prs": ["javascript:alert(1)", "https://github.com/pr/1"],
              "recommendation": "r"}
        html = _render_analysis_card(da)
        assert "javascript:" not in html
        assert "https://github.com/pr/1" in html

    def test_per_attempt_breakdown_when_different_root_causes(self):
        da = {
            "root_cause": "Multiple failures", "failure_type": "Mixed",
            "impact": "SNO", "suspect_prs": [], "recommendation": "investigate",
            "same_root_cause": False,
            "attempt_analyses": [
                {"prow_url": "https://prow/1", "root_cause": "DNS failure", "failure_type": "Infrastructure flake"},
                {"prow_url": "https://prow/2", "root_cause": "Test regression", "failure_type": "Test regression"},
            ],
        }
        html = _render_analysis_card(da)
        assert "Per-Attempt Breakdown" in html
        assert "Attempt #1" in html
        assert "DNS failure" in html
        assert "Attempt #2" in html
        assert "Test regression" in html

    def test_no_per_attempt_breakdown_when_same_root_cause(self):
        da = {
            "root_cause": "DNS failure", "failure_type": "Infrastructure flake",
            "impact": "SNO", "suspect_prs": [], "recommendation": "retry",
            "same_root_cause": True,
        }
        html = _render_analysis_card(da)
        assert "Per-Attempt Breakdown" not in html

    def test_no_per_attempt_breakdown_when_field_missing(self):
        da = {"root_cause": "x", "failure_type": "y", "impact": "z",
              "suspect_prs": [], "recommendation": "r"}
        html = _render_analysis_card(da)
        assert "Per-Attempt Breakdown" not in html

    def test_job_name_rendered_when_provided(self):
        da = {"root_cause": "x", "failure_type": "y", "impact": "z",
              "suspect_prs": [], "recommendation": "r"}
        html = _render_analysis_card(da, job_name="periodic-ci-openshift-tnf-e2e")
        assert "da-job-name" in html
        assert "periodic-ci-openshift-tnf-e2e" in html

    def test_no_job_name_div_when_not_provided(self):
        da = {"root_cause": "x", "failure_type": "y", "impact": "z",
              "suspect_prs": [], "recommendation": "r"}
        html = _render_analysis_card(da)
        assert "da-job-name" not in html


class TestGenerateHtml:
    def test_generates_html(self, sample_report):
        html = generate_html(sample_report)
        assert "Edge OCP Payload Monitor" in html
        assert "4.19" in html

    def test_writes_to_file(self, sample_report, tmp_path):
        out = tmp_path / "report.html"
        generate_html(sample_report, out)
        assert out.exists()
        content = out.read_text()
        assert "Edge OCP Payload Monitor" in content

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


class TestLoadJson:
    def test_round_trip(self, sample_report, tmp_path):
        out = tmp_path / "report.json"
        generate_json(sample_report, out)
        loaded = load_json(out)

        assert loaded.generated_at == sample_report.generated_at
        assert len(loaded.streams) == 1
        assert loaded.streams[0].version == "4.19"
        assert len(loaded.streams[0].payloads) == 1

        payload = loaded.streams[0].payloads[0]
        assert payload.tag == sample_report.streams[0].payloads[0].tag
        assert payload.status == PayloadStatus.REJECTED

    def test_loads_deep_analysis(self, tmp_path):
        da = DeepAnalysis(root_cause="DNS", failure_type="Infra",
                          impact="All", recommendation="Fix",
                          suspect_prs=["https://github.com/pr/1"])
        job = JobRun("j", "url", JobResult.FAILURE, JobType.BLOCKING,
                     "SNO", deep_analysis=da)
        payload = Payload("t", "s", "4.19", PayloadStatus.REJECTED, jobs=[job])
        report = MonitorReport(
            generated_at="now",
            streams=[StreamReport("s", "4.19", payloads=[payload])],
        )

        out = tmp_path / "report.json"
        generate_json(report, out)
        loaded = load_json(out)

        loaded_da = loaded.streams[0].payloads[0].jobs[0].deep_analysis
        assert loaded_da is not None
        assert loaded_da.root_cause == "DNS"
        assert loaded_da.suspect_prs == ["https://github.com/pr/1"]

    def test_loads_deep_analysis_with_attempt_analyses(self, tmp_path):
        da = DeepAnalysis(
            root_cause="Multiple causes", failure_type="Mixed",
            impact="All", recommendation="Investigate",
            same_root_cause=False,
            attempt_analyses=[
                AttemptAnalysis(prow_url="https://prow/1", root_cause="DNS", failure_type="Infra"),
                AttemptAnalysis(prow_url="https://prow/2", root_cause="OOM", failure_type="Platform issue"),
            ],
        )
        job = JobRun("j", "url", JobResult.FAILURE, JobType.BLOCKING, "SNO", deep_analysis=da)
        payload = Payload("t", "s", "4.19", PayloadStatus.REJECTED, jobs=[job])
        report = MonitorReport(
            generated_at="now",
            streams=[StreamReport("s", "4.19", payloads=[payload])],
        )

        out = tmp_path / "report.json"
        generate_json(report, out)
        loaded = load_json(out)

        loaded_da = loaded.streams[0].payloads[0].jobs[0].deep_analysis
        assert loaded_da.same_root_cause is False
        assert len(loaded_da.attempt_analyses) == 2
        assert loaded_da.attempt_analyses[0].root_cause == "DNS"
        assert loaded_da.attempt_analyses[1].prow_url == "https://prow/2"

    def test_loads_deep_analysis_backward_compat(self, tmp_path):
        """Old JSON without same_root_cause/attempt_analyses loads with defaults."""
        da = DeepAnalysis(root_cause="DNS", failure_type="Infra",
                          impact="All", recommendation="Fix")
        job = JobRun("j", "url", JobResult.FAILURE, JobType.BLOCKING, "SNO", deep_analysis=da)
        payload = Payload("t", "s", "4.19", PayloadStatus.REJECTED, jobs=[job])
        report = MonitorReport(
            generated_at="now",
            streams=[StreamReport("s", "4.19", payloads=[payload])],
        )

        out = tmp_path / "report.json"
        generate_json(report, out)

        # Simulate old JSON by stripping new fields
        data = json.loads(out.read_text())
        da_data = data["streams"][0]["payloads"][0]["edge_jobs"][0]["deep_analysis"]
        da_data.pop("same_root_cause", None)
        da_data.pop("attempt_analyses", None)
        out.write_text(json.dumps(data))

        loaded = load_json(out)
        loaded_da = loaded.streams[0].payloads[0].jobs[0].deep_analysis
        assert loaded_da.same_root_cause is True
        assert loaded_da.attempt_analyses == []

    def test_loads_regressions(self, tmp_path):
        reg = Regression(
            test_name="test1", test_id="id1", component="c1",
            capability="cap1", basis_pass_rate=90.0, sample_pass_rate=50.0,
            version="4.19", topology="SNO", current_runs=10,
        )
        stream = StreamReport("s", "4.19", regressions=[reg])
        report = MonitorReport(generated_at="now", streams=[stream])

        out = tmp_path / "report.json"
        generate_json(report, out)
        loaded = load_json(out)

        loaded_reg = loaded.streams[0].regressions[0]
        assert loaded_reg.test_name == "test1"
        assert loaded_reg.basis_pass_rate == 90.0
        assert loaded_reg.sample_pass_rate == 50.0

    def test_loads_suggested_bugs(self, tmp_path):
        bug = SuggestedBug(title="Bug", description="desc",
                           job_name="j", topology="SNO",
                           versions=["4.19"], failing_tests=["t1"])
        report = MonitorReport(generated_at="now", suggested_bugs=[bug])

        out = tmp_path / "report.json"
        generate_json(report, out)
        loaded = load_json(out)

        assert len(loaded.suggested_bugs) == 1
        assert loaded.suggested_bugs[0].title == "Bug"

    def test_loads_component_regressions(self, tmp_path):
        cr = ComponentRegression(
            component="c1", test_name="t1", test_suite="s1",
            test_id="id1", capability="cap", version="4.19",
            sample_pass_rate=25.0, base_pass_rate=95.0,
        )
        report = MonitorReport(generated_at="now", component_regressions=[cr])

        out = tmp_path / "report.json"
        generate_json(report, out)
        loaded = load_json(out)

        assert len(loaded.component_regressions) == 1
        assert loaded.component_regressions[0].component == "c1"

    def test_filters_unsafe_urls_on_load(self, tmp_path):
        da_data = {
            "root_cause": "x", "failure_type": "y", "impact": "z",
            "suspect_prs": ["javascript:alert(1)", "https://github.com/pr/1"],
            "recommendation": "r",
        }
        data = {
            "generated_at": "now",
            "streams": [{
                "stream": "s", "version": "4.19",
                "payloads": [{
                    "tag": "t", "status": "Rejected", "url": "",
                    "edge_jobs": [{
                        "name": "j", "result": "F", "job_type": "blocking",
                        "topology": "SNO", "prow_url": "url",
                        "error_summary": "", "failing_tests": [],
                        "deep_analysis": da_data,
                    }],
                }],
                "regressions": [],
            }],
            "suggested_bugs": [],
            "component_regressions": [],
        }
        json_path = tmp_path / "report.json"
        json_path.write_text(json.dumps(data))

        loaded = load_json(json_path)
        prs = loaded.streams[0].payloads[0].jobs[0].deep_analysis.suspect_prs
        assert prs == ["https://github.com/pr/1"]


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


class TestSuggestedBugsContext:
    def test_context_includes_suggested_bugs_by_job(self):
        suggested = SuggestedBug(
            title="Bug", description="desc", job_name="j2",
            topology="SNO", versions=["4.19"],
            create_url="https://issues.redhat.com/create",
        )
        job = JobRun("j2", "url", JobResult.FAILURE, JobType.BLOCKING, "SNO")
        payload = Payload("t", "s", "4.19", PayloadStatus.REJECTED, jobs=[job])
        stream = StreamReport("s", "4.19", payloads=[payload])
        report = MonitorReport(
            generated_at="now",
            streams=[stream],
            suggested_bugs=[suggested],
        )
        ctx = _build_template_context(report)
        assert "suggested_bugs_by_job" in ctx
        assert ctx["suggested_bugs_by_job"]["j2"] is suggested


class TestJsonRoundTripNewFields:
    def test_failure_counts_round_trip(self, tmp_path):
        report = MonitorReport(
            generated_at="now",
            failure_counts={"j1": 3, "j2": 1},
        )
        out = tmp_path / "report.json"
        generate_json(report, out)
        loaded = load_json(out)
        assert loaded.failure_counts == {"j1": 3, "j2": 1}

    def test_escalation_risks_round_trip(self, tmp_path):
        er = EscalationRisk(
            job_name="j1", topology="SNO", version="4.19",
            consecutive_failures=3, prow_url="https://prow/j1",
            triage_url="https://sippy.dptools.openshift.org/sippy-ng/jobs/4.19/analysis?filters=x",
            failing_runs=[
                {"payload_tag": "t5", "prow_url": "https://prow/j1"},
                {"payload_tag": "t4", "prow_url": "https://prow/j1"},
                {"payload_tag": "t3", "prow_url": "https://prow/j1"},
            ],
        )
        report = MonitorReport(generated_at="now", escalation_risks=[er])
        out = tmp_path / "report.json"
        generate_json(report, out)
        loaded = load_json(out)
        assert len(loaded.escalation_risks) == 1
        assert loaded.escalation_risks[0].job_name == "j1"
        assert loaded.escalation_risks[0].consecutive_failures == 3
        assert loaded.escalation_risks[0].triage_url == er.triage_url
        assert loaded.escalation_risks[0].failing_runs == er.failing_runs

    def test_cross_topology_round_trip(self, tmp_path):
        report = MonitorReport(
            generated_at="now",
            cross_topology={"j1": ["TNA"], "j2": ["SNO", "TNF"]},
        )
        out = tmp_path / "report.json"
        generate_json(report, out)
        loaded = load_json(out)
        assert loaded.cross_topology == {"j1": ["TNA"], "j2": ["SNO", "TNF"]}

    def test_thresholds_round_trip(self, tmp_path):
        report = MonitorReport(
            generated_at="now",
            recurring_threshold=5,
            persistent_threshold=10,
        )
        out = tmp_path / "report.json"
        generate_json(report, out)
        loaded = load_json(out)
        assert loaded.recurring_threshold == 5
        assert loaded.persistent_threshold == 10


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
    def test_retries_round_trip(self, tmp_path):
        pa = PreviousAttempt(
            prow_url="https://prow/1",
            result=JobResult.FAILURE,
            failing_tests=[FailingTest(name="t1", error_message="err1")],
            error_summary="t1: err1",
        )
        job = JobRun("j", "https://prow/2", JobResult.FAILURE, JobType.BLOCKING,
                     "SNO", retries=1, previous_attempts=[pa])
        payload = Payload("t", "s", "4.19", PayloadStatus.REJECTED, jobs=[job])
        stream = StreamReport("s", "4.19", payloads=[payload])
        report = MonitorReport(generated_at="now", streams=[stream])

        out = tmp_path / "report.json"
        generate_json(report, out)
        loaded = load_json(out)

        loaded_job = loaded.streams[0].payloads[0].jobs[0]
        assert loaded_job.retries == 1
        assert len(loaded_job.previous_attempts) == 1
        loaded_pa = loaded_job.previous_attempts[0]
        assert loaded_pa.prow_url == "https://prow/1"
        assert loaded_pa.result == JobResult.FAILURE
        assert len(loaded_pa.failing_tests) == 1
        assert loaded_pa.failing_tests[0].name == "t1"
        assert loaded_pa.error_summary == "t1: err1"

    def test_no_retries_backward_compat(self, tmp_path):
        data = {
            "generated_at": "now",
            "streams": [{
                "stream": "s", "version": "4.19",
                "payloads": [{
                    "tag": "t", "status": "Rejected", "url": "",
                    "edge_jobs": [{
                        "name": "j", "result": "F", "job_type": "blocking",
                        "topology": "SNO", "prow_url": "url",
                        "error_summary": "", "failing_tests": [],
                    }],
                }],
                "regressions": [],
            }],
            "suggested_bugs": [],
            "component_regressions": [],
        }
        json_path = tmp_path / "report.json"
        json_path.write_text(json.dumps(data))

        loaded = load_json(json_path)
        job = loaded.streams[0].payloads[0].jobs[0]
        assert job.retries == 0
        assert job.previous_attempts == []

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


class TestSafeDataclassInit:
    def test_ignores_unknown_keys(self):
        result = _safe_dataclass_init(AttemptAnalysis, {
            "prow_url": "https://prow/1", "root_cause": "x",
            "unknown_field": "should be ignored",
        })
        assert result.prow_url == "https://prow/1"
        assert not hasattr(result, "unknown_field")

    def test_uses_defaults_for_missing_optional(self):
        result = _safe_dataclass_init(AttemptAnalysis, {
            "prow_url": "https://prow/1",
        })
        assert result.failure_type == ""


class TestPatchAnalysisHtml:
    PROW_URL = "https://prow.ci.openshift.org/view/gs/test-platform-results/logs/test-job/123"
    ANALYSIS = {
        "by_prow_url": {
            PROW_URL: {
                "root_cause": "test root cause",
                "failure_type": "Infrastructure flake",
                "impact": "low impact",
                "suspect_prs": [],
                "recommendation": "retry",
            },
        },
    }

    def _suggestion_div(self, attempt_count=1, prow_url=None):
        """Build a claude-suggestion div with data attributes matching the template."""
        url = prow_url or self.PROW_URL
        return (
            f'<div class="claude-suggestion" data-prow-url="{url}"'
            f' data-attempt-count="{attempt_count}">\n'
            '  For deeper analysis, use Claude directly:<br>\n'
            '  <div class="cmd-copy-row">\n'
            f'    <code>/ci:prow-job-analysis {url}</code>\n'
            '    <button class="copy-btn" onclick="copyCommand(this)" title="Copy to clipboard">Copy</button>\n'
            '  </div>\n'
            '</div><!-- /claude-suggestion -->'
        )

    def _write_files(self, tmp_path, html_content, analysis=None):
        html_path = tmp_path / "report.html"
        analysis_path = tmp_path / "analysis.json"
        html_path.write_text(html_content)
        analysis_path.write_text(json.dumps(analysis or self.ANALYSIS))
        return html_path, analysis_path

    def test_patches_non_retry_layout(self, tmp_path):
        html = (
            '<p><strong>Prow Job:</strong> '
            f'<a href="{self.PROW_URL}" target="_blank">View in Prow</a></p>\n'
            + self._suggestion_div(attempt_count=1)
        )
        html_path, analysis_path = self._write_files(tmp_path, html)
        patch_analysis_html(html_path, analysis_path)
        result = html_path.read_text()
        assert "deep-analysis-card" in result
        assert "test root cause" in result
        assert "claude-suggestion" not in result

    def test_patches_retry_layout(self, tmp_path):
        html = (
            '<div class="previous-attempts">\n'
            '  <div class="previous-attempt-card">\n'
            f'    <p><strong>Attempt #1:</strong> <a href="https://prow/prev">View in Prow</a></p>\n'
            '  </div>\n'
            '  <div class="previous-attempt-card" style="margin-top:8px">\n'
            f'    <p><strong>Attempt #2:</strong> <a href="{self.PROW_URL}">View in Prow</a></p>\n'
            '  </div>\n'
            '</div>\n'
            + self._suggestion_div(attempt_count=2)
        )
        html_path, analysis_path = self._write_files(tmp_path, html)
        patch_analysis_html(html_path, analysis_path)
        result = html_path.read_text()
        assert "deep-analysis-card" in result
        assert "test root cause" in result
        assert "Analysis covers all 2 attempts" in result
        assert "same root cause identified" in result

    def test_no_match_leaves_html_unchanged(self, tmp_path):
        html = '<p>No matching prow URL here</p>'
        html_path, analysis_path = self._write_files(tmp_path, html)
        patch_analysis_html(html_path, analysis_path)
        assert html_path.read_text() == html

    def test_attempt_count_from_data_attribute(self, tmp_path):
        """Attempt count comes from data-attempt-count, not from scanning HTML."""
        html = (
            '<div class="previous-attempts">\n'
            '  <div class="previous-attempt-card">other job attempt 1</div>\n'
            '  <div class="previous-attempt-card">other job attempt 2</div>\n'
            '</div>\n'
            + self._suggestion_div(attempt_count=3)
        )
        html_path, analysis_path = self._write_files(tmp_path, html)
        patch_analysis_html(html_path, analysis_path)
        result = html_path.read_text()
        assert "Analysis covers all 3 attempts" in result

    def _retry_html(self, attempt_count=2):
        return (
            '<div class="previous-attempts">\n'
            '  <div class="previous-attempt-card">\n'
            f'    <p><strong>Attempt #1:</strong> <a href="https://prow/prev">View in Prow</a></p>\n'
            '  </div>\n'
            '  <div class="previous-attempt-card" style="margin-top:8px">\n'
            f'    <p><strong>Attempt #2:</strong> <a href="{self.PROW_URL}">View in Prow</a></p>\n'
            '  </div>\n'
            '</div>\n'
            + self._suggestion_div(attempt_count=attempt_count)
        )

    def test_retry_different_root_causes(self, tmp_path):
        analysis = {"by_prow_url": {self.PROW_URL: {
            "root_cause": "Multiple failures", "failure_type": "Mixed",
            "impact": "SNO", "suspect_prs": [], "recommendation": "investigate",
            "same_root_cause": False,
            "attempt_analyses": [
                {"prow_url": "https://prow/prev", "root_cause": "DNS", "failure_type": "Infra"},
                {"prow_url": self.PROW_URL, "root_cause": "OOM", "failure_type": "Platform issue"},
            ],
        }}}
        html_path, analysis_path = self._write_files(tmp_path, self._retry_html(), analysis)
        patch_analysis_html(html_path, analysis_path)
        result = html_path.read_text()
        assert "different root causes found" in result
        assert "Per-Attempt Breakdown" in result
        assert "DNS" in result
        assert "OOM" in result

    def test_retry_same_root_cause_explicit(self, tmp_path):
        analysis = {"by_prow_url": {self.PROW_URL: {
            "root_cause": "DNS failure", "failure_type": "Infra",
            "impact": "SNO", "suspect_prs": [], "recommendation": "retry",
            "same_root_cause": True,
            "attempt_analyses": [],
        }}}
        html_path, analysis_path = self._write_files(tmp_path, self._retry_html(), analysis)
        patch_analysis_html(html_path, analysis_path)
        result = html_path.read_text()
        assert "same root cause identified" in result
        assert "Per-Attempt Breakdown" not in result

    def test_no_scope_note_for_single_attempt(self, tmp_path):
        html_path, analysis_path = self._write_files(
            tmp_path, self._suggestion_div(attempt_count=1),
        )
        patch_analysis_html(html_path, analysis_path)
        result = html_path.read_text()
        assert "deep-analysis-card" in result
        assert "Analysis covers all" not in result

    def test_badge_inserted_via_data_attribute(self, tmp_path):
        html = (
            f'<details class="detail-row" data-prow-url="{self.PROW_URL}">\n'
            '  <summary>\n'
            '    <span class="badge sno">SNO</span>\n'
            '    <span class="badge blocking">blocking</span>\n'
            '    job-name (4.19)\n'
            '  </summary>\n'
            '  <div class="content">\n'
            + self._suggestion_div(attempt_count=1) + '\n'
            '  </div>\n'
            '</details>'
        )
        html_path, analysis_path = self._write_files(tmp_path, html)
        patch_analysis_html(html_path, analysis_path)
        result = html_path.read_text()
        assert "ai-analyzed" in result

    def test_badge_inserted_in_grid_layout(self, tmp_path):
        html = (
            f'<details class="detail-row" data-prow-url="{self.PROW_URL}">\n'
            '  <summary>\n'
            '    <span class="detail-cell-job" title="job-name">job-name</span>\n'
            '    <span class="detail-cell-version">4.19</span>\n'
            '    <span class="detail-cell-payload"><a href="#">tag</a></span>\n'
            '    <span class="detail-cell-topology"><span class="badge sno">SNO</span></span>\n'
            '    <span class="detail-cell-type"><span class="badge blocking">blocking</span></span>\n'
            '    <span class="detail-cell-recurrence">&mdash;</span>\n'
            '    <span class="detail-cell-date">2026-03-25</span>\n'
            '  </summary>\n'
            '  <div class="content">\n'
            + self._suggestion_div(attempt_count=1) + '\n'
            '  </div>\n'
            '</details>'
        )
        html_path, analysis_path = self._write_files(tmp_path, html)
        patch_analysis_html(html_path, analysis_path)
        result = html_path.read_text()
        assert "ai-analyzed" in result
        assert 'job-name<span class="badge ai-analyzed">' in result

    def test_job_name_from_analysis_json(self, tmp_path):
        analysis = {"by_prow_url": {self.PROW_URL: {
            "job_name": "periodic-ci-openshift-tnf-e2e",
            "root_cause": "test root cause", "failure_type": "Infrastructure flake",
            "impact": "low impact", "suspect_prs": [], "recommendation": "retry",
        }}}
        html = (
            '<p><strong>Prow Job:</strong> '
            f'<a href="{self.PROW_URL}" target="_blank">View in Prow</a></p>\n'
            + self._suggestion_div(attempt_count=1)
        )
        html_path, analysis_path = self._write_files(tmp_path, html, analysis)
        patch_analysis_html(html_path, analysis_path)
        result = html_path.read_text()
        assert 'class="da-job-name"' in result
        assert "periodic-ci-openshift-tnf-e2e" in result

    def test_no_job_name_div_when_not_in_analysis_json(self, tmp_path):
        html = (
            f'<p><strong>Prow Job:</strong> '
            f'<a href="{self.PROW_URL}" target="_blank">View in Prow</a></p>\n'
            + self._suggestion_div(attempt_count=1)
        )
        html_path, analysis_path = self._write_files(tmp_path, html)
        patch_analysis_html(html_path, analysis_path)
        result = html_path.read_text()
        assert 'class="da-job-name"' not in result

    def test_header_status_updated_via_data_attribute(self, tmp_path):
        html = (
            '<div class="meta" style="margin-top:4px" data-enrichment-status="data-only">\n'
            '  <span style="color:var(--text-muted)">○ Data only</span>\n'
            '</div>\n'
            + self._suggestion_div(attempt_count=1)
        )
        html_path, analysis_path = self._write_files(tmp_path, html)
        patch_analysis_html(html_path, analysis_path)
        result = html_path.read_text()
        assert "AI-enriched via Claude" in result
        assert "data-only" not in result

    def test_url_with_ampersand(self, tmp_path):
        """URLs containing & are HTML-escaped in data-prow-url but raw in analysis JSON."""
        raw_url = "https://prow.ci.openshift.org/view/gs/logs?a=1&b=2"
        escaped_url = "https://prow.ci.openshift.org/view/gs/logs?a=1&amp;b=2"
        analysis = {"by_prow_url": {raw_url: {
            "root_cause": "ampersand test", "failure_type": "test",
            "impact": "none", "suspect_prs": [], "recommendation": "ok",
        }}}
        html = self._suggestion_div(attempt_count=1, prow_url=escaped_url)
        html_path, analysis_path = self._write_files(tmp_path, html, analysis)
        patch_analysis_html(html_path, analysis_path)
        result = html_path.read_text()
        assert "deep-analysis-card" in result
        assert "ampersand test" in result
        assert "claude-suggestion" not in result

    def test_extra_nested_div_inside_suggestion(self, tmp_path):
        """Extra wrapper div inside .claude-suggestion doesn't break matching."""
        html = (
            f'<div class="claude-suggestion" data-prow-url="{self.PROW_URL}"'
            f' data-attempt-count="1">\n'
            '  <div class="extra-wrapper">\n'
            '    For deeper analysis, use Claude directly:<br>\n'
            '    <div class="cmd-copy-row">\n'
            f'      <code>/ci:prow-job-analysis {self.PROW_URL}</code>\n'
            '      <button class="copy-btn">Copy</button>\n'
            '    </div>\n'
            '  </div>\n'
            '</div><!-- /claude-suggestion -->'
        )
        html_path, analysis_path = self._write_files(tmp_path, html)
        patch_analysis_html(html_path, analysis_path)
        result = html_path.read_text()
        assert "deep-analysis-card" in result
        assert "test root cause" in result
        assert "claude-suggestion" not in result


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


class TestLoadJsonErrors:
    def test_malformed_json_raises_value_error_with_path(self, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text("{invalid json")
        with pytest.raises(ValueError, match=str(bad)):
            _load_json(bad, "Test JSON")

    def test_missing_file_raises_file_not_found_with_path(self, tmp_path):
        missing = tmp_path / "nope.json"
        with pytest.raises(FileNotFoundError, match=str(missing)):
            _load_json(missing, "Test JSON")

    def test_patch_analysis_malformed_json(self, tmp_path):
        html_path = tmp_path / "report.html"
        html_path.write_text("<html></html>")
        bad_json = tmp_path / "analysis.json"
        bad_json.write_text("{broken")
        with pytest.raises(ValueError, match="Analysis JSON"):
            patch_analysis_html(html_path, bad_json)

    def test_merge_analysis_missing_file(self, tmp_path):
        report = MonitorReport(generated_at="now")
        missing = tmp_path / "nope.json"
        with pytest.raises(FileNotFoundError, match="Analysis JSON"):
            merge_analysis(report, missing)

    def test_load_json_malformed(self, tmp_path):
        bad = tmp_path / "report.json"
        bad.write_text("not json")
        with pytest.raises(ValueError, match="Report JSON"):
            load_json(bad)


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

    def test_json_round_trip_and_backward_compatibility(self, tmp_path):
        report = self._report(self._payload("t1", available=False), self._payload("t2"))
        path = tmp_path / "report.json"
        generate_json(report, path)
        data = json.loads(path.read_text())
        assert [p["job_data_available"] for p in data["streams"][0]["payloads"]] == [False, True]
        loaded = load_json(path)
        assert [p.job_data_available for p in loaded.streams[0].payloads] == [False, True]

        for payload in data["streams"][0]["payloads"]:
            del payload["job_data_available"]
        path.write_text(json.dumps(data))
        assert all(p.job_data_available for p in load_json(path).streams[0].payloads)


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
