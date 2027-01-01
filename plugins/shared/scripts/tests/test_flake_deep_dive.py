"""Offline tests for the opt-in Flake Hunter artifact investigation."""

import copy
import io
import json
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from flake_hunter import REPOSITORIES, SCHEMA_VERSION, ci_incidents, deep_dive, evidence, report
from flake_hunter.collector import CollectionError

SCRIPTS = Path(__file__).resolve().parents[1]
JOB = "pull-ci-example"
ROBOT = ("artifacts/sample/openshift-microshift-e2e-metal-tests/artifacts/"
         "scenario-info/sample@network/junit.xml")
PHASE = ROBOT[:-len("junit.xml")] + "phase_create-and-run/junit.xml"
SNO = "artifacts/integration/lvms-sno-integration-test/build-log.txt"
MNO = "artifacts/integration/lvms-mno-integration-test/build-log.txt"
CONFORMANCE = (
    "artifacts/ocp-full-conformance-rhel-eus/openshift-microshift-e2e-origin-conformance/"
    "artifacts/junit/junit_e2e__20261007-175741.xml"
)
CONFORMANCE_STEP = "Run multi-stage step openshift-microshift-e2e-origin-conformance"


def source(component="microshift", builds=((1, "101"),)):
    return {
        "schema_version": SCHEMA_VERSION, "component": component,
        "repo": REPOSITORIES[component], "status": "complete",
        "window": {"start": "2026-12-24T00:00:00Z", "end": "2026-12-31T00:00:00Z", "days": 7},
        "failed_runs": [{"pr": pr, "job": JOB, "commit": "a" * 40, "base_commit": "c" * 40,
                         "build_id": build, "url": "https://example.test/not-trusted"}
                        for pr, build in builds],
    }


def junit(*cases):
    content = "".join(cases)
    return f'<testsuites><testsuite name="Suite">{content}</testsuite></testsuites>'.encode()


def failed(name, detail="assertion failed"):
    return f'<testcase name="{name}"><failure>{detail}</failure></testcase>'


class FakeProw:
    def __init__(self, component="microshift"):
        self.repo = REPOSITORIES[component]
        self.objects = {}
        self.errors = set()
        self.requested = []

    def add(self, pr, build, name, data):
        path = f"pr-logs/pull/{self.repo.replace('/', '_')}/{pr}/{JOB}/{build}/{name}"
        self.objects[path] = data
        return path

    def object_paths(self, prefix, match_glob):
        return [name for name in reversed(self.objects) if name.startswith(prefix)]

    def artifact(self, path):
        self.requested.append(path)
        if path in self.errors:
            raise CollectionError("fetch_artifact", path, "HTTP 503")
        return self.objects.get(path)


class EvidenceTests(unittest.TestCase):
    def test_robot_uses_scenario_suite_and_individual_test(self):
        data = junit('<testcase name="passing"/>',
                     '<testcase name="skipped"><skipped/><failure/></testcase>',
                     '<testcase name="DNS resolves" classname="Network"><failure message="DNS failed"/></testcase>')
        self.assertEqual(list(evidence.robot_failures(ROBOT, data)), [
            {"category": "test", "name": "DNS resolves", "scenario": "sample@network",
             "suite": "Network", "detail": "DNS failed"},
        ])

    def test_phase_wrapper_is_not_a_test_or_infrastructure_failure(self):
        data = junit(failed("scenario_run_tests"), failed("sos-report"), failed("vm_start"))
        results = list(evidence.robot_failures(PHASE, data))
        self.assertEqual([(f["name"], f["category"]) for f in results],
                         [("sos-report", "teardown"), ("vm_start", "setup")])

    def test_robot_test_and_suite_lifecycle_are_test_failures(self):
        data = junit(failed("Snapshotter Smoke Test", "Setup failed: 1 != 0 Also teardown failed: cleanup"),
                     failed("Resolve Host from Default Hosts File", "Setup failed: 0 != 1"),
                     failed("Shared setup", "Parent suite setup failed: SSH timeout "
                            "Also parent suite teardown failed: connection closed"))
        findings = list(evidence.robot_failures(ROBOT, data))
        self.assertEqual([(f["name"], f["category"], f.get("test_phase"), f.get("test_scope"), f["detail"])
                          for f in findings], [
            ("Snapshotter Smoke Test", "test", "setup", None, "1 != 0"),
            ("Snapshotter Smoke Test", "test", "teardown", None, "cleanup"),
            ("Resolve Host from Default Hosts File", "test", "setup", None, "0 != 1"),
            ("Shared setup", "test", "setup", "suite", "Parent suite setup failed: SSH timeout"),
            ("Shared setup", "test", "teardown", "suite", "parent suite teardown failed: connection closed"),
        ])

    def test_lvms_preserves_case_and_full_name(self):
        test = "[sig-storage] Author:fixture-author-High-10001-[OTP][LVMS] Check volume"
        text = b"synthetic preamble\n" + json.dumps([
            {"name": test, "result": "failed", "error": "volume not found"},
            {"name": "passing test", "result": "passed"},
            {"name": "skipped test", "result": "skipped"},
        ]).encode() + b"\nError: 1 tests failed\n"
        [failure] = evidence.lvms_failures(text)
        self.assertEqual(failure, {"category": "test", "name": test,
                                  "detail": "volume not found", "test_case": "10001"})

    def test_operator_distinguishes_build_and_setup(self):
        data = junit(failed("Build image lvm-operator from the repository",
                            "build failed with reason DockerBuildFailed: details"),
                     failed("Import the release payload"))
        self.assertEqual([(f["category"], f["name"], f.get("reason"))
                          for f in evidence.operator_failures(data)],
                          [("build", "lvm-operator", "DockerBuildFailed"),
                           ("setup", "Import the release payload", None)])

    def test_build_reason_is_extracted_before_display_truncation(self):
        detail = "build failed " + "context " * 100 + " with reason DockerBuildFailed: details"
        [failure] = evidence.operator_failures(junit(failed("Build image operator from the repository", detail)))
        self.assertEqual(failure["reason"], "DockerBuildFailed")
        self.assertLessEqual(len(failure["detail"]), 600)

    def test_build_reason_can_be_in_junit_body_when_message_is_present(self):
        data = junit('<testcase name="Build image operator from the repository">'
                     '<failure message="Build failed">'
                     'Build failed with reason DockerBuildFailed: details'
                     '</failure></testcase>')
        [failure] = evidence.operator_failures(data)
        self.assertEqual(failure["reason"], "DockerBuildFailed")
        self.assertEqual(failure["detail"], "Build failed")

    def test_build_reason_uses_first_reason_after_failure_and_preserves_fallback(self):
        name = "Build image operator from the repository"
        body = "build failed " * 8192
        cases = (
            (f'<testcase name="{name}"><failure message="build failed with reason Fallback: details">'
             f'{body}</failure></testcase>', "Fallback"),
            (failed(name, "with reason Premature: context. " + body
                    + "with reason First: details, failed with reason Second: details"), "First"),
            (failed(name, "attempt finished with reason NotAFailure: details"), "image_build"),
        )
        for case, expected in cases:
            [failure] = evidence.operator_failures(junit(case))
            self.assertEqual(failure["reason"], expected)

    def test_ginkgo_description_normalizes_whitespace_and_preserves_non_decorators(self):
        space = " " * 32768
        self.assertEqual(evidence._ginkgo_spec(f"Volume{space}[It]\tcan expand{space}[Serial]  [Ordered]"),
                         ("Volume", "It", "can expand"))
        self.assertEqual(evidence._ginkgo_spec(f"Volume{space}[It]  can expand [Disruptive]"),
                         ("Volume", "It", "can expand [Disruptive]"))
        self.assertEqual(evidence._ginkgo_spec(f"Volume{space}[It]  can expand"),
                         ("Volume", "It", "can expand"))

    def test_remote_junit_does_not_accept_doctype(self):
        with self.assertRaisesRegex(ValueError, "must not declare a DTD"):
            list(evidence.robot_failures(ROBOT, b"<!DOCTYPE testsuites>" + junit(failed("DNS"))))

    def test_structured_infrastructure_evidence(self):
        log = b'{"msg":"Reporting job state \'failed\' with reason \'initializing_namespace\'"}\n'
        [failure] = evidence.operator_log_failures(log)
        self.assertEqual(failure["name"], "Namespace initialization failed")
        pod = b'{"pod":{"status":{"reason":"Evicted"}}}'
        self.assertEqual(next(evidence.pod_failures(pod))["name"], "Pod evicted")

    def test_ci_log_does_not_let_unknown_overwrite_known_reason(self):
        log = b"""{"msg":"Reporting job state 'failed' with reason 'building_graph'"}
{"msg":"Reporting job state 'failed' with reason 'unknown'"}"""
        [failure] = evidence.operator_log_failures(log)
        self.assertEqual((failure["category"], failure["reason"]), ("setup", "building_graph"))

    def test_ginkgo_text_parser_extracts_specs_sources_and_messages(self):
        log = (
            "  STEP: validating the StorageClass @ 12/18/26 12:22:58.828\n"
            "  [FAILED] in [BeforeAll] - /go/src/github.com/openshift/lvm-operator"
            "/test/e2e/raid_test.go:63 @ 12/18/26 12:22:58.983\n"
            "  \"level\"=0 \"msg\"=\"generating test namespace summary right after test failure\"\n"
            "\u2022 [FAILED] [13.349 seconds]\n"
            "LVM Operator e2e tests RAID [BeforeAll] should report healthy RAID status [Serial]\n"
            "  [BeforeAll] /go/src/github.com/openshift/lvm-operator/test/e2e/raid_test.go:42\n"
            "  [It] /go/src/github.com/openshift/lvm-operator/test/e2e/raid_test.go:96\n"
            "\n"
            "  [FAILED] at least 2 devices are required for RAID1\n"
            "  Expected\n"
            "      <int>: 1\n"
            "  to be >=\n"
            "      <int>: 2\n"
            "  In [BeforeAll] at: /go/src/github.com/openshift/lvm-operator/test/e2e/raid_test.go:63\n"
            "------------------------------\n"
            "S [SKIPPED] [0.000 seconds]\n"
            "Ran 45 of 53 Specs in 1379.737 seconds\n"
            "FAIL! -- 44 Passed | 1 Failed | 0 Pending | 8 Skipped\n"
            "Summarizing 1 Failure:\n"
            "  [FAIL] LVM Operator e2e tests RAID [BeforeAll] should report healthy RAID status [Serial]\n"
            "  /go/src/github.com/openshift/lvm-operator/test/e2e/raid_test.go:63\n"
        ).encode()
        [failure] = evidence.ginkgo_text_failures(log)
        self.assertEqual(failure, {
            "category": "test", "name": "should report healthy RAID status",
            "suite": "LVM Operator e2e tests RAID", "hook": "BeforeAll",
            "test_phase": "setup", "test_scope": "suite",
            "source": "/go/src/github.com/openshift/lvm-operator/test/e2e/raid_test.go:63",
            "detail": "at least 2 devices are required for RAID1",
        })

    def test_ginkgo_text_parser_requires_spec_summary(self):
        with self.assertRaisesRegex(ValueError, "no Ginkgo spec summary"):
            evidence.ginkgo_text_failures(b"make: *** Error 1\n")
        with self.assertRaisesRegex(ValueError, "incomplete Ginkgo failure summary"):
            evidence.ginkgo_text_failures(b"Ran 2 of 2 Specs in 1 second\nFAIL! -- 1 Passed | 1 Failed\n")

    def test_ginkgo_legacy_aws_toolchain_error_is_ci_setup_not_a_failed_spec(self):
        client = FakeProw("lvm-operator")
        step = "Run multi-stage step e2e-test-aws"
        artifact = "artifacts/lvm-operator-bundle-e2e-aws/e2e-test-aws/build-log.txt"
        path = client.add(1, "101", artifact,
                          b"go: github.com/onsi/ginkgo/v2/ginkgo@v2: github.com/onsi/ginkgo/v2@v2.37.0 "
                          b"requires go >= 1.26.7 (running go 1.25.14; GOTOOLCHAIN=local)\n")
        client.add(1, "101", evidence.OPERATOR_JUNIT, junit(failed(step)))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(source("lvm-operator"), root, client=client, progress=lambda _: None)
            result = deep_dive.analyze(root)
        self.assertIn(path, client.requested)
        [run] = result["runs"]
        self.assertEqual((run["status"], run["test_evidence"], run["gaps"]), ("complete", "unavailable", []))
        [finding] = result["findings"]
        self.assertEqual((finding["category"], finding["reason"]), ("setup", "ginkgo_toolchain"))

    def test_operator_junit_classifies_baremetal_reservation_and_aws_cleanup(self):
        findings = list(evidence.operator_failures(junit(
            failed("Run multi-stage step baremetal-lab-pre-reserve-nodes"),
            failed("Run multi-stage step baremetal-lab-post-dns"),
            failed("Run multi-stage step aws-deprovision-verification"),
            failed("Run multi-stage step unrelated"))))
        self.assertEqual([f["category"] for f in findings], ["setup", "teardown", "teardown", "ci_step"])

    def test_ginkgo_shared_hook_matches_each_spec_and_ignores_ambiguous_messages(self):
        location = "/go/shared.go:42"
        specs = ["LVMS [BeforeEach] provisions [PVC]", "LVMS [BeforeEach] expands [PVC]",
                 "LVMS [It] recovers"]
        blocks = "".join(
            f"• [FAILED] [1 seconds]\n{spec}\n  [FAILED] message {i}\n"
            f"  In [BeforeEach] at: {location} @ today\n------------------------------\n"
            for i, spec in enumerate(reversed(specs))
        )
        summary = "Summarizing 3 Failures:\n" + "".join(f"  [FAIL] {spec}\n  {location}\n" for spec in specs)
        end = "Ran 3 of 3 Specs in 3 seconds\n"
        failures = evidence.ginkgo_text_failures((blocks + summary + end).encode())
        self.assertEqual([(f["name"], f["detail"]) for f in failures], [
            ("provisions [PVC]", "message 2"), ("expands [PVC]", "message 1"), ("recovers", "message 0"),
        ])
        anonymous = (f"  [FAILED] in [BeforeEach] - {location} @ today\n"
                     "• [FAILED] [1 seconds]\n  [FAILED] ambiguous\n------------------------------\n")
        self.assertEqual([f["detail"] for f in evidence.ginkgo_text_failures(
            (anonymous + summary + end).encode())], ["", "", ""])
        gaps = []
        failures = evidence.ginkgo_text_failures(blocks.encode(), on_gap=gaps.append)
        self.assertEqual({f["name"] for f in failures}, {"provisions [PVC]", "expands [PVC]", "recovers"})
        self.assertEqual(gaps, ["no Ginkgo spec summary found"])

    def test_go_test_parser_extracts_top_level_failures(self):
        log = (
            "--- FAIL: Test_loadCSIPluginConfig (5.05s)\n"
            "    --- FAIL: Test_loadCSIPluginConfig/user_config_loading (5.05s)\n"
            "        --- FAIL: Test_loadCSIPluginConfig/user_config_loading/sub (5.05s)\n"
            "--- FAIL: TestOtherPackage (1s)\n"
            "FAIL\n"
        ).encode()
        self.assertEqual(evidence.go_test_failures(log), [
            {"category": "test", "name": "Test_loadCSIPluginConfig",
             "detail": "failed after 5.05s"},
            {"category": "test", "name": "TestOtherPackage", "detail": "failed after 1s"},
        ])

    def test_go_test_parser_requires_go_test_output(self):
        with self.assertRaisesRegex(ValueError, "no go test output"):
            evidence.go_test_failures(b"nothing to see\n")
        with self.assertRaisesRegex(ValueError, "no go test output"):
            evidence.go_test_failures(b"=== RUN   TestConfig\n")
        self.assertEqual(evidence.go_test_failures(b"ok  \texample/pkg/config\t0.247s\n"), [])
        self.assertEqual(evidence.go_test_failures(b"--- PASS: TestConfig (0.01s)\nok  \texample/pkg/config\t0.247s\n"),
                         [])

    def test_job_junit_reports_initialization_failures_as_setup(self):
        data = junit(failed("initialize", "could not sort nodes"),
                     failed("initialize", "steps are missing dependencies"))
        self.assertEqual([(f["category"], f["name"]) for f in evidence.job_failures(data)],
                         [("setup", "initialize"), ("setup", "initialize")])


class DeepDiveTests(unittest.TestCase):
    def test_pass_then_fail_qualifies_only_with_known_matching_base(self):
        for base, expected in (("c" * 40, True), (None, False)):
            with self.subTest(base=base), tempfile.TemporaryDirectory() as tmp:
                client = FakeProw()
                client.add(1, "100", ROBOT, junit('<testcase name="Test case"/>'))
                client.add(1, "101", ROBOT, junit(failed("Test case")))
                scan = source()
                scan["failed_runs"][0]["base_commit"] = base
                scan["comparison_runs"] = [{**scan["failed_runs"][0], "build_id": "100", "result": "SUCCESS"}]
                root = Path(tmp) / "cache"
                deep_dive.collect(scan, root, client=client, progress=lambda _: None)
                result = deep_dive.analyze(root)
                self.assertEqual(bool(result["candidate_findings"]), expected)
                self.assertEqual(result["comparison_status"], "complete" if expected else "partial")
                if not expected:
                    self.assertIn("base_commit", result["runs"][0]["comparison_gaps"][0]["error"])

    def test_missing_base_on_successful_rerun_is_reported_without_downloading_artifacts(self):
        client = FakeProw()
        client.add(1, "101", ROBOT, junit(failed("Test case")))
        pass_path = client.add(1, "102", ROBOT, junit('<testcase name="Test case"/>'))
        scan = source()
        scan["comparison_runs"] = [{**scan["failed_runs"][0], "build_id": "102",
                                    "base_commit": None, "result": "SUCCESS"}]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(scan, root, client=client, progress=lambda _: None)
            result = deep_dive.analyze(root)
        self.assertNotIn(pass_path, client.requested)
        self.assertFalse(result["candidate_findings"])
        self.assertEqual(result["comparison_status"], "partial")
        self.assertIn("base_commit", result["comparisons"][0]["gaps"][0]["error"])

    def test_timestamped_conformance_files_must_agree_on_a_pass(self):
        client = FakeProw()
        duplicate = CONFORMANCE.replace("175741", "175742")
        client.add(1, "101", CONFORMANCE, junit(failed("Conflicting"), failed("Consistent")))
        positive = '<testcase name="Consistent"/>'
        client.add(1, "102", CONFORMANCE, junit('<testcase name="Conflicting"/>', positive))
        client.add(1, "102", duplicate, junit('<testcase name="Conflicting"><skipped/></testcase>', positive))
        scan = source()
        scan["comparison_runs"] = [{**scan["failed_runs"][0], "build_id": "102", "result": "SUCCESS"}]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(scan, root, client=client, progress=lambda _: None)
            result = deep_dive.analyze(root)
        [candidate] = result["candidate_findings"]
        self.assertEqual(candidate["name"], "Consistent")
        self.assertEqual(len(candidate["evidence"][0]["passing_evidence"]), 1)

    def test_invalidated_tests_do_not_supply_pass_or_failure_evidence(self):
        client = FakeProw()
        client.add(1, "101", ROBOT, junit(failed("Only passes in interrupted jobs")))
        client.add(1, "102", ROBOT, junit(
            '<testcase name="Only passes in interrupted jobs"/>', failed("Only fails in interrupted jobs")))
        client.add(1, "102", evidence.OPERATOR_JUNIT, junit(
            failed("Run multi-stage test test phase", "pod pending for more than 1h0m0s")))
        client.add(1, "103", ROBOT, junit('<testcase name="Only fails in interrupted jobs"/>'))
        client.add(1, "104", ROBOT, junit(failed("Usable result despite cleanup error")))
        client.add(1, "104", evidence.OPERATOR_JUNIT, junit(
            failed("Run multi-stage test post phase", "pod pending for more than 1h0m0s")))
        client.add(1, "105", ROBOT, junit('<testcase name="Usable result despite cleanup error"/>'))
        client.add(1, "106", ROBOT, junit('<testcase name="Only passes in interrupted jobs"/>'))
        client.add(1, "106", "podinfo.json", b'{"pod":{"status":{"reason":"Evicted"}}}')
        scan = source(builds=((1, "101"), (1, "102"), (1, "104")))
        scan["comparison_runs"] = [{**scan["failed_runs"][0], "build_id": build, "result": "SUCCESS"}
                                   for build in ("103", "105", "106")]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(scan, root, client=client, progress=lambda _: None)
            result = deep_dive.analyze(root)
        test_candidates = {f["name"] for f in result["candidate_findings"] if f["category"] == "test"}
        self.assertEqual(test_candidates, {"Usable result despite cleanup error"})
        runs = {run["build_id"]: run for run in result["runs"]}
        self.assertTrue(runs["102"]["test_execution_invalidated"])
        self.assertFalse(runs["104"]["test_execution_invalidated"])
        self.assertTrue(next(r for r in result["comparisons"] if r["build_id"] == "106")[
            "test_execution_invalidated"])

    def test_invalidated_failures_do_not_count_as_repeats_or_block_likely_wip(self):
        client = FakeProw()
        client.add(1, "101", ROBOT, junit(failed("Failed once"), failed("Fixed on final revision")))
        client.add(1, "102", ROBOT, junit(failed("Failed once")))
        client.add(1, "103", ROBOT, junit(failed("Fixed on final revision")))
        for build in ("102", "103"):
            client.add(1, build, "podinfo.json", b'{"pod":{"status":{"reason":"Evicted"}}}')
        client.add(1, "104", ROBOT, junit('<testcase name="Fixed on final revision"/>'))
        scan = source(builds=((1, "101"), (1, "102"), (1, "103")))
        scan["failed_runs"][2]["commit"] = "b" * 40
        scan["pr_heads"] = {"1": "b" * 40}
        scan["comparison_runs"] = [{**scan["failed_runs"][2], "build_id": "104", "result": "SUCCESS"}]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(scan, root, client=client, progress=lambda _: None)
            result = deep_dive.analyze(root)
        original = next(run for run in result["runs"] if run["build_id"] == "101")
        self.assertEqual({f["name"]: f["classification"] for f in original["findings"]}, {
            "Failed once": "undetermined",
            "Fixed on final revision": "likely_wip",
        })
        self.assertFalse(result["candidate_findings"])

    def test_unsupported_junit_encoding_does_not_hide_other_comparison_evidence(self):
        client = FakeProw()
        unknown_encoding = b'<?xml version="1.0" encoding="not-a-real-charset"?><testsuite/>'
        client.add(1, "101", ROBOT, junit(failed("Flaky test")))
        client.add(1, "102", ROBOT, unknown_encoding)
        client.add(1, "103", ROBOT, unknown_encoding)
        client.add(1, "104", ROBOT, junit('<testcase name="Flaky test"/>'))
        scan = source(builds=((1, "101"), (1, "102")))
        scan["comparison_runs"] = [{**scan["failed_runs"][0], "build_id": build, "result": "SUCCESS"}
                                   for build in ("103", "104")]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(scan, root, client=client, progress=lambda _: None)
            result = deep_dive.analyze(root)
        [candidate] = result["candidate_findings"]
        self.assertEqual(candidate["evidence"][0]["passing_evidence"][0]["build_id"], "104")
        self.assertEqual(result["comparison_status"], "partial")
        self.assertIn("unknown encoding", result["comparisons"][0]["gaps"][0]["error"])
        self.assertIn("unknown encoding", result["runs"][1]["comparison_gaps"][0]["error"])

    def test_failed_jobs_supply_explicit_passes_and_keep_independent_ci_candidates(self):
        client = FakeProw()
        client.add(1, "101", ROBOT, junit(failed("Flaky test"), '<testcase name="Ambiguous"/>'))
        client.add(1, "102", ROBOT, junit(
            '<testcase name="Flaky test"/>', failed("Other test"), failed("Ambiguous"),
            '<testcase name="Ambiguous"/>'))
        step = "Run test test-unit - container test"
        client.add(1, "101", evidence.OPERATOR_JUNIT, junit(failed(step)))
        client.add(1, "101", "artifacts/test/build-log.txt", b"--- FAIL: TestNoPass (1s)\n")
        client.add(1, "102", evidence.OPERATOR_JUNIT, junit(f'<testcase name="{step}"/>'))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(source(builds=((1, "101"), (1, "102"))), root,
                              client=client, progress=lambda _: None)
            result = deep_dive.analyze(root)
        candidates = {f["name"]: f for f in result["candidate_findings"]}
        self.assertEqual(set(candidates), {"Flaky test", step, "Ambiguous"})
        for name in ("Flaky test", step):
            [item] = candidates[name]["evidence"]
            self.assertEqual(item["build_id"], "101")
            self.assertEqual([proof["build_id"] for proof in item["passing_evidence"]], ["102"])
        [ambiguous] = candidates["Ambiguous"]["evidence"]
        self.assertEqual(ambiguous["build_id"], "102")
        self.assertEqual([proof["build_id"] for proof in ambiguous["passing_evidence"]], ["101"])

    def test_go_comparison_requires_a_named_pass_in_the_same_package(self):
        failed = b"--- FAIL: TestConfig (0.01s)\nFAIL\nFAIL\texample/pkg/one\t0.1s\n"
        passed = (b"--- PASS: TestConfig (0.01s)\nok  \texample/pkg/one\t0.1s\n"
                  b"ok  \texample/pkg/two\t0.1s\n--- PASS: TestNoPackage (0.01s)\n")
        [finding] = evidence.go_test_failures(failed)
        self.assertEqual(finding["suite"], "example/pkg/one")
        self.assertEqual(list(evidence.go_test_passes(passed)), [("TestConfig", "example/pkg/one")])

    def test_ci_incidents_group_known_cascades_but_keep_independent_failures(self):
        def step(name, detail, category="ci_step", artifact=evidence.OPERATOR_JUNIT, **fields):
            return {"name": name, "detail": detail, "category": category, "artifact": artifact,
                    "classification": "flake_candidate", **fields}

        def baremetal(name, host):
            return step(f"Run multi-stage step baremetal-lab-{name}",
                        f"ssh: connect to host {host} port 22: Connection timed out")

        failures = [
            baremetal("pre-reserve-nodes", "same-lab-host"),
            baremetal("post-dns", "same-lab-host"),
            baremetal("post-release-nodes", "other-lab-host"),
            step("Run multi-stage test pre phase", 'pod "job-baremetal-lab-pre-reserve-nodes" failed', "setup"),
            step("Run multi-stage test post phase", 'pod "job-baremetal-lab-post-dns" failed', "teardown"),
            *(step(name, "Parent suite setup failed: service unavailable", "test", ROBOT,
                   suite=suite, scenario="sample@network", test_phase="setup", test_scope="suite")
              for name, suite in (("Reads logs", "Metrics"), ("Reads events", "Metrics"),
                                  ("Routes traffic", "Gateway"))),
        ]
        candidates = {f["name"]: f for f in ci_incidents.candidates(failures)}
        self.assertEqual(set(candidates), {"Run multi-stage step baremetal-lab-pre-reserve-nodes",
                                          "Run multi-stage step baremetal-lab-post-release-nodes",
                                          "Metrics — suite setup", "Gateway — suite setup"})
        self.assertEqual(len(candidates["Run multi-stage step baremetal-lab-pre-reserve-nodes"]["related"]), 3)
        self.assertEqual({item["name"] for item in candidates["Metrics — suite setup"]["related"]},
                         {"Reads logs", "Reads events"})
        self.assertEqual(candidates["Metrics — suite setup"]["category"], "test")
        self.assertTrue(all("related" not in item for item in failures))

    def test_successful_graph_node_proves_initialization_recovered(self):
        client = FakeProw("lvm-operator")
        client.add(1, "101", evidence.JOB_JUNIT, junit(failed("initialize", "missing dependencies")))
        client.add(1, "101", evidence.OPERATOR_LOG,
                   b"""{"msg":"Reporting job state 'failed' with reason 'building_graph'}\n""")
        client.add(1, "102", evidence.OPERATOR_JUNIT,
                   junit('<testcase name="Build image lvm-operator from the repository"/>'))
        client.add(1, "103", evidence.OPERATOR_JUNIT,
                   junit('<testcase name="Build image lvm-operator from the repository"><skipped/></testcase>'))
        scan = source("lvm-operator")
        scan["comparison_runs"] = [{**scan["failed_runs"][0], "build_id": build, "result": "SUCCESS"}
                                   for build in ("102", "103")]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(scan, root, client=client, progress=lambda _: None)
            result = deep_dive.analyze(root)
        [candidate] = result["candidate_findings"]
        self.assertEqual(candidate["name"], "initialize")
        [passing] = candidate["evidence"][0]["passing_evidence"]
        self.assertEqual(passing["build_id"], "102")
        self.assertTrue(passing["artifact_url"].endswith(evidence.OPERATOR_JUNIT))
        self.assertEqual(result["comparison_status"], "complete")

    def test_ginkgo_named_pass_matches_hook_failure_without_matching_skips(self):
        client = FakeProw("lvm-operator")
        artifact = "artifacts/lvm-operator-bundle-e2e-aws/e2e-test-aws/build-log.txt"
        client.add(1, "101", artifact, (
            "Summarizing 2 Failures:\n  [FAIL] LVMS RAID [BeforeAll] reports healthy RAID [Serial]\n"
            "  /go/raid_test.go:63\n  [FAIL] LVMS [It] resizes\n  /go/resize_test.go:84\n"
            "Ran 2 of 2 Specs in 10 seconds\nFAIL! -- 0 Passed | 2 Failed\n").encode())
        passed = (
            "------------------------------\nLVMS RAID reports healthy RAID [Serial]\n/go/raid_test.go:96\n"
            "  STEP: validating RAID\n• [1.23 seconds]\n------------------------------\n"
            "S [SKIPPED] [0.00 seconds]\nLVMS [It] resizes\n/go/resize_test.go:84\n"
            "------------------------------\nRan 1 of 2 Specs in 1 second\n"
            "SUCCESS! -- 1 Passed | 0 Failed | 0 Pending | 1 Skipped\n"
        ).encode()
        client.add(1, "102", artifact, passed)
        client.add(1, "103", artifact, passed)
        scan = source("lvm-operator")
        scan["comparison_runs"] = [
            {**scan["failed_runs"][0], "build_id": "102", "result": "SUCCESS"},
            {**scan["failed_runs"][0], "build_id": "103", "result": "SUCCESS", "base_commit": "b" * 40},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(scan, root, client=client, progress=lambda _: None)
            result = deep_dive.analyze(root)
        [candidate] = result["candidate_findings"]
        self.assertEqual((candidate["category"], candidate["name"]), ("test", "LVMS RAID — suite setup"))
        self.assertEqual([row["build_id"] for row in candidate["evidence"][0]["passing_evidence"]], ["102"])

    def test_override_is_same_candidate_category_without_a_pass(self):
        client = FakeProw()
        client.add(1, "101", ROBOT, junit(failed("Test ran")))
        client.add(1, "102", ROBOT, junit(failed("Test ran")))
        scan = source(builds=((1, "101"), (1, "102"), (1, "103")))
        scan["overrides"] = [{"pr": 1, "job": JOB, "build_id": build,
                              "url": "https://github.com/openshift/microshift/pull/1#issuecomment-123"}
                             for build in ("102", "103")]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(scan, root, client=client, progress=lambda _: None)
            result = deep_dive.analyze(root)
        by_category = {f["category"]: f for f in result["candidate_findings"]}
        self.assertEqual(set(by_category), {"test", "ci_step"})
        [test] = by_category["test"]["evidence"]
        self.assertEqual(test["build_id"], "102")
        self.assertIn("override_evidence", test)
        self.assertNotIn("passing_evidence", test)
        self.assertEqual(by_category["ci_step"]["evidence"][0]["build_id"], "103")
        self.assertEqual(result["runs"][0]["findings"][0]["classification"], "repeated_failure")

    def test_candidate_comparison_requires_explicit_pass_and_preserves_history(self):
        client = FakeProw()
        final = "b" * 40
        base = "c" * 40
        historical = ("valid", "old", "skipped", "unseen", "teardown", "both", "other suite")
        for build in ("101", "102"):
            client.add(1, build, ROBOT, junit(*(
                failed(name, {"teardown": "Teardown failed: cleanup", "both": "assertion Also teardown failed: cleanup"}
                       .get(name, "assertion")) for name in historical)))
        setup = "Run multi-stage test pre phase"
        pending = "Run multi-stage step aws-deprovision-verification"
        client.add(1, "101", evidence.OPERATOR_JUNIT,
                   junit(failed(setup), failed(pending, "pod pending for more than 1h0m0s")))
        client.add(1, "201", evidence.OPERATOR_JUNIT,
                   junit(f'<testcase name="{setup}"/>', f'<testcase name="{pending}"/>'))
        client.add(1, "201", ROBOT, junit(
            '<testcase name="valid"/>', '<testcase name="teardown"/>', '<testcase name="both"/>',
            '<testcase name="skipped"><skipped/></testcase>',
            '<testcase name="other suite" classname="unrelated"/>'))
        client.add(1, "202", ROBOT, junit('<testcase name="old"/>'))
        client.add(1, "202", evidence.OPERATOR_JUNIT, junit(f'<testcase name="{setup}"/>'))
        unwanted = client.add(1, "203", ROBOT, junit('<testcase name="unseen"/>'))
        other_scenario = client.add(1, "201", ROBOT.replace("sample@network", "another@network"),
                                    junit('<testcase name="unseen"/>'))
        scan = source(builds=((1, "101"), (1, "102")))
        for run in scan["failed_runs"]:
            run["base_commit"] = base
        scan["pr_heads"] = {"1": final}
        scan["comparison_runs"] = [
            {"pr": 1, "job": JOB, "build_id": build, "commit": commit, "base_commit": base_commit,
             "result": "SUCCESS"}
            for build, commit, base_commit in (("201", "a" * 40, base), ("202", final, "d" * 40),
                                                ("203", "a" * 40, "d" * 40))
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(scan, root, client=client, progress=lambda _: None)
            result = deep_dive.analyze(root)
        self.assertNotIn(unwanted, client.requested)
        self.assertNotIn(other_scenario, client.requested)
        self.assertEqual(result["comparison_status"], "complete")
        self.assertEqual({(f["category"], f["name"]) for f in result["candidate_findings"]}, {
            ("test", "valid"), ("setup", setup), ("test", "teardown"),
            ("test", "both"), ("infrastructure", pending),
        })
        findings = {(f["category"], f["name"]): f for f in result["runs"][0]["findings"]}
        self.assertEqual(findings["test", "old"]["classification"], "likely_wip")
        for name in ("skipped", "unseen", "other suite"):
            self.assertEqual(findings["test", name]["classification"], "repeated_failure")
        self.assertEqual(findings["test", "valid"]["passing_evidence"][0]["build_id"], "201")
        self.assertEqual(findings["test", "teardown"]["test_phase"], "teardown")

    def test_lvms_passes_do_not_borrow_results_from_another_test_target(self):
        client = FakeProw("lvm-operator")
        client.add(1, "101", SNO, b'[{"name":"PVC resize","result":"failed"}]')
        client.add(1, "102", SNO, b'[{"name":"PVC resize","result":"passed"}]')
        other = client.add(1, "102", MNO, b'[{"name":"PVC resize","result":"passed"}]')
        scan = source("lvm-operator")
        scan["comparison_runs"] = [{**scan["failed_runs"][0], "build_id": "102", "result": "SUCCESS"}]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(scan, root, client=client, progress=lambda _: None)
            result = deep_dive.analyze(root)
        self.assertNotIn(other, client.requested)
        [candidate] = result["candidate_findings"]
        self.assertEqual(candidate["name"], "PVC resize")
        self.assertEqual(candidate["evidence"][0]["passing_evidence"][0]["build_id"], "102")

    def test_conformance_junit_and_artifact_gap_with_other_readable_test_results(self):
        client = FakeProw()
        conformance = client.add(1, "101", CONFORMANCE, junit(
            failed("migrates storage versions"), failed("creates pod certificate requests")))
        for build in ("101", "102"):
            client.add(1, build, evidence.OPERATOR_JUNIT, junit(failed(CONFORMANCE_STEP)))
        client.add(1, "102", ROBOT, junit(failed("different test step")))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(source(builds=((1, "101"), (1, "102"))), root,
                              client=client, progress=lambda _: None)
            result = deep_dive.analyze(root)
        self.assertIn(conformance, client.requested)
        first, second = result["runs"]
        self.assertEqual(first["test_evidence"], "available")
        self.assertEqual(second["test_evidence"], "partial")
        self.assertIn(CONFORMANCE_STEP, second["gaps"][0]["error"])
        self.assertEqual({finding["name"] for finding in result["findings"]}, {
            "migrates storage versions", "creates pod certificate requests", "different test step", CONFORMANCE_STEP,
        })
        [wrapper] = [finding for finding in result["findings"] if finding["name"] == CONFORMANCE_STEP]
        self.assertEqual([row["build_id"] for row in wrapper["evidence"]], ["102"])

    def test_replay_v1_keeps_distinct_observations_and_labels_run_selection(self):
        client = FakeProw("lvm-operator")
        client.add(1, "101", SNO, b'[{"name":"PVC resize","result":"failed"}]')
        client.add(1, "101", evidence.JOB_JUNIT, junit(
            failed("initialize", "could not sort nodes"),
            failed("initialize", "missing dependencies"),
            failed("initialize", "missing dependencies")))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(source("lvm-operator"), root, client=client, progress=lambda _: None)
            manifest_path = root / deep_dive.SNAPSHOT_FILE
            manifest = json.loads(manifest_path.read_text())
            first = deep_dive.analyze(root)
            # Version 1 collected a subset of runs, before job JUnit support.
            manifest["snapshot_version"] = 1
            manifest["runs"][0]["artifacts"].remove(evidence.JOB_JUNIT)
            manifest_path.write_text(json.dumps(manifest))
            replay = deep_dive.analyze(root)
        [finding] = [f for f in first["findings"] if f["name"] == "initialize"]
        self.assertEqual(finding["failed_run_count"], 1)
        self.assertEqual([item["detail"] for item in finding["evidence"]],
                         ["could not sort nodes", "missing dependencies"])
        self.assertEqual(replay["run_selection"], "repeated_jobs_only")
        self.assertEqual(replay["runs"][0]["status"], "complete")
        self.assertEqual(replay["status"], "partial")

    def test_job_architecture_uses_workflow_defaults_not_runner_architecture(self):
        for component, branch, target, expected in (
            ("microshift", "main", "e2e-aws-tests-bootc-periodic-el10", "amd64"),
            ("microshift", "main", "e2e-aws-tests-bootc-periodic-arm-el10", "arm64"),
            ("microshift", "feature-e2e-arm", "e2e-aws-tests", "amd64"),
            ("microshift", "feature-e2e-foo", "e2e-aws-tests", "amd64"),
            ("microshift", "feature-e2e-arm", "test-unit", None),
            ("microshift", "feature/e2e-arm", "e2e-aws-tests", "amd64"),
            ("lvm-operator", "main", "e2e-aws-single-node-integration-tests", "amd64"),
            ("lvm-operator", "release-management", "zstream-4.22-e2e-aws-disc-mno-qe-integration-tests", "amd64"),
            ("lvm-operator", "main", "e2e-aws-sno-arm-qe-integration-tests", "arm64"),
            ("lvm-operator", "main", "e2e-aws-hypershift", None),
            ("lvm-operator", "main", "images", None),
        ):
            job = f"pull-ci-openshift-{component}-{branch.replace('/', '-')}-{target}"
            with self.subTest(job=job):
                self.assertEqual(deep_dive.job_architecture(component, job, branch), expected)
        job = "pull-ci-openshift-microshift-main-e2e-aws-tests-arm"
        self.assertIsNone(deep_dive.job_architecture("microshift", job, None))
        self.assertIsNone(deep_dive.job_architecture("microshift", job, "main-secondary"))

    def test_setup_step_does_not_hide_a_more_specific_infrastructure_reason(self):
        client = FakeProw()
        client.add(1, "101", evidence.OPERATOR_JUNIT, junit(failed("Run multi-stage test pre phase")))
        client.add(1, "101", evidence.OPERATOR_LOG,
                   b"""{"msg":"Reporting job state 'failed' with reason 'executing_graph:pod_pending'"}\n""")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(source(), root, client=client, progress=lambda _: None)
            result = deep_dive.analyze(root)
        self.assertEqual({f["category"] for f in result["findings"]}, {"setup", "infrastructure"})
        self.assertEqual(result["statistics"]["failed_builds"], 1)

    def test_robot_interruptions_are_preserved_but_not_counted_as_test_failures(self):
        client = FakeProw()
        client.add(1, "101", ROBOT, junit(
            failed("Interrupted in teardown", "Parent suite teardown failed: Execution terminated by signal"),
            failed("Never executed", "Test execution stopped due to a fatal error."),
            failed("DNS resolves", "expected DNS record")))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(source(), root, client=client, progress=lambda _: None)
            result = deep_dive.analyze(root)
        self.assertEqual([f["name"] for f in result["findings"] if f["category"] == "test"],
                         ["DNS resolves"])
        self.assertEqual(sum(f["category"] == "interrupted" for f in result["findings"]), 2)
        self.assertEqual(result["runs"][0]["test_evidence"], "available")
        self.assertEqual(result["runs"][0]["status"], "complete")

    def test_incomplete_listing_marks_test_evidence_partial(self):
        class FailedListing(FakeProw):
            def object_paths(self, prefix, match_glob):
                yield from super().object_paths(prefix, match_glob)
                raise CollectionError("list_history", prefix, "page unavailable")

        client = FailedListing()
        client.add(1, "101", ROBOT, junit(failed("DNS resolves")))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(source(), root, client=client, progress=lambda _: None)
            result = deep_dive.analyze(root)
        self.assertEqual(result["runs"][0]["test_evidence"], "partial")
        self.assertEqual(result["findings"][0]["name"], "DNS resolves")

    def test_aggregates_distinct_prs_and_builds_without_discarding_partial_run(self):
        client = FakeProw()
        for pr, build in ((1, "101"), (1, "102"), (2, "103")):
            client.add(pr, build, ROBOT, junit(failed("DNS resolves"), failed("DNS resolves")))
            client.add(pr, build, "prowjob.json", b'{"spec":{"refs":{"base_ref":"main"}}}')
        client.add(1, "101", ROBOT.replace("sample@network", "sample@broken"), b"<truncated")
        client.add(1, "101", evidence.OPERATOR_JUNIT, junit(failed("Run multi-stage test test phase")))
        # Unrelated artifact types should never be fetched.
        path = client.add(1, "101", "artifacts/other/build-log.txt", b"not test evidence")
        scans = source(builds=((1, "101"), (1, "102"), (2, "103"), (1, "101")))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(scans, root, client=client, progress=lambda _: None)
            first = deep_dive.analyze(root)
            manifest = json.loads((root / deep_dive.SNAPSHOT_FILE).read_text())
            manifest["runs"].reverse()
            (root / deep_dive.SNAPSHOT_FILE).write_text(json.dumps(manifest))
            second = deep_dive.analyze(root)
        self.assertEqual(report.canonical_json(first), report.canonical_json(second))
        self.assertNotIn(path, client.requested)
        self.assertEqual(first["status"], "partial")
        self.assertEqual(first["statistics"]["failed_builds"], 3)
        self.assertEqual(first["statistics"]["partial_builds"], 1)
        self.assertEqual(first["runs"][0]["test_evidence"], "partial")
        [group] = first["findings"]
        self.assertIn("ci_step", {f["category"] for f in first["runs"][0]["findings"]})
        self.assertEqual((group["affected_pr_count"], group["failed_run_count"]), (2, 3))
        self.assertEqual(group["branches"], ["main"])
        self.assertIn("storage.googleapis.com", group["evidence"][0]["artifact_url"])

    def test_lvms_reports_image_failure_without_inventing_failed_tests(self):
        client = FakeProw("lvm-operator")
        client.add(1, "101", evidence.OPERATOR_JUNIT, junit(
            failed("Build image integration-test from the repository", "failed with reason BuildFailed: details")))
        client.add(2, "102", SNO, b'[{"name":"PVC resize","result":"failed"}]')
        client.add(2, "102", MNO, b'[{"name":"PVC resize","result":"failed"}]')
        client.errors.add(client.add(2, "102", "podinfo.json", b"{}"))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(source("lvm-operator", ((1, "101"), (2, "102"), (3, "103"))),
                              root, client=client, progress=lambda _: None)
            result = deep_dive.analyze(root)
        self.assertEqual(result["runs"][0]["test_evidence"], "unavailable")
        self.assertEqual(result["runs"][0]["status"], "complete")
        self.assertEqual(result["runs"][2]["status"], "unavailable")
        self.assertEqual(result["statistics"]["failed_builds"], 3)
        self.assertEqual(result["statistics"]["unavailable_builds"], 1)
        self.assertEqual({f["category"] for f in result["findings"]}, {"build", "test"})
        [test] = [f for f in result["findings"] if f["category"] == "test"]
        self.assertEqual(test["name"], "PVC resize")
        self.assertEqual(test["failed_run_count"], 1)
        self.assertNotIn("topology", test)

    def test_lvms_ginkgo_text_and_job_junit_failures(self):
        client = FakeProw("lvm-operator")
        raid_log = (
            "  [FAILED] in [BeforeAll] - /go/src/github.com/openshift/lvm-operator"
            "/test/e2e/raid_test.go:63 @ 12/18/26 12:22:58.983\n"
            "\u2022 [FAILED] [13.349 seconds]\n"
            "  [FAILED] at least 2 devices are required for RAID1\n"
            "Ran 45 of 53 Specs in 1379.737 seconds\n"
            "FAIL! -- 44 Passed | 1 Failed | 0 Pending | 8 Skipped\n"
            "Summarizing 1 Failure:\n"
            "  [FAIL] LVM Operator e2e tests RAID [BeforeAll] should report healthy RAID status [Serial]\n"
            "  /go/src/github.com/openshift/lvm-operator/test/e2e/raid_test.go:63\n"
        ).encode()
        client.add(1, "101", "artifacts/e2e-aws-single-node/e2e-test/build-log.txt", raid_log)
        client.add(1, "102", evidence.JOB_JUNIT,
                   junit(failed("initialize", "steps are missing dependencies")))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(source("lvm-operator", ((1, "101"), (1, "102"))),
                              root, client=client, progress=lambda _: None)
            result = deep_dive.analyze(root)
        [raid] = [f for f in result["findings"] if f["name"] == "should report healthy RAID status"]
        self.assertEqual(raid["category"], "test")
        self.assertEqual(raid["source"], "/go/src/github.com/openshift/lvm-operator/test/e2e/raid_test.go:63")
        self.assertEqual(raid["evidence"][0]["detail"], "at least 2 devices are required for RAID1")
        self.assertEqual(raid["failed_run_count"], 1)
        [setup] = [f for f in result["findings"] if f["name"] == "initialize"]
        self.assertEqual(setup["category"], "setup")
        # The Ginkgo run counts as available test evidence.
        raid_run = next(run for run in result["runs"] if run["build_id"] == "101")
        self.assertEqual(raid_run["test_evidence"], "available")

    def test_microshift_go_test_unit_failures(self):
        client = FakeProw()
        client.add(1, "101", "artifacts/test/build-log.txt",
                   b"--- FAIL: Test_loadCSIPluginConfig (5.05s)\n"
                   b"    --- FAIL: Test_loadCSIPluginConfig/sub (5.05s)\nFAIL\n")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            deep_dive.collect(source(), root, client=client, progress=lambda _: None)
            result = deep_dive.analyze(root)
        [test] = [f for f in result["findings"] if f["category"] == "test"]
        self.assertEqual(test["name"], "Test_loadCSIPluginConfig")
        self.assertEqual(result["runs"][0]["test_evidence"], "available")

    def test_replay_cli_and_snapshot_protection(self):
        client = FakeProw()
        client.add(1, "101", ROBOT, junit(failed("test")))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "snap"
            deep_dive.collect(source(), root, client=client, progress=lambda _: None)
            command = [sys.executable, str(SCRIPTS / "flake-hunter.py"),
                       "--replay-deep-dive", str(root)]
            result = subprocess.run(command, capture_output=True, text=True, check=True)
            self.assertNotIn("test", result.stdout)
            self.assertIn("Extracting", result.stderr)
            result_path = root.parent / "deep-dive-replay.json"
            self.assertEqual(result_path.read_text(), report.canonical_json(deep_dive.analyze(root)))
            result = subprocess.run(command + ["--output", str(root / deep_dive.SNAPSHOT_FILE)],
                                    capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 2)
            self.assertIn("must not overwrite", result.stderr)

    def test_validates_build_path_and_refuses_duplicate_run_with_conflicting_commit(self):
        original = source()
        invalid = copy.deepcopy(original)
        invalid["failed_runs"][0]["job"] = "../other-job"
        conflict = copy.deepcopy(original)
        conflict["failed_runs"].append({**conflict["failed_runs"][0],
                                        "commit": "b" * 40, "build_id": "101"})
        unattributed = copy.deepcopy(original)
        unattributed["failed_runs"][0]["commit"] = None
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            for data in (invalid, conflict):
                with self.assertRaises(ValueError):
                    deep_dive.collect(data, root, client=FakeProw())
                self.assertFalse(root.exists())
            # A failure with unattributed commit metadata is still investigated.
            deep_dive.collect(unattributed, root, client=FakeProw(), progress=lambda _: None)
            manifest = json.loads((root / deep_dive.SNAPSHOT_FILE).read_text())
            self.assertIsNone(manifest["runs"][0]["commit"])

    def test_existing_output_rejected_before_collection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            existing = root / "deep-dive.json"
            existing.write_text("previous report")
            result = subprocess.run(
                [sys.executable, str(SCRIPTS / "flake-hunter.py"),
                 "--component", "microshift", "--workdir", tmp],
                 capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 2)
            self.assertIn("already exists", result.stderr)
            self.assertFalse((root / "deep-dive").exists())
            self.assertFalse((root / "snapshot").exists())
            self.assertEqual(existing.read_text(), "previous report")

    def test_invalid_manifest_is_reported_without_traceback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cache"
            root.mkdir()
            (root / deep_dive.SNAPSHOT_FILE).write_text("[]")
            result = subprocess.run(
                [sys.executable, str(SCRIPTS / "flake-hunter.py"), "--replay-deep-dive", str(root)],
                 capture_output=True, text=True, check=False)
            self.assertEqual(result.returncode, 2)
            self.assertIn("unsupported deep-dive artifact snapshot", result.stderr)
            self.assertNotIn("Traceback", result.stderr)

    def test_scan_automatically_collects_and_analyzes_failed_runs(self):
        main = runpy.run_path(str(SCRIPTS / "flake-hunter.py"))["main"]
        history = SCRIPTS / "tests" / "fixtures" / "flake_hunter"
        client = FakeProw()
        client.objects[f"pr-logs/pull/openshift_microshift/101/release-bootc/100/{ROBOT}"] = (
            junit(failed("Example test")))
        with tempfile.TemporaryDirectory() as tmp, \
                patch("flake_hunter.collector.collect", return_value=history), \
                patch("flake_hunter.deep_dive.GcsClient", return_value=client), \
                redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--component", "microshift", "--workdir", tmp]), 0)
            root = Path(tmp)
            scan = json.loads((root / "flakes.json").read_text())
            result = json.loads((root / "deep-dive.json").read_text())
            self.assertEqual(scan["statistics"]["failed_runs"], 5)
            self.assertEqual(result["statistics"]["failed_builds"], 5)
            self.assertEqual([item["name"] for item in result["findings"]], ["Example test"])
            self.assertTrue((root / "deep-dive" / deep_dive.SNAPSHOT_FILE).is_file())
            self.assertIn(f"Deep dive: {root / 'deep-dive.json'}", stdout.getvalue())
            self.assertNotIn("Example test", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
