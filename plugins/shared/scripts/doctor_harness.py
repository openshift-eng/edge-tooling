"""AI harness adapters for the CI doctor analyze stage.

run-doctor.py orchestrates the pipeline deterministically and delegates only
per-job root cause analysis to an AI coding harness. This module provides one
adapter per supported harness behind a shared interface:

    start(...)   run a new analyzer session for a job prompt
    resume(...)  continue an existing session, used to feed validation
                 errors back into the same conversation

Both adapters write the raw session transcript to the caller's log path and
return a HarnessSessionResult with the final assistant text, the session ID,
and normalized usage stats. Adapters never decide whether analyzer output is
acceptable — run-doctor.py validates it and drives corrections.
"""

import json
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import threading
from pathlib import Path

log = logging.getLogger("doctor.harness")

SESSION_COMPLETED = "completed"
SESSION_FAILED = "failed"
SESSION_TIMEOUT = "timeout"
TERMINATE_GRACE_SECONDS = 5
MIN_CLAUDE_VERSION = (2, 1, 277)
INVOCATION_START = "ci_doctor_invocation_start"


def _check_claude_version(value):
    """Require cumulative-cost Claude Code versions; unknown versions fail closed."""
    match = re.match(r"(\d+)\.(\d+)\.(\d+)(?:\s|$)", str(value))
    if not match or tuple(map(int, match.groups())) < MIN_CLAUDE_VERSION:
        raise ValueError(
            f"Claude Code >= 2.1.277 is required; found {value!r}. "
            "Upgrade Claude Code before running analyze.")


def _cost_stats(cost, tokens=None):
    """Normalize an estimate without interpreting unpriced token usage as free.

    A zero is only known when the provider also reports zero token usage.
    In particular, OpenCode can report cost=0 for models with no pricing.
    """
    valid = (isinstance(cost, (int, float)) and not isinstance(cost, bool)
             and math.isfinite(cost) and cost >= 0)
    counts = []

    def collect(value):
        if isinstance(value, dict):
            for child in value.values():
                collect(child)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            counts.append(value)

    collect(tokens)
    usage_reported = isinstance(tokens, dict) and (
        {"input", "output"} <= tokens.keys()
        or {"input_tokens", "output_tokens"} <= tokens.keys())
    known = valid and (cost > 0 or (
        usage_reported and bool(counts) and all(n == 0 for n in counts)))
    return {"cost_usd": cost if known else None,
            "cost_status": "reported" if known else "unavailable"}


def merge_cost_stats(total, incoming, cumulative=False):
    """Merge estimates, retaining a known subtotal when some costs are unknown.

    Missing status on an existing numeric estimate is supported for callers
    using the older stats format. An empty *total* is the aggregation identity.
    """
    cost = incoming.get("cost_usd")
    status = incoming.get("cost_status",
                          "reported" if cost is not None else "unavailable")
    if "cost_usd" not in total:
        total.update(cost_usd=cost, cost_status=status)
        return
    previous = total["cost_usd"]
    previous_status = total.get(
        "cost_status", "reported" if previous is not None else "unavailable")
    if previous is None:
        combined = cost
    elif cost is None:
        combined = previous
    else:
        combined = max(previous, cost) if cumulative else previous + cost
    if cumulative and status == "reported":
        # Supported Claude versions include earlier invocations in this estimate.
        combined_status = "reported"
    elif status == previous_status == "reported":
        combined_status = "reported"
    elif status == previous_status == "unavailable":
        combined_status = "unavailable"
    else:
        combined_status = "partial"
    total.update(cost_usd=combined, cost_status=combined_status)


class HarnessSessionResult:
    """Outcome of one harness session invocation (start or resume).

    status is one of "completed", "failed", or "timeout". final_text is the
    last assistant message extracted from the transcript (also populated on
    timeout, where it is the best salvageable output). stats carries
    normalized usage counters; cost_usd is nullable and cost_status identifies
    reported estimates, unavailable costs, or partial known subtotals.
    """

    def __init__(self, status, final_text=None, session_id=None, stats=None,
                 error=None):
        self.status = status
        self.final_text = final_text
        self.session_id = session_id
        self.stats = stats or {}
        self.error = error


def _run_session_process(cmd, cwd, log_path, timeout, env=None, append=False,
                         register_child=None, unregister_child=None,
                         record_boundary=False):
    """Run *cmd*, writing combined stdout/stderr to *log_path*.

    The process runs in its own session (process group) so a timeout can
    kill the whole tree. When *append* is true the log is extended instead
    of truncated and the pre-existing size is returned as the parse offset,
    so callers can parse only the events of this invocation.
    With *record_boundary*, write an invocation marker for duration recovery.
    Timeout cleanup allows a bounded SIGTERM grace period before SIGKILL.

    Returns (status, returncode, parse_offset, error_message).
    """
    parse_offset = 0
    if append:
        try:
            parse_offset = os.path.getsize(log_path)
        except OSError:
            parse_offset = 0
    if cwd:
        cwd = str(Path(cwd).resolve())
        # OpenCode resolves its project location from the PWD environment
        # variable, not only from the process working directory, so PWD
        # must match cwd when spawning into another directory.
        if env is None:
            env = os.environ.copy()
        env["PWD"] = str(cwd)
    try:
        with open(log_path, "a" if append else "w") as log_f:
            if record_boundary:
                # Start on a fresh line even if the prior process was interrupted.
                log_f.write("\n" + json.dumps({"type": INVOCATION_START}) + "\n")
                log_f.flush()
            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=log_f,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    env=env,
                    cwd=cwd,
                )
            except OSError as exc:
                return SESSION_FAILED, None, parse_offset, str(exc)
            if register_child:
                register_child(proc)
            timed_out = False
            try:
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except OSError:
                        pass
                    try:
                        proc.wait(timeout=TERMINATE_GRACE_SECONDS)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        proc.wait()
            finally:
                if unregister_child:
                    unregister_child(proc)
        if timed_out:
            return SESSION_TIMEOUT, proc.returncode, parse_offset, None
        status = SESSION_COMPLETED if proc.returncode == 0 else SESSION_FAILED
        return status, proc.returncode, parse_offset, None
    except OSError as exc:
        return SESSION_FAILED, None, parse_offset, str(exc)


class BaseHarness:
    """Common interface for AI harness adapters."""

    name = ""
    executable = ""

    def __init__(self, model, register_child=None, unregister_child=None):
        self.model = model
        self._register_child = register_child
        self._unregister_child = unregister_child

    def available(self):
        """Return True when the harness executable is on PATH."""
        return shutil.which(self.executable) is not None

    def check_runtime(self):
        """Raise when an installed harness is unsupported."""

    def start(self, prompt, system_prompt, log_path, max_turns, timeout,
              add_dirs=None):
        raise NotImplementedError

    def resume(self, session_id, message, log_path, max_turns, timeout,
               add_dirs=None, system_prompt=None):
        raise NotImplementedError


class ClaudeHarness(BaseHarness):
    """Claude Code adapter (claude -p with stream-json output)."""

    name = "claude"
    executable = "claude"
    ALLOWED_TOOLS = ["Bash", "Read", "Glob", "Grep"]

    def __init__(self, model, plugin_dir=None, repo_root=None,
                 register_child=None, unregister_child=None):
        super().__init__(model, register_child, unregister_child)
        self.plugin_dir = plugin_dir
        self.repo_root = repo_root

    def check_runtime(self):
        try:
            result = subprocess.run(
                [self.executable, "--version"], capture_output=True, text=True,
                check=True, timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError(f"Could not determine Claude Code version: {exc}") from exc
        _check_claude_version(result.stdout.strip())

    def start(self, prompt, system_prompt, log_path, max_turns, timeout,
              add_dirs=None):
        cmd = self._build_command(
            prompt=prompt,
            system_prompt=system_prompt,
            max_turns=max_turns,
            add_dirs=add_dirs,
            debug_file=self._debug_file(log_path),
        )
        return self._run(cmd, log_path, timeout, append=False)

    def resume(self, session_id, message, log_path, max_turns, timeout,
               add_dirs=None, system_prompt=None):
        cmd = self._build_command(
            prompt=message,
            system_prompt=system_prompt,
            max_turns=max_turns,
            add_dirs=add_dirs,
            debug_file=self._debug_file(log_path),
            resume_session=session_id,
        )
        return self._run(cmd, log_path, timeout, append=True)

    @staticmethod
    def _debug_file(log_path):
        log_path = Path(log_path)
        return str(log_path.with_name(log_path.stem + "-debug.log"))

    def _build_command(self, prompt, system_prompt, max_turns, add_dirs=None,
                       debug_file=None, resume_session=None):
        cmd = ["claude", "-p", prompt]
        if resume_session:
            cmd.extend(["--resume", resume_session])
        # Reapply launch context on resume: plugins are not restored, and a
        # recorded system prompt is rebuilt after compaction.
        system_prompt = (system_prompt or "") + (
            "\n\nDo NOT spawn or delegate to the prow-job-analyzer subagent"
            " — YOU are the analyzer. Do the analysis yourself and output"
            " the JSON array directly."
        )
        cmd.extend(["--append-system-prompt", system_prompt])
        if self.plugin_dir:
            cmd.extend(["--plugin-dir", self.plugin_dir])
        cmd.extend([
            "--model", self.model,
            "--max-turns", str(max_turns),
            "--output-format", "stream-json",
            "--forward-subagent-text",
            "--verbose",
        ])
        if debug_file:
            cmd.extend(["--debug-file", debug_file])
        cmd.extend(["--allowed-tools", ",".join(self.ALLOWED_TOOLS)])
        if add_dirs:
            for d in add_dirs:
                cmd.extend(["--add-dir", d])
        return cmd

    def _run(self, cmd, log_path, timeout, append):
        env = os.environ.copy()
        env["CLAUDE_CODE_DEBUG_LOG_LEVEL"] = "verbose"
        status, returncode, offset, error = _run_session_process(
            cmd,
            cwd=self.repo_root,
            log_path=log_path,
            timeout=timeout,
            env=env,
            append=append,
            register_child=self._register_child,
            unregister_child=self._unregister_child,
        )
        if error:
            log.error("Failed to start claude: %s", error)
        session_id, final_text, stats = _parse_claude_log(log_path, offset)
        stats["exit_code"] = returncode
        return HarnessSessionResult(status, final_text, session_id, stats,
                                    error)


def _parse_claude_log(log_path, offset=0):
    """Parse a claude stream-json log; return (session_id, final_text, stats).

    Only records from *offset* onward are considered, so a log extended by a
    resume attempt is parsed as that attempt alone. Only Claude Code 2.1.277+
    is supported: costs are cumulative across resumes. Init events, when
    present, must identify a supported version; unknown versions are rejected.
    """
    session_id = None
    final_text = None
    costs = {}
    duration_ms = 0
    num_turns = 0
    subagent_turns = 0
    permission_denials = 0
    context_exhausted = False
    try:
        with open(log_path, errors="replace") as f:
            f.seek(offset)
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                if record.get("type") == "system" and record.get("subtype") == "init":
                    _check_claude_version(record.get("claude_code_version", ""))
                elif record.get("type") == "result":
                    sid = record.get("session_id")
                    if isinstance(sid, str) and sid:
                        session_id = sid
                    merge_cost_stats(
                        costs,
                        _cost_stats(record.get("total_cost_usd"), record.get("usage")),
                        cumulative=True,
                    )
                    duration_ms += record.get("duration_ms") or 0
                    num_turns += record.get("num_turns") or 0
                    denials = record.get("permission_denials")
                    if isinstance(denials, list):
                        permission_denials += len(denials)
                elif record.get("type") == "assistant":
                    msg = record.get("message")
                    content = msg.get("content") if isinstance(msg, dict) else None
                    if not isinstance(content, list):
                        continue
                    texts = [b["text"] for b in content
                             if isinstance(b, dict) and b.get("type") == "text"
                             and b.get("text")]
                    if texts:
                        final_text = "\n".join(texts)
                    if record.get("parent_tool_use_id"):
                        subagent_turns += 1
                    else:
                        for block in content:
                            if (isinstance(block, dict)
                                    and block.get("type") == "text"
                                    and str(block.get("text", "")).strip()
                                    == "Prompt is too long"):
                                context_exhausted = True
    except OSError:
        pass
    stats = {
        "cost_usd": costs.get("cost_usd"),
        "cost_status": costs.get("cost_status", "unavailable"),
        "cost_is_cumulative": True,
        "duration_ms": duration_ms,
        "num_turns": num_turns,
        "subagent_turns": subagent_turns,
        "permission_denials": permission_denials,
        "context_exhausted": context_exhausted,
    }
    return session_id, final_text, stats


OPENCODE_AGENT_ID = "prow-job-analyzer"

# The analyzer only needs to read artifacts and run investigation commands.
# Editing files, delegating, asking questions, web access, and image
# generation are denied; the base policy already allows shell and reads.
_OPENCODE_DENIED_ACTIONS = (
    "edit", "subagent", "question", "webfetch", "websearch", "generate_image",
)


def _render_opencode_agent(system_prompt, steps):
    """Render the runtime OpenCode agent markdown for the analyzer."""
    lines = [
        "---",
        "description: CI doctor prow job root cause analyzer",
        "mode: primary",
        "steps: {}".format(int(steps)),
        "permissions:",
    ]
    for action in _OPENCODE_DENIED_ACTIONS:
        lines.append("  - action: {}".format(action))
        lines.append('    resource: "*"')
        lines.append("    effect: deny")
    lines.append("---")
    lines.append("")
    lines.append(system_prompt.strip())
    lines.append("")
    return "\n".join(lines)


class OpencodeHarness(BaseHarness):
    """OpenCode adapter (opencode run --standalone with NDJSON output).

    Sessions run against a minimal per-workdir project directory holding a
    generated .opencode/agents/prow-job-analyzer.md definition; no user or
    repository OpenCode configuration is modified. Sessions are created
    archived so scripted runs stay out of session lists.
    """

    name = "opencode"
    executable = "opencode"

    def __init__(self, model, workdir=None, register_child=None,
                 unregister_child=None):
        super().__init__(model, register_child, unregister_child)
        self.project_dir = (Path(workdir).resolve() / "opencode-project"
                            if workdir else None)
        self._agent_lock = threading.Lock()

    def start(self, prompt, system_prompt, log_path, max_turns, timeout,
              add_dirs=None):
        if self.project_dir is None:
            return HarnessSessionResult(
                SESSION_FAILED,
                error="opencode harness requires a workdir",
            )
        try:
            self._ensure_agent(system_prompt or "", max_turns)
        except OSError as exc:
            return HarnessSessionResult(
                SESSION_FAILED,
                error="could not write opencode agent config: {}".format(exc),
            )
        cmd = self._build_command(prompt, resume_session=None)
        return self._run(cmd, log_path, timeout, append=False)

    def resume(self, session_id, message, log_path, max_turns, timeout,
               add_dirs=None, system_prompt=None):
        cmd = self._build_command(message, resume_session=session_id)
        return self._run(cmd, log_path, timeout, append=True)

    def _build_command(self, message, resume_session=None):
        cmd = [
            "opencode", "run",
            "--standalone",
            "--format", "json",
            "--agent", OPENCODE_AGENT_ID,
            "--model", self.model,
        ]
        if resume_session:
            cmd.extend(["--session", resume_session])
        else:
            cmd.append("--archived")
        cmd.append(message)
        return cmd

    def _ensure_agent(self, system_prompt, steps):
        """Write the runtime agent definition once per run.

        All parallel jobs share the same system prompt and step limit, so
        concurrent writers produce identical content; the lock plus the
        content check keep the file stable.
        """
        agent_file = (self.project_dir / ".opencode" / "agents"
                      / "{}.md".format(OPENCODE_AGENT_ID))
        content = _render_opencode_agent(system_prompt, steps)
        with self._agent_lock:
            if agent_file.is_file() and agent_file.read_text() == content:
                return
            agent_file.parent.mkdir(parents=True, exist_ok=True)
            agent_file.write_text(content)

    def _run(self, cmd, log_path, timeout, append):
        status, returncode, offset, error = _run_session_process(
            cmd,
            cwd=self.project_dir,
            log_path=log_path,
            timeout=timeout,
            env=os.environ.copy(),
            append=append,
            register_child=self._register_child,
            unregister_child=self._unregister_child,
            record_boundary=True,
        )
        if error:
            log.error("Failed to start opencode: %s", error)
        session_id, final_text, stats = _parse_opencode_log(log_path, offset)
        stats["exit_code"] = returncode
        return HarnessSessionResult(status, final_text, session_id, stats,
                                    error)


def _parse_opencode_log(log_path, offset=0):
    """Parse an opencode run NDJSON log; return (session_id, final_text, stats).

    Only records from *offset* onward are considered so resumed attempts are
    parsed in isolation. The final text is the concatenation of the text
    parts of the last assistant message. Runner-written invocation boundaries
    exclude gaps between corrections from recovered durations. Legacy logs
    without boundaries retain their single-interval behavior.
    """
    session_id = None
    message_texts = {}
    message_order = []
    costs = {}
    step_count = 0
    timestamps = []
    duration_ms = 0
    try:
        with open(log_path, errors="replace") as f:
            f.seek(offset)
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                if record.get("type") == INVOCATION_START:
                    if len(timestamps) >= 2:
                        duration_ms += max(timestamps) - min(timestamps)
                    timestamps = []
                    continue
                sid = record.get("sessionID")
                if isinstance(sid, str) and sid:
                    session_id = sid
                ts = record.get("timestamp")
                if isinstance(ts, int):
                    timestamps.append(ts)
                part = record.get("part")
                if not isinstance(part, dict):
                    continue
                event_type = record.get("type")
                if event_type == "text":
                    mid = part.get("messageID")
                    text = part.get("text")
                    if (isinstance(text, str) and text
                            and isinstance(mid, str)):
                        if mid not in message_texts:
                            message_texts[mid] = []
                            message_order.append(mid)
                        message_texts[mid].append(text)
                elif event_type == "step_finish":
                    step_count += 1
                    merge_cost_stats(
                        costs, _cost_stats(part.get("cost"), part.get("tokens")))
    except OSError:
        pass
    final_text = None
    if message_order:
        final_text = "\n".join(message_texts[message_order[-1]])
    if len(timestamps) >= 2:
        duration_ms += max(timestamps) - min(timestamps)
    stats = {
        "cost_usd": costs.get("cost_usd"),
        "cost_status": costs.get("cost_status", "unavailable"),
        "duration_ms": duration_ms,
        "num_turns": step_count,
    }
    return session_id, final_text, stats


def create_harness(name, model, plugin_dir=None, workdir=None,
                   register_child=None, unregister_child=None):
    """Build the harness adapter named *name* for the given model."""
    if name == "claude":
        repo_root = None
        if plugin_dir:
            repo_root = str(Path(plugin_dir).resolve().parent.parent)
        return ClaudeHarness(
            model,
            plugin_dir=plugin_dir,
            repo_root=repo_root,
            register_child=register_child,
            unregister_child=unregister_child,
        )
    if name == "opencode":
        return OpencodeHarness(
            model,
            workdir=workdir,
            register_child=register_child,
            unregister_child=unregister_child,
        )
    raise ValueError("unknown harness {!r}".format(name))
