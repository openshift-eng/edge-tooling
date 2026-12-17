"""Report search probes: counts are rendered groups/jobs, scoped to tab and the Last N hours window.

Run with: python3 plugins/shared/scripts/tests/test_report_filter.py
The Node harness runs the actual embedded renderer with a dependency-free DOM.
"""

import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS))
SPEC = importlib.util.spec_from_file_location("report", SCRIPTS / "create-report.py")
REPORT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(REPORT)
MISSING = object()  # fixture sentinel: leave the field out of the Prow status entry
# Fixed old generation instants: the Last N hours window counts back from the report's
# embedded generation time, so these fixtures never depend on the clock running the tests.
GENERATED = datetime(2021, 6, 15, 6, 0, tzinfo=timezone.utc)
REPORT_DAY = GENERATED.date().isoformat()
GENERATED_EARLY = datetime(2021, 6, 15, 1, 30, tzinfo=timezone.utc)


class FrozenClock(datetime):
    """datetime whose now() is GENERATED, so create-report.py stamps a fixed old report."""

    @classmethod
    def now(cls, tz=None):
        return GENERATED.astimezone(tz) if tz else GENERATED.replace(tzinfo=None)


def embedded_report_data(html):
    """The REPORT_DATA object embedded in a generated report."""
    return json.loads(html.split("window.REPORT_DATA = ", 1)[1].split(";</script>", 1)[0])


def recent_fixture():
    """Synthetic releases, Prow status and PR data around GENERATED_EARLY for the Last N hours test.

    Failure associations carry a date only, as the analyzers record them; their run's status
    entry (matched by URL) gives the finish time.
    """
    def run(name, finished=MISSING, status="success"):
        job = {"job": name, "type": "periodic", "status": status, "duration": "1h0m0s",
               "url": f"https://example.invalid/{name}"}
        if finished is not MISSING:
            job["finished"] = finished
        return job

    def affected(name, date=MISSING, url=True):
        job = {"name": name}
        if url:
            job["url"] = f"https://example.invalid/{name}"
        if date is not MISSING:
            job["date"] = date
        return job

    def issue(number, title, jobs, failure_type="test"):
        return {"number": number, "title": title, "job_count": len(jobs), "severity": "HIGH",
                "failure_type": failure_type, "affected_jobs": jobs}

    after_midnight = int((GENERATED_EARLY - timedelta(hours=1, minutes=15)).timestamp())
    status = {
        "4.20": [
            run("at-generation", "2021-06-15T01:30:00Z"),
            run("just-before", "2021-06-15T01:29:59Z", "failure"),
            run("offset-zone", "2021-06-15T03:00:00+02:00"),
            run("after-midnight", after_midnight, "failure"),
            run("before-midnight", "2021-06-14T23:00:00Z", "failure"),
            run("window-start", "2021-06-14T01:30:00Z"),
            run("before-window", "2021-06-14T01:29:59Z", "failure"),
            run("future", "2021-06-15T01:30:01Z", "failure"),
            run("date-only", "2021-06-15"),
            run("malformed", "not-a-time"),
            run("running", status="pending"),
            run("old", "2020-01-01T00:00:00Z"),
        ],
        "4.21": [
            run("other-release-recent", "2021-06-14T20:00:00Z"),
            run("other-release-old", "2021-05-01T00:00:00Z", "failure"),
        ],
    }
    releases = {
        "4.20": {"total_failed": 10, "issues": [
            issue(1, "midnight failure", [affected("before-midnight", "2021-06-14"), affected("after-midnight", "2021-06-15")]),
            issue(2, "stale failure", [affected("before-window", "2021-06-14")], "build"),
            issue(3, "future failure", [affected("future", "2021-06-15")]),
            issue(4, "mixed failure", [affected("just-before", "2021-06-15"), affected("old", "2020-01-01")], "infrastructure"),
            issue(5, "own timestamp failure", [affected("unlisted-run", "2021-06-15T00:45:00Z")]),
            issue(6, "unmatched day failure", [affected("unlisted-day", "2021-06-15")]),
            issue(7, "unknown time failure", [affected("no-time", url=False)]),
            issue(8, "malformed time failure", [affected("malformed", "2021-06-15")]),
            issue(9, "window start failure", [affected("window-start", "2021-06-14")]),
        ]},
        "4.21": {"total_failed": 2, "issues": [
            issue(1, "other release failure", [affected("other-release-recent", "2021-06-14")]),
            issue(2, "other release old failure", [affected("other-release-old", "2021-05-01")]),
        ]},
    }
    pr_data = {"has_content": True, "total_failed": 1, "prs": [
        {"number": 11, "title": "PR", "failed": 1, "issues": [
            issue(1, "PR failure", [affected("pr-run", "2020-01-01")])]},
    ]}
    return releases, status, pr_data


def job_summary(text, status_class, visible):
    """Expected All Jobs summary text, colour class and visible job names for one release."""
    return {"summary": "All Jobs \u2014 " + text,
            "className": "jobs-pass-rate" + status_class, "visible": sorted(visible)}


class ReportFilterTests(unittest.TestCase):
    def test_literal_placeholder_and_existing_causal_chain_model(self):
        chain = [{"cause": "cause", "evidence": "evidence", "quote": "quote"}]
        issue = {"number": 1, "title": "add", "causal_chain": chain}
        html = REPORT.generate_html(
            "Probe", {"4.20": {"issues": [issue]}}, [], None, None,
            datetime(2026, 10, 19, tzinfo=timezone.utc),
        )
        self.assertIn('placeholder="Filter… (regex: title, root cause, causal chain, job name)"', html)
        self.assertNotIn(r"\u2026", html)
        self.assertNotIn('id="filter-regex"', html)
        self.assertNotIn('Regex mode', html)
        self.assertNotIn('literal matching', html)
        self.assertIn('aria-describedby="report-filter-error" aria-invalid="false"', html)
        self.assertIn('id="report-filter-error" class="filter-error" role="alert"', html)
        data = embedded_report_data(html)
        self.assertEqual(data["releases_data"]["4.20"]["issues"][0]["causal_chain"], chain)

    def test_embedded_generation_instant_is_explicit_utc(self):
        """The Last N hours anchor is an unambiguous UTC instant that matches the displayed UTC time."""
        cases = [
            datetime(2021, 6, 15, 1, 30, 5, 999999, tzinfo=timezone.utc),
            datetime(2021, 6, 15, 1, 30, 5),  # naive: already UTC
            datetime(2021, 6, 15, 3, 30, 5, tzinfo=timezone(timedelta(hours=2))),
            datetime(2021, 6, 14, 22, 30, 5, tzinfo=timezone(timedelta(hours=-3))),  # previous local day
        ]
        for timestamp in cases:
            with self.subTest(timestamp=timestamp.isoformat()):
                html = REPORT.generate_html("Probe", {}, [], None, None, timestamp)
                data = embedded_report_data(html)
                self.assertEqual(data["generated_at"], "2021-06-15T01:30:05Z")
                self.assertEqual(data["timestamp"], "2021-06-15 01:30:05")
                self.assertEqual(data["date"], "2021-06-15")
        self.assertNotIn("Today only", REPORT.JS)
        self.assertNotIn("filter-today", REPORT.JS)
        self.assertNotIn("new Date().toISOString().substring(0, 10)", REPORT.JS)

    def test_last_hours_filter_counts_back_from_generation(self):
        releases, status, pr_data = recent_fixture()
        with tempfile.TemporaryDirectory() as temporary:
            renderer = Path(temporary) / "renderer.js"
            renderer.write_text(REPORT.JS)
            html = Path(temporary) / "report.html"
            html.write_text(REPORT.generate_html(
                "Probe", releases, [], pr_data, None, GENERATED_EARLY, status_data=status,
            ))
            result = subprocess.run(
                ["node", str(Path(__file__).with_name("test_report_filter.js")), str(renderer),
                 "", "", str(html), "--recent-tests"],
                capture_output=True, text=True, check=False,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS Last N hours filter", result.stdout)
        print(result.stdout.strip().splitlines()[-1])

    def test_embedded_renderer_filters_and_counters(self):
        with tempfile.TemporaryDirectory() as temporary:
            renderer = Path(temporary) / "renderer.js"
            renderer.write_text(REPORT.JS)
            html = Path(temporary) / "report.html"
            html.write_text(REPORT.generate_html(
                "Probe", {}, [], None, None, datetime(2026, 10, 19, tzinfo=timezone.utc),
            ))
            result = subprocess.run(
                ["node", str(Path(__file__).with_name("test_report_filter.js")), str(renderer), "", "--regex-tests", str(html)],
                capture_output=True, text=True, check=False,
            )
            finished = subprocess.run(
                ["node", str(Path(__file__).with_name("test_report_filter.js")), str(renderer), "", "--regex-tests", str(html), "--finished-tests"],
                capture_output=True, text=True, check=False,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
        self.assertIn("PASS Finished regressions", finished.stdout)
        self.assertIn("PASS renderer filter regressions", result.stdout)
        self.assertIn("PASS isolated regex regressions", result.stdout)
        print(result.stdout.strip())
        print(finished.stdout.strip())

    def test_supplied_finished_timestamp_representations(self):
        values = [
            "2026-10-15T01:21:52Z", 1792027312, "1792027312", 0, "0",
            -1, "-1", 0.5, "0.5", " 0 ", "2026-10-15T03:21:52+02:00",
            "2026-10-14T23:21:52-02:00", "2024-02-29T00:00:00Z",
            "", " ", None, "not-a-date", "2026junk", "2026-02-30T00:00:00Z",
            "2026-02-29T00:00:00Z", "2026-10-15T01:21:52", "2026-10-15T24:00:00Z",
            "NaN", "Infinity", 1e30, 1e308, "9" * 400, True, {}, [],
        ]
        jobs = [
            {"job": f"supplied-{index}", "url": f"https://example.invalid/supplied-{index}",
             "status": "success", "finished": value}
            for index, value in enumerate(values)
        ]
        jobs.append({"job": "missing-finished", "status": "success"})
        with tempfile.TemporaryDirectory() as temporary:
            renderer = Path(temporary) / "renderer.js"
            renderer.write_text(REPORT.JS)
            supplied = Path(temporary) / "supplied.json"
            supplied.write_text(json.dumps({"status_data": {"mixed": jobs}}))
            html = Path(temporary) / "report.html"
            html.write_text(REPORT.generate_html(
                "Probe", {}, [], None, None, datetime(2026, 10, 19, tzinfo=timezone.utc),
                status_data={"mixed": jobs},
            ))
            result = subprocess.run(
                ["node", str(Path(__file__).with_name("test_report_filter.js")), str(renderer),
                 str(supplied), "--regex-tests", str(html), "--finished-tests"],
                capture_output=True, text=True, check=False,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"PASS supplied Finished timestamps: {len(jobs)} actual job rows", result.stdout)
        print(result.stdout.strip())

    def run_jobs_table_harness(self, fixtures, search):
        """Run create-report.py on synthetic Prow status files and drive the All Jobs tables.

        fixtures maps a release to (job, finished, status, Prow duration, Duration cell)
        tuples; MISSING leaves the finished or duration field out of the status file.
        The report is generated at GENERATED, which anchors Last N hours.
        """
        def prow_job(name, finished, status, duration):
            job = {"job": name, "type": "periodic", "status": status,
                   "url": f"https://example.invalid/{name}"}
            if finished is not MISSING:
                job["finished"] = finished
            if duration is not MISSING:
                job["duration"] = duration
            return job

        with tempfile.TemporaryDirectory() as temporary:
            workdir = Path(temporary)
            (workdir / "jobs").mkdir()
            for version, jobs in fixtures.items():
                (workdir / "jobs" / f"release-{version}-summary.json").write_text(
                    json.dumps({"total_failed": 0, "issues": []}))
                (workdir / "jobs" / f"release-{version}-status.json").write_text(json.dumps([
                    prow_job(name, finished, status, duration)
                    for name, finished, status, duration, _ in jobs]))
            argv = ["create-report.py", "--component", "microshift", "--workdir", str(workdir), ",".join(fixtures)]
            with mock.patch.object(REPORT, "datetime", FrozenClock), mock.patch.object(sys, "argv", argv), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                REPORT.main()
            html = workdir / "report-microshift-ci-doctor.html"
            self.assertEqual(embedded_report_data(html.read_text())["generated_at"], "2021-06-15T06:00:00Z")
            renderer_source = html.read_text().rsplit("<script>\n", 1)[1].split("\n</script>", 1)[0]
            self.assertEqual(renderer_source, REPORT.JS)
            renderer = workdir / "renderer.js"
            renderer.write_text(renderer_source)
            result = subprocess.run(
                ["node", str(Path(__file__).with_name("test_report_filter.js")), str(renderer),
                 "", "", str(html), "--jobs-table-tests", search],
                capture_output=True, text=True, check=False,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout.split("JOBS TABLE ", 1)[1].splitlines()[0])
        self.assertEqual(report["durations"], {
            name: expected for jobs in fixtures.values() for name, *_, expected in jobs})
        return report, result.stdout

    def test_generated_report_job_durations_and_recent_pass_counts(self):
        today = REPORT_DAY
        old = "2020-01-01"
        epoch = int(datetime.fromisoformat(f"{today}T03:00:00+00:00").timestamp())
        # (job, finished, status, Prow duration, expected Duration cell); only today-* finish in the
        # 24 hours before the report was generated at 06:00 UTC.
        fixtures = {
            "4.20": [
                ("today-go-duration", f"{today}T01:00:00Z", "success", "2h5m22s", "2h 5m"),
                ("today-numeric-seconds", f"{today}T02:00:00Z", "success", 7522, "2h 5m"),
                ("today-numeric-text", epoch, "success", "60", "1m 0s"),
                ("today-fractional", f"{today}T04:00:00Z", "success", "45m3.5s", "45m 3s"),
                ("today-failure", f"{today}T05:00:00Z", "failure", "59m59s", "59m 59s"),
                ("running", MISSING, "pending", MISSING, "\u2014"),
                ("old-hour", f"{old}T01:00:00Z", "success", "1h0m0s", "1h 0m"),
                ("old-zero", f"{old}T02:00:00Z", "failure", "0s", "0m 0s"),
                ("old-milliseconds", f"{old}T02:00:00Z", "failure", "90500ms", "1m 30s"),
                ("old-micro-sign", f"{old}T02:00:00Z", "failure", "90000000\u00b5s", "1m 30s"),
                ("old-greek-mu", f"{old}T02:00:00Z", "failure", "90000000\u03bcs", "1m 30s"),
                ("old-microseconds", f"{old}T02:00:00Z", "failure", "90000000us", "1m 30s"),
                ("old-nanoseconds", f"{old}T02:00:00Z", "failure", "90000000000ns", "1m 30s"),
                ("old-padded-text", f"{old}T02:00:00Z", "failure", " 90.9 ", "1m 30s"),
                ("old-null", f"{old}T03:00:00Z", "failure", None, "\u2014"),
                ("old-empty", f"{old}T03:00:00Z", "failure", "", "\u2014"),
                ("old-invalid", f"{old}T03:00:00Z", "failure", "soon", "\u2014"),
                ("old-negative", f"{old}T03:00:00Z", "failure", -5, "\u2014"),
                ("old-negative-go", f"{old}T03:00:00Z", "failure", "-1h", "\u2014"),
                ("old-partial", f"{old}T03:00:00Z", "failure", "1h2", "\u2014"),
                ("old-spaced", f"{old}T03:00:00Z", "failure", "1h 2m", "\u2014"),
                ("old-boolean", f"{old}T03:00:00Z", "failure", True, "\u2014"),
            ],
            "4.21": [
                ("old-only", f"{old}T06:00:00Z", "success", "1h2m3s", "1h 2m"),
            ],
        }
        report, stdout = self.run_jobs_table_harness(fixtures, "failure|go-duration|old-hour")

        names = [name for name, *_ in fixtures["4.20"]]
        today_names = [name for name in names if name.startswith("today-")]
        no_jobs = job_summary("0/0 passed", "", [])
        all_jobs = {"4.20": job_summary("5/22 passed (23%)", " status-fail", names),
                    "4.21": job_summary("1/1 passed (100%)", " status-pass", ["old-only"])}
        recent_jobs = {"4.20": job_summary("4/5 passed (80%)", "", today_names), "4.21": no_jobs}
        search_jobs = {"4.20": job_summary("2/3 passed (67%)", " status-fail",
                                           ["old-hour", "today-failure", "today-go-duration"]),
                       "4.21": no_jobs}
        recent_search_jobs = {"4.20": job_summary("1/2 passed (50%)", " status-fail",
                                                  ["today-failure", "today-go-duration"]),
                              "4.21": no_jobs}
        self.assertEqual(report["states"], {
            "initial": all_jobs, "recent": recent_jobs, "reset": all_jobs, "recentAgain": recent_jobs,
            "recentSearch": recent_search_jobs, "search": search_jobs, "cleared": all_jobs,
            "sortedRecent": recent_jobs, "sortedReset": all_jobs,
        })
        self.assertIn("PASS All Jobs table: 23 duration cells, 9 Last N hours/search states, 5 headers sorted both ways",
                      stdout)
        print(stdout.strip().splitlines()[-1])

    def test_generated_report_duration_header_sorts_by_parsed_duration(self):
        today = REPORT_DAY
        old = "2020-01-01"
        # (job, finished, status, Prow duration, expected Duration cell). Each *-early/*-late
        # pair shares a rounded label, so only the parsed duration can order it.
        jobs = [
            ("eight-minutes", f"{old}T01:00:00Z", "success", "8m26s", "8m 26s"),
            ("hour-late", f"{today}T01:00:00Z", "failure", "1h5m50s", "1h 5m"),
            ("hour-early", f"{old}T02:00:00Z", "success", "1h5m10s", "1h 5m"),
            ("two-hours", f"{today}T02:00:00Z", "success", "2h0m1s", "2h 0m"),
            ("ten-hours", f"{old}T03:00:00Z", "failure", 36000, "10h 0m"),
            ("seconds-late", f"{today}T03:00:00Z", "success", "45.5s", "0m 45s"),
            ("seconds-early", f"{old}T04:00:00Z", "success", "45s", "0m 45s"),
            ("zero", f"{today}T04:00:00Z", "failure", "0s", "0m 0s"),
            ("under-hour", f"{old}T05:00:00Z", "success", "59m59.9s", "59m 59s"),
            ("hour", f"{today}T05:00:00Z", "success", 3600, "1h 0m"),
            ("running", MISSING, "pending", MISSING, "\u2014"),
            ("invalid", f"{old}T06:00:00Z", "failure", "soon", "\u2014"),
            ("null", f"{today}T06:00:00Z", "failure", None, "\u2014"),
        ]
        report, stdout = self.run_jobs_table_harness({"4.20": jobs}, "")
        sorts = report["sorts"]["4.20"]

        by_duration = ["zero", "seconds-early", "seconds-late", "eight-minutes", "under-hour",
                       "hour", "hour-early", "hour-late", "two-hours", "ten-hours"]
        unknown = ["invalid", "null", "running"]
        for direction, known in (("asc", by_duration), ("desc", by_duration[::-1])):
            order = sorts["Duration"][direction]
            self.assertEqual(order[:len(known)], known, direction)
            self.assertEqual(sorted(order[len(known):]), unknown, direction)

        # Job names are lowercase letters and hyphens, so Python order matches localeCompare.
        names = sorted(name for name, *_ in jobs)
        self.assertEqual(sorts["Job Name"], {"asc": names, "desc": names[::-1]})
        by_finished = [name for name, finished, *_ in sorted(
            jobs, key=lambda job: "" if job[1] is MISSING else job[1])]
        self.assertEqual(sorts["initial"], by_finished)
        self.assertEqual(sorts["Finished"], {"asc": by_finished, "desc": by_finished[::-1]})
        labels = {"success": "PASS", "failure": "FAIL", "pending": "RUNNING"}
        status_label = {name: labels[status] for name, _, status, *_ in jobs}
        statuses = sorted(status_label.values())
        self.assertEqual([status_label[name] for name in sorts["Status"]["asc"]], statuses)
        self.assertEqual([status_label[name] for name in sorts["Status"]["desc"]], statuses[::-1])

        # The null run finished at 06:00, the generation instant itself: the window includes it.
        today_names = [name for name, finished, *_ in jobs
                       if finished is not MISSING and finished.startswith(today)]
        self.assertIn("null", today_names)
        self.assertEqual(report["states"]["sortedRecent"],
                         {"4.20": job_summary("3/6 passed (50%)", " status-fail", today_names)})
        self.assertEqual(report["states"]["sortedReset"], {
            "4.20": job_summary("7/13 passed (54%)", " status-fail", [name for name, *_ in jobs])})
        print(stdout.strip().splitlines()[-1])


if __name__ == "__main__":
    unittest.main()
