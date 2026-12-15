"""Report probes for jobs the CI doctor hides from analysis (release-<R>-hidden.json).

Run with: python3 plugins/shared/scripts/tests/test_report_hidden_jobs.py
create-report.py builds reports from local fixture workdirs, and the Node harness in
test_report_filter.js runs the embedded renderer with a dependency-free DOM. Hidden jobs
appear only while the unchecked-by-default "Show hidden jobs" checkbox is checked. Job
counts, pass rates, failure groups and health badges are the same with or without them,
whatever the checkbox, Last N hours and search state.
"""

import contextlib
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS))
SPEC = importlib.util.spec_from_file_location("report_hidden_jobs", SCRIPTS / "create-report.py")
REPORT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(REPORT)
HARNESS = Path(__file__).with_name("test_report_filter.js")
# A fixed old generation instant anchors the Last N hours window.
GENERATED = datetime(2021, 6, 15, 6, 0, tzinfo=timezone.utc)
OLM_PREFIX = "periodic-ci-openshift-operator-framework-olm"
OLM_REASON = "Defined in the openshift/operator-framework-olm CI configuration, not MicroShift's."
SEARCH = "e2e-aws|operator-framework-olm"


class FrozenClock(datetime):
    """datetime whose now() is GENERATED, so create-report.py stamps a fixed old report."""

    @classmethod
    def now(cls, tz=None):
        return GENERATED.astimezone(tz) if tz else GENERATED.replace(tzinfo=None)


def embedded_report_data(html):
    return json.loads(html.split("window.REPORT_DATA = ", 1)[1].split(";</script>", 1)[0])


def url(name):
    return f"https://prow.example/view/{name}/1"


def prow_job(name, status, finished):
    return {"job": name, "type": "periodic", "status": status, "finished": finished,
            "duration": "1h0m0s", "url": url(name), "build_id": "1"}


def hidden_job(name, status, finished):
    """A hidden job as hidden_jobs.py writes it: Prow metadata plus the skip reason."""
    return {"job": name, "status": status, "finished": finished, "url": url(name),
            "reason": OLM_REASON}


E2E = "periodic-ci-openshift-microshift-release-4.19-periodics-e2e-aws"
STATUS = {
    "4.19": [
        prow_job(E2E, "failure", "2021-06-15T03:00:00Z"),
        prow_job("periodic-ci-openshift-microshift-release-4.19-periodics-rebase",
                 "success", "2021-06-15T04:00:00Z"),
        prow_job("periodic-ci-openshift-microshift-release-4.19-periodics-old",
                 "success", "2020-01-01T00:00:00Z"),
    ],
    "4.22": [
        prow_job("periodic-ci-openshift-microshift-release-4.22-periodics-rebase",
                 "success", "2021-06-15T05:00:00Z"),
    ],
}
HIDDEN = {
    "4.19": [
        hidden_job(f"{OLM_PREFIX}-release-4.19-periodics-e2e-microshift",
                   "failure", "2021-06-15T02:00:00Z"),
        hidden_job(f"{OLM_PREFIX}-release-4.19-periodics-microshift-conformance",
                   "success", "2021-06-15T01:00:00Z"),
    ],
    "4.22": [
        hidden_job(f"{OLM_PREFIX}-release-4.22-periodics-e2e-microshift",
                   "failure", "2020-01-01T00:00:00Z"),
    ],
}
SUMMARIES = {
    "4.19": {"total_failed": 1, "issues": [{
        "number": 1, "title": "e2e failure", "severity": "HIGH", "failure_type": "test",
        "job_count": 1, "affected_jobs": [{"name": E2E, "url": url(E2E), "date": "2021-06-15"}],
    }]},
    "4.22": {"total_failed": 0, "issues": []},
}


@unittest.skipUnless(shutil.which("node"), "node is required")
class ReportHiddenJobsTests(unittest.TestCase):
    def write_workdir(self, status, summaries, failed_jobs=None, hidden=None):
        """Write prepare and analysis files; a str hidden value is written verbatim."""
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        workdir = Path(tmpdir.name)
        jobs = workdir / "jobs"
        jobs.mkdir()
        for version, version_status in status.items():
            if version in summaries:
                (jobs / f"release-{version}-summary.json").write_text(json.dumps(summaries[version]))
            if version in (failed_jobs or {}):
                (jobs / f"release-{version}-jobs.json").write_text(json.dumps(failed_jobs[version]))
            (jobs / f"release-{version}-status.json").write_text(json.dumps(version_status))
            if hidden is not None:
                content = hidden[version]
                (jobs / f"release-{version}-hidden.json").write_text(
                    content if isinstance(content, str) else json.dumps(content))
        return workdir

    def run_report(self, component, workdir, releases):
        """Run create-report.py's main() and return its exit code, stdout and stderr."""
        argv = ["create-report.py", "--component", component, "--workdir", str(workdir),
                ",".join(releases)]
        stdout, stderr = io.StringIO(), io.StringIO()
        code = 0
        with mock.patch.object(REPORT, "datetime", FrozenClock), mock.patch.object(sys, "argv", argv), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                REPORT.main()
            except SystemExit as exc:
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue()

    def generate(self, component="microshift", hidden=None, status=None, summaries=None,
                 failed_jobs=None):
        """Write a fixture workdir, run create-report.py and drive the report in Node.

        hidden maps a release to the hidden file's content; None writes no hidden files.
        status and summaries default to STATUS and SUMMARIES. A release without a summary
        has failed analysis when failed_jobs[release] is nonempty, and has no visible
        failures when it is an empty list.
        """
        status = STATUS if status is None else status
        summaries = SUMMARIES if summaries is None else summaries
        workdir = self.write_workdir(status, summaries, failed_jobs, hidden)
        code, stdout, stderr = self.run_report(component, workdir, status)
        self.assertEqual(code, 0, stderr)
        html = workdir / f"report-{component}-ci-doctor.html"
        renderer_source = html.read_text().rsplit("<script>\n", 1)[1].split("\n</script>", 1)[0]
        self.assertEqual(renderer_source, REPORT.JS)
        renderer = workdir / "renderer.js"
        renderer.write_text(renderer_source)
        result = subprocess.run(
            ["node", str(HARNESS), str(renderer), "", "", str(html), "--hidden-jobs-tests", SEARCH],
            capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        states = json.loads(result.stdout.split("HIDDEN JOBS ", 1)[1].splitlines()[0])
        return {
            "data": embedded_report_data(html.read_text()),
            "states": states,
            "summary": stdout,
            "pass_line": result.stdout.strip().splitlines()[-1],
        }

    def test_hidden_jobs_render_behind_unchecked_checkbox(self):
        report = self.generate(hidden=HIDDEN)
        states = report["states"]

        self.assertEqual(report["data"]["hidden_data"], HIDDEN)
        self.assertEqual(report["data"]["status_data"], STATUS)
        self.assertEqual(states["initial"]["hidden"]["toggle"], {
            "type": "checkbox", "checked": False, "label": "label", "name": "Show hidden jobs",
            "inToc": True, "controls": "hidden-jobs-4.19 hidden-jobs-4.22",
            "describedBy": "hidden-job-count", "count": "(3 not analyzed)",
            "countOutsideLabel": True,
        })

        headers = [["Status", "col"], ["Job Name", "col"], ["Finished", "col"],
                   ["Reason Analysis Was Skipped", "col"]]

        def row(job, label, finished):
            return {"status": label, "job": job["job"], "href": job["url"], "target": "_blank",
                    "finished": finished, "reason": OLM_REASON, "ownStyle": ""}

        def panels(visible):
            return [
                {"id": "hidden-jobs-4.19", "section": "release-4.19", "visible": visible,
                 "inSectionPanels": False, "labelledBy": "hidden-jobs-heading-4.19",
                 "heading": "Hidden Jobs — 2 not analyzed", "headers": headers,
                 # Sorted by finish time, like All Jobs.
                 "rows": [row(HIDDEN["4.19"][1], "PASS", "2021-06-15 01:00"),
                          row(HIDDEN["4.19"][0], "FAIL", "2021-06-15 02:00")]},
                {"id": "hidden-jobs-4.22", "section": "release-4.22", "visible": visible,
                 "inSectionPanels": False, "labelledBy": "hidden-jobs-heading-4.22",
                 "heading": "Hidden Jobs — 1 not analyzed", "headers": headers,
                 "rows": [row(HIDDEN["4.22"][0], "FAIL", "2020-01-01 00:00")]},
            ]

        shown = {"shown", "recentShown", "recentSearchShown", "searchShown", "cleared"}
        for name, state in states.items():
            with self.subTest(state=name):
                self.assertEqual(state["hidden"]["panels"], panels(name in shown))
                self.assertEqual(state["hidden"]["toggle"]["checked"], name in shown)
        self.assertIn("PASS hidden jobs: 3 hidden rows, checkbox present, 11 ", report["pass_line"])

    def test_hidden_jobs_render_without_analysis_or_optional_fields(self):
        """Hidden jobs come from prepare, so a release whose analysis failed still lists them."""
        failed = "periodic-ci-openshift-microshift-release-4.20-periodics-e2e-aws"
        running = {"job": f"{OLM_PREFIX}-release-4.20-periodics-upgrade", "status": "pending",
                   "reason": OLM_REASON}
        olm_failure = hidden_job(f"{OLM_PREFIX}-release-4.20-periodics-e2e-microshift",
                                 "failure", "2021-06-15T02:00:00Z")
        report = self.generate(
            status={"4.19": STATUS["4.19"], "4.20": [prow_job(failed, "failure", "2021-06-15T03:00:00Z")]},
            summaries={"4.19": SUMMARIES["4.19"]},
            failed_jobs={"4.20": [prow_job(failed, "failure", "2021-06-15T03:00:00Z")]},
            hidden={"4.19": [], "4.20": [olm_failure, running, None]})

        self.assertIsNone(report["data"]["releases_data"]["4.20"])
        # The null entry is not a hidden job record, so discovery counts two.
        self.assertIn("  Release 4.20: summary MISSING, no bug mapping, 2 hidden jobs\n",
                      report["summary"])
        initial = report["states"]["initial"]["hidden"]
        self.assertEqual(initial["toggle"]["count"], "(2 not analyzed)")
        self.assertEqual(initial["toggle"]["controls"], "hidden-jobs-4.20")
        [panel] = initial["panels"]
        self.assertEqual((panel["section"], panel["heading"], panel["visible"]),
                         ("release-4.20", "Hidden Jobs — 2 not analyzed", False))
        # Rows without a finish time sort first; the null entry is skipped.
        self.assertEqual(panel["rows"], [
            {"status": "RUNNING", "job": running["job"], "href": None, "target": None,
             "finished": "", "reason": OLM_REASON, "ownStyle": ""},
            {"status": "FAIL", "job": olm_failure["job"], "href": olm_failure["url"],
             "target": "_blank", "finished": "2021-06-15 02:00", "reason": OLM_REASON,
             "ownStyle": ""},
        ])
        self.assertTrue(report["states"]["shown"]["hidden"]["panels"][0]["visible"])

    def test_hidden_jobs_alone_still_generate_report(self):
        """Hidden jobs are report data even when no summary or PR data exists.

        When a release has no visible failure, aggregate.py writes no summary, so the
        hidden jobs from prepare are the only release data the report gets.
        """
        olm_failure = HIDDEN["4.22"][0]
        status = {"4.22": STATUS["4.22"]}
        report = self.generate(status=status, summaries={}, failed_jobs={"4.22": []},
                               hidden={"4.22": [olm_failure]})

        data = report["data"]
        self.assertEqual(data["hidden_data"], {"4.22": [olm_failure]})
        self.assertEqual(data["status_data"], status)
        self.assertEqual(data["releases_data"]["4.22"], {
            "total_failed": 0, "issues": [],
            "breakdown": {"build": 0, "test": 0, "infrastructure": 0}})
        self.assertIsNone(data["pr_status"])
        self.assertIn("  Release 4.22: summary MISSING, no bug mapping, 1 hidden job\n",
                      report["summary"])
        self.assertIn("    Release 4.22: 0 failures (0 producer job/entry associations) "
                      "(1/1 passed, 100% pass rate); 1 hidden job not analyzed\n",
                      report["summary"])

        states = report["states"]
        initial = states["initial"]
        self.assertEqual((initial["hidden"]["toggle"]["checked"], initial["hidden"]["toggle"]["count"]),
                         (False, "(1 not analyzed)"))
        [panel] = initial["hidden"]["panels"]
        self.assertEqual((panel["section"], panel["visible"], [row["job"] for row in panel["rows"]]),
                         ("release-4.22", False, [olm_failure["job"]]))
        self.assertTrue(states["shown"]["hidden"]["panels"][0]["visible"])
        # The hidden failure stays out of the headline metrics, checked or not.
        self.assertEqual(initial["metrics"]["passRates"],
                         [["All Jobs — 1/1 passed (100%)", "jobs-pass-rate status-pass"]])
        self.assertEqual(initial["metrics"]["filterCount"], "Jobs: 1/1, Failures: 0/0")
        self.assertEqual(states["shown"]["metrics"], initial["metrics"])

    def test_no_report_data_without_hidden_job_records(self):
        """Without a summary or PR data, an absent, empty or invalid hidden file is no data."""
        status = {"4.22": STATUS["4.22"]}
        cases = [
            ("microshift", "absent", None),
            ("microshift", "empty", {"4.22": []}),
            ("microshift", "no job objects", {"4.22": [None, "job", 1]}),
            ("microshift", "not a list", {"4.22": HIDDEN["4.22"][0]}),
            ("microshift", "malformed", {"4.22": "[{"}),
            # prepare writes an empty hidden file for components without rules.
            ("lvm-operator", "empty", {"4.22": []}),
        ]
        for component, name, hidden in cases:
            with self.subTest(component=component, hidden=name):
                workdir = self.write_workdir(status, {}, {"4.22": []}, hidden)
                code, stdout, stderr = self.run_report(component, workdir, status)
                self.assertEqual(code, 1)
                self.assertIn(f"Error: no analysis files found in {workdir}", stderr)
                self.assertIn("  Release 4.22: summary MISSING, no bug mapping\n", stdout)
                self.assertFalse((workdir / f"report-{component}-ci-doctor.html").exists())

    def test_checkbox_and_hidden_jobs_never_change_metrics(self):
        with_hidden = self.generate(hidden=HIDDEN)["states"]
        without_hidden = self.generate()["states"]

        self.assertEqual(set(with_hidden), set(without_hidden))
        for name in with_hidden:
            with self.subTest(state=name):
                self.assertEqual(with_hidden[name]["metrics"], without_hidden[name]["metrics"])
                self.assertEqual(without_hidden[name]["hidden"], {"toggle": None, "panels": []})
        # Checking the box changes nothing but the hidden tables.
        for before, after in (("initial", "shown"), ("shown", "hiddenAgain"),
                              ("recent", "recentShown"), ("recentSearchShown", "recentSearch"),
                              ("search", "searchShown"), ("cleared", "clearedHidden")):
            with self.subTest(change=f"{before}->{after}"):
                self.assertEqual(with_hidden[before]["metrics"], with_hidden[after]["metrics"])

        initial = with_hidden["initial"]["metrics"]
        self.assertEqual(initial["passRates"], [
            ["All Jobs — 2/3 passed (67%)", "jobs-pass-rate status-fail"],
            ["All Jobs — 1/1 passed (100%)", "jobs-pass-rate status-pass"],
        ])
        self.assertEqual(initial["filterCount"], "Jobs: 4/4, Failures: 1/1")
        # All Jobs rows are the visible status jobs only.
        self.assertEqual(sorted(job for job, _ in initial["jobRows"]),
                         sorted(job["job"] for jobs in STATUS.values() for job in jobs))
        self.assertEqual(with_hidden["recent"]["metrics"]["filterCount"], "Jobs: 3/3, Failures: 1/1")
        self.assertEqual(with_hidden["search"]["metrics"]["filterCount"], "Jobs: 1/4, Failures: 1/1")

    def test_cli_summary_lists_hidden_jobs_apart_from_pass_rate(self):
        with_hidden = self.generate(hidden=HIDDEN)["summary"]
        without_hidden = self.generate()["summary"]
        line = "    Release 4.19: 1 failure (1 producer job/entry associations) (2/3 passed, 67% pass rate)"
        self.assertIn(line + "; 2 hidden jobs not analyzed\n", with_hidden)
        self.assertIn("    Release 4.22: 0 failures (0 producer job/entry associations) "
                      "(1/1 passed, 100% pass rate); 1 hidden job not analyzed\n", with_hidden)
        self.assertIn(line + "\n", without_hidden)
        self.assertNotIn("hidden", without_hidden)

    def test_components_without_hidden_jobs_render_unchanged(self):
        # prepare writes an empty hidden file for components without rules (LVMS).
        empty = {version: [] for version in STATUS}
        for component in ("lvm-operator", "microshift"):
            with self.subTest(component=component):
                with_empty = self.generate(component, hidden=empty)
                without = self.generate(component)
                self.assertEqual(with_empty["data"]["hidden_data"], {})
                for key in set(with_empty["data"]) - {"commit_version", "commit_subject", "commit_date"}:
                    self.assertEqual(with_empty["data"][key], without["data"][key], key)
                self.assertEqual(with_empty["states"], without["states"])
                self.assertEqual(with_empty["states"]["initial"]["hidden"],
                                 {"toggle": None, "panels": []})


if __name__ == "__main__":
    unittest.main()
