"""Report probes for the header link to a Prow run's full HTML report artifact.

Run with: python3 plugins/shared/scripts/tests/test_report_link.py
Spyglass shows a CI Doctor report inline in a sandboxed frame. A report built in Prow
links to the run's own report artifact, the file the doctor step uploads, so it can be
opened as a page of its own or saved. full_report_url builds that link from the Prow
job metadata; without valid metadata the report has no link. The plugin entry points
(symlinks to create-report.py) embed the link, and the Node harness in
test_report_filter.js runs the embedded renderer with a dependency-free DOM.
Job names follow the doctor jobs' periodic names; build IDs and pull request numbers
are synthetic.
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent
PLUGINS = SCRIPTS.parent.parent
sys.path.insert(0, str(SCRIPTS))
SPEC = importlib.util.spec_from_file_location("report_link", SCRIPTS / "create-report.py")
REPORT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(REPORT)
HARNESS = Path(__file__).with_name("test_report_filter.js")
# generate_html reads a naive timestamp as UTC.
STAMP = datetime(2026, 10, 19)

PROW_KEYS = ("JOB_NAME", "BUILD_ID", "JOB_TYPE", "REPO_OWNER", "REPO_NAME", "PULL_NUMBER")
BUILD = "1900000000000000001"
MICROSHIFT_JOB = "periodic-ci-openshift-eng-edge-tooling-main-microshift-ci-doctor"
LVMS_JOB = "periodic-ci-openshift-eng-edge-tooling-main-lvms-ci-doctor"
REHEARSAL_JOB = "rehearse-12345-" + LVMS_JOB
GCSWEB = "https://gcs.ci.openshift.org/gcs/test-platform-results-public"
# Expected URLs are spelled out so a change to any path segment fails the tests.
MICROSHIFT_URL = (
    f"{GCSWEB}/logs/periodic-ci-openshift-eng-edge-tooling-main-microshift-ci-doctor/{BUILD}"
    "/artifacts/microshift-ci-doctor/openshift-edge-tooling-microshift-ci-doctor/artifacts"
    "/report-microshift-ci-doctor.html")
LVMS_URL = (
    f"{GCSWEB}/logs/periodic-ci-openshift-eng-edge-tooling-main-lvms-ci-doctor/{BUILD}"
    "/artifacts/lvms-ci-doctor/openshift-edge-tooling-lvms-ci-doctor/artifacts"
    "/report-lvm-operator-ci-doctor.html")
REHEARSAL_URL = (
    f"{GCSWEB}/pr-logs/pull/openshift_release/12345"
    f"/rehearse-12345-periodic-ci-openshift-eng-edge-tooling-main-lvms-ci-doctor/{BUILD}"
    "/artifacts/lvms-ci-doctor/openshift-edge-tooling-lvms-ci-doctor/artifacts"
    "/report-lvm-operator-ci-doctor.html")


def periodic(job=MICROSHIFT_JOB, build=BUILD, **extra):
    return {"JOB_NAME": job, "BUILD_ID": build, "JOB_TYPE": "periodic", **extra}


def presubmit(**overrides):
    env = {"JOB_NAME": REHEARSAL_JOB, "BUILD_ID": BUILD, "JOB_TYPE": "presubmit",
           "REPO_OWNER": "openshift", "REPO_NAME": "release", "PULL_NUMBER": "12345"}
    env.update(overrides)
    return env


def payload(html):
    return json.loads(html.split("window.REPORT_DATA = ", 1)[1].split(";</script>", 1)[0])


class FullReportUrlTests(unittest.TestCase):
    def test_periodic_runs_link_to_the_doctor_step_report(self):
        self.assertEqual(REPORT.full_report_url("microshift", periodic()), MICROSHIFT_URL)
        self.assertEqual(REPORT.full_report_url("lvm-operator", periodic(LVMS_JOB)), LVMS_URL)

    def test_job_types_other_than_presubmit_use_the_logs_path(self):
        for job_type in (None, "periodic", "postsubmit", ""):
            with self.subTest(job_type=job_type):
                env = {"JOB_NAME": MICROSHIFT_JOB, "BUILD_ID": BUILD}
                if job_type is not None:
                    env["JOB_TYPE"] = job_type
                self.assertEqual(REPORT.full_report_url("microshift", env), MICROSHIFT_URL)

    def test_presubmit_rehearsals_use_the_pull_request_path(self):
        self.assertEqual(REPORT.full_report_url("lvm-operator", presubmit()), REHEARSAL_URL)

    def test_repository_names_may_contain_dots_and_underscores(self):
        url = REPORT.full_report_url("lvm-operator", presubmit(REPO_OWNER="openshift-eng",
                                                               REPO_NAME="edge_tooling.io"))
        self.assertIn("/pr-logs/pull/openshift-eng_edge_tooling.io/12345/", url)

    def test_link_names_the_file_the_report_is_written_to(self):
        for component, job in (("microshift", MICROSHIFT_JOB), ("lvm-operator", LVMS_JOB)):
            with self.subTest(component=component):
                url = REPORT.full_report_url(component, periodic(job))
                self.assertTrue(url.endswith("/artifacts/" + REPORT.report_filename(component)))

    def test_missing_metadata_omits_the_link(self):
        cases = {
            "no Prow metadata": {},
            "no BUILD_ID": {"JOB_NAME": MICROSHIFT_JOB, "JOB_TYPE": "periodic"},
            "no JOB_NAME": {"BUILD_ID": BUILD, "JOB_TYPE": "periodic"},
            "empty JOB_NAME": periodic(job=""),
            "empty BUILD_ID": periodic(build=""),
            "presubmit without PULL_NUMBER": {k: v for k, v in presubmit().items() if k != "PULL_NUMBER"},
            "presubmit without REPO_OWNER": {k: v for k, v in presubmit().items() if k != "REPO_OWNER"},
            "presubmit without REPO_NAME": {k: v for k, v in presubmit().items() if k != "REPO_NAME"},
        }
        for name, env in cases.items():
            with self.subTest(name):
                self.assertIsNone(REPORT.full_report_url("microshift", env))

    def test_malformed_metadata_omits_the_link(self):
        bad_names = ["../" + MICROSHIFT_JOB, "a/b", "job name", 'job"x', "<job>", "javascript:alert(1)",
                     "-leading-dash", ".hidden", "..", MICROSHIFT_JOB + "\n", "jöb", "job?x=1", "job#x"]
        bad_numbers = ["12a", "-1", "+1", "1 2", "1e3", "1.0", "١٢٣", "１２", "1\n", " 1"]
        for job in bad_names:
            with self.subTest(JOB_NAME=job):
                self.assertIsNone(REPORT.full_report_url("microshift", periodic(job=job)))
        for build in bad_numbers:
            with self.subTest(BUILD_ID=build):
                self.assertIsNone(REPORT.full_report_url("microshift", periodic(build=build)))
        for pull in bad_numbers:
            with self.subTest(PULL_NUMBER=pull):
                self.assertIsNone(REPORT.full_report_url("lvm-operator", presubmit(PULL_NUMBER=pull)))
        for key in ("REPO_OWNER", "REPO_NAME"):
            for value in ("a/b", "re po", "..", "x:y", ""):
                with self.subTest(**{key: value}):
                    self.assertIsNone(REPORT.full_report_url("lvm-operator", presubmit(**{key: value})))

    def test_components_without_a_doctor_job_have_no_link(self):
        self.assertIsNone(REPORT.full_report_url("unknown", periodic()))

    def test_metadata_is_read_from_the_process_environment_by_default(self):
        with mock.patch.dict(os.environ, periodic(), clear=True):
            self.assertEqual(REPORT.full_report_url("microshift"), MICROSHIFT_URL)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(REPORT.full_report_url("microshift"))


class ReportDataTests(unittest.TestCase):
    def test_report_embeds_the_link_and_its_header_slot(self):
        html = REPORT.generate_html("Probe", {}, [], None, None, STAMP, report_url=MICROSHIFT_URL)
        self.assertEqual(payload(html)["report_url"], MICROSHIFT_URL)
        self.assertIn('<p class="report-link" id="report-link"></p>', html)

    def test_report_without_a_link_embeds_null(self):
        self.assertIsNone(payload(REPORT.generate_html("Probe", {}, [], None, None, STAMP))["report_url"])


class EntryPointTests(unittest.TestCase):
    """Runs each plugin's create-report.py symlink, as doctor-helper.sh finalize does."""

    def run_entry_point(self, plugin, component, release, prow_env):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        workdir = Path(tmpdir.name)
        (workdir / "jobs").mkdir()
        (workdir / "jobs" / f"release-{release}-summary.json").write_text(
            json.dumps({"total_failed": 0, "issues": []}))
        env = {key: value for key, value in os.environ.items() if key not in PROW_KEYS}
        env.update(prow_env)
        result = subprocess.run(
            [sys.executable, str(PLUGINS / plugin / "scripts" / "create-report.py"),
             "--component", component, "--workdir", str(workdir), release],
            capture_output=True, text=True, check=False, timeout=120, env=env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return payload((workdir / REPORT.report_filename(component)).read_text()), result.stderr

    def test_prow_runs_embed_their_own_report_artifact(self):
        for plugin, component, release, prow_env, expected in (
                ("microshift-ci", "microshift", "4.20", periodic(), MICROSHIFT_URL),
                ("lvms-ci", "lvm-operator", "main", periodic(LVMS_JOB), LVMS_URL),
                ("lvms-ci", "lvm-operator", "main", presubmit(), REHEARSAL_URL)):
            with self.subTest(plugin=plugin, job_type=prow_env["JOB_TYPE"]):
                data, stderr = self.run_entry_point(plugin, component, release, prow_env)
                self.assertEqual(data["report_url"], expected)
                self.assertIn(f"Full report link: {expected}", stderr)

    def test_reports_built_outside_prow_have_no_link(self):
        for plugin, component, release in (("microshift-ci", "microshift", "4.20"),
                                           ("lvms-ci", "lvm-operator", "main")):
            with self.subTest(plugin=plugin):
                data, stderr = self.run_entry_point(plugin, component, release, {})
                self.assertIsNone(data["report_url"])
                self.assertIn("Full report link: omitted (no valid Prow job metadata)", stderr)

    def test_invalid_metadata_leaves_the_report_without_a_link(self):
        data, stderr = self.run_entry_point("microshift-ci", "microshift", "4.20",
                                            periodic(build="not-a-build"))
        self.assertIsNone(data["report_url"])
        self.assertIn("Full report link: omitted", stderr)


@unittest.skipUnless(shutil.which("node"), "node is required")
class RendererTests(unittest.TestCase):
    def render(self, report_url, expected_href):
        with tempfile.TemporaryDirectory() as temporary:
            renderer = Path(temporary) / "renderer.js"
            renderer.write_text(REPORT.JS)
            html = Path(temporary) / "report.html"
            html.write_text(REPORT.generate_html("Probe", {}, [], None, None, STAMP, report_url=report_url))
            result = subprocess.run(
                ["node", str(HARNESS), str(renderer), "", "", str(html), "--report-link-tests", expected_href],
                capture_output=True, text=True, check=False, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS report link:", result.stdout)
        print(result.stdout.strip().splitlines()[-1])

    def test_header_links_to_the_report_artifact_in_a_new_tab(self):
        for url in (MICROSHIFT_URL, LVMS_URL):
            with self.subTest(url=url):
                self.render(url, url)

    def test_header_shows_no_link_without_a_safe_url(self):
        for url in (None, "", "javascript:alert(1)", "http://insecure.invalid/report.html",
                    "//gcs.ci.openshift.org/report.html"):
            with self.subTest(url=url):
                self.render(url, "")


if __name__ == "__main__":
    unittest.main()
