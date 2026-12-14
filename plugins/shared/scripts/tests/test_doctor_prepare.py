#!/usr/bin/env python3
"""Tests for periodic job selection in the doctor prepare stage.

Zero-dependency (stdlib unittest + importlib + tempfile). Run with:

    python3 plugins/shared/scripts/tests/test_doctor_prepare.py

Runs run-doctor.py's prepare stage against the real doctor-helper.sh with
stub Prow query and artifact download scripts, so no network is used. Covers
the MicroShift exclusion of periodic jobs whose names start with
periodic-ci-openshift-operator-framework-olm: they are left out of status
accounting, artifact download and analysis for every release, while other
jobs and the LVMS selection are unchanged.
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

OLM_PREFIX = "periodic-ci-openshift-operator-framework-olm"


def fixture_jobs(release):
    """Prow jobs as prow-jobs-for-release.sh --mode status would return them."""
    def job(name, status, build_id, job_type="periodic"):
        return {
            "job": name,
            "type": job_type,
            "status": status,
            "finished": "2026-12-14T08:00:00Z",
            "duration": "1h0m0s",
            "url": f"https://prow.example/view/{name}/{build_id}",
            "build_id": build_id,
        }

    return [
        job(f"{OLM_PREFIX}-release-{release}-periodics-e2e-microshift",
            "failure", f"{release}-1"),
        job(f"{OLM_PREFIX}-release-{release}-periodics-microshift-conformance",
            "success", f"{release}-2"),
        job(f"periodic-ci-openshift-microshift-release-{release}-periodics-e2e-aws",
            "failure", f"{release}-3"),
        job(f"periodic-ci-openshift-microshift-release-{release}-periodics-rebase",
            "success", f"{release}-4"),
        # Names the OLM repository, but not as the leading prefix.
        job(f"periodic-ci-openshift-release-master-nightly-{release}-e2e-"
            "operator-framework-olm-microshift", "failure", f"{release}-5"),
        # Same GitHub org, different repository: not the literal prefix.
        job("periodic-ci-openshift-operator-framework-operator-controller-"
            f"release-{release}-periodics-e2e-microshift", "failure", f"{release}-7"),
        job(f"pull-ci-openshift-microshift-release-{release}-e2e-aws",
            "failure", f"{release}-6", job_type="presubmit"),
    ]


STUB_PROW_JOBS = textwrap.dedent("""\
    #!/usr/bin/bash
    set -euo pipefail
    # Stub prow-jobs-for-release.sh: record the arguments, emit the fixture.
    echo "$*" >> "${STUB_DIR}/prow-jobs-args.txt"
    release="${!#}"
    cat "${STUB_DIR}/release-${release}.json"
""")

STUB_DOWNLOAD_JOBS = textwrap.dedent("""\
    #!/usr/bin/bash
    set -euo pipefail
    # Stub download-jobs.sh: record the jobs sent for download and return
    # them with an artifacts_dir, as the real script does.
    input=$(cat)
    echo "${input}" | jq -c . >> "${STUB_DIR}/download-input.jsonl"
    echo "${input}" | jq -c '[.[] | . + {artifacts_dir: ("/artifacts/" + .build_id)}]'
""")


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq"),
                     "bash and jq are required")
class PreparePeriodicSelectionTests(unittest.TestCase):
    releases = ("4.19", "4.22")

    def run_prepare(self, component):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        tmp = Path(tmpdir.name)
        stub_dir = tmp / "stub"
        stub_dir.mkdir()
        for release in self.releases:
            (stub_dir / f"release-{release}.json").write_text(
                json.dumps(fixture_jobs(release)))

        plugin_dir = tmp / "plugin"
        scripts = plugin_dir / "scripts"
        scripts.mkdir(parents=True)
        shutil.copy(SCRIPTS / "doctor-helper.sh", scripts / "doctor-helper.sh")
        (scripts / "prow-jobs-for-release.sh").write_text(STUB_PROW_JOBS)
        (scripts / "download-jobs.sh").write_text(STUB_DOWNLOAD_JOBS)

        workdir = tmp / "workdir"
        with mock.patch.object(sys, "argv", [
            str(SCRIPT), "--component", component,
            "--releases", ",".join(self.releases),
            "--workdir", str(workdir), "--stages", "prepare",
        ]):
            args = run_doctor.parse_args()
        with mock.patch.object(run_doctor, "detect_plugin_dir",
                               return_value=str(plugin_dir)), \
                mock.patch.dict("os.environ", {"STUB_DIR": str(stub_dir)}):
            pipeline = run_doctor.DoctorPipeline(args)
            self.assertTrue(pipeline.prepare(),
                            (workdir / "logs" / "prepare.log").read_text())

        downloads = [json.loads(line) for line in
                     (stub_dir / "download-input.jsonl").read_text().splitlines()]
        return pipeline, workdir, stub_dir, downloads

    def status_jobs(self, workdir, release):
        path = workdir / "jobs" / f"release-{release}-status.json"
        return {job["job"] for job in json.loads(path.read_text())}

    def test_microshift_excludes_olm_periodics_before_download(self):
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
                })
                self.assertEqual({job["job"] for job in downloaded}, {
                    f"periodic-ci-openshift-microshift-release-{release}-periodics-e2e-aws",
                    f"periodic-ci-openshift-release-master-nightly-{release}-e2e-"
                    "operator-framework-olm-microshift",
                    "periodic-ci-openshift-operator-framework-operator-controller-"
                    f"release-{release}-periodics-e2e-microshift",
                })

        summary = {info["release"]: info
                   for info in pipeline.prepare_summary["releases"]}
        for release in self.releases:
            self.assertEqual(summary[release]["total_jobs"], 4)
            self.assertEqual(summary[release]["jobs"], 3)

        analyzed = pipeline._collect_jobs_to_analyze()
        self.assertEqual(len(analyzed), 3 * len(self.releases))
        self.assertFalse([job["job_name"] for job in analyzed
                          if job["job_name"].startswith(OLM_PREFIX)])

        log_text = (workdir / "logs" / "prepare.log").read_text()
        self.assertIn("Excluded 2 periodic jobs by microshift job name prefix",
                      log_text)

    def test_lvms_keeps_olm_prefixed_periodics(self):
        pipeline, workdir, _, downloads = self.run_prepare("lvm-operator")

        self.assertEqual(len(downloads), len(self.releases))
        for release, downloaded in zip(self.releases, downloads):
            with self.subTest(release=release):
                status = self.status_jobs(workdir, release)
                self.assertEqual(len(status), 6)
                self.assertIn(
                    f"{OLM_PREFIX}-release-{release}-periodics-e2e-microshift",
                    status)
                self.assertEqual(len(downloaded), 4)

        self.assertEqual(len(pipeline._collect_jobs_to_analyze()),
                         4 * len(self.releases))
        self.assertNotIn("Excluded",
                         (workdir / "logs" / "prepare.log").read_text())


if __name__ == "__main__":
    unittest.main()
