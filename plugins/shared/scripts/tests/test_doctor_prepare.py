#!/usr/bin/env python3
"""Tests for periodic job selection in the doctor prepare stage.

Zero-dependency (stdlib unittest + importlib + tempfile). Run with:

    python3 plugins/shared/scripts/tests/test_doctor_prepare.py

Runs run-doctor.py's prepare stage against the real doctor-helper.sh and
hidden_jobs.py with stub Prow query and artifact download scripts, so no
network is used. doctor-helper.sh is symlinked into a stub plugin, as in
plugins/<plugin>/scripts/. MicroShift hides periodic jobs whose names start
with a hidden_jobs.py rule prefix in every release. They are
written with their Prow metadata and skip reason to release-<R>-hidden.json,
outside status accounting, artifact download, analysis and the bug stage's
health check. Other jobs, PR jobs and the LVMS selection are unchanged.
RealDiscoveryTests also runs the real prow-jobs-for-release.sh on a Prow
data.js fixture (served by a curl stub) to cover its job selection.
"""

import importlib.util
import json
import os
import re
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
AGGREGATOR_PREFIX = "aggregator-periodic-ci-openshift-microshift-"
AGGREGATOR_REASON = "Aggregates the results of other periodic runs."
# An aggregator periodic as Prow lists it, and the MicroShift periodic it aggregates.
AGGREGATOR_JOB = ("aggregator-periodic-ci-openshift-microshift-release-5.2-periodics-"
                  "e2e-aws-ovn-ocp-conformance")
AGGREGATED_JOB = AGGREGATOR_JOB.removeprefix("aggregator-")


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
    #!/usr/bin/env bash
    set -euo pipefail
    # Stub prow-jobs-for-release.sh: record the arguments, emit the fixture.
    echo "$*" >> "${STUB_DIR}/prow-jobs-args.txt"
    release="${!#}"
    cat "${STUB_DIR}/release-${release}.json"
""")

STUB_PR_JOBS = textwrap.dedent("""\
    #!/usr/bin/env bash
    set -euo pipefail
    # Stub prow-jobs-for-pull-requests.sh --mode detail.
    cat "${STUB_DIR}/prs.json"
""")

STUB_DOWNLOAD_JOBS = textwrap.dedent("""\
    #!/usr/bin/env bash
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

STUB_GSUTIL = textwrap.dedent("""\
    #!/usr/bin/env bash
    set -euo pipefail
    echo "$*" >> "${STUB_DIR}/gsutil-args.txt"
    if [[ "$*" == *"stat "* || "$1" == ls ]]; then
        case "${GSUTIL_PROBE:-ok}" in
            auth)
                echo "Reauthentication required." >&2
                echo "Traceback (most recent call last):" >&2
                echo "  gsutil authentication details" >&2
                exit 1 ;;
            rejected)
                # gsutil's quiet stat can fail without printing the 401.
                if [[ "$1" == ls ]]; then
                    echo "AccessDeniedException: 401 Login Required" >&2
                fi
                exit 1 ;;
            partial|denied)
                echo "AccessDeniedException: 403 Anonymous caller does not have storage.objects.get access." >&2
                exit 1 ;;
            anonymous401)
                echo "ServiceException: 401 Anonymous caller does not have storage.objects.list access." >&2
                exit 1 ;;
            bare401)
                echo "ServiceException: 401" >&2
                exit 1 ;;
            missing) echo "No URLs matched" >&2; exit 1 ;;
        esac
    elif [[ "${GSUTIL_PROBE:-ok}" == denied || "${GSUTIL_PROBE:-ok}" == rejected ||
             ( ( "${GSUTIL_PROBE:-ok}" == partial || "${GSUTIL_PROBE:-ok}" == anonymous401 ||
                 "${GSUTIL_PROBE:-ok}" == bare401 ) &&
                "$*" == *"-3/"* ) ]]; then
        echo "AccessDeniedException: 403 Anonymous caller does not have storage.objects.get access." >&2
        exit 1
    fi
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

    def run_prepare(self, component, fixture=fixture_jobs, pull_requests=False,
                    gsutil_probe=None, cache_periodics=False, previous_jobs=None,
                    cached_build_ids=()):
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
        extra_env = None
        if gsutil_probe is None:
            (scripts / "download-jobs.sh").write_text(STUB_DOWNLOAD_JOBS)
        else:
            (scripts / "download-jobs.sh").symlink_to(SCRIPTS / "download-jobs.sh")
            gsutil = stub_dir / "gsutil"
            gsutil.write_text(STUB_GSUTIL)
            gsutil.chmod(0o755)
            extra_env = {"PATH": f"{stub_dir}:{os.environ['PATH']}", "GSUTIL_PROBE": gsutil_probe}

        workdir = tmp / "workdir"
        if previous_jobs is not None:
            jobs_dir = workdir / "jobs"
            jobs_dir.mkdir(parents=True)
            (jobs_dir / f"release-{self.releases[0]}-jobs.json").write_text(json.dumps(previous_jobs))
        if cache_periodics:
            cached_build_ids = [job["build_id"] for release in self.releases for job in fixture(release)]
        for build_id in cached_build_ids:
            cached = workdir / "artifacts" / build_id
            cached.mkdir(parents=True, exist_ok=True)
            (cached / "finished.json").touch()
        pipeline = self.invoke_prepare(component, plugin_dir, stub_dir, workdir, pull_requests,
                                       extra_env, expect_success=gsutil_probe not in ("auth", "denied", "rejected"))
        downloads_path = stub_dir / "download-input.jsonl"
        downloads = ([json.loads(line) for line in downloads_path.read_text().splitlines()]
                     if downloads_path.exists() else [])
        return pipeline, workdir, stub_dir, downloads

    def invoke_prepare(self, component, plugin_dir, stub_dir, workdir, pull_requests=False,
                       extra_env=None, expect_success=True):
        argv = [str(SCRIPT), "--component", component,
                "--releases", ",".join(self.releases),
                "--workdir", str(workdir), "--stages", "prepare"]
        if pull_requests:
            argv.append("--pull-requests")
        with mock.patch.object(sys, "argv", argv):
            args = run_doctor.parse_args()
        with mock.patch.object(run_doctor, "detect_plugin_dir",
                               return_value=str(plugin_dir)), \
                mock.patch.dict("os.environ", {"STUB_DIR": str(stub_dir), **(extra_env or {})}):
            pipeline = run_doctor.DoctorPipeline(args)
            exit_code = pipeline.run()
            self.assertEqual(exit_code, 0 if expect_success else 1,
                             (workdir / "logs" / "prepare.log").read_text())
        return pipeline

    def test_artifact_auth_probe_runs_once_before_release_and_pr_downloads(self):
        for probe in ("ok", "missing"):
            with self.subTest(probe=probe):
                _, _, stub_dir, _ = self.run_prepare(
                    "microshift", pull_requests=True, gsutil_probe=probe)
                calls = (stub_dir / "gsutil-args.txt").read_text().splitlines()
                self.assertTrue(calls[0].startswith("ls "), calls)
                self.assertGreater(len(calls), 2)
                self.assertTrue(all(" cp " in call for call in calls[1:]), calls)
                self.assertTrue(any("42-1" in call for call in calls[1:]), calls)

    def test_artifact_auth_failure_aborts_prepare_before_copy(self):
        previous_jobs = [{"build_id": "previous", "artifacts_dir": "/artifacts/previous"}]
        _, workdir, stub_dir, _ = self.run_prepare(
            "microshift", gsutil_probe="auth", previous_jobs=previous_jobs)
        calls = (stub_dir / "gsutil-args.txt").read_text().splitlines()
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].startswith("ls "), calls)
        log = (workdir / "logs" / "prepare.log").read_text()
        self.assertIn("FATAL: gsutil authentication failed", log)
        self.assertIn("gcloud auth login interactively", log)
        self.assertNotIn("Traceback", log)
        [debug_log] = (workdir / "logs").glob("artifact-auth.*.log")
        self.assertIn(str(debug_log), log)
        self.assertIn("Reauthentication required.\nTraceback", debug_log.read_text())
        self.assertFalse((workdir / "prepare-summary.json").exists())
        self.assertEqual(self.jobs_file(workdir, self.releases[0], "jobs"), previous_jobs)
        self.assertFalse(list((workdir / "jobs").glob("release-*-jobs.json.*")))

    def test_rejected_credentials_abort_even_with_cached_jobs(self):
        previous_jobs = [{"build_id": "previous"}]
        _, workdir, stub_dir, _ = self.run_prepare(
            "microshift", gsutil_probe="rejected", previous_jobs=previous_jobs,
            cached_build_ids=("4.19-3",))
        [probe] = (stub_dir / "gsutil-args.txt").read_text().splitlines()
        self.assertTrue(probe.startswith("ls "))
        self.assertTrue(probe.endswith("4.19-5/*"))
        self.assertIn("FATAL: gsutil authentication failed", (workdir / "logs" / "prepare.log").read_text())
        [debug_log] = (workdir / "logs").glob("artifact-auth.*.log")
        self.assertIn("401 Login Required", debug_log.read_text())
        self.assertEqual(self.jobs_file(workdir, self.releases[0], "jobs"), previous_jobs)

    def test_cached_periodics_defer_auth_probe_until_first_uncached_batch(self):
        for pull_requests in (False, True):
            with self.subTest(pull_requests=pull_requests):
                _, _, stub_dir, _ = self.run_prepare(
                    "microshift", pull_requests=pull_requests, gsutil_probe="ok",
                    cache_periodics=True)
                calls = stub_dir / "gsutil-args.txt"
                if pull_requests:
                    self.assertIn("42-1/*", calls.read_text().splitlines()[0])
                else:
                    self.assertFalse(calls.exists())

    def test_object_access_denial_does_not_abort_partial_batch(self):
        for probe in ("partial", "anonymous401", "bare401"):
            with self.subTest(probe=probe):
                _, workdir, _, _ = self.run_prepare("microshift", gsutil_probe=probe)
                log = (workdir / "logs" / "prepare.log").read_text()
                self.assertIn("Done: 2 downloaded/cached, 1 failed.", log)
                self.assertNotIn("FATAL: gsutil authentication failed", log)
                for release in self.releases:
                    jobs = self.jobs_file(workdir, release, "jobs")
                    self.assertEqual([job["build_id"] for job in jobs], [f"{release}-5", f"{release}-7"])

    def test_batch_with_no_available_artifacts_aborts_prepare(self):
        _, workdir, stub_dir, _ = self.run_prepare("microshift", gsutil_probe="denied")
        log = (workdir / "logs" / "prepare.log").read_text()
        self.assertIn("Done: 0 downloaded/cached, 3 failed.", log)
        self.assertIn("FATAL: No requested job artifacts were downloaded or cached", log)
        self.assertNotIn("FATAL: gsutil authentication failed", log)
        calls = (stub_dir / "gsutil-args.txt").read_text().splitlines()
        self.assertEqual(sum(" cp " in call for call in calls), 3)
        self.assertFalse((workdir / "prepare-summary.json").exists())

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
            "#!/usr/bin/env bash\nset -euo pipefail\necho 'prow unavailable' >&2\nexit 1\n")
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


def prow_run(name, state, started, build_id, job_type="periodic"):
    """A run as Prow's data.js lists it, the input of prow-jobs-for-release.sh."""
    return {"job": name, "type": job_type, "state": state, "started": str(started),
            "finished": f"2026-12-14T09:{started:02d}:00Z", "duration": "1h0m0s",
            "url": f"https://prow.example/view/{name}/{build_id}", "build_id": build_id}


PROW_DATA_URL = "https://prow.ci.openshift.org/data.js"
SERIAL_AGGREGATOR_JOB = AGGREGATOR_JOB + "-serial"
OTHER_AGGREGATOR_JOB = "aggregator-periodic-ci-openshift-release-master-nightly-5.2-e2e-aws-ovn-microshift"
# Names both components: hidden for MicroShift, kept for LVMS.
LVMS_AGGREGATOR_JOB = AGGREGATOR_PREFIX + "release-5.2-periodics-e2e-lvm-operator"
PROW_DATA = [
    # An older passing and a newer failing run: only the latest run is kept.
    prow_run(AGGREGATOR_JOB, "success", 1, "5.2-1"),
    prow_run(AGGREGATOR_JOB, "failure", 2, "5.2-2"),
    prow_run(SERIAL_AGGREGATOR_JOB, "success", 3, "5.2-3"),
    prow_run(AGGREGATED_JOB, "failure", 4, "5.2-4"),
    prow_run("periodic-ci-openshift-microshift-release-5.2-periodics-rebase-on-nightlies",
             "success", 5, "5.2-5"),
    prow_run(f"{OLM_PREFIX}-release-5.2-periodics-e2e-microshift", "failure", 6, "5.2-6"),
    prow_run(LVMS_AGGREGATOR_JOB, "failure", 7, "5.2-7"),
    # Not periodic: dropped before classification, although the prefix matches.
    prow_run(AGGREGATOR_PREFIX + "release-5.2-presubmit-check", "failure", 8, "5.2-8",
             job_type="presubmit"),
    # Release 5.1: only the aggregator failed.
    prow_run(AGGREGATOR_JOB.replace("5.2", "5.1"), "failure", 9, "5.1-9"),
    prow_run(AGGREGATED_JOB.replace("5.2", "5.1"), "success", 10, "5.1-10"),
    # Another repository's aggregator that mentions MicroShift: discovered, stays visible.
    prow_run(OTHER_AGGREGATOR_JOB, "success", 13, "5.2-13"),
    # Never selected: a release that is not requested, and a non-MicroShift aggregator.
    prow_run(AGGREGATOR_JOB.replace("5.2", "5.0"), "failure", 11, "5.0-11"),
    prow_run("aggregator-periodic-ci-openshift-release-master-nightly-5.2-e2e-aws-ovn",
             "failure", 12, "5.2-12"),
]

STUB_CURL = textwrap.dedent(f"""\
    #!/usr/bin/env bash
    set -euo pipefail
    # Stub curl for prow-jobs-for-release.sh, run from PATH: serve the data.js fixture.
    echo "$*" >> "${{STUB_DIR}}/curl-args.txt"
    [[ "${{!#}}" == "{PROW_DATA_URL}" ]] || exit 22
    cat "${{STUB_DIR}}/data.js"
""")


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq"),
                     "bash and jq are required")
class RealDiscoveryTests(unittest.TestCase):
    """Aggregator periodics through the real Prow query, prepare and analysis job list."""

    releases = ("5.2", "5.1")
    invoke_prepare = PreparePeriodicSelectionTests.invoke_prepare
    jobs_file = PreparePeriodicSelectionTests.jobs_file

    def run_prepare(self, component):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        tmp = Path(tmpdir.name)
        stub_dir = tmp / "stub"
        stub_dir.mkdir()
        (stub_dir / "data.js").write_text(json.dumps(PROW_DATA))
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "curl").write_text(STUB_CURL)
        (bin_dir / "curl").chmod(0o755)

        scripts = tmp / "plugin" / "scripts"
        scripts.mkdir(parents=True)
        for name in ("doctor-helper.sh", "prow-jobs-for-release.sh"):
            (scripts / name).symlink_to(SCRIPTS / name)
        (scripts / "download-jobs.sh").write_text(STUB_DOWNLOAD_JOBS)

        workdir = tmp / "workdir"
        pipeline = self.invoke_prepare(
            component, scripts.parent, stub_dir, workdir,
            extra_env={"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})
        self.assertEqual((stub_dir / "curl-args.txt").read_text().count(PROW_DATA_URL),
                         len(self.releases))
        downloads_path = stub_dir / "download-input.jsonl"
        downloads = ([[job["job"] for job in json.loads(line)]
                      for line in downloads_path.read_text().splitlines()]
                     if downloads_path.exists() else [])
        return pipeline, workdir, downloads

    def names(self, workdir, release, kind):
        return {job["job"] for job in self.jobs_file(workdir, release, kind)}

    def test_microshift_hides_aggregator_periodics_found_by_discovery(self):
        pipeline, workdir, downloads = self.run_prepare("microshift")
        runs = {run["build_id"]: run for run in PROW_DATA}

        def hidden(build_id, reason=AGGREGATOR_REASON):
            """The hidden entry for a fixture run: its Prow metadata and the reason."""
            run = runs[build_id]
            return {"job": run["job"], "status": run["state"], "finished": run["finished"],
                    "url": run["url"], "reason": reason}

        self.assertEqual(self.names(workdir, "5.2", "status"), {
            AGGREGATED_JOB, OTHER_AGGREGATOR_JOB,
            "periodic-ci-openshift-microshift-release-5.2-periodics-rebase-on-nightlies"})
        # The aggregator's latest run (5.2-2, failed) is kept, not the older pass.
        self.assertEqual(
            {job["job"]: job for job in self.jobs_file(workdir, "5.2", "hidden")}, {
                AGGREGATOR_JOB: hidden("5.2-2"),
                SERIAL_AGGREGATOR_JOB: hidden("5.2-3"),
                LVMS_AGGREGATOR_JOB: hidden("5.2-7"),
                f"{OLM_PREFIX}-release-5.2-periodics-e2e-microshift": hidden("5.2-6", OLM_REASON),
            })
        self.assertEqual(self.names(workdir, "5.1", "status"),
                         {AGGREGATED_JOB.replace("5.2", "5.1")})
        self.assertEqual(self.jobs_file(workdir, "5.1", "hidden"), [hidden("5.1-9")])
        selected = set().union(*(self.names(workdir, release, kind)
                                 for release in self.releases
                                 for kind in ("status", "hidden")))
        self.assertFalse({AGGREGATOR_PREFIX + "release-5.2-presubmit-check",
                          AGGREGATOR_JOB.replace("5.2", "5.0"),
                          "aggregator-periodic-ci-openshift-release-master-nightly-5.2-e2e-aws-ovn"}
                         & selected)

        # Only the visible failure is downloaded and analyzed; 5.1 stays healthy.
        self.assertEqual(downloads, [[AGGREGATED_JOB]])
        self.assertEqual([(job["release"], job["job_name"])
                          for job in pipeline._collect_jobs_to_analyze()],
                         [("5.2", AGGREGATED_JOB)])
        self.assertEqual([(info["release"], info["total_jobs"], info["jobs"])
                          for info in pipeline.prepare_summary["releases"]],
                         [("5.2", 3, 1), ("5.1", 1, 0)])
        self.assertFalse(search_bugs._confirmed_no_failures(str(workdir), "5.2"))
        self.assertTrue(search_bugs._confirmed_no_failures(str(workdir), "5.1"))
        log_text = (workdir / "logs" / "prepare.log").read_text()
        self.assertEqual(re.findall(r"Hidden periodic jobs \(microshift rules, listed in the "
                                    r"report, not analyzed\): (\d+)", log_text), ["4", "1"])

    def test_lvms_keeps_aggregator_periodics(self):
        pipeline, workdir, downloads = self.run_prepare("lvm-operator")

        self.assertEqual(self.names(workdir, "5.2", "status"), {LVMS_AGGREGATOR_JOB})
        self.assertEqual(self.jobs_file(workdir, "5.2", "hidden"), [])
        self.assertEqual(downloads, [[LVMS_AGGREGATOR_JOB]])
        self.assertEqual([job["job_name"] for job in pipeline._collect_jobs_to_analyze()],
                         [LVMS_AGGREGATOR_JOB])
        self.assertFalse(search_bugs._confirmed_no_failures(str(workdir), "5.2"))


if __name__ == "__main__":
    unittest.main()
