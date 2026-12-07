#!/usr/bin/env python3
"""Tests for the analyze-stage validation and correction loop.

Zero-dependency (stdlib unittest + importlib + tempfile). Run with:

    python3 plugins/microshift-ci/scripts/tests/test_run_doctor_analysis.py

Covers _analyze_single_job with a fake harness: only validated RCA output
may be saved, invalid output is corrected by resuming the same session, and
corrections are bounded by MAX_CORRECTION_ATTEMPTS and the stage timeout.
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[3] / "shared" / "scripts" / "run-doctor.py"
SPEC = importlib.util.spec_from_file_location("run_doctor_under_test", SCRIPT)
run_doctor = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(run_doctor)


class FakeResult:
    def __init__(self, status="completed", final_text=None,
                 session_id="ses_fake", stats=None, error=None):
        self.status = status
        self.final_text = final_text
        self.session_id = session_id
        self.stats = stats or {}
        self.error = error


class FakeHarness:
    name = "fake"
    executable = "fake"

    def __init__(self, responses):
        self.responses = list(responses)
        self.resumes = []
        self.starts = 0
        self.start_arguments = None

    def available(self):
        return True

    def check_runtime(self):
        pass

    def start(self, prompt, system_prompt, log_path, max_turns, timeout,
              add_dirs=None):
        self.starts += 1
        self.start_arguments = {"prompt": prompt, "add_dirs": add_dirs}
        return self.responses.pop(0)

    def resume(self, session_id, message, log_path, max_turns, timeout,
               add_dirs=None, system_prompt=None):
        self.resumes.append(
            {"session_id": session_id, "message": message, "timeout": timeout,
             "system_prompt": system_prompt})
        return self.responses.pop(0)


def valid_rca_text(evidence_path):
    """JSON text of a one-entry RCA array that passes validate_message."""
    entry = {
        "severity": 3,
        "stack_layer": "deploy phase",
        "step_name": "ipi-install",
        "error_signature": "install timed out",
        "root_cause": "cluster operators never went available",
        "raw_error": "timed out waiting for the condition",
        "infrastructure_failure": False,
        "job_url": "https://prow.example/job/123",
        "job_name": "periodic-ci-example",
        "release": "4.20",
        "remediation": "retry the install",
        "finished": "2026-08-13T00:00:00Z",
        "confidence": "high",
        "analysis_gaps": [],
        "scenarios": [],
        "causal_chain": [
            {
                "cause": "install timed out",
                "evidence": "{}:1".format(evidence_path),
                "quote": "timed out waiting for the condition",
            }
        ],
    }
    return json.dumps([entry], indent=2)


INVALID_RCA_TEXT = json.dumps([{"foo": "bar"}])


class AnalyzeSingleJobTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.logs_dir = tmp / "logs"
        self.logs_dir.mkdir()
        self.workdir = tmp / "workdir"
        (self.workdir / "jobs").mkdir(parents=True)
        evidence = tmp / "build-log.txt"
        evidence.write_text("timed out waiting for the condition\n")
        self.valid_text = valid_rca_text(evidence)
        self.job_info = {
            "label": "4.20/123",
            "release": "4.20",
            "artifacts_dir": str(tmp / "artifacts" / "123"),
            "job_url": "https://prow.example/job/123",
            "job_name": "periodic-ci-example-4.20",
            "build_id": "123",
            "log_name": "prow-job-analyzer-4.20-123.log",
            "output_name": "release-4.20-job-0-123.json",
            "graphs_dir": None,
            "source_dir": None,
            "is_pr": False,
        }
        self.output_path = self.workdir / "jobs" / self.job_info["output_name"]

    def tearDown(self):
        self._tmp.cleanup()

    def run_analysis(self, harness):
        return run_doctor._analyze_single_job(
            job_info=self.job_info,
            harness=harness,
            agent_system_prompt="analyzer system prompt",
            logs_dir=str(self.logs_dir),
            workdir=str(self.workdir),
        )

    def test_valid_output_saved_without_corrections(self):
        harness = FakeHarness([
            FakeResult(final_text=self.valid_text,
                       stats={"cost_usd": 0.4, "duration_ms": 500,
                              "num_turns": 6}),
        ])
        saved, output_path, errors, stats = self.run_analysis(harness)
        self.assertTrue(saved)
        self.assertEqual(output_path, str(self.output_path))
        self.assertEqual(errors, [])
        self.assertEqual(harness.starts, 1)
        self.assertEqual(harness.resumes, [])
        self.assertEqual(stats["correction_attempts"], 0)
        self.assertEqual(stats["cost_usd"], 0.4)
        self.assertEqual(stats["num_turns"], 6)
        saved_data = json.loads(self.output_path.read_text())
        self.assertEqual(saved_data[0]["error_signature"], "install timed out")

    def test_invalid_output_corrected_via_session_resume(self):
        harness = FakeHarness([
            FakeResult(final_text=INVALID_RCA_TEXT,
                       stats={"cost_usd": 0.1, "num_turns": 4}),
            FakeResult(final_text=self.valid_text,
                       stats={"cost_usd": 0.2, "num_turns": 3}),
        ])
        saved, output_path, errors, stats = self.run_analysis(harness)
        self.assertTrue(saved)
        self.assertEqual(errors, [])
        self.assertEqual(len(harness.resumes), 1)
        resume = harness.resumes[0]
        self.assertEqual(resume["session_id"], "ses_fake")
        self.assertIn("RCA output validation failed", resume["message"])
        self.assertIn("missing required fields", resume["message"])
        self.assertEqual(resume["system_prompt"], "analyzer system prompt")
        self.assertEqual(stats["correction_attempts"], 1)
        self.assertAlmostEqual(stats["cost_usd"], 0.3)
        self.assertEqual(stats["num_turns"], 7)

    def test_claude_cumulative_correction_cost_is_not_added_twice(self):
        harness = FakeHarness([
            FakeResult(final_text=INVALID_RCA_TEXT,
                       stats={"cost_usd": 0.5, "cost_is_cumulative": True}),
            FakeResult(final_text=self.valid_text,
                       stats={"cost_usd": 0.75, "cost_is_cumulative": True}),
        ])
        saved, _, errors, stats = self.run_analysis(harness)
        self.assertTrue(saved)
        self.assertEqual(errors, [])
        self.assertEqual(stats["cost_usd"], 0.75)

    def test_cumulative_resume_restores_complete_cost_estimate(self):
        harness = FakeHarness([
            FakeResult(final_text=INVALID_RCA_TEXT, stats={
                "cost_usd": None, "cost_status": "unavailable",
                "cost_is_cumulative": True}),
            FakeResult(final_text=self.valid_text, stats={
                "cost_usd": 0.75, "cost_status": "reported",
                "cost_is_cumulative": True}),
        ])
        saved, _, errors, stats = self.run_analysis(harness)
        self.assertTrue(saved)
        self.assertEqual(errors, [])
        self.assertEqual(stats["cost_usd"], 0.75)
        self.assertEqual(stats["cost_status"], "reported")

    def test_turns_are_summed_but_limit_is_per_attempt(self):
        harness = FakeHarness([
            FakeResult(final_text=INVALID_RCA_TEXT, stats={"num_turns": 60}),
            FakeResult(final_text=self.valid_text, stats={"num_turns": 55}),
        ])
        saved, _, _, stats = self.run_analysis(harness)
        self.assertTrue(saved)
        self.assertEqual(stats["num_turns"], 115)
        self.assertEqual(stats["max_attempt_turns"], 60)

    def test_cumulative_cost_survives_zeroed_timeout_counters(self):
        stats = {"cost_usd": 0.5}
        run_doctor._merge_session_stats(
            stats, {"cost_usd": 0, "cost_is_cumulative": True})
        self.assertEqual(stats["cost_usd"], 0.5)

    def test_unpriced_correction_retains_duration_and_partial_cost(self):
        harness = FakeHarness([
            FakeResult(final_text=INVALID_RCA_TEXT,
                       stats={"cost_usd": 0.5, "cost_status": "reported",
                              "duration_ms": 1000}),
            FakeResult(final_text=self.valid_text,
                       stats={"cost_usd": None, "cost_status": "unavailable",
                              "duration_ms": 2000}),
        ])
        saved, _, errors, stats = self.run_analysis(harness)
        self.assertTrue(saved)
        self.assertEqual(errors, [])
        self.assertEqual(stats["cost_usd"], 0.5)
        self.assertEqual(stats["cost_status"], "partial")
        self.assertEqual(stats["duration_ms"], 3000)

    def test_all_unpriced_attempts_have_no_cost_estimate(self):
        harness = FakeHarness([
            FakeResult(final_text=INVALID_RCA_TEXT,
                       stats={"cost_usd": None, "cost_status": "unavailable"}),
            FakeResult(final_text=self.valid_text,
                       stats={"cost_usd": None, "cost_status": "unavailable"}),
        ])
        saved, _, _, stats = self.run_analysis(harness)
        self.assertTrue(saved)
        self.assertIsNone(stats["cost_usd"])
        self.assertEqual(stats["cost_status"], "unavailable")

    def test_relative_investigation_paths_are_resolved_before_launch(self):
        harness = FakeHarness([FakeResult(final_text=self.valid_text)])
        for key in ("artifacts_dir", "graphs_dir", "source_dir"):
            self.job_info[key] = "work/" + key
        saved, _, _, _ = self.run_analysis(harness)
        self.assertTrue(saved)
        expected = [str(Path("work", key).resolve())
                    for key in ("artifacts_dir", "graphs_dir", "source_dir")]
        self.assertEqual(harness.start_arguments["add_dirs"], expected)
        for path in expected:
            self.assertIn(path, harness.start_arguments["prompt"])
        self.assertEqual(self.job_info["artifacts_dir"], "work/artifacts_dir")

    def test_correction_exhaustion_does_not_save(self):
        harness = FakeHarness(
            [FakeResult(final_text=INVALID_RCA_TEXT)]
            + [FakeResult(final_text=INVALID_RCA_TEXT)
               for _ in range(run_doctor.MAX_CORRECTION_ATTEMPTS)])
        saved, output_path, errors, stats = self.run_analysis(harness)
        self.assertFalse(saved)
        self.assertIsNone(output_path)
        self.assertFalse(self.output_path.exists())
        self.assertEqual(len(harness.resumes), run_doctor.MAX_CORRECTION_ATTEMPTS)
        self.assertEqual(stats["correction_attempts"],
                         run_doctor.MAX_CORRECTION_ATTEMPTS)
        joined = "\n".join(errors)
        self.assertIn("validation still failing after", joined)
        self.assertIn("missing required fields", joined)

    def test_timeout_with_valid_text_saves_with_warning(self):
        harness = FakeHarness([
            FakeResult(status="timeout", final_text=self.valid_text),
        ])
        saved, _, errors, stats = self.run_analysis(harness)
        self.assertTrue(saved)
        self.assertEqual(errors, [])
        self.assertEqual(stats["runtime_warnings"], ["Timed out after 2700s"])
        self.assertTrue(stats["timed_out"])
        self.assertEqual(harness.resumes, [])
        self.assertTrue(self.output_path.exists())

    def test_timeout_with_invalid_text_does_not_save_or_resume(self):
        harness = FakeHarness([
            FakeResult(status="timeout", final_text=INVALID_RCA_TEXT),
        ])
        saved, _, errors, stats = self.run_analysis(harness)
        self.assertFalse(saved)
        self.assertFalse(self.output_path.exists())
        self.assertEqual(harness.resumes, [])
        joined = "\n".join(errors)
        self.assertEqual(stats["runtime_warnings"], ["Timed out after 2700s"])
        self.assertNotIn("Timed out", joined)
        self.assertIn("missing required fields", joined)

    def test_missing_session_id_disables_corrections(self):
        harness = FakeHarness([
            FakeResult(final_text=INVALID_RCA_TEXT, session_id=None),
        ])
        saved, _, errors, _ = self.run_analysis(harness)
        self.assertFalse(saved)
        self.assertFalse(self.output_path.exists())
        self.assertEqual(harness.resumes, [])
        joined = "\n".join(errors)
        self.assertIn("session could not be resumed for corrections", joined)
        self.assertIn("missing required fields", joined)

    def test_missing_text_triggers_resume_prompt(self):
        harness = FakeHarness([
            FakeResult(final_text=None),
            FakeResult(final_text=self.valid_text),
        ])
        saved, _, errors, _ = self.run_analysis(harness)
        self.assertTrue(saved)
        self.assertEqual(len(harness.resumes), 1)
        self.assertIn("No assistant response was captured",
                      harness.resumes[0]["message"])

    def test_failed_exit_with_valid_text_saves_with_note(self):
        harness = FakeHarness([
            FakeResult(status="failed", final_text=self.valid_text,
                       stats={"exit_code": 3}, error=None),
        ])
        saved, _, errors, stats = self.run_analysis(harness)
        self.assertTrue(saved)
        self.assertEqual(errors, [])
        self.assertEqual(stats["runtime_warnings"], ["harness exited with code 3"])

    def test_runtime_warning_survives_a_successful_correction(self):
        harness = FakeHarness([
            FakeResult(status="failed", final_text=INVALID_RCA_TEXT,
                       stats={"exit_code": 3}),
            FakeResult(final_text=self.valid_text),
        ])
        saved, _, errors, stats = self.run_analysis(harness)
        self.assertTrue(saved)
        self.assertEqual(errors, [])
        self.assertEqual(stats["runtime_warnings"], ["harness exited with code 3"])
        self.assertEqual(stats["correction_attempts"], 1)

    def test_existing_output_is_reused_without_harness(self):
        self.output_path.write_text("[]")
        harness = FakeHarness([])
        saved, output_path, errors, stats = self.run_analysis(harness)
        self.assertTrue(saved)
        self.assertEqual(output_path, str(self.output_path))
        self.assertEqual(errors, [])
        self.assertEqual(harness.starts, 0)
        self.assertEqual(stats["correction_attempts"], 0)
        self.assertTrue(stats["reused"])
        self.assertIsNone(stats["cost_usd"])

    def make_pipeline(self, harness):
        pipeline = run_doctor.DoctorPipeline.__new__(run_doctor.DoctorPipeline)
        pipeline.harness = harness
        pipeline.prepare_summary = {"releases": []}
        pipeline.max_parallel = 1
        pipeline.logs_dir = self.logs_dir
        pipeline.workdir = self.workdir
        pipeline._agent_system_prompt = "analyzer system prompt"
        pipeline.analyze_costs = {}
        pipeline.message = mock.Mock()
        pipeline._collect_jobs_to_analyze = mock.Mock(return_value=[self.job_info])
        pipeline._acquire_predecessor = mock.Mock()
        pipeline._write_job_diagnostics = mock.Mock()
        pipeline._write_evidence_gaps = mock.Mock()
        return pipeline

    def test_pipeline_rejects_unsupported_runtime_before_sessions(self):
        harness = FakeHarness([])
        pipeline = self.make_pipeline(harness)
        with mock.patch.object(harness, "check_runtime",
                               side_effect=ValueError("Claude Code >= 2.1.277 required")):
            self.assertFalse(pipeline.analyze())
        self.assertEqual(harness.starts, 0)
        pipeline._collect_jobs_to_analyze.assert_not_called()
        self.assertIn("2.1.277", pipeline.message.call_args.args[0])

    def test_pipeline_reports_runtime_warning_not_schema_failure_for_valid_output(self):
        for status, warning in (("timeout", "Timed out"), ("failed", "exited with code 3")):
            with self.subTest(status=status):
                if self.output_path.exists():
                    self.output_path.unlink()
                harness = FakeHarness([FakeResult(
                    status=status, final_text=self.valid_text, stats={"exit_code": 3})])
                pipeline = self.make_pipeline(harness)
                self.assertTrue(pipeline.analyze())
                messages = "\n".join(call.args[0] for call in pipeline.message.call_args_list)
                self.assertIn(warning, messages)
                self.assertNotIn("Post-hoc validation failed", messages)
                self.assertTrue(self.output_path.exists())


class ParseArgsTests(unittest.TestCase):
    def run_script(self, *extra):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--releases", "main",
             "--workdir", "/tmp/unused"] + list(extra),
            capture_output=True, text=True)

    def test_harness_and_model_are_required(self):
        proc = self.run_script()
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--harness", proc.stderr)
        self.assertIn("--model", proc.stderr)

    def test_harness_must_be_known(self):
        proc = self.run_script("--harness", "bogus", "--model", "m")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("invalid choice", proc.stderr)

    def test_deterministic_stages_do_not_require_harness_or_model(self):
        with mock.patch.object(sys, "argv", [
            str(SCRIPT), "--releases", "main", "--workdir", "work",
            "--stages", "prepare,graphs,bugs,finalize",
        ]):
            args = run_doctor.parse_args()
        self.assertIsNone(args.harness)
        self.assertIsNone(args.model)

    def test_explicit_analyze_stage_requires_harness_and_model(self):
        proc = self.run_script("--stages", "analyze,finalize")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--harness", proc.stderr)
        self.assertIn("--model", proc.stderr)

    def test_pipeline_resolves_workdir_without_creating_unused_harness(self):
        with tempfile.TemporaryDirectory() as tmp:
            relative = os.path.relpath(tmp)
            with mock.patch.object(sys, "argv", [
                str(SCRIPT), "--releases", "main", "--workdir", str(relative),
                "--stages", "finalize",
            ]):
                args = run_doctor.parse_args()
            with mock.patch.object(run_doctor, "detect_component",
                                   return_value="microshift"), \
                    mock.patch.object(run_doctor, "detect_plugin_dir",
                                      return_value=str(SCRIPT.parent)), \
                    mock.patch.object(run_doctor, "create_harness") as create:
                pipeline = run_doctor.DoctorPipeline(args)
            self.assertEqual(pipeline.workdir, Path(tmp))
            self.assertIsNone(pipeline.harness)
            create.assert_not_called()


class CostRecoveryTests(unittest.TestCase):
    def test_log_recovery_matches_cumulative_claude_cost(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "claude.log"
            path.write_text("\n".join(
                json.dumps({"type": "result", "total_cost_usd": cost})
                for cost in (0.5, 0.75, 0)) + "\n")
            pipeline = run_doctor.DoctorPipeline.__new__(run_doctor.DoctorPipeline)
            self.assertEqual(pipeline.extract_cost(path)["cost_usd"], 0.75)

    def test_unpriced_opencode_log_recovery_preserves_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "opencode.log"
            path.write_text("\n".join([
                json.dumps({"type": "step_start", "timestamp": 1000}),
                json.dumps({"type": "step_finish", "timestamp": 2500,
                            "part": {"cost": 0, "tokens": {"input": 100}}}),
            ]) + "\n")
            pipeline = run_doctor.DoctorPipeline.__new__(run_doctor.DoctorPipeline)
            self.assertEqual(pipeline.extract_cost(path), {
                "cost_usd": None, "cost_status": "unavailable", "duration_ms": 1500,
            })

    def test_supported_claude_log_recovery_uses_cumulative_costs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "claude.log"
            records = []
            for cost in (0.5, 0.75):
                records.extend([
                    {"type": "system", "subtype": "init",
                     "claude_code_version": "2.1.330"},
                    {"type": "result", "total_cost_usd": cost},
                ])
            path.write_text("\n".join(map(json.dumps, records)) + "\n")
            pipeline = run_doctor.DoctorPipeline.__new__(run_doctor.DoctorPipeline)
            self.assertEqual(pipeline.extract_cost(path)["cost_usd"], 0.75)

    def test_opencode_recovery_excludes_inter_invocation_gap(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "opencode.log"
            records = []
            for start in (1000, 5000):
                records.extend([
                    {"type": "ci_doctor_invocation_start"},
                    {"type": "step_start", "timestamp": start},
                    {"type": "step_finish", "timestamp": start + 100,
                     "part": {"cost": 0.1}},
                ])
            path.write_text("\n".join(map(json.dumps, records)) + "\n")
            pipeline = run_doctor.DoctorPipeline.__new__(run_doctor.DoctorPipeline)
            self.assertEqual(pipeline.extract_cost(path)["duration_ms"], 200)

    def test_opencode_step_costs_remain_additive(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "opencode.log"
            path.write_text("\n".join(
                json.dumps({"type": "step_finish", "part": {"cost": cost}})
                for cost in (0.5, 0.25)) + "\n")
            pipeline = run_doctor.DoctorPipeline.__new__(run_doctor.DoctorPipeline)
            self.assertEqual(pipeline.extract_cost(path)["cost_usd"], 0.75)


class CostSummaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pipeline = run_doctor.DoctorPipeline.__new__(run_doctor.DoctorPipeline)
        self.pipeline.workdir = Path(self.tmp.name)
        self.pipeline.logs_dir = self.pipeline.workdir / "logs"
        self.pipeline.logs_dir.mkdir()
        self.pipeline.diagnostics_file = self.pipeline.workdir / "diagnostics.txt"
        self.pipeline.analyze_costs = {}

    def write_log(self, name, cost, duration=1000, tokens=None):
        path = self.pipeline.logs_dir / name
        part = {"cost": cost, "tokens": {"input": 100} if tokens is None else tokens}
        path.write_text("\n".join([
            json.dumps({"type": "step_start", "timestamp": 1000}),
            json.dumps({"type": "step_finish", "timestamp": 1000 + duration,
                        "part": part}),
        ]) + "\n")
        return path

    def test_unpriced_jobs_are_counted_and_keep_runtime(self):
        self.write_log("prow-job-analyzer-4.22-123.log", cost=0, duration=1500)
        costs = self.pipeline.compute_costs()
        self.assertIsNone(costs["total_cost_usd"])
        self.assertEqual(costs["cost_status"], "unavailable")
        self.assertEqual(costs["total_duration_ms"], 1500)
        release = costs["stages"]["analyze"]["releases"]["4.22"]
        self.assertEqual(len(release["jobs"]), 1)
        self.assertIsNone(release["cost_usd"])
        self.assertEqual(release["duration_ms"], 1500)
        self.assertEqual(release["jobs"][0]["cost_status"], "unavailable")
        saved = json.loads((self.pipeline.workdir / "cost-summary.json").read_text())
        self.assertEqual(saved, costs)
        diagnostics = self.pipeline.diagnostics_file.read_text()
        self.assertIn("1 jobs, N/A (cost unavailable)", diagnostics)
        self.assertIn("1.5s summed session duration", diagnostics)
        self.assertIn("Grand Total: N/A", diagnostics)
        self.assertNotIn("$0.00", diagnostics)

    def test_mixed_pricing_is_a_partial_subtotal_not_an_average(self):
        self.write_log("prow-job-analyzer-4.22-123.log", cost=0, duration=1500)
        self.write_log("prow-job-analyzer-4.22-456.log", cost=0.5, duration=2000)
        costs = self.pipeline.compute_costs()
        self.assertEqual(costs["total_cost_usd"], 0.5)
        self.assertEqual(costs["cost_status"], "partial")
        self.assertEqual(costs["total_duration_ms"], 3500)
        stage = costs["stages"]["analyze"]
        self.assertEqual(stage["cost_status"], "partial")
        self.assertEqual(stage["releases"]["4.22"]["cost_status"], "partial")
        diagnostics = self.pipeline.diagnostics_file.read_text()
        self.assertIn("$0.50 known subtotal (partial)", diagnostics)
        self.assertNotIn("avg", diagnostics)

    def test_known_zero_cost_is_not_dropped(self):
        self.write_log("prow-job-analyzer-4.22-123.log", cost=0,
                       tokens={"input": 0, "output": 0})
        costs = self.pipeline.compute_costs()
        self.assertEqual(costs["total_cost_usd"], 0)
        self.assertEqual(costs["cost_status"], "reported")
        self.assertEqual(costs["total_duration_ms"], 1000)
        self.assertIn("1 jobs, $0.00", self.pipeline.diagnostics_file.read_text())

    def test_paid_jobs_keep_existing_estimates_and_averages(self):
        self.write_log("prow-job-analyzer-4.22-123.log", cost=0.5)
        self.write_log("prow-job-analyzer-4.22-456.log", cost=0.25)
        costs = self.pipeline.compute_costs()
        self.assertEqual(costs["total_cost_usd"], 0.75)
        self.assertEqual(costs["cost_status"], "reported")
        self.assertIn("avg $0.375/analyzed job", self.pipeline.diagnostics_file.read_text())

    def test_cached_unpriced_stats_and_reuse_without_log_are_retained(self):
        self.write_log("prow-job-analyzer-4.22-123.log", cost=100)
        self.pipeline.analyze_costs = {
            "prow-job-analyzer-4.22-123.log": {
                "cost_usd": None, "cost_status": "unavailable", "duration_ms": 1500,
            },
            "prow-job-analyzer-4.22-456.log": {
                "cost_usd": None, "cost_status": "unavailable", "duration_ms": 0,
                "reused": True,
            },
        }
        costs = self.pipeline.compute_costs()
        self.assertIsNone(costs["total_cost_usd"])
        self.assertEqual(costs["cost_status"], "unavailable")
        self.assertEqual(costs["total_duration_ms"], 1500)
        self.assertEqual(len(costs["stages"]["analyze"]["releases"]["4.22"]["jobs"]), 2)
        self.assertNotIn("$0.00", self.pipeline.diagnostics_file.read_text())

    def test_reuse_does_not_dilute_average_even_with_a_stale_log(self):
        self.write_log("prow-job-analyzer-4.22-123.log", cost=0.5)
        self.write_log("prow-job-analyzer-4.22-456.log", cost=100)
        self.pipeline.analyze_costs = {
            "prow-job-analyzer-4.22-456.log": {
                "cost_usd": None, "cost_status": "unavailable",
                "duration_ms": 0, "reused": True,
            },
        }
        costs = self.pipeline.compute_costs()
        self.assertEqual(costs["total_cost_usd"], 0.5)
        self.assertEqual(costs["cost_status"], "reported")
        diagnostics = self.pipeline.diagnostics_file.read_text()
        self.assertIn("avg $0.500/analyzed job", diagnostics)
        self.assertIn("1 reused, 1 analyzed", diagnostics)

    def test_all_reused_jobs_have_no_session_cost_or_average(self):
        self.pipeline.analyze_costs = {
            "prow-job-analyzer-4.22-123.log": {
                "cost_usd": None, "cost_status": "unavailable",
                "duration_ms": 0, "reused": True,
            },
        }
        costs = self.pipeline.compute_costs()
        self.assertEqual(costs["total_cost_usd"], 0)
        self.assertEqual(costs["total_duration_ms"], 0)
        diagnostics = self.pipeline.diagnostics_file.read_text()
        self.assertIn("1 reused, 0 analyzed", diagnostics)
        self.assertNotIn("avg", diagnostics)

    def test_turn_limit_diagnostics_use_maximum_individual_attempt(self):
        for turns, maximum, expected in ((115, 60, False), (155, 100, True)):
            with self.subTest(maximum=maximum):
                self.pipeline.diagnostics_file.write_text("")
                self.pipeline._write_job_diagnostics({
                    "job": {"success": True, "stats": {
                        "num_turns": turns, "max_attempt_turns": maximum,
                        "correction_attempts": 1}},
                })
                diagnostics = self.pipeline.diagnostics_file.read_text()
                self.assertEqual("HIT MAX TURNS" in diagnostics, expected)
                self.assertIn(f"{turns} turns", diagnostics)
                self.assertIn("1 correction attempts", diagnostics)

    def test_reuse_and_timeout_are_visible_in_job_diagnostics(self):
        self.pipeline._write_job_diagnostics({
            "reuse": {"success": True, "stats": {"reused": True}},
            "timeout": {"success": True, "stats": {"timed_out": True}},
        })
        diagnostics = self.pipeline.diagnostics_file.read_text()
        self.assertIn("REUSED (no analyzer session)", diagnostics)
        self.assertIn("TIMED OUT", diagnostics)

    def test_non_session_logs_do_not_create_unpriced_jobs(self):
        (self.pipeline.logs_dir / "prepare.log").write_text("\n".join([
            json.dumps({"timestamp": 1000, "message": "collecting jobs"}),
            json.dumps({"timestamp": 2000, "message": "collection done"}),
        ]) + "\n")
        self.write_log("prow-job-analyzer-4.22-123-debug.log", cost=100)
        self.write_log("prow-job-analyzer-4.22-123-hook.log", cost=100)
        costs = self.pipeline.compute_costs()
        self.assertEqual(costs["stages"], {})
        self.assertEqual(costs["total_cost_usd"], 0)
        self.assertEqual(costs["cost_status"], "reported")

    def test_job_diagnostics_formats_unknown_and_partial_estimates(self):
        self.pipeline._write_job_diagnostics({
            "unknown": {"success": True, "stats": {
                "cost_usd": None, "cost_status": "unavailable"}},
            "partial": {"success": True, "stats": {
                "cost_usd": 0.5, "cost_status": "partial"}},
            "zero": {"success": True, "stats": {
                "cost_usd": 0, "cost_status": "reported"}},
        })
        diagnostics = self.pipeline.diagnostics_file.read_text()
        self.assertIn("unknown: OK, N/A (cost unavailable)", diagnostics)
        self.assertIn("partial: OK, $0.50 known subtotal (partial)", diagnostics)
        self.assertIn("zero: OK, $0.00", diagnostics)

    def test_html_report_includes_unavailable_cost_and_duration(self):
        self.write_log("prow-job-analyzer-4.22-123.log", cost=0, duration=1500)
        self.pipeline.compute_costs()
        jobs = self.pipeline.workdir / "jobs"
        jobs.mkdir()
        (jobs / "release-4.22-summary.json").write_text(json.dumps({
            "release": "4.22", "total_failed": 0, "issues": [],
            "breakdown": {"build": 0, "test": 0, "infrastructure": 0},
        }))
        proc = subprocess.run([
            sys.executable, str(SCRIPT.parent / "create-report.py"),
            "--component", "microshift", "--workdir", str(self.pipeline.workdir),
            "4.22",
        ], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = (self.pipeline.workdir / "report-microshift-ci-doctor.html").read_text()
        marker = "window.REPORT_DATA = "
        data, _ = json.JSONDecoder().raw_decode(report.split(marker, 1)[1])
        self.assertIn("Grand Total: N/A", data["diagnostics_text"])
        self.assertIn("1.5s summed session duration", data["diagnostics_text"])
        self.assertNotIn("$0.00", data["diagnostics_text"])


if __name__ == "__main__":
    unittest.main()
