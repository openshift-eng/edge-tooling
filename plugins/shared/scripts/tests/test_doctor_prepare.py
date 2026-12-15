#!/usr/bin/env python3
"""Tests for periodic job selection in the doctor prepare stage.

Zero-dependency (stdlib unittest + importlib + tempfile). Run with:

    python3 plugins/shared/scripts/tests/test_doctor_prepare.py

Runs run-doctor.py's prepare stage against the real doctor-helper.sh and
hidden_jobs.py with stub Prow query and artifact download scripts, so no
network is used. doctor-helper.sh is symlinked into a stub plugin, as in
plugins/<plugin>/scripts/. MicroShift hides periodic jobs whose names start
with periodic-ci-openshift-operator-framework-olm in every release. They are
written with their Prow metadata and skip reason to release-<R>-hidden.json,
outside status accounting, artifact download, analysis and the bug stage's
health check. Other jobs, PR jobs and the LVMS selection are unchanged.
"""

import importlib.util
import json
import shutil
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent
SCRIPT = SCRIPTS / "run-doctor.py"
SPEC = importlib.util.spec_from_file_location("run_doctor_prepare_under_test", SCRIPT)
run_doctor = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(run_doctor)
SEARCH_BUGS_SPEC = importlib.util.spec_from_file_location(
    "search_bugs_prepare_under_test", SCRIPTS / "search-bugs.py")
search_bugs = importlib.util.module_from_spec(SEARCH_BUGS_SPEC)
SEARCH_BUGS_SPEC.loader.exec_module(search_bugs)

OLM_PREFIX = "periodic-ci-openshift-operator-framework-olm"
OLM_REASON = "Defined in the openshift/operator-framework-olm CI configuration, not MicroShift's."


def prow_job(name, status, build_id, job_type="periodic"):
    """A Prow job as prow-jobs-for-release.sh --mode status returns it."""
    return {
        "job": name,
        "type": job_type,
        "status": status,
        "finished": f"2026-12-14T08:{int(build_id.rsplit('-', 1)[1]):02d}:00Z",
        "duration": "1h0m0s",
        "url": f"https://prow.example/view/{name}/{build_id}",
        "build_id": build_id,
    }


def olm_failing(release):
    return prow_job(f"{OLM_PREFIX}-release-{release}-periodics-e2e-microshift",
                    "failure", f"{release}-1")


def olm_passing(release):
    return prow_job(f"{OLM_PREFIX}-release-{release}-periodics-microshift-conformance",
                    "success", f"{release}-2")


def fixture_jobs(release):
    """Prow jobs for one release: OLM-prefixed and other periodic and PR jobs."""
    return [
        olm_failing(release),
        olm_passing(release),
        prow_job(f"periodic-ci-openshift-microshift-release-{release}-periodics-e2e-aws",
                 "failure", f"{release}-3"),
        prow_job(f"periodic-ci-openshift-microshift-release-{release}-periodics-rebase",
                 "success", f"{release}-4"),
        # Names the OLM repository, but not as the leading prefix.
        prow_job(f"periodic-ci-openshift-release-master-nightly-{release}-e2e-"
                 "operator-framework-olm-microshift", "failure", f"{release}-5"),
        # Same GitHub org, different repository: not the literal prefix.
        prow_job("periodic-ci-openshift-operator-framework-operator-controller-"
                 f"release-{release}-periodics-e2e-microshift", "failure", f"{release}-7"),
        # The full literal prefix, but not at the start of the name.
        prow_job(f"rehearse-1234-{OLM_PREFIX}-release-{release}-periodics-e2e-microshift",
                 "success", f"{release}-9"),
        prow_job(f"pull-ci-openshift-microshift-release-{release}-e2e-aws",
                 "failure", f"{release}-6", job_type="presubmit"),
        # Not periodic, so neither counted nor hidden, despite the prefix.
        prow_job(f"{OLM_PREFIX}-release-{release}-presubmit-e2e-microshift",
                 "failure", f"{release}-8", job_type="presubmit"),
    ]


def only_olm_fails(release):
    """Every non-OLM periodic job passed; only the OLM job failed."""
    return [
        olm_failing(release),
        olm_passing(release),
        prow_job(f"periodic-ci-openshift-microshift-release-{release}-periodics-rebase",
                 "success", f"{release}-4"),
    ]


STUB_PROW_JOBS = textwrap.dedent("""\
    #!/usr/bin/bash
    set -euo pipefail
    # Stub prow-jobs-for-release.sh: record the arguments, emit the fixture.
    echo "$*" >> "${STUB_DIR}/prow-jobs-args.txt"
    release="${!#}"
    cat "${STUB_DIR}/release-${release}.json"
""")

STUB_PR_JOBS = textwrap.dedent("""\
    #!/usr/bin/bash
    set -euo pipefail
    # Stub prow-jobs-for-pull-requests.sh --mode detail.
    cat "${STUB_DIR}/prs.json"
""")

STUB_DOWNLOAD_JOBS = textwrap.dedent("""\
    #!/usr/bin/bash
    set -euo pipefail
    # Stub download-jobs.sh: record the jobs sent for download and return
    # them flattened with an artifacts_dir, as the real script does.
    input=$(cat)
    echo "${input}" | jq -c . >> "${STUB_DIR}/download-input.jsonl"
    echo "${input}" | jq -c '
        (if (.[0].jobs) then [.[] | .pr_number as $pr | .jobs[] | . + {pr_number: $pr}]
         else . end)
        | [.[] | . + {artifacts_dir: ("/artifacts/" + .build_id)}]'
""")

# A rebase PR whose failed job happens to carry the OLM prefix: PR jobs are
# never hidden.
PR_OLM_JOB = f"{OLM_PREFIX}-pull-e2e-microshift"
PRS = [{
    "pr_number": 42, "title": "rebase-release-4.22", "url": "https://github.example/pr/42",
    "jobs": [
        {"job": PR_OLM_JOB, "status": "FAILURE",
         "url": "https://prow.example/view/pr/42-1", "build_id": "pr-42-1"},
        {"job": "pull-ci-openshift-microshift-main-e2e-aws", "status": "SUCCESS",
         "url": "https://prow.example/view/pr/42-2", "build_id": "pr-42-2"},
    ],
}]


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq"),
                     "bash and jq are required")
class PreparePeriodicSelectionTests(unittest.TestCase):
    releases = ("4.19", "4.22")

    def run_prepare(self, component, fixture=fixture_jobs, pull_requests=False):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        tmp = Path(tmpdir.name)
        stub_dir = tmp / "stub"
        stub_dir.mkdir()
        for release in self.releases:
            (stub_dir / f"release-{release}.json").write_text(json.dumps(fixture(release)))
        (stub_dir / "prs.json").write_text(json.dumps(PRS))

        plugin_dir = tmp / "plugin"
        scripts = plugin_dir / "scripts"
        scripts.mkdir(parents=True)
        # Symlinked like plugins/<plugin>/scripts/doctor-helper.sh, so the
        # stubs come from the plugin and hidden_jobs.py from shared/scripts.
        (scripts / "doctor-helper.sh").symlink_to(SCRIPTS / "doctor-helper.sh")
        (scripts / "prow-jobs-for-release.sh").write_text(STUB_PROW_JOBS)
        (scripts / "prow-jobs-for-pull-requests.sh").write_text(STUB_PR_JOBS)
        (scripts / "download-jobs.sh").write_text(STUB_DOWNLOAD_JOBS)

        workdir = tmp / "workdir"
        pipeline = self.invoke_prepare(component, plugin_dir, stub_dir, workdir, pull_requests)
        downloads_path = stub_dir / "download-input.jsonl"
        downloads = ([json.loads(line) for line in downloads_path.read_text().splitlines()]
                     if downloads_path.exists() else [])
        return pipeline, workdir, stub_dir, downloads

    def invoke_prepare(self, component, plugin_dir, stub_dir, workdir, pull_requests=False):
        argv = [str(SCRIPT), "--component", component,
                "--releases", ",".join(self.releases),
                "--workdir", str(workdir), "--stages", "prepare"]
        if pull_requests:
            argv.append("--pull-requests")
        with mock.patch.object(sys, "argv", argv):
            args = run_doctor.parse_args()
        with mock.patch.object(run_doctor, "detect_plugin_dir",
                               return_value=str(plugin_dir)), \
                mock.patch.dict("os.environ", {"STUB_DIR": str(stub_dir)}):
            pipeline = run_doctor.DoctorPipeline(args)
            self.assertTrue(pipeline.prepare(),
                            (workdir / "logs" / "prepare.log").read_text())
        return pipeline

    def jobs_file(self, workdir, release, kind):
        return json.loads((workdir / "jobs" / f"release-{release}-{kind}.json").read_text())

    def status_jobs(self, workdir, release):
        return {job["job"] for job in self.jobs_file(workdir, release, "status")}

    def test_microshift_hides_olm_periodics_before_download(self):
        pipeline, workdir, stub_dir, downloads = self.run_prepare("microshift")

        # The shared Prow query is called unchanged for every release.
        self.assertEqual(
            (stub_dir / "prow-jobs-args.txt").read_text().splitlines(),
            [f"--mode status microshift {r}" for r in self.releases])

        self.assertEqual(len(downloads), len(self.releases))
        for release, downloaded in zip(self.releases, downloads):
            with self.subTest(release=release):
                self.assertEqual(self.status_jobs(workdir, release), {
                    f"periodic-ci-openshift-microshift-release-{release}-periodics-e2e-aws",
                    f"periodic-ci-openshift-microshift-release-{release}-periodics-rebase",
                    f"periodic-ci-openshift-release-master-nightly-{release}-e2e-"
                    "operator-framework-olm-microshift",
                    "periodic-ci-openshift-operator-framework-operator-controller-"
                    f"release-{release}-periodics-e2e-microshift",
                    f"rehearse-1234-{OLM_PREFIX}-release-{release}-periodics-e2e-microshift",
                })
                self.assertEqual({job["job"] for job in downloaded}, {
                    f"periodic-ci-openshift-microshift-release-{release}-periodics-e2e-aws",
                    f"periodic-ci-openshift-release-master-nightly-{release}-e2e-"
                    "operator-framework-olm-microshift",
                    "periodic-ci-openshift-operator-framework-operator-controller-"
                    f"release-{release}-periodics-e2e-microshift",
                })
                # The failing and the successful OLM job keep the existing
                # Prow name, latest status, finish time and run link, plus
                # the reason analysis was skipped.
                self.assertEqual(self.jobs_file(workdir, release, "hidden"), [
                    {"job": job["job"], "status": job["status"],
                     "finished": job["finished"], "url": job["url"],
                     "reason": OLM_REASON}
                    for job in (olm_failing(release), olm_passing(release))
                ])

        # Headline counts are unchanged by the hidden jobs.
        summary = {info["release"]: info
                   for info in pipeline.prepare_summary["releases"]}
        for release in self.releases:
            self.assertEqual(summary[release]["total_jobs"], 5)
            self.assertEqual(summary[release]["jobs"], 3)

        analyzed = pipeline._collect_jobs_to_analyze()
        self.assertEqual(len(analyzed), 3 * len(self.releases))
        self.assertFalse([job["job_name"] for job in analyzed
                          if job["job_name"].startswith(OLM_PREFIX)])

        log_text = (workdir / "logs" / "prepare.log").read_text()
        self.assertIn("Hidden periodic jobs (microshift rules, listed in the report, "
                      "not analyzed): 2", log_text)

    def test_hidden_failures_do_not_count_as_failures(self):
        pipeline, workdir, _, downloads = self.run_prepare("microshift", only_olm_fails)

        # Nothing visible failed: no download, no analysis, healthy release.
        self.assertEqual(downloads, [])
        self.assertEqual(pipeline._collect_jobs_to_analyze(), [])
        for release in self.releases:
            with self.subTest(release=release):
                self.assertEqual(self.jobs_file(workdir, release, "jobs"), [])
                self.assertEqual([job["status"] for job in
                                  self.jobs_file(workdir, release, "status")], ["success"])
                self.assertEqual([job["status"] for job in
                                  self.jobs_file(workdir, release, "hidden")],
                                 ["failure", "success"])
                self.assertTrue(search_bugs._confirmed_no_failures(str(workdir), release))

    def test_lvms_counts_the_same_olm_failure(self):
        pipeline, workdir, _, downloads = self.run_prepare("lvm-operator", only_olm_fails)

        self.assertEqual([[job["job"] for job in downloaded] for downloaded in downloads],
                         [[olm_failing(release)["job"]] for release in self.releases])
        self.assertEqual(len(pipeline._collect_jobs_to_analyze()), len(self.releases))
        for release in self.releases:
            with self.subTest(release=release):
                self.assertEqual(self.jobs_file(workdir, release, "hidden"), [])
                self.assertFalse(search_bugs._confirmed_no_failures(str(workdir), release))

    def test_pr_jobs_are_never_hidden(self):
        pipeline, workdir, _, downloads = self.run_prepare("microshift", pull_requests=True)

        self.assertEqual(len(downloads), len(self.releases) + 1)
        # The PR with a failed job is downloaded as before, OLM-named job included.
        self.assertEqual(downloads[-1], PRS)
        status = json.loads((workdir / "jobs" / "prs-status.json").read_text())
        self.assertEqual([(pr["failed"], pr["passed"]) for pr in status], [(1, 1)])
        analyzed = [(job["release"], job["job_name"])
                    for job in pipeline._collect_jobs_to_analyze()]
        self.assertIn(("prs", PR_OLM_JOB), analyzed)
        self.assertEqual(pipeline.prepare_summary["prs"]["jobs"], 2)

    def test_collection_error_resets_hidden_file(self):
        _, workdir, stub_dir, _ = self.run_prepare("microshift")
        for release in self.releases:
            self.assertEqual(len(self.jobs_file(workdir, release, "hidden")), 2)
        # A rerun in the same workdir whose collection fails must not leave
        # the previous run's hidden jobs behind.
        plugin_dir = workdir.parent / "plugin"
        (plugin_dir / "scripts" / "prow-jobs-for-release.sh").write_text(
            "#!/usr/bin/bash\necho 'prow unavailable' >&2\nexit 1\n")
        pipeline = self.invoke_prepare("microshift", plugin_dir, stub_dir, workdir)
        self.assertEqual([info.get("error") for info in pipeline.prepare_summary["releases"]],
                         ["prow unavailable"] * len(self.releases))
        for release in self.releases:
            with self.subTest(release=release):
                self.assertEqual(self.jobs_file(workdir, release, "hidden"), [])
                self.assertEqual(self.jobs_file(workdir, release, "status"), [])

    def test_lvms_keeps_olm_prefixed_periodics(self):
        pipeline, workdir, _, downloads = self.run_prepare("lvm-operator")

        self.assertEqual(len(downloads), len(self.releases))
        for release, downloaded in zip(self.releases, downloads):
            with self.subTest(release=release):
                status = self.status_jobs(workdir, release)
                self.assertEqual(len(status), 7)
                self.assertIn(
                    f"{OLM_PREFIX}-release-{release}-periodics-e2e-microshift",
                    status)
                self.assertEqual(len(downloaded), 4)
                self.assertEqual(self.jobs_file(workdir, release, "hidden"), [])

        self.assertEqual(len(pipeline._collect_jobs_to_analyze()),
                         4 * len(self.releases))
        self.assertNotIn("Hidden periodic jobs", (workdir / "logs" / "prepare.log").read_text())


if __name__ == "__main__":
    unittest.main()
