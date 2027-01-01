"""Presubmit Flakes report adapter, HTML interactions and optional collection."""

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from flake_hunter import BUCKET, REPOSITORIES, SCHEMA_VERSION
from flake_hunter.deep_dive import VERSION
from flake_hunter.doctor_collection import DoctorCollection
from flake_hunter.doctor_report import _test_group, load_presubmit_flakes

SCRIPTS = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("create_report_flakes", SCRIPTS / "create-report.py")
REPORT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(REPORT)
RUNNER_SPEC = importlib.util.spec_from_file_location("run_doctor_flakes", SCRIPTS / "run-doctor.py")
RUNNER = importlib.util.module_from_spec(RUNNER_SPEC)
RUNNER_SPEC.loader.exec_module(RUNNER)
STAMP = datetime(2026, 12, 31, tzinfo=timezone.utc)


def reports(root, component="microshift"):
    directory = root / "flakes"
    directory.mkdir()
    repo = REPOSITORIES[component]
    slug = repo.replace("/", "_")
    job = "pull-ci-" + repo.replace("/", "-") + "-e2e"
    window = {"start": "2026-12-24T00:00:00Z", "end": "2026-12-31T00:00:00Z", "days": 7}
    runs = [
        {"pr": pr, "job": job, "commit": "a" * 40, "build_id": str(build),
         "branch": "release-5.1" if build == 11 else "main",
         "architecture": {10: "arm64", 11: "amd64"}.get(build),
         "test_evidence": "available", "status": "complete",
         "detail": "<example assertion>" if build == 10 else "other failure",
         "artifact_url": f"https://storage.googleapis.com/{BUCKET}/pr-logs/pull/{slug}/{pr}/"
                         f"{job}/{build}/artifacts/junit.xml"}
        for pr, build in ((100, 10), (100, 11), (101, 12), (101, 13))
    ]
    runs[1].update(status="partial", test_evidence="partial", gaps=[{"error": "missing test report"}])
    scan = {
        "schema_version": SCHEMA_VERSION, "component": component, "repo": repo,
        "window": window, "status": "complete",
        "statistics": {"merged_prs": 2, "presubmit_attempts": 15, "failed_attempts": 6,
                       "failed_runs": 4},
        "failed_runs": [{"pr": run["pr"], "job": job, "commit": "a" * 40,
                         "build_id": run["build_id"]} for run in runs],
    }
    specific = {"scenario": "scenario@standard"} if component == "microshift" else {
        "test_case": "12345",
    }
    test_name = ("Volume resize" if component == "microshift"
                 else "[sig-storage] STORAGE Author:fixture-author-High-12345-[OTP][LVMS] Volume resize")
    findings = [
        {"category": "test", "name": test_name,
         **specific, "evidence": runs[:2]},
        {"category": "test", "name": "Basic smoke test", **specific, "evidence": runs[2:3]},
        {"category": "build", "name": "example image", "evidence": runs[3:]},
        {"category": "setup", "name": "example cluster setup", "evidence": runs[3:]},
        {"category": "infrastructure", "name": "example infrastructure error", "evidence": runs[3:]},
        {"category": "teardown", "name": "example teardown", "evidence": runs[3:]},
        {"category": "ci_step", "name": "example check", "evidence": runs[3:]},
        {"category": "interrupted", "name": "Networking test", **specific, "evidence": runs[3:]},
    ]
    deep = {
        "schema_version": VERSION, "component": component, "repo": repo, "window": window,
        "status": "partial", "scan_status": "complete", "run_selection": "all_failed_runs",
        "runs": runs, "findings": findings,
        "candidate_findings": findings, "comparison_status": "complete",
        "statistics": {"affected_prs": 2, "failed_builds": 4, "complete_builds": 3, "partial_builds": 1,
                       "unavailable_builds": 0},
    }
    findings.append({"category": "interrupted", "name": test_name, **specific,
                     "evidence": [{**runs[0], "detail": "Execution terminated by signal"}]})
    (directory / "flakes.json").write_text(json.dumps(scan), encoding="utf-8")
    (directory / "deep-dive.json").write_text(json.dumps(deep), encoding="utf-8")
    return directory, deep


class AdapterTests(unittest.TestCase):
    def test_zero_attempts_are_distinct_from_observed_runs_without_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory, _ = reports(root)
            (directory / "deep-dive.json").unlink()
            path = directory / "flakes.json"
            scan = json.loads(path.read_text())
            scan["failed_runs"] = []
            for attempts in (0, 3):
                with self.subTest(attempts=attempts):
                    scan["statistics"].update(presubmit_attempts=attempts, failed_attempts=0, failed_runs=0)
                    path.write_text(json.dumps(scan))
                    data = load_presubmit_flakes(root, "microshift")
                    self.assertEqual(data["no_attempts"], attempts == 0)
                    self.assertEqual(data["no_failures"], attempts > 0)

    def test_invalid_metric_counts_are_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory, _ = reports(root)
            path = directory / "flakes.json"
            scan = json.loads(path.read_text())
            scan["statistics"].update(merged_prs=-1, failed_attempts=True, presubmit_attempts=0)
            path.write_text(json.dumps(scan))
            metrics = load_presubmit_flakes(root, "microshift")["metrics"]
        self.assertIsNone(metrics["merged_prs"])
        self.assertIsNone(metrics["failed_attempts"])
        self.assertEqual(metrics["presubmit_attempts"], 0)

    def test_invalid_run_identities_are_not_rendered(self):
        for field, value in (("pr", 0), ("pr", True), ("job", "../unit"),
                             ("commit", "not-a-sha"), ("build_id", "not-a-build-id")):
            with self.subTest(field=field, value=value), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                directory, deep = reports(root)
                deep["runs"][0][field] = value
                (directory / "deep-dive.json").write_text(json.dumps(deep))
                data = load_presubmit_flakes(root, "microshift")
                self.assertIn("invalid or does not match", data["notice"])
                self.assertEqual(data["findings"], [])

    def test_invalid_collection_generation_is_not_rendered(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory, _ = reports(root)
            (directory / "collection.json").write_text(json.dumps({"generation": "../outside"}))
            data = load_presubmit_flakes(root, "microshift")
        self.assertIn("invalid or does not match", data["notice"])
        self.assertEqual(data["findings"], [])

    def test_only_legacy_reports_filter_redundant_wrappers_in_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory, deep = reports(root)
            name = "Run multi-stage test test phase"
            deep["candidate_findings"].append({"category": "ci_step", "name": name, "evidence": deep["runs"][:1]})
            path = directory / "deep-dive.json"
            path.write_text(json.dumps(deep))
            current = load_presubmit_flakes(root, "microshift")
            self.assertIn(name, {item["name"] for item in current["findings"]})
            del deep["run_selection"]
            path.write_text(json.dumps(deep))
            legacy = load_presubmit_flakes(root, "microshift")
        self.assertNotIn(name, {item["name"] for item in legacy["findings"]})
        self.assertTrue(legacy["findings"])

    def test_legacy_saved_reports_and_replayed_repeated_subset(self):
        component = "microshift"
        repo = REPOSITORIES[component]
        window = {"start": "2026-12-24T00:00:00Z", "end": "2026-12-31T00:00:00Z", "days": 7}
        job = "pull-ci-openshift-microshift-main-unit"
        identity = {"pr": 100, "job": job, "commit": "a" * 40}
        suspect = {**identity, "pr_url": f"https://github.com/{repo}/pull/100", "failure_count": 2,
                   "failed_runs": [{"build_id": build, "url": f"https://example.test/build/{build}"}
                                   for build in ("10", "11")]}
        stats = {"merged_prs": 2, "presubmit_attempts": 15, "failed_attempts": 3, "aborted_attempts": 1,
                 "unfinished_attempts": 1, "unknown_attempts": 0, "collection_errors": 0, "suspects": 1}
        scan = dict(schema_version=4, component=component, repo=repo, window=window, status="complete",
                    failure_threshold=2, statistics=stats, suspects=[suspect])
        runs = [{**identity, "build_id": build, "status": "complete", "test_evidence": "available",
                 "findings": [], "gaps": []} for build in ("10", "11")]
        deep = dict(schema_version=1, component=component, repo=repo, window=window, scan_status="complete",
                    status="complete", runs=runs, findings=[],
                    statistics={"suspects": 1, "failed_builds": 2, "affected_prs": 1, "complete_builds": 2,
                                "partial_builds": 0, "unavailable_builds": 0})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory = root / "flakes"
            directory.mkdir()
            scan_path, deep_path = directory / "flakes.json", directory / "deep-dive.json"
            scan_path.write_text(json.dumps(scan))
            deep_path.write_text(json.dumps(deep))
            legacy = load_presubmit_flakes(root, component)
            self.assertEqual(legacy["scan_status"], "complete")
            self.assertEqual(legacy["evidence_status"], "partial")
            self.assertEqual((legacy["metrics"]["failed_attempts"], legacy["metrics"]["failed_builds"]), (3, 2))
            self.assertEqual(legacy["comparison_status"], "unavailable")
            self.assertIn("Run a fresh scan", legacy["notice"])
            self.assertEqual(legacy["findings"], [])

            scan.update(schema_version=SCHEMA_VERSION, repeated_jobs=[suspect],
                        failed_runs=[{**identity, "build_id": build} for build in ("10", "11", "12")])
            scan["statistics"].update(failed_runs=3, repeated_jobs=1)
            del scan["suspects"]
            deep.update(schema_version=VERSION, run_selection="repeated_jobs_only",
                        comparison_status="unavailable", candidate_findings=[])
            scan_path.write_text(json.dumps(scan))
            deep_path.write_text(json.dumps(deep))
            replayed = load_presubmit_flakes(root, component)
            self.assertEqual(replayed["evidence_status"], "partial")
            self.assertEqual((replayed["metrics"]["failed_runs"], replayed["metrics"]["failed_builds"]), (3, 2))
            self.assertIn("only repeated job failures", replayed["notice"])
            deep.update(run_selection="all_failed_runs")
            deep_path.write_text(json.dumps(deep))
            self.assertIn("invalid or does not match", load_presubmit_flakes(root, component)["notice"])

    def test_html_uses_only_candidates_and_links_to_passing_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory, deep = reports(root)
            only_candidate = deep["findings"][0]
            item = only_candidate["evidence"][0]
            url = item["artifact_url"].replace("/10/artifacts/", "/20/artifacts/")
            item["passing_evidence"] = [{"build_id": "20", "artifact_url": url}]
            deep["candidate_findings"] = [only_candidate]
            (directory / "deep-dive.json").write_text(json.dumps(deep))
            data = load_presubmit_flakes(root, "microshift")
            [candidate] = data["findings"]
            self.assertEqual(candidate["name"], only_candidate["name"])
            self.assertEqual(candidate["evidence"][0]["observations"][0]["passing_artifacts"], [url])
            del deep["candidate_findings"]
            deep["schema_version"] = 2
            (directory / "deep-dive.json").write_text(json.dumps(deep))
            self.assertEqual(load_presubmit_flakes(root, "microshift")["findings"], [])

    def test_lvms_group_names_follow_explicit_precedence_and_fallback(self):
        for suite, name, expected in (
            ("", "Check LVMCluster works with devices for thin and thick provisioning", "LVMCluster"),
            ("", "Check deviceSelector logic works with only optional paths", "Device Management"),
            ("", "Make thin pool overprovisionRatio editable", "Thin Provisioning"),
            ("LVM Operator e2e tests", "should report healthy RAID status", "RAID"),
            ("", "Unclassified integration check", "Other"),
        ):
            with self.subTest(name=name):
                self.assertEqual(_test_group("lvm-operator", name, "", suite), expected)

    def test_microshift_groups_variants_and_keeps_their_scenario_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory, deep = reports(root)
            original = deep["findings"][0]
            original["scenario"], original["suite"] = "el98-src@cis-lvl2", "el98-src@cis-lvl2.CIS"
            deep["findings"].append({**original, "scenario": "el102-src@cis-lvl2",
                                     "suite": "el102-src@cis-lvl2.CIS",
                                     "evidence": original["evidence"][:1]})
            (directory / "deep-dive.json").write_text(json.dumps(deep), encoding="utf-8")
            data = load_presubmit_flakes(root, "microshift")
        [test] = [finding for finding in data["findings"] if finding.get("group") == "cis-lvl2"]
        self.assertEqual(test["name"], "Volume resize")
        self.assertEqual(len(test["evidence"]), 2)
        self.assertEqual({item["scenario"] for item in test["evidence"][0]["observations"]},
                         {"el98-src@cis-lvl2", "el102-src@cis-lvl2"})

    def test_legacy_lvms_topologies_merge_in_the_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory, deep = reports(root, "lvm-operator")
            finding = deep["findings"][0]
            first, second = finding["evidence"]
            finding.update(topology="SNO", evidence=[first])
            deep["findings"].append({**finding, "topology": "MNO", "evidence": [second]})
            (directory / "deep-dive.json").write_text(json.dumps(deep), encoding="utf-8")
            data = load_presubmit_flakes(root, "lvm-operator")
        [finding] = [item for item in data["findings"] if item["name"] == "Volume resize"]
        self.assertEqual(len(finding["evidence"]), 2)
        self.assertNotIn("topology", finding)

    def test_saved_reports_resolve_missing_architectures_for_known_targets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory, deep = reports(root)
            scan = json.loads((directory / "flakes.json").read_text(encoding="utf-8"))
            branch = "feature-e2e-arm"
            job = f"pull-ci-openshift-microshift-{branch}-e2e-aws-tests-bootc-periodic-el10"
            for run in scan["failed_runs"]:
                if run["pr"] == 100:
                    run["job"] = job
            for item in deep["runs"] + [item for f in deep["findings"] for item in f["evidence"]]:
                if item["pr"] == 100:
                    item.update(job=job, branch=branch, architecture=None)
            (directory / "flakes.json").write_text(json.dumps(scan), encoding="utf-8")
            (directory / "deep-dive.json").write_text(json.dumps(deep), encoding="utf-8")
            data = load_presubmit_flakes(root, "microshift")
            self.assertEqual({r["architecture"] for f in data["findings"] for r in f["evidence"]},
                             {"amd64", "unknown"})

    def test_rejects_mismatched_reports_and_preserves_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(load_presubmit_flakes(root, "microshift")["scan_status"], "not_collected")
            directory, deep = reports(root)
            deep["runs"].pop()
            (directory / "deep-dive.json").write_text(json.dumps(deep), encoding="utf-8")
            data = load_presubmit_flakes(root, "microshift")
        self.assertEqual(data["scan_status"], "complete")
        self.assertEqual(data["evidence_status"], "unavailable")
        self.assertEqual(data["findings"], [])
        self.assertIn("does not match", data["notice"])

    def test_exposes_curated_findings_only_and_rejects_external_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory, deep = reports(root, "lvm-operator")
            deep["findings"][0]["evidence"][0]["artifact_url"] = "javascript:alert(1)"
            deep["findings"][0]["evidence"][0].update(source="raid_test.go:63", hook="BeforeAll")
            (directory / "deep-dive.json").write_text(json.dumps(deep), encoding="utf-8")
            data = load_presubmit_flakes(root, "lvm-operator")
        self.assertNotIn("suspects", data)
        self.assertEqual(len(data["findings"]), 8)
        volume = next(finding for finding in data["findings"] if finding["name"] == "Volume resize")
        self.assertEqual(len(volume["evidence"]), 2)
        observations = volume["evidence"][0]["observations"]
        self.assertEqual(observations[0]["artifact_url"], "")
        self.assertEqual((observations[0]["source"], observations[0]["hook"]), ("raid_test.go:63", "BeforeAll"))
        self.assertEqual({item["failure_type"] for item in observations}, {"failed", "interrupted"})

    def test_legacy_interruption_only_coverage_does_not_hide_real_gaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            directory, deep = reports(root)
            interruption = {"category": "interrupted"}
            deep["runs"][0].update(status="partial", test_evidence="partial", gaps=[],
                                   findings=[interruption])
            deep["runs"][1].update(status="partial", test_evidence="partial",
                                   gaps=[{"error": "malformed JUnit"}], findings=[interruption])
            (directory / "deep-dive.json").write_text(json.dumps(deep), encoding="utf-8")
            data = load_presubmit_flakes(root, "microshift")
            self.assertEqual(data["metrics"]["complete_builds"], 3)
            self.assertEqual(data["metrics"]["partial_builds"], 1)
            self.assertEqual(data["evidence_status"], "partial")
            deep["runs"][1]["gaps"] = []
            (directory / "deep-dive.json").write_text(json.dumps(deep), encoding="utf-8")
            data = load_presubmit_flakes(root, "microshift")
            self.assertEqual(data["metrics"]["complete_builds"], 4)
            self.assertEqual(data["test_coverage"]["available"], 4)
            self.assertEqual(data["evidence_status"], "complete")

    @unittest.skipUnless(shutil.which("node"), "node is required")
    def test_shared_tab_rendering_and_interactions(self):
        for component in REPOSITORIES:
            with self.subTest(component=component), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                reports(root, component)
                data = load_presubmit_flakes(root, component)
                current = REPORT.generate_html("Probe", {}, [], None, None, STAMP, presubmit_flakes=data)
                html, js = root / "report.html", root / "report.js"
                html.write_text(current, encoding="utf-8")
                js.write_text(REPORT.JS, encoding="utf-8")
                self.assertNotIn('"suspects"', current.split("window.REPORT_DATA = ")[1].split(";</script>")[0])
                result = subprocess.run(
                    ["node", str(Path(__file__).with_name("test_report_filter.js")), str(js),
                     "", "", str(html), "--flakes-tests"],
                    capture_output=True, text=True, timeout=20, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class CollectionTests(unittest.TestCase):
    def test_doctor_only_collects_on_opt_in_and_keeps_success_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pipeline = RUNNER.DoctorPipeline.__new__(RUNNER.DoctorPipeline)
            pipeline.args = SimpleNamespace(presubmit_flakes=False, presubmit_flakes_timeout=300,
                                            presubmit_flakes_days=28)
            pipeline.component = "microshift"
            pipeline.workdir = pipeline.logs_dir = root
            pipeline.diagnostics_file = root / "diagnostics.txt"
            pipeline.stages = ["prepare", "finalize"]
            events = []
            pipeline.prepare = lambda: events.append("prepare") or True
            pipeline.finalize = lambda: events.append("finalize") or True
            pipeline.compute_costs = lambda: None
            pipeline.message = mock.Mock()
            with mock.patch.object(RUNNER, "DoctorCollection") as collection:
                self.assertEqual(pipeline.run(), 0)
                collection.assert_not_called()
                pipeline.args.presubmit_flakes = True
                collection.side_effect = lambda *args, **kwargs: events.append("start") or collection.return_value
                collection.return_value.finish.side_effect = lambda: events.append("finish") or "Timed out."
                events.clear()
                self.assertEqual(pipeline.run(), 0)
                self.assertEqual(events, ["start", "prepare", "finish", "finalize"])
                self.assertEqual(collection.call_args.kwargs["days"], 28)
                collection.return_value.close.assert_called_once()
                collection.return_value.finish.side_effect = OSError("save failed")
                self.assertEqual(pipeline.run(), 0)

    def test_presubmit_flakes_days_cli(self):
        command = ["run-doctor.py", "--releases", "main", "--workdir", "/tmp/opencode", "--stages", "finalize"]
        with mock.patch.object(sys, "argv", command):
            self.assertEqual(RUNNER.parse_args().presubmit_flakes_days, 7)
        with mock.patch.object(sys, "argv", command + ["--presubmit-flakes-days", "28"]):
            self.assertEqual(RUNNER.parse_args().presubmit_flakes_days, 28)
        with mock.patch.object(sys, "argv", command + ["--presubmit-flakes-days", "0"]), \
                self.assertRaises(SystemExit) as raised:
            RUNNER.parse_args()
        self.assertEqual(raised.exception.code, 2)

    def test_timeout_retains_scan_and_does_not_publish_raw_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scanner = root / "scanner.py"
            scanner.write_text(textwrap.dedent("""\
                import sys
                import time
                from pathlib import Path
                workdir = Path(sys.argv[sys.argv.index("--workdir") + 1])
                (workdir / "flakes.json").write_text(sys.argv[sys.argv.index("--days") + 1])
                (workdir / "raw.log").write_text("private temporary artifact")
                time.sleep(60)
            """), encoding="utf-8")
            registered = set()
            collection = DoctorCollection("microshift", root, 1.0, scanner, root / "log",
                                          registered.add, registered.remove, days=28)
            try:
                self.assertIn("timed out", collection.finish())
                saved = json.loads((root / "flakes" / "collection.json").read_text())
                self.assertTrue(saved["incomplete"])
                self.assertEqual((root / "flakes" / saved["generation"] / "flakes.json").read_text(), "28")
                self.assertFalse(list((root / "flakes").rglob("raw.log")))
            finally:
                collection.close()
            self.assertFalse(registered)

    def test_early_doctor_failure_keeps_completed_flake_reports(self):
        for stage in ("prepare", "bugs"):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                scanner = root / "scanner.py"
                scanner.write_text(textwrap.dedent("""\
                    import sys
                    from pathlib import Path
                    workdir = Path(sys.argv[sys.argv.index("--workdir") + 1])
                    (workdir / "flakes.json").write_text('{"kind": "scan"}')
                    (workdir / "deep-dive.json").write_text('{"kind": "investigation"}')
                    (workdir / "raw.log").write_text("temporary artifact")
                """), encoding="utf-8")
                pipeline = RUNNER.DoctorPipeline.__new__(RUNNER.DoctorPipeline)
                pipeline.args = SimpleNamespace(presubmit_flakes=True, presubmit_flakes_timeout=5,
                                                presubmit_flakes_days=7)
                pipeline.component = "microshift"
                pipeline.workdir = pipeline.logs_dir = root
                pipeline.diagnostics_file = root / "diagnostics.txt"
                pipeline.stages = ["prepare", "bugs", "finalize"]
                pipeline.message = mock.Mock()
                pipeline.prepare = pipeline.bugs = mock.Mock(return_value=True)
                pipeline.finalize = mock.Mock()
                collection = DoctorCollection("microshift", root, 5, scanner, root / "log",
                                              lambda proc: None, lambda proc: None)

                def fail_after_scan(collection=collection):
                    self.assertEqual(collection.proc.wait(timeout=5), 0)
                    return False

                setattr(pipeline, stage, fail_after_scan)
                with mock.patch.object(RUNNER, "DoctorCollection", return_value=collection):
                    self.assertEqual(pipeline.run(), 1)
                pipeline.finalize.assert_not_called()
                marker = json.loads((root / "flakes" / "collection.json").read_text())
                self.assertFalse(marker["incomplete"])
                reports_dir = root / "flakes" / marker["generation"]
                self.assertEqual(json.loads((reports_dir / "flakes.json").read_text()), {"kind": "scan"})
                self.assertEqual(json.loads((reports_dir / "deep-dive.json").read_text()),
                                 {"kind": "investigation"})
                self.assertFalse((reports_dir / "raw.log").exists())
                self.assertFalse(Path(collection.temp.name).exists())

    def test_interruption_keeps_written_scan_without_waiting_for_deep_dive(self):
        for interrupted_at, error in (("prepare", RuntimeError("unexpected stage failure")),
                                      ("prepare", SystemExit(143)), ("finish", SystemExit(143))):
            with self.subTest(interrupted_at=interrupted_at, error=error), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                scanner = root / "scanner.py"
                scanner.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
                collection = DoctorCollection("microshift", root, 5, scanner, root / "log",
                                              lambda proc: None, lambda proc: None)
                saved = Path(collection.temp.name)
                (saved / "flakes.json").write_text('{"kind": "scan"}', encoding="utf-8")
                (saved / "deep-dive.json").write_text('{"unfinished":', encoding="utf-8")
                (saved / "raw.log").write_text("temporary artifact", encoding="utf-8")
                pipeline = RUNNER.DoctorPipeline.__new__(RUNNER.DoctorPipeline)
                pipeline.args = SimpleNamespace(presubmit_flakes=True, presubmit_flakes_timeout=5,
                                                presubmit_flakes_days=7)
                pipeline.component = "microshift"
                pipeline.workdir = pipeline.logs_dir = root
                pipeline.diagnostics_file = root / "diagnostics.txt"
                pipeline.stages = ["prepare", "finalize"]
                pipeline.message = mock.Mock()
                pipeline.prepare = mock.Mock(return_value=True)
                if interrupted_at == "finish":
                    collection.finish = mock.Mock(side_effect=error)
                else:
                    pipeline.prepare.side_effect = error
                pipeline.finalize = mock.Mock()
                with mock.patch.object(RUNNER, "DoctorCollection", return_value=collection), \
                        self.assertRaises(type(error)) as raised:
                    pipeline.run()
                self.assertIs(raised.exception, error)
                pipeline.finalize.assert_not_called()
                self.assertLess(collection.proc.returncode, 0)
                self.assertFalse(collection.timed_out)
                marker = json.loads((root / "flakes" / "collection.json").read_text())
                self.assertTrue(marker["incomplete"])
                reports_dir = root / "flakes" / marker["generation"]
                self.assertEqual(sorted(p.name for p in reports_dir.iterdir()), ["flakes.json"])
                self.assertEqual(json.loads((reports_dir / "flakes.json").read_text()), {"kind": "scan"})
                self.assertFalse(saved.exists())
