#!/usr/bin/env python3
"""Tests for doctor_harness.py adapters.

Zero-dependency (stdlib unittest + importlib + tempfile). Run with:

    python3 plugins/shared/scripts/tests/test_doctor_harness.py
"""

import importlib.util
import json
import os
import signal
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / "doctor_harness.py"
SPEC = importlib.util.spec_from_file_location("doctor_harness_under_test", SCRIPT)
doctor_harness = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(doctor_harness)


def claude_assistant_line(text, parent=None):
    record = {
        "type": "assistant",
        "parent_tool_use_id": parent,
        "message": {"content": [{"type": "text", "text": text}]},
    }
    return json.dumps(record)


def claude_result_line(session_id="ses_1", cost=0.5, duration=1000, turns=7):
    return json.dumps({
        "type": "result",
        "session_id": session_id,
        "total_cost_usd": cost,
        "duration_ms": duration,
        "num_turns": turns,
    })


def opencode_event(event_type, session_id, message_id, text=None, cost=None,
                   ts=None, tokens=None):
    part = {
        "id": "prt_%s" % message_id,
        "sessionID": session_id,
        "messageID": message_id,
        "type": event_type.replace("_", "-"),
    }
    if text is not None:
        part["text"] = text
    if cost is not None:
        part["cost"] = cost
        part["tokens"] = {"input": 1, "output": 1}
    if tokens is not None:
        part["tokens"] = tokens
    return json.dumps({
        "type": event_type,
        "timestamp": ts if ts is not None else 0,
        "sessionID": session_id,
        "part": part,
    })


class CostStatsTests(unittest.TestCase):
    def test_cumulative_estimate_supersedes_unavailable_or_partial_cost(self):
        for previous in (
            {"cost_usd": None, "cost_status": "unavailable"},
            {"cost_usd": 0.5, "cost_status": "partial"},
        ):
            with self.subTest(previous=previous):
                total = dict(previous)
                doctor_harness.merge_cost_stats(
                    total, {"cost_usd": 0.75, "cost_status": "reported"},
                    cumulative=True)
                self.assertEqual(total, {"cost_usd": 0.75, "cost_status": "reported"})

    def test_positive_reported_cost(self):
        self.assertEqual(doctor_harness._cost_stats(0.25),
                         {"cost_usd": 0.25, "cost_status": "reported"})

    def test_missing_invalid_or_unpriced_cost_is_unavailable(self):
        for cost in (None, 0, -1, True, "1.00", float("nan"), float("inf")):
            with self.subTest(cost=cost):
                self.assertEqual(
                    doctor_harness._cost_stats(
                        cost, {"input": 100, "cache": {"read": 10}}),
                    {"cost_usd": None, "cost_status": "unavailable"})

    def test_zero_without_usage_cannot_confirm_free_execution(self):
        self.assertIsNone(doctor_harness._cost_stats(0)["cost_usd"])

    def test_incomplete_zero_usage_cannot_confirm_free_execution(self):
        self.assertIsNone(doctor_harness._cost_stats(0, {"output": 0})["cost_usd"])

    def test_explicit_zero_usage_and_zero_cost_are_known(self):
        self.assertEqual(
            doctor_harness._cost_stats(
                0, {"input": 0, "output": 0, "cache": {"read": 0, "write": 0}}),
            {"cost_usd": 0, "cost_status": "reported"})

    def test_cache_usage_is_not_assumed_free(self):
        self.assertIsNone(doctor_harness._cost_stats(
            0, {"input": 0, "output": 0, "cache": {"read": 100}})["cost_usd"])

    def test_priced_and_unpriced_estimates_produce_partial_subtotal(self):
        for estimates in ((0.5, None), (None, 0.5)):
            with self.subTest(estimates=estimates):
                total = {}
                for cost in estimates:
                    doctor_harness.merge_cost_stats(
                        total, doctor_harness._cost_stats(cost))
                self.assertEqual(total, {"cost_usd": 0.5, "cost_status": "partial"})

    def test_all_unpriced_estimates_remain_unavailable(self):
        total = {}
        for _ in range(2):
            doctor_harness.merge_cost_stats(total, doctor_harness._cost_stats(None))
        self.assertEqual(total, {"cost_usd": None, "cost_status": "unavailable"})

    def test_partial_status_is_preserved_when_adding_priced_estimates(self):
        total = {"cost_usd": 0.5, "cost_status": "partial"}
        doctor_harness.merge_cost_stats(total, doctor_harness._cost_stats(0.25))
        self.assertEqual(total, {"cost_usd": 0.75, "cost_status": "partial"})

    def test_cumulative_costs_are_not_added(self):
        total = {"cost_usd": 0.5, "cost_status": "reported"}
        doctor_harness.merge_cost_stats(
            total, doctor_harness._cost_stats(0.75), cumulative=True)
        self.assertEqual(total, {"cost_usd": 0.75, "cost_status": "reported"})


class ProcessRunnerTests(unittest.TestCase):
    def test_timeout_escalates_for_process_ignoring_sigterm(self):
        registered, unregistered = [], []
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.log"
            started = time.monotonic()
            with mock.patch.object(doctor_harness, "TERMINATE_GRACE_SECONDS", 0.1):
                status, code, _, error = doctor_harness._run_session_process(
                    [sys.executable, "-u", "-c",
                     "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                     "print('preserved transcript', flush=True); time.sleep(60)"],
                    cwd=None, log_path=log, timeout=1,
                    register_child=registered.append,
                    unregister_child=unregistered.append)
            self.assertLess(time.monotonic() - started, 10)
            self.assertEqual(status, doctor_harness.SESSION_TIMEOUT)
            self.assertEqual(code, -signal.SIGKILL)
            self.assertIsNone(error)
            self.assertIn("preserved transcript", log.read_text())
            self.assertEqual(registered, unregistered)
            self.assertIsNotNone(registered[0].poll())

    def test_recorded_invocation_boundaries_preserve_parse_offset(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.log"
            cmd = [sys.executable, "-c", "print('output')"]
            doctor_harness._run_session_process(
                cmd, cwd=None, log_path=log, timeout=10, record_boundary=True)
            first = log.read_bytes()
            status, _, offset, _ = doctor_harness._run_session_process(
                cmd, cwd=None, log_path=log, timeout=10, append=True,
                record_boundary=True)
            self.assertEqual(status, doctor_harness.SESSION_COMPLETED)
            self.assertEqual(offset, len(first))
            self.assertTrue(log.read_bytes().startswith(first))
            self.assertEqual(log.read_text().count(doctor_harness.INVOCATION_START), 2)

    def test_successful_command_completes(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.log"
            status, code, offset, error = doctor_harness._run_session_process(
                ["true"], cwd=None, log_path=log, timeout=10)
            self.assertEqual(status, doctor_harness.SESSION_COMPLETED)
            self.assertEqual(code, 0)
            self.assertEqual(offset, 0)
            self.assertIsNone(error)
            self.assertTrue(log.exists())

    def test_nonzero_command_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.log"
            status, code, offset, error = doctor_harness._run_session_process(
                ["false"], cwd=None, log_path=log, timeout=10)
            self.assertEqual(status, doctor_harness.SESSION_FAILED)
            self.assertEqual(code, 1)
            self.assertIsNone(error)

    def test_timeout_kills_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.log"
            status, code, offset, error = doctor_harness._run_session_process(
                ["sleep", "30"], cwd=None, log_path=log, timeout=1)
            self.assertEqual(status, doctor_harness.SESSION_TIMEOUT)
            self.assertIsNone(error)

    def test_missing_executable_fails_with_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.log"
            status, code, offset, error = doctor_harness._run_session_process(
                ["definitely-not-a-real-binary-xyz"], cwd=None, log_path=log,
                timeout=10)
            self.assertEqual(status, doctor_harness.SESSION_FAILED)
            self.assertIsNone(code)
            self.assertIn("definitely-not-a-real-binary-xyz", error)

    def test_child_registration_callbacks(self):
        registered, unregistered = [], []
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.log"
            doctor_harness._run_session_process(
                ["true"], cwd=None, log_path=log, timeout=10,
                register_child=registered.append,
                unregister_child=unregistered.append)
        self.assertEqual(len(registered), 1)
        self.assertEqual(len(unregistered), 1)
        self.assertIs(registered[0], unregistered[0])

    def test_child_env_pwd_matches_cwd(self):
        # OpenCode resolves its location from PWD, so a spawned child must
        # carry the target cwd in PWD, not the parent's working directory.
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "sub"
            target.mkdir()
            log = Path(tmp) / "session.log"
            doctor_harness._run_session_process(
                [sys.executable, "-c",
                 "import os; print(os.environ.get('PWD', ''))"],
                cwd=str(target), log_path=log, timeout=30)
            self.assertEqual(log.read_text().strip(), str(target))

    def test_append_returns_existing_size_as_offset(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.log"
            log.write_text("existing content\n")
            status, _, offset, _ = doctor_harness._run_session_process(
                ["true"], cwd=None, log_path=log, timeout=10, append=True)
            self.assertEqual(status, doctor_harness.SESSION_COMPLETED)
            self.assertEqual(offset, len("existing content\n"))
            self.assertIn("existing content", log.read_text())

    def test_relative_cwd_sets_absolute_pwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            log = target / "session.log"
            relative = os.path.relpath(target)
            status, _, _, _ = doctor_harness._run_session_process(
                [sys.executable, "-c",
                 "import os; print(os.getcwd()); print(os.environ['PWD'])"],
                cwd=relative, log_path=log, timeout=10)
            self.assertEqual(status, doctor_harness.SESSION_COMPLETED)
            self.assertEqual(log.read_text().splitlines(),
                             [str(target), str(target)])


class ClaudeHarnessTests(unittest.TestCase):
    def test_runtime_checks_minimum_version(self):
        for version in ("2.1.277", "2.1.330", "2.2.0", "3.0.0"):
            with self.subTest(version=version):
                with mock.patch.object(doctor_harness.subprocess, "run") as run:
                    run.return_value.stdout = version + " (Claude Code)\n"
                    self.make_harness().check_runtime()
                    self.assertEqual(run.call_args.args[0], ["claude", "--version"])
                    self.assertTrue(run.call_args.kwargs["check"])
                    self.assertEqual(run.call_args.kwargs["timeout"], 15)

    def test_runtime_rejects_old_missing_and_unrecognized_versions(self):
        for version in ("2.1.276", "1.9.0", "", "unknown", "2.1", "2.1.330oops"):
            with self.subTest(version=version):
                with mock.patch.object(doctor_harness.subprocess, "run") as run:
                    run.return_value.stdout = version
                    with self.assertRaisesRegex(ValueError, r">= 2.1.277"):
                        self.make_harness().check_runtime()

    def test_runtime_reports_version_command_failure(self):
        with mock.patch.object(doctor_harness.subprocess, "run",
                               side_effect=OSError("cannot execute")):
            with self.assertRaisesRegex(ValueError, "Could not determine"):
                self.make_harness().check_runtime()

    def make_harness(self):
        return doctor_harness.ClaudeHarness(
            "claude-opus-4-6",
            plugin_dir="/repo/plugins/microshift-ci",
            repo_root="/repo",
        )

    def test_start_command_flags(self):
        harness = self.make_harness()
        cmd = harness._build_command(
            prompt="analyze this",
            system_prompt="system prompt",
            max_turns=42,
            add_dirs=["/artifacts", "/graphs"],
            debug_file="/logs/debug.log",
        )
        self.assertEqual(cmd[0], "claude")
        self.assertIn("-p", cmd)
        self.assertEqual(cmd[cmd.index("-p") + 1], "analyze this")
        self.assertIn("--append-system-prompt", cmd)
        self.assertIn("--plugin-dir", cmd)
        self.assertEqual(cmd[cmd.index("--plugin-dir") + 1],
                         "/repo/plugins/microshift-ci")
        self.assertEqual(cmd[cmd.index("--model") + 1], "claude-opus-4-6")
        self.assertEqual(cmd[cmd.index("--max-turns") + 1], "42")
        self.assertIn("stream-json", cmd)
        self.assertIn("--forward-subagent-text", cmd)
        self.assertIn("--verbose", cmd)
        self.assertEqual(cmd[cmd.index("--debug-file") + 1], "/logs/debug.log")
        self.assertEqual(cmd[cmd.index("--allowed-tools") + 1],
                         "Bash,Read,Glob,Grep")
        # Two --add-dir entries in order.
        add_dirs = [cmd[i + 1] for i, flag in enumerate(cmd)
                    if flag == "--add-dir"]
        self.assertEqual(add_dirs, ["/artifacts", "/graphs"])
        self.assertNotIn("--resume", cmd)

    def test_resume_reapplies_system_prompt_and_plugin(self):
        harness = self.make_harness()
        cmd = harness._build_command(
            prompt="fix this",
            system_prompt="original analyzer instructions",
            max_turns=42,
            resume_session="ses_abc",
        )
        self.assertIn("--resume", cmd)
        self.assertEqual(cmd[cmd.index("--resume") + 1], "ses_abc")
        self.assertIn("original analyzer instructions",
                      cmd[cmd.index("--append-system-prompt") + 1])
        self.assertIn("Do NOT spawn or delegate",
                      cmd[cmd.index("--append-system-prompt") + 1])
        self.assertEqual(cmd[cmd.index("--plugin-dir") + 1],
                         "/repo/plugins/microshift-ci")
        self.assertEqual(cmd[cmd.index("--model") + 1], "claude-opus-4-6")

    def test_resume_passes_original_system_prompt(self):
        harness = self.make_harness()
        with mock.patch.object(harness, "_run") as run:
            harness.resume("ses_abc", "fix output", Path("/logs/job.log"),
                           max_turns=42, timeout=30,
                           system_prompt="original analyzer instructions")
        cmd = run.call_args.args[0]
        self.assertIn("original analyzer instructions",
                      cmd[cmd.index("--append-system-prompt") + 1])
        self.assertIn("--plugin-dir", cmd)

    def test_start_appends_subagent_suppression_note(self):
        captured = {}

        def fake_run(cmd, cwd, log_path, timeout, env=None, append=False,
                     register_child=None, unregister_child=None):
            captured["cmd"] = cmd
            captured["cwd"] = cwd
            return (doctor_harness.SESSION_FAILED, 1, 0, None)

        original = doctor_harness._run_session_process
        doctor_harness._run_session_process = fake_run
        try:
            harness = self.make_harness()
            result = harness.start(prompt="p", system_prompt="base",
                                   log_path=Path("/tmp/nonexistent.log"),
                                   max_turns=1, timeout=1)
        finally:
            doctor_harness._run_session_process = original
        cmd = captured["cmd"]
        system_prompt = cmd[cmd.index("--append-system-prompt") + 1]
        self.assertIn("base", system_prompt)
        self.assertIn("Do NOT spawn or delegate", system_prompt)
        self.assertEqual(captured["cwd"], "/repo")
        self.assertEqual(result.status, doctor_harness.SESSION_FAILED)

    def test_debug_file_derived_from_log_path(self):
        self.assertEqual(
            doctor_harness.ClaudeHarness._debug_file(
                Path("/logs/prow-job-analyzer-4.20-1.log")),
            "/logs/prow-job-analyzer-4.20-1-debug.log",
        )

    def test_parse_log_extracts_text_session_and_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.log"
            log.write_text("\n".join([
                claude_assistant_line("working on it"),
                claude_assistant_line("subagent text", parent="toolu_1"),
                claude_assistant_line("[{\"entry\": 1}]"),
                claude_result_line(session_id="ses_9", cost=0.75,
                                   duration=1200, turns=9),
            ]) + "\n")
            session_id, final_text, stats = doctor_harness._parse_claude_log(log)
        self.assertEqual(session_id, "ses_9")
        self.assertEqual(final_text, "[{\"entry\": 1}]")
        self.assertEqual(stats["cost_usd"], 0.75)
        self.assertEqual(stats["duration_ms"], 1200)
        self.assertEqual(stats["num_turns"], 9)
        self.assertEqual(stats["subagent_turns"], 1)
        self.assertFalse(stats["context_exhausted"])

    def test_parse_log_with_offset_reads_only_resume_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.log"
            first_attempt = "\n".join([
                claude_assistant_line("first answer"),
                claude_result_line(session_id="ses_1", cost=0.5, turns=5),
            ]) + "\n"
            log.write_text(first_attempt)
            offset = len(first_attempt.encode())
            with open(log, "a") as f:
                f.write("\n".join([
                    claude_assistant_line("corrected answer"),
                    claude_result_line(session_id="ses_1", cost=0.25, turns=2),
                ]) + "\n")
            session_id, final_text, stats = doctor_harness._parse_claude_log(
                log, offset)
        self.assertEqual(session_id, "ses_1")
        self.assertEqual(final_text, "corrected answer")
        self.assertEqual(stats["cost_usd"], 0.25)
        self.assertEqual(stats["num_turns"], 2)

    def test_parse_log_detects_context_exhaustion(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.log"
            log.write_text("\n".join([
                claude_assistant_line("Prompt is too long"),
                claude_result_line(),
            ]) + "\n")
            _, _, stats = doctor_harness._parse_claude_log(log)
        self.assertTrue(stats["context_exhausted"])

    def test_parse_log_keeps_cumulative_cost_without_double_counting(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.log"
            log.write_text("\n".join([
                claude_result_line(cost=0.5),
                claude_result_line(cost=0.75),
                claude_result_line(cost=0),
            ]) + "\n")
            _, _, stats = doctor_harness._parse_claude_log(log)
        self.assertEqual(stats["cost_usd"], 0.75)
        self.assertTrue(stats["cost_is_cumulative"])

    def test_supported_claude_costs_are_cumulative(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.log"
            for version in ("2.1.277", "2.1.330"):
                with self.subTest(version=version):
                    init = json.dumps({"type": "system", "subtype": "init",
                                       "claude_code_version": version})
                    initial = init + "\n" + claude_result_line(cost=0.5) + "\n"
                    log.write_text(initial + init + "\n" + claude_result_line(cost=0.75) + "\n")
                    _, _, total = doctor_harness._parse_claude_log(log)
                    _, _, resumed = doctor_harness._parse_claude_log(log, len(initial.encode()))
                    self.assertEqual(total["cost_usd"], 0.75)
                    self.assertEqual(resumed["cost_usd"], 0.75)
                    self.assertTrue(resumed["cost_is_cumulative"])

    def test_init_rejects_unknown_missing_and_unsupported_versions(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.log"
            for version in ("unknown", "", None, "2.1.276"):
                with self.subTest(version=version):
                    init = {"type": "system", "subtype": "init"}
                    if version is not None:
                        init["claude_code_version"] = version
                    log.write_text(json.dumps(init) + "\n" + claude_result_line() + "\n")
                    with self.assertRaisesRegex(ValueError, r">= 2.1.277"):
                        doctor_harness._parse_claude_log(log)

    def test_parse_missing_log_returns_defaults(self):
        _, final_text, stats = doctor_harness._parse_claude_log(
            Path("/nonexistent/session.log"))
        self.assertIsNone(final_text)
        self.assertIsNone(stats["cost_usd"])
        self.assertEqual(stats["cost_status"], "unavailable")
        self.assertEqual(stats["num_turns"], 0)

    def test_missing_claude_cost_retains_duration(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.log"
            record = json.loads(claude_result_line(duration=1200))
            record.pop("total_cost_usd")
            record["usage"] = {"input_tokens": 100, "output_tokens": 10}
            path.write_text(json.dumps(record) + "\n")
            _, _, stats = doctor_harness._parse_claude_log(path)
        self.assertIsNone(stats["cost_usd"])
        self.assertEqual(stats["cost_status"], "unavailable")
        self.assertEqual(stats["duration_ms"], 1200)

    def test_zero_claude_cost_with_usage_is_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.log"
            record = json.loads(claude_result_line(cost=0))
            record["usage"] = {"input_tokens": 100, "output_tokens": 10}
            path.write_text(json.dumps(record) + "\n")
            _, _, stats = doctor_harness._parse_claude_log(path)
        self.assertIsNone(stats["cost_usd"])
        self.assertEqual(stats["cost_status"], "unavailable")


class OpencodeHarnessTests(unittest.TestCase):
    def test_runner_records_invocation_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = self.make_harness(tmp)
            with mock.patch.object(doctor_harness, "_run_session_process",
                                   return_value=("completed", 0, 0, None)) as run:
                harness._run(["opencode"], Path(tmp) / "job.log", 10, False)
            self.assertTrue(run.call_args.kwargs["record_boundary"])

    def test_recovered_duration_sums_invocations_not_gaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.log"
            first = "\n".join([
                json.dumps({"type": doctor_harness.INVOCATION_START}),
                opencode_event("text", "ses_1", "msg_a", text="first", ts=1000),
                opencode_event("step_finish", "ses_1", "msg_a", cost=0.1, ts=1100),
            ]) + "\n"
            log.write_text(first + "\n".join([
                json.dumps({"type": doctor_harness.INVOCATION_START}),
                opencode_event("text", "ses_1", "msg_b", text="corrected", ts=5000),
                opencode_event("step_finish", "ses_1", "msg_b", cost=0.2, ts=5100),
                json.dumps({"type": doctor_harness.INVOCATION_START}),
            ]) + "\n")
            _, final_text, total = doctor_harness._parse_opencode_log(log)
            _, _, resumed = doctor_harness._parse_opencode_log(log, len(first.encode()))
        self.assertEqual(total["duration_ms"], 200)
        self.assertEqual(resumed["duration_ms"], 100)
        self.assertAlmostEqual(total["cost_usd"], 0.3)
        self.assertEqual(final_text, "corrected")

    def make_harness(self, workdir):
        return doctor_harness.OpencodeHarness("anthropic/claude-sonnet-4-5",
                                              workdir=workdir)

    def test_start_command_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = self.make_harness(tmp)
            cmd = harness._build_command("analyze this")
        self.assertEqual(cmd[:2], ["opencode", "run"])
        self.assertIn("--standalone", cmd)
        self.assertEqual(cmd[cmd.index("--format") + 1], "json")
        self.assertEqual(cmd[cmd.index("--agent") + 1], "prow-job-analyzer")
        self.assertEqual(cmd[cmd.index("--model") + 1],
                         "anthropic/claude-sonnet-4-5")
        self.assertIn("--archived", cmd)
        self.assertNotIn("--session", cmd)
        self.assertEqual(cmd[-1], "analyze this")

    def test_resume_command_uses_session_without_archived(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = self.make_harness(tmp)
            cmd = harness._build_command("fix this",
                                         resume_session="ses_xyz")
        self.assertIn("--session", cmd)
        self.assertEqual(cmd[cmd.index("--session") + 1], "ses_xyz")
        self.assertNotIn("--archived", cmd)
        self.assertEqual(cmd[-1], "fix this")

    def test_agent_rendering(self):
        content = doctor_harness._render_opencode_agent("ANALYZER BODY", 12)
        self.assertTrue(content.startswith("---\n"))
        self.assertIn("mode: primary", content)
        self.assertIn("steps: 12", content)
        for action in ("edit", "subagent", "question", "webfetch",
                       "websearch", "generate_image"):
            self.assertIn("action: {}".format(action), content)
        self.assertIn("effect: deny", content)
        # Body follows the closing frontmatter delimiter.
        closing = content.index("\n---\n", 3)
        self.assertIn("ANALYZER BODY", content[closing:])

    def test_ensure_agent_writes_under_workdir_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = self.make_harness(tmp)
            harness._ensure_agent("BODY ONE", 5)
            agent_file = (Path(tmp) / "opencode-project" / ".opencode"
                          / "agents" / "prow-job-analyzer.md")
            self.assertTrue(agent_file.is_file())
            first = agent_file.read_text()
            self.assertIn("BODY ONE", first)

            harness._ensure_agent("BODY ONE", 5)
            self.assertEqual(agent_file.read_text(), first)

            harness._ensure_agent("BODY TWO", 6)
            second = agent_file.read_text()
            self.assertIn("BODY TWO", second)
            self.assertIn("steps: 6", second)

    def test_start_without_workdir_fails(self):
        harness = doctor_harness.OpencodeHarness("m")
        result = harness.start(prompt="p", system_prompt="s",
                               log_path=Path("/tmp/x.log"), max_turns=1,
                               timeout=1)
        self.assertEqual(result.status, doctor_harness.SESSION_FAILED)
        self.assertIn("workdir", result.error)

    def test_relative_workdir_creates_absolute_project_path(self):
        harness = self.make_harness("work")
        self.assertEqual(harness.project_dir,
                         Path.cwd() / "work" / "opencode-project")

    def test_parse_log_extracts_last_message_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.log"
            log.write_text("\n".join([
                opencode_event("step_start", "ses_1", "msg_a", ts=1000),
                opencode_event("text", "ses_1", "msg_a", text="partial",
                               ts=1100),
                opencode_event("step_finish", "ses_1", "msg_a", cost=0.1,
                               ts=1200),
                opencode_event("step_start", "ses_1", "msg_b", ts=2000),
                opencode_event("text", "ses_1", "msg_b", text="final part 1",
                               ts=2100),
                opencode_event("text", "ses_1", "msg_b", text="final part 2",
                               ts=2200),
                opencode_event("step_finish", "ses_1", "msg_b", cost=0.2,
                               ts=2300),
            ]) + "\n")
            session_id, final_text, stats = doctor_harness._parse_opencode_log(log)
        self.assertEqual(session_id, "ses_1")
        self.assertEqual(final_text, "final part 1\nfinal part 2")
        self.assertAlmostEqual(stats["cost_usd"], 0.3)
        self.assertEqual(stats["num_turns"], 2)
        self.assertEqual(stats["duration_ms"], 2300 - 1000)

    def test_parse_log_with_offset_reads_only_resume_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.log"
            first = "\n".join([
                opencode_event("text", "ses_1", "msg_a", text="first", ts=1000),
                opencode_event("step_finish", "ses_1", "msg_a", cost=0.1, ts=1100),
            ]) + "\n"
            log.write_text(first)
            offset = len(first.encode())
            with open(log, "a") as f:
                f.write("\n".join([
                    opencode_event("text", "ses_1", "msg_b", text="second",
                                   ts=2000),
                    opencode_event("step_finish", "ses_1", "msg_b", cost=0.2,
                                   ts=2100),
                ]) + "\n")
            session_id, final_text, stats = doctor_harness._parse_opencode_log(
                log, offset)
        self.assertEqual(session_id, "ses_1")
        self.assertEqual(final_text, "second")
        self.assertEqual(stats["cost_usd"], 0.2)
        self.assertEqual(stats["num_turns"], 1)
        self.assertEqual(stats["duration_ms"], 100)

    def test_parse_missing_log_returns_defaults(self):
        _, final_text, stats = doctor_harness._parse_opencode_log(
            Path("/nonexistent/session.log"))
        self.assertIsNone(final_text)
        self.assertEqual(stats, {"cost_usd": None, "cost_status": "unavailable",
                                 "duration_ms": 0,
                                 "num_turns": 0})

    def test_unpriced_opencode_usage_retains_steps_and_duration(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.log"
            path.write_text("\n".join([
                opencode_event("step_start", "ses_1", "msg_a", ts=1000),
                opencode_event("step_finish", "ses_1", "msg_a", cost=0, ts=2500),
            ]) + "\n")
            _, _, stats = doctor_harness._parse_opencode_log(path)
        self.assertEqual(stats, {"cost_usd": None, "cost_status": "unavailable",
                                 "duration_ms": 1500, "num_turns": 1})

    def test_partially_priced_opencode_steps_keep_known_subtotal(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.log"
            path.write_text("\n".join([
                opencode_event("step_finish", "ses_1", "msg_a", cost=0.5, ts=1000),
                opencode_event("step_finish", "ses_1", "msg_b", cost=0, ts=2500),
            ]) + "\n")
            _, _, stats = doctor_harness._parse_opencode_log(path)
        self.assertEqual(stats["cost_usd"], 0.5)
        self.assertEqual(stats["cost_status"], "partial")
        self.assertEqual(stats["duration_ms"], 1500)

    def test_opencode_missing_cost_with_usage_is_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.log"
            path.write_text(opencode_event(
                "step_finish", "ses_1", "msg_a", tokens={"input": 100}) + "\n")
            _, _, stats = doctor_harness._parse_opencode_log(path)
        self.assertIsNone(stats["cost_usd"])
        self.assertEqual(stats["cost_status"], "unavailable")

    def test_opencode_explicit_zero_cost_without_usage_is_retained(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.log"
            path.write_text(opencode_event(
                "step_finish", "ses_1", "msg_a", cost=0,
                tokens={"input": 0, "output": 0}) + "\n")
            _, _, stats = doctor_harness._parse_opencode_log(path)
        self.assertEqual(stats["cost_usd"], 0)
        self.assertEqual(stats["cost_status"], "reported")


class CreateHarnessTests(unittest.TestCase):
    def test_claude_harness_derives_repo_root_from_plugin_dir(self):
        harness = doctor_harness.create_harness(
            "claude", "claude-opus-4-6",
            plugin_dir="/repo/plugins/lvms-ci")
        self.assertIsInstance(harness, doctor_harness.ClaudeHarness)
        self.assertEqual(harness.repo_root, "/repo")
        self.assertEqual(harness.model, "claude-opus-4-6")

    def test_opencode_harness_uses_workdir(self):
        harness = doctor_harness.create_harness(
            "opencode", "anthropic/claude-sonnet-4-5", workdir="/tmp/wd")
        self.assertIsInstance(harness, doctor_harness.OpencodeHarness)
        self.assertEqual(str(harness.project_dir), "/tmp/wd/opencode-project")

    def test_unknown_harness_raises(self):
        with self.assertRaises(ValueError):
            doctor_harness.create_harness("bogus", "m")


if __name__ == "__main__":
    unittest.main()
