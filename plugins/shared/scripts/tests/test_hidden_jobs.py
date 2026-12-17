#!/usr/bin/env python3
"""Tests for the CI doctor hidden job rules.

Zero-dependency (stdlib unittest + importlib + tempfile). Run with:

    python3 plugins/shared/scripts/tests/test_hidden_jobs.py

Covers hidden_jobs.py: which jobs each component hides (only jobs of a rule's
type whose names start with its literal prefix), the reason each rule gives,
the metadata a hidden job keeps, and the command doctor-helper.sh runs.
test_doctor_prepare.py covers the same rules through the prepare stage.
"""

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent
HIDDEN_JOBS_SCRIPT = SCRIPTS / "hidden_jobs.py"
SPEC = importlib.util.spec_from_file_location("hidden_jobs_under_test", HIDDEN_JOBS_SCRIPT)
hidden_jobs = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hidden_jobs)

OLM_PREFIX = "periodic-ci-openshift-operator-framework-olm"
OLM_REASON = "Defined in the openshift/operator-framework-olm CI configuration, not MicroShift's."
AGGREGATOR_PREFIX = "aggregator-periodic-ci-openshift-microshift-"
AGGREGATOR_REASON = "Aggregates the results of other periodic runs."
# An aggregator periodic as Prow lists it.
AGGREGATOR_JOB = ("aggregator-periodic-ci-openshift-microshift-release-5.2-periodics-"
                  "e2e-aws-ovn-ocp-conformance")


def prow_job(name, job_type="periodic", status="failure", build_id="1"):
    """A job as prow-jobs-for-release.sh --mode status returns it."""
    return {
        "job": name,
        "type": job_type,
        "status": status,
        "finished": "2026-12-14T08:00:00Z",
        "duration": "1h0m0s",
        "url": f"https://prow.example/view/{name}/{build_id}",
        "build_id": build_id,
    }


class HiddenJobRuleTests(unittest.TestCase):
    def test_rules_are_python_literals_with_reasons(self):
        self.assertEqual(set(hidden_jobs.HIDDEN_JOB_RULES), {"microshift"})
        rules = hidden_jobs.HIDDEN_JOB_RULES["microshift"]
        self.assertEqual([(r.prefix, r.job_type, r.reason) for r in rules],
                         [(OLM_PREFIX, "periodic", OLM_REASON),
                          (AGGREGATOR_PREFIX, "periodic", AGGREGATOR_REASON)])
        for component_rules in hidden_jobs.HIDDEN_JOB_RULES.values():
            for rule in component_rules:
                with self.subTest(prefix=rule.prefix):
                    self.assertTrue(rule.reason.strip())
                    self.assertEqual(rule.job_type, "periodic")

    def test_microshift_hides_only_the_leading_literal_prefix(self):
        hidden = [
            f"{OLM_PREFIX}-release-4.19-periodics-e2e-microshift",
            f"{OLM_PREFIX}-release-4.22-periodics-microshift-conformance",
            f"{OLM_PREFIX}-master-periodics-e2e-microshift",
            # A literal prefix: no separator is required after it.
            f"{OLM_PREFIX}x-release-4.19-periodics-e2e-microshift",
            OLM_PREFIX,
        ]
        kept = [
            # The OLM repository named later in the job name.
            ("periodic-ci-openshift-release-master-nightly-4.19-e2e-"
             "operator-framework-olm-microshift"),
            # Same GitHub org, different repository.
            ("periodic-ci-openshift-operator-framework-operator-controller-"
             "release-4.19-periodics-e2e-microshift"),
            "periodic-ci-openshift-microshift-release-4.19-periodics-e2e-aws",
            # The full literal prefix, but not at the start of the name.
            f"rehearse-1234-{OLM_PREFIX}-release-4.19-periodics-e2e-microshift",
            # Literal, case-sensitive prefix: no trimming or case folding.
            f" {OLM_PREFIX}-release-4.19-periodics-e2e-microshift",
            f"{OLM_PREFIX.upper()}-release-4.19-periodics-e2e-microshift",
            OLM_PREFIX[:-1],
        ]
        for name in hidden:
            with self.subTest(hidden=name):
                self.assertEqual(
                    hidden_jobs.hidden_reason("microshift", prow_job(name)), OLM_REASON)
        for name in kept:
            with self.subTest(kept=name):
                self.assertIsNone(hidden_jobs.hidden_reason("microshift", prow_job(name)))

    def test_microshift_hides_aggregator_periodics_by_leading_prefix(self):
        hidden = [
            AGGREGATOR_JOB,
            "aggregator-periodic-ci-openshift-microshift-release-4.22-periodics-e2e-aws-tests",
            AGGREGATOR_PREFIX,
        ]
        kept = [
            # The aggregated MicroShift periodic itself.
            AGGREGATOR_JOB.removeprefix("aggregator-"),
            # The prefix ends with "-": a longer name that starts with "microshift" does not match.
            AGGREGATOR_PREFIX.rstrip("-"),
            AGGREGATOR_JOB.replace("-microshift-", "-microshiftx-"),
            # Aggregators of other repositories, even when they mention MicroShift.
            "aggregator-periodic-ci-openshift-release-master-nightly-5.2-e2e-aws-ovn-microshift",
            # The prefix later in the name, or with different case or whitespace.
            f"rehearse-1234-{AGGREGATOR_JOB}",
            f" {AGGREGATOR_JOB}",
            AGGREGATOR_JOB.replace("aggregator-", "Aggregator-", 1),
        ]
        for name in hidden:
            with self.subTest(hidden=name):
                self.assertEqual(
                    hidden_jobs.hidden_reason("microshift", prow_job(name)), AGGREGATOR_REASON)
        for name in kept:
            with self.subTest(kept=name):
                self.assertIsNone(hidden_jobs.hidden_reason("microshift", prow_job(name)))
        for job_type in ("presubmit", "postsubmit", "batch"):
            with self.subTest(job_type=job_type):
                self.assertIsNone(hidden_jobs.hidden_reason(
                    "microshift", prow_job(AGGREGATOR_JOB, job_type=job_type)))
        self.assertIsNone(hidden_jobs.hidden_reason("lvm-operator", prow_job(AGGREGATOR_JOB)))

    def test_rules_apply_to_periodic_jobs_of_their_component_only(self):
        name = f"{OLM_PREFIX}-release-4.19-periodics-e2e-microshift"
        for job_type in ("presubmit", "postsubmit", "batch", "", None):
            with self.subTest(job_type=job_type):
                self.assertIsNone(hidden_jobs.hidden_reason(
                    "microshift", prow_job(name, job_type=job_type)))
        untyped = prow_job(name)
        del untyped["type"]
        self.assertIsNone(hidden_jobs.hidden_reason("microshift", untyped))
        for component in ("lvm-operator", "unknown", ""):
            with self.subTest(component=component):
                self.assertIsNone(hidden_jobs.hidden_reason(component, prow_job(name)))

    def test_every_rule_applies_with_its_own_reason_and_type(self):
        rules = (
            hidden_jobs.HiddenJobRule(prefix="a-", reason="reason a"),
            hidden_jobs.HiddenJobRule(prefix="b-", reason="reason b", job_type="postsubmit"),
            hidden_jobs.HiddenJobRule(prefix="a-x", reason="reason a-x"),
        )
        with mock.patch.dict(hidden_jobs.HIDDEN_JOB_RULES, {"demo": rules}):
            def reason(name, job_type="periodic"):
                return hidden_jobs.hidden_reason("demo", prow_job(name, job_type=job_type))

            self.assertEqual(reason("a-1"), "reason a")
            self.assertEqual(reason("b-1", "postsubmit"), "reason b")
            self.assertIsNone(reason("b-1"))
            # The first matching rule gives the reason.
            self.assertEqual(reason("a-x1"), "reason a")
            self.assertIsNone(reason("c-1"))
            self.assertIsNone(hidden_jobs.hidden_reason("microshift", prow_job("a-1")))

    def test_malformed_jobs_are_never_hidden(self):
        for job in (None, "job", [], {}, {"type": "periodic"},
                    {"type": "periodic", "job": None}, {"type": "periodic", "job": 7}):
            with self.subTest(job=job):
                self.assertIsNone(hidden_jobs.hidden_reason("microshift", job))

    def test_split_keeps_visible_jobs_and_hidden_metadata(self):
        failing = prow_job(f"{OLM_PREFIX}-release-4.19-e2e", status="failure", build_id="1")
        passing = prow_job(f"{OLM_PREFIX}-release-4.19-conformance", status="success",
                           build_id="2")
        running = {"job": f"{OLM_PREFIX}-release-4.19-upgrade", "type": "periodic",
                   "status": "pending", "url": "https://prow.example/view/run/3"}
        kept = [prow_job("periodic-ci-openshift-microshift-release-4.19-e2e-aws", build_id="4"),
                prow_job("periodic-ci-openshift-microshift-release-4.19-rebase",
                         status="success", build_id="5")]
        jobs = [failing, kept[0], passing, running, kept[1]]

        visible, hidden = hidden_jobs.split_jobs("microshift", jobs)

        self.assertEqual(visible, kept)
        self.assertIs(visible[0], kept[0])
        self.assertEqual(hidden, [
            {"job": failing["job"], "status": "failure", "finished": failing["finished"],
             "url": failing["url"], "reason": OLM_REASON},
            {"job": passing["job"], "status": "success", "finished": passing["finished"],
             "url": passing["url"], "reason": OLM_REASON},
            # A field Prow did not return stays absent rather than invented.
            {"job": running["job"], "status": "pending", "url": running["url"],
             "reason": OLM_REASON},
        ])

        self.assertEqual(hidden_jobs.split_jobs("lvm-operator", jobs), (jobs, []))

    def test_command_writes_visible_and_hidden_files(self):
        jobs = [prow_job(f"{OLM_PREFIX}-release-4.22-e2e", build_id="1"),
                prow_job("periodic-ci-openshift-microshift-release-4.22-e2e-aws", build_id="2")]
        with tempfile.TemporaryDirectory() as tmp:
            visible_out = Path(tmp) / "status.json"
            hidden_out = Path(tmp) / "hidden.json"
            result = subprocess.run(
                [sys.executable, str(HIDDEN_JOBS_SCRIPT), "--component", "microshift",
                 "--visible-out", str(visible_out), "--hidden-out", str(hidden_out)],
                input=json.dumps(jobs), capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(visible_out.read_text()), jobs[1:])
            self.assertEqual([job["job"] for job in json.loads(hidden_out.read_text())],
                             [jobs[0]["job"]])

            result = subprocess.run(
                [sys.executable, str(HIDDEN_JOBS_SCRIPT), "--component", "microshift",
                 "--visible-out", str(visible_out), "--hidden-out", str(hidden_out)],
                input=json.dumps({"job": "x"}), capture_output=True, text=True, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("JSON array", result.stderr)

            for bad_input in ("", "not json"):
                with self.subTest(stdin=bad_input):
                    result = subprocess.run(
                        [sys.executable, str(HIDDEN_JOBS_SCRIPT), "--component", "microshift",
                         "--visible-out", str(visible_out), "--hidden-out", str(hidden_out)],
                        input=bad_input, capture_output=True, text=True, check=False)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("stdin is not valid JSON", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
