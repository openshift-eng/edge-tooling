"""Tests for edge_ocp_ci_monitor.collectors.prow."""



from edge_ocp_ci_monitor import prow
from edge_ocp_ci_monitor.models import FailingTest


class TestProwUrlToGcsPath:
    def test_standard_url(self):
        url = "https://prow.ci.openshift.org/view/gs/test-platform-results/logs/periodic-test/12345"
        result = prow._prow_url_to_gcs_path(url)
        assert result == "gs://test-platform-results/logs/periodic-test/12345"

    def test_no_match(self):
        assert prow._prow_url_to_gcs_path("https://example.com/other") is None

    def test_empty_string(self):
        assert prow._prow_url_to_gcs_path("") is None


class TestTruncate:
    def test_short_string(self):
        assert prow._truncate("short", 100) == "short"

    def test_long_string(self):
        result = prow._truncate("a" * 600)
        assert result.endswith("... [truncated]")
        assert len(result) == prow.MAX_ERROR_LENGTH + len("... [truncated]")

    def test_exact_length(self):
        s = "x" * prow.MAX_ERROR_LENGTH
        assert prow._truncate(s) == s


class TestParseJunit:
    def test_basic_failure(self):
        xml = """<?xml version="1.0"?>
        <testsuite>
          <testcase name="test1" time="1.5">
            <failure message="expected true">details</failure>
          </testcase>
          <testcase name="test2" time="2.0" />
        </testsuite>"""
        tests = prow._parse_junit(xml)
        assert len(tests) == 1
        assert tests[0].name == "test1"
        assert tests[0].error_message == "expected true"
        assert tests[0].duration_seconds == 1.5

    def test_failure_with_text_body(self):
        xml = """<?xml version="1.0"?>
        <testsuite>
          <testcase name="test1" time="0">
            <failure>error text here</failure>
          </testcase>
        </testsuite>"""
        tests = prow._parse_junit(xml)
        assert tests[0].error_message == "error text here"

    def test_no_failures(self):
        xml = """<?xml version="1.0"?>
        <testsuite>
          <testcase name="test1" time="1.0" />
        </testsuite>"""
        assert prow._parse_junit(xml) == []

    def test_invalid_xml(self):
        assert prow._parse_junit("not xml") == []

    def test_nested_testsuites(self):
        xml = """<?xml version="1.0"?>
        <testsuites>
          <testsuite>
            <testcase name="inner" time="0.5">
              <failure message="fail" />
            </testcase>
          </testsuite>
        </testsuites>"""
        tests = prow._parse_junit(xml)
        assert len(tests) == 1
        assert tests[0].name == "inner"


class TestExtractErrorSummary:
    def test_empty_list(self):
        assert prow._extract_error_summary([]) == ""

    def test_single_test(self):
        tests = [FailingTest(name="my-step container test", error_message="something failed")]
        result = prow._extract_error_summary(tests)
        assert "my-step" in result
        assert "something failed" in result

    def test_filters_gather_tests(self):
        tests = [
            FailingTest(name="gather-must-gather container test", error_message="gather error"),
            FailingTest(name="real-test container test", error_message="real error"),
        ]
        result = prow._extract_error_summary(tests)
        assert "real-test" in result
        assert "gather" not in result

    def test_falls_back_to_gather_if_only(self):
        tests = [
            FailingTest(name="gather-must-gather container test", error_message="gather error"),
        ]
        result = prow._extract_error_summary(tests)
        assert "gather" in result

    def test_max_three_summaries(self):
        tests = [
            FailingTest(name=f"test-{i} container test", error_message=f"err {i}")
            for i in range(5)
        ]
        result = prow._extract_error_summary(tests)
        assert result.count(";") == 2  # 3 items separated by 2 semicolons
