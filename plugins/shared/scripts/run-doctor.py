#!/usr/bin/env python3
"""Deterministic CI doctor pipeline.

Replaces LLM-orchestrated agent fan-out with a Python script that runs
the entire doctor pipeline: prepare -> graphs -> analyze -> bugs -> finalize.

Component is auto-detected from the symlink path (e.g.
plugins/microshift-ci/scripts/run-doctor.py -> component "microshift").

The analyze stage delegates per-job root cause analysis to an AI harness
selected with --harness (claude or opencode). Analyzer output is validated
in Python against the RCA schema; invalid output is corrected by resuming
the same session with the validation errors, and only validated output is
saved. All other stages are deterministic and need no harness.
"""

import argparse
import json
import logging
import os
import re
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib import parse, request

# The runner is invoked through plugin symlinks, so sys.path[0] points at the
# plugin's scripts directory rather than this file's resolved location.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from doctor_harness import (
    _parse_claude_log, _parse_opencode_log, create_harness, merge_cost_stats,
)
from flake_hunter import DEFAULT_DAYS
from flake_hunter.doctor_collection import DoctorCollection

log = logging.getLogger("doctor")


def _format_cost(stats, key="cost_usd"):
    """Format an estimate without presenting missing pricing as zero spend."""
    cost = stats.get(key)
    status = stats.get("cost_status", "reported" if cost is not None else "unavailable")
    if cost is None or status == "unavailable":
        return "N/A (cost unavailable)"
    if status == "partial":
        return f"${cost:.2f} known subtotal (partial)"
    return f"${cost:.2f}"


_active_children = set()
_children_lock = threading.RLock()


def _register_child(proc):
    with _children_lock:
        _active_children.add(proc)


def _unregister_child(proc):
    with _children_lock:
        _active_children.discard(proc)


def _kill_all_children(signum, frame):
    with _children_lock:
        for proc in _active_children:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                pass
    sys.exit(128 + signum)


COMPONENT_MAP = {
    "microshift-ci": "microshift",
    "lvms-ci": "lvm-operator",
}

ALL_STAGES_BY_COMPONENT = {
    "microshift": ["prepare", "graphs", "analyze", "bugs", "finalize"],
    "lvm-operator": ["prepare", "analyze", "bugs", "finalize"],
}

STAGE_LIMITS = {
    "analyze": {"max_turns": 100, "timeout": 2700},
    "bugs": {"max_turns": 50, "timeout": 900},
}

# Resume attempts fed back into the same analyzer session when its output
# fails RCA validation, within the stage's overall timeout.
MAX_CORRECTION_ATTEMPTS = 3

DOCTOR_SH_TIMEOUT = {
    "prepare": 1800,
    "graphs": 600,
    "finalize": 300,
}

GCS_BUCKET = "test-platform-results-public"
GCS_PUBLIC_BASE = f"https://storage.googleapis.com/{GCS_BUCKET}"
GCS_LIST_URL = f"https://storage.googleapis.com/storage/v1/b/{GCS_BUCKET}/o"
GCS_LOG_PREFIX = "logs"
MAX_GCS_LIST_PAGES = 50
MAX_PREDECESSOR_CANDIDATES = 20
DOCTOR_JOB_NAMES = {
    "microshift": "microshift-ci-doctor",
    "lvm-operator": "lvms-ci-doctor",
}
EVIDENCE_DIRS = {"artifacts"}


def detect_component():
    """Auto-detect component from the invocation path of sys.argv[0].

    Uses the unresolved path (before symlink resolution) so that
    plugins/microshift-ci/scripts/run-doctor.py -> component "microshift".
    """
    invoked = Path(sys.argv[0])
    for part in invoked.parts:
        if part in COMPONENT_MAP:
            return COMPONENT_MAP[part]
    abs_invoked = invoked.absolute()
    for part in abs_invoked.parts:
        if part in COMPONENT_MAP:
            return COMPONENT_MAP[part]
    return None


def detect_plugin_dir():
    """Return the plugin directory from the invocation path.

    Uses the unresolved path so symlinks work correctly:
    plugins/microshift-ci/scripts/run-doctor.py -> plugins/microshift-ci
    """
    invoked = Path(sys.argv[0]).absolute()
    for i, part in enumerate(invoked.parts):
        if part in COMPONENT_MAP:
            return str(Path(*invoked.parts[:i + 1]))
    return None


def strip_frontmatter(text):
    """Remove YAML frontmatter from agent markdown files."""
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            return text[end + 4:].lstrip("\n")
    return text


def _parse_build_id(value):
    """Return an integer for an ASCII-numeric Prow build ID, or None."""
    if not isinstance(value, str) or not value.isascii() or not value.isdigit():
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _find_predecessor_url():
    """Return the GCS path of the latest successful earlier run for this Prow job.

    Prow updates ``latest-build.txt`` when a build starts, so list the job's
    build directories instead. Exclude the current and newer build IDs, then
    inspect earlier candidates newest-first until a successful run is found.
    Rehearsal jobs strip their ``rehearse-NNNNN-`` prefix so they reuse
    predecessors from the periodic job's history.
    """
    current_job_name = os.environ.get("JOB_NAME")
    current_build = os.environ.get("BUILD_ID")
    if not current_job_name or not current_build:
        missing = [
            name
            for name, value in (
                ("JOB_NAME", current_job_name),
                ("BUILD_ID", current_build),
            )
            if not value
        ]
        log.info("Predecessor discovery skipped; missing %s", ", ".join(missing))
        return None
    current_build_id = _parse_build_id(current_build)
    if current_build_id is None:
        log.info("Predecessor discovery got invalid BUILD_ID: %r", current_build)
        return None

    lookup_job = re.sub(r"^rehearse-\d+-", "", current_job_name)
    job_base = f"{GCS_PUBLIC_BASE}/{GCS_LOG_PREFIX}/{lookup_job}"
    build_ids = set()
    page_token = None

    for _ in range(MAX_GCS_LIST_PAGES):
        params = {
            "prefix": f"{GCS_LOG_PREFIX}/{lookup_job}/",
            "delimiter": "/",
        }
        if page_token:
            params["pageToken"] = page_token
        list_url = f"{GCS_LIST_URL}?{parse.urlencode(params)}"

        try:
            with request.urlopen(list_url, timeout=15) as resp:
                listing = json.loads(resp.read())
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            log.info("Predecessor discovery failed listing GCS builds: %s", exc)
            return None

        if not isinstance(listing, dict):
            log.info(
                "Predecessor discovery got %s instead of a GCS listing",
                type(listing).__name__,
            )
            return None

        prefixes = listing.get("prefixes", [])
        if isinstance(prefixes, list):
            for prefix in prefixes:
                if not isinstance(prefix, str):
                    continue
                build_id = prefix.strip("/").rsplit("/", 1)[-1]
                parsed_build_id = _parse_build_id(build_id)
                if parsed_build_id is not None and parsed_build_id < current_build_id:
                    build_ids.add(build_id)

        page_token = listing.get("nextPageToken")
        if not page_token:
            break
    else:
        log.info(
            "Predecessor discovery exceeded the %d-page GCS listing limit",
            MAX_GCS_LIST_PAGES,
        )
        return None

    candidates = sorted(build_ids, key=int, reverse=True)[:MAX_PREDECESSOR_CANDIDATES]
    for build_id in candidates:
        try:
            with request.urlopen(
                f"{job_base}/{build_id}/finished.json", timeout=15
            ) as resp:
                finished = json.loads(resp.read())
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            log.info(
                "Predecessor discovery skipped build %s with unavailable or invalid "
                "finished.json: %s",
                build_id,
                exc,
            )
            continue

        if not isinstance(finished, dict) or finished.get("result") != "SUCCESS":
            result = finished.get("result") if isinstance(finished, dict) else None
            log.info(
                "Predecessor build %s did not succeed (result=%s), skipping",
                build_id,
                result,
            )
            continue

        gcs_path = f"gs://{GCS_BUCKET}/{GCS_LOG_PREFIX}/{lookup_job}/{build_id}"
        log.info("Predecessor discovered via GCS: %s", gcs_path)
        return gcs_path

    if len(candidates) == MAX_PREDECESSOR_CANDIDATES:
        log.info(
            "No successful earlier predecessor found among the %d newest candidates "
            "for %s; candidate limit exhausted",
            MAX_PREDECESSOR_CANDIDATES,
            lookup_job,
        )
    else:
        log.info("No successful earlier predecessor found for %s", lookup_job)
    return None


def _rebase_evidence_path(original_path, current_root):
    """Return the unique existing current-workdir evidence path, or None."""
    if not original_path.is_absolute() or ".." in original_path.parts:
        return None
    try:
        resolved_root = Path(current_root).resolve(strict=True)
    except OSError:
        return None

    candidates = []
    for index, part in enumerate(original_path.parts):
        if part not in EVIDENCE_DIRS:
            continue
        try:
            candidate = (resolved_root / Path(*original_path.parts[index:])).resolve(strict=True)
        except OSError:
            continue
        if candidate.is_relative_to(resolved_root) and candidate.is_file():
            candidates.append(candidate)

    return candidates[0] if len(candidates) == 1 else None


def _atomic_write_text(text, target):
    """Write text to *target*, creating its parent directory."""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)


def _materialize_predecessor_report(downloaded_report, current_output):
    """Rebase, validate, and save one predecessor report."""
    try:
        report = json.loads(downloaded_report.read_text())
        for entry_index, entry in enumerate(report):
            kept = []
            for link_index, link in enumerate(entry.get("causal_chain", [])):
                evidence = link["evidence"]
                match = re.fullmatch(r"(.+):(\d+)", evidence)
                if not match:
                    log.debug(
                        "Dropping causal link %d in entry %d of %s: invalid evidence format",
                        link_index, entry_index, downloaded_report,
                    )
                    continue
                original_path = Path(match.group(1))
                rebased_path = _rebase_evidence_path(original_path, current_output.parent.parent)
                if rebased_path is None:
                    log.debug(
                        "Dropping causal link %d in entry %d of %s: could not rebase evidence",
                        link_index, entry_index, downloaded_report,
                    )
                    continue
                link["evidence"] = f"{rebased_path}:{match.group(2)}"
                kept.append(link)
            if not kept:
                log.debug(
                    "Predecessor report rejected for %s: entry %d has no rebaseable evidence",
                    downloaded_report, entry_index,
                )
                return False
            entry["causal_chain"] = kept

        text = json.dumps(report, indent=2)
        validation_errors = _run_validation(text)
        if validation_errors:
            log.debug(
                "Predecessor report rejected for %s: validation failed (%d errors): %s",
                downloaded_report, len(validation_errors), validation_errors[0],
            )
            return False

        _atomic_write_text(text, current_output)
    except (AttributeError, KeyError, OSError, TypeError, json.JSONDecodeError, ValueError) as exc:
        log.debug(
            "Predecessor report materialization failed for %s -> %s: %s",
            downloaded_report, current_output, exc,
        )
        return False
    return True


def parse_args():
    parser = argparse.ArgumentParser(
        description="Deterministic CI doctor pipeline",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
            Component is auto-detected from the symlink path. Use --component
            to override. Stages default to all stages for the component.
            --harness and --model (required for analyze) select the AI harness and
            model used by the analyze stage; every other stage is
            deterministic and needs no harness.

            Available stages:
              microshift:    prepare, graphs, analyze, bugs, finalize
              lvm-operator:  prepare, analyze, bugs, finalize

            Examples:
              python3 plugins/microshift-ci/scripts/run-doctor.py \\
                  --harness claude --model claude-opus-4-6 \\
                  --releases 4.19,4.20,main --workdir /tmp/workdir
              python3 plugins/lvms-ci/scripts/run-doctor.py \\
                  --harness opencode --model anthropic/claude-sonnet-4-5 \\
                  --releases main --workdir /tmp/workdir --stages analyze,finalize
        """),
    )
    parser.add_argument("--releases", required=True,
                        help="Comma-separated release versions (e.g. 4.19,4.20,main)")
    parser.add_argument("--workdir", required=True,
                        help="Working directory for artifacts and logs")
    parser.add_argument("--harness",
                        choices=["claude", "opencode"],
                        help="AI harness for per-job RCA analysis")
    parser.add_argument("--model",
                        help="Model for the selected harness, in the harness's own"
                             " format (claude: claude-opus-4-6; opencode: provider/model)")
    parser.add_argument("--parallel", type=int, default=64,
                        help="Max parallel analyzer sessions (default: 64;"
                             " use a lower value for the opencode harness)")
    parser.add_argument("--stages",
                        help="Comma-separated stages to run (default: all for component)")
    parser.add_argument("--component",
                        choices=["microshift", "lvm-operator"],
                        help="Override auto-detected component")
    parser.add_argument("--pull-requests", action="store_true",
                        help="Include pull request analysis")
    parser.add_argument("--presubmit-flakes", action="store_true",
                        help="Collect Presubmit Flakes evidence alongside Doctor (opt-in)")
    parser.add_argument("--presubmit-flakes-days", type=int, default=DEFAULT_DAYS,
                        help=f"Presubmit Flakes merge window in days (default: {DEFAULT_DAYS})")
    parser.add_argument("--presubmit-flakes-timeout", type=int, default=300,
                        help="Maximum seconds for optional Presubmit Flakes collection (default: 300)")
    parser.add_argument("--repo",
                        help="GitHub org/repo for source checkout (e.g. openshift/microshift)")
    predecessor_group = parser.add_mutually_exclusive_group()
    predecessor_group.add_argument("--predecessor-workdir",
                                   help="GCS base or component artifact path for predecessor RCA reuse")
    predecessor_group.add_argument("--no-predecessor-reuse", action="store_true",
                                   help="Force fresh RCA analysis without predecessor reuse")
    args = parser.parse_args()
    if args.presubmit_flakes_days <= 0:
        parser.error("--presubmit-flakes-days must be positive")
    if args.presubmit_flakes_timeout <= 0:
        parser.error("--presubmit-flakes-timeout must be positive")
    if not args.stages or "analyze" in [s.strip() for s in args.stages.split(",")]:
        missing = [flag for flag in ("harness", "model")
                   if not getattr(args, flag)]
        if missing:
            parser.error("the analyze stage requires: "
                         + ", ".join("--" + flag for flag in missing))
    return args


class DoctorPipeline:
    def __init__(self, args):
        self.args = args
        self.component = args.component or detect_component()
        if not self.component:
            log.error("Could not detect component from path. Use --component.")
            sys.exit(1)

        self.plugin_dir = detect_plugin_dir()
        if not self.plugin_dir:
            log.error("Could not detect plugin directory.")
            sys.exit(1)

        self.workdir = Path(args.workdir).resolve()
        self.logs_dir = self.workdir / "logs"
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        (self.workdir / "jobs").mkdir(parents=True, exist_ok=True)

        self.diagnostics_file = self.workdir / "diagnostics.txt"
        self.diagnostics_file.write_text("")

        all_stages = ALL_STAGES_BY_COMPONENT.get(self.component, [])
        if args.stages:
            requested = [s.strip() for s in args.stages.split(",")]
            invalid = [s for s in requested if s not in all_stages]
            if invalid:
                log.error("Invalid stages for %s: %s. Valid: %s",
                          self.component, invalid, all_stages)
                sys.exit(1)
            self.stages = requested
        else:
            self.stages = list(all_stages)

        self.releases = [r.strip() for r in args.releases.split(",")]
        self.max_parallel = args.parallel
        self.harness = create_harness(
            name=args.harness,
            model=args.model,
            plugin_dir=self.plugin_dir,
            workdir=self.workdir,
            register_child=_register_child,
            unregister_child=_unregister_child,
        ) if "analyze" in self.stages else None

        self.agent_prompt_path = Path(self.plugin_dir) / "agents" / "prow-job-analyzer.md"
        if "analyze" in self.stages and not self.agent_prompt_path.is_file():
            log.error("Agent prompt not found: %s", self.agent_prompt_path)
            sys.exit(1)
        self._agent_system_prompt = None

        self.prepare_summary = None
        self.analyze_costs = {}
        self.predecessor_gcs_path = args.predecessor_workdir
        self.no_predecessor_reuse = args.no_predecessor_reuse
        self._predecessor_attempted = False

    @property
    def agent_system_prompt(self):
        if self._agent_system_prompt is None:
            text = self.agent_prompt_path.read_text()
            prompt = strip_frontmatter(text)
            repo_root = Path(self.plugin_dir).resolve().parent.parent
            prompt += (
                "\n\n## Session Environment\n\n"
                f"- Repository root: {repo_root}\n"
                "- The session may not run from the repository root. Resolve"
                " relative script paths from these instructions against the"
                " repository root above and prefer absolute paths.\n"
            )
            self._agent_system_prompt = prompt
        return self._agent_system_prompt

    def message(self, msg):
        """Append a diagnostic message to diagnostics.txt and log it."""
        log.warning(msg)
        with open(self.diagnostics_file, "a") as f:
            f.write(msg + "\n")

    def _acquire_predecessor(self, jobs):
        """Download and materialize reusable predecessor reports after graphs."""
        if self._predecessor_attempted:
            return
        self._predecessor_attempted = True

        output_paths = {
            self.workdir / "jobs" / job["output_name"]
            for job in jobs
        }
        # These current-workdir/jobs targets are not downloaded predecessor files; clear stale
        # outputs so failed acquisition is not mistaken for successful reuse.
        for output_path in output_paths:
            try:
                output_path.unlink(missing_ok=True)
            except OSError as exc:
                self.message(f"WARNING: Could not clear stale predecessor target {output_path}: {exc}")

        if self.no_predecessor_reuse:
            log.info("Predecessor reuse disabled")
            return

        doctor_job = DOCTOR_JOB_NAMES.get(self.component)
        if not doctor_job:
            return
        predecessor_base = self.predecessor_gcs_path or _find_predecessor_url()
        if not predecessor_base:
            return
        log.info("Using predecessor: %s", predecessor_base)

        gcs_base = re.sub(
            r"^https://prow\.ci\.openshift\.org/view/gs/", "gs://", predecessor_base,
        )
        gcs_base = re.sub(
            r"^https://gcsweb-ci\.apps\.ci\.l2s4\.p1\.openshiftapps\.com/gcs/", "gs://", gcs_base,
        )
        if not gcs_base.startswith("gs://"):
            self.message(f"WARNING: Invalid predecessor GCS path: {predecessor_base}")
            return

        artifact_suffix = (
            f"artifacts/{doctor_job}/openshift-edge-tooling-{doctor_job}/artifacts"
        )
        gcs_base = gcs_base.rstrip("/")
        gcs_artifacts = (
            gcs_base if gcs_base.endswith(artifact_suffix)
            else f"{gcs_base}/{artifact_suffix}"
        )
        for output_path in output_paths:
            source = f"{gcs_artifacts}/jobs/{output_path.name}"
            try:
                with tempfile.TemporaryDirectory(prefix="doctor-predecessor-") as temporary_dir:
                    downloaded_report = Path(temporary_dir) / output_path.name
                    result = subprocess.run(
                        ["gsutil", "-q", "cp", source, str(downloaded_report)],
                        capture_output=True, text=True, timeout=60, check=False,
                    )
                    if result.returncode != 0:
                        log.debug(
                            "Predecessor download failed for %s -> %s: gsutil exited %d: %s",
                            source, output_path, result.returncode, result.stderr.strip(),
                        )
                        continue
                    if _materialize_predecessor_report(downloaded_report, output_path):
                        log.info("[REUSE] Acquired predecessor analysis %s", output_path)
                    else:
                        log.debug("Predecessor report was not reused for %s", output_path)
            except (OSError, subprocess.TimeoutExpired) as exc:
                log.debug("Predecessor acquisition unavailable for %s -> %s: %s",
                          source, output_path, exc)

    def run_doctor_sh(self, subcommand, extra_args, log_name):
        """Run a doctor-helper.sh subcommand, streaming output live and to a log file."""
        doctor_sh = Path(self.plugin_dir) / "scripts" / "doctor-helper.sh"
        cmd = [
            "bash", str(doctor_sh), subcommand,
            "--component", self.component,
            "--workdir", str(self.workdir),
        ] + extra_args

        log_path = self.logs_dir / log_name
        timeout = DOCTOR_SH_TIMEOUT.get(subcommand, 600)
        output_lines = []

        log.info("Running: doctor-helper.sh %s", subcommand)
        try:
            with open(log_path, "w") as log_f:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    start_new_session=True,
                )
                _register_child(proc)
                timed_out = False
                def _kill():
                    nonlocal timed_out
                    timed_out = True
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except OSError:
                        pass
                timer = threading.Timer(timeout, _kill)
                timer.start()
                try:
                    for line in proc.stdout:
                        log_f.write(line)
                        log.info("[doctor-helper.sh] %s", line.rstrip())
                        output_lines.append(line)
                    proc.wait()
                finally:
                    timer.cancel()
                    if proc.returncode == 0:
                        timed_out = False
                    _unregister_child(proc)

            stdout = "".join(output_lines)
            if timed_out:
                self.message(f"ERROR: doctor-helper.sh {subcommand} timed out after {timeout}s")
                return False, stdout
            if proc.returncode != 0:
                self.message(f"ERROR: doctor-helper.sh {subcommand} exited with code {proc.returncode}")
                return False, stdout
            return True, stdout
        except OSError as e:
            self.message(f"ERROR: doctor-helper.sh {subcommand} failed to start: {e}")
            return False, ""

    def extract_cost(self, log_path):
        """Extract nullable cost, availability, and duration from a session log.

        Understands both harness log formats: claude stream-json (result
        events) and opencode NDJSON (step_finish events plus event
        timestamps). Supported Claude versions report cumulative session costs;
        OpenCode step costs are additive.
        """
        parser = _parse_opencode_log
        try:
            with open(log_path, errors="replace") as f:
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
                    if record.get("type") == "result":
                        parser = _parse_claude_log
                        break
        except OSError:
            pass
        stats = parser(log_path)[2]
        return {key: stats[key] for key in ("cost_usd", "cost_status", "duration_ms")}

    def _write_job_diagnostics(self, results):
        """Write per-job cost and session stats to diagnostics.txt."""
        lines = ["Job Diagnostics:"]
        max_turns_limit = STAGE_LIMITS.get("analyze", {}).get("max_turns", 0)
        for label in sorted(results):
            r = results[label]
            stats = r.get("stats", {})
            num_turns = stats.get("num_turns", 0)
            subagent_turns = stats.get("subagent_turns", 0)
            perm_denials = stats.get("permission_denials", 0)
            corrections = stats.get("correction_attempts", 0)
            status = "OK" if r["success"] else "FAILED"
            timed_out = stats.get("timed_out", False)
            max_attempt_turns = stats.get("max_attempt_turns", num_turns)
            hit_max_turns = max_turns_limit > 0 and max_attempt_turns >= max_turns_limit

            turn_str = f"{num_turns} turns"
            if subagent_turns > 0:
                turn_str += f" (+{subagent_turns} subagent)"
            parts = [f"  {label}: {status}, {_format_cost(stats)}, {turn_str}"]
            if corrections > 0:
                parts.append(f"{corrections} correction attempts")
            if stats.get("reused"):
                parts.append("REUSED (no analyzer session)")
            if timed_out:
                parts.append("TIMED OUT")
            if hit_max_turns:
                parts.append(f"HIT MAX TURNS ({max_attempt_turns}/{max_turns_limit} in one invocation)")
            if perm_denials > 0:
                parts.append(f"{perm_denials} PERMISSION DENIALS")
            if stats.get("context_exhausted"):
                parts.append("CONTEXT EXHAUSTED")
            lines.append(", ".join(parts))

        with open(self.diagnostics_file, "a") as f:
            f.write("\n".join(lines) + "\n")

    def _write_evidence_gaps(self, results):
        """Collect analysis_gaps from job outputs and write to diagnostics.txt."""
        gaps_by_job = {}
        for label in sorted(results):
            r = results[label]
            output_path = r.get("output_path")
            if not output_path or not Path(output_path).is_file():
                continue
            try:
                data = json.loads(Path(output_path).read_text())
            except (json.JSONDecodeError, OSError):
                continue
            if not isinstance(data, list):
                continue
            job_gaps = []
            for entry in data:
                if not isinstance(entry, dict):
                    continue
                for gap in entry.get("analysis_gaps", []):
                    if isinstance(gap, str) and gap:
                        gap_text = gap
                    elif isinstance(gap, dict) and gap.get("gap"):
                        gap_text = gap["gap"]
                        reason = gap.get("reason", "")
                        detail = gap.get("detail", "")
                        if reason or detail:
                            parts = [p for p in (reason, detail) if p]
                            gap_text += f" ({'; '.join(parts)})"
                    else:
                        continue
                    if gap_text not in job_gaps:
                        job_gaps.append(gap_text)
            if job_gaps:
                gaps_by_job[label] = job_gaps

        if not gaps_by_job:
            return

        lines = ["Evidence Gaps:"]
        for label in sorted(gaps_by_job):
            for gap in gaps_by_job[label]:
                lines.append(f"  {label}: {gap}")

        with open(self.diagnostics_file, "a") as f:
            f.write("\n".join(lines) + "\n")

    # ------------------------------------------------------------------
    # Stages
    # ------------------------------------------------------------------

    def prepare(self):
        log.info("=== Stage: prepare ===")
        extra = [",".join(self.releases)]
        if self.args.pull_requests:
            extra.append("--pull-requests")
        if self.args.repo:
            extra.extend(["--repo", self.args.repo])

        ok, stdout = self.run_doctor_sh("prepare", extra, "prepare.log")
        if not ok:
            return False

        summary_path = self.workdir / "prepare-summary.json"

        # doctor-helper.sh prints a JSON summary as its last output (may be multi-line).
        # Find the last top-level '{' (at start of line) to skip nested braces.
        # Use raw_decode to tolerate trailing text after the JSON object.
        decoder = json.JSONDecoder()
        pos = len(stdout)
        while pos > 0:
            pos = stdout.rfind("{", 0, pos)
            if pos == -1:
                break
            if pos == 0 or stdout[pos - 1] == "\n":
                try:
                    summary, _ = decoder.raw_decode(stdout, pos)
                    with open(summary_path, "w") as f:
                        json.dump(summary, f, indent=2)
                    self.prepare_summary = summary
                    return True
                except json.JSONDecodeError:
                    pass

        if summary_path.exists():
            return self._load_prepare_summary(summary_path)

        self.message("ERROR: prepare did not produce a JSON summary")
        return False

    def _load_prepare_summary(self, path):
        """Load prepare-summary.json with error handling."""
        try:
            self.prepare_summary = json.loads(path.read_text())
            return True
        except (json.JSONDecodeError, OSError) as e:
            self.message(f"ERROR: Could not parse {path}: {e}")
            return False

    def graphs(self):
        log.info("=== Stage: graphs ===")
        ok, _ = self.run_doctor_sh("graphs", [], "graphs.log")
        return ok

    def analyze(self):
        log.info("=== Stage: analyze ===")

        if not self.harness.available():
            self.message(
                f"ERROR: harness executable '{self.harness.executable}' not found"
                f" (harness: {self.harness.name})"
            )
            return False
        try:
            self.harness.check_runtime()
        except ValueError as exc:
            self.message(f"ERROR: {exc}")
            return False

        if not self.prepare_summary:
            summary_path = self.workdir / "prepare-summary.json"
            if summary_path.exists():
                if not self._load_prepare_summary(summary_path):
                    return False
            else:
                self.message("ERROR: analyze requires prepare-summary.json")
                return False

        jobs = self._collect_jobs_to_analyze()
        if not jobs:
            log.info("No jobs to analyze")
            return True
        self._acquire_predecessor(jobs)

        log.info("Analyzing %d jobs (max %d parallel)...", len(jobs), self.max_parallel)

        _load_validate_module()
        results = {}
        with ThreadPoolExecutor(max_workers=self.max_parallel) as pool:
            futures = {}
            for job_info in jobs:
                future = pool.submit(
                    _analyze_single_job,
                    job_info=job_info,
                    harness=self.harness,
                    agent_system_prompt=self.agent_system_prompt,
                    logs_dir=str(self.logs_dir),
                    workdir=str(self.workdir),
                )
                futures[future] = job_info

            for future in as_completed(futures):
                job_info = futures[future]
                label = job_info["label"]
                try:
                    success, output_path, validation_errors, stats = future.result()
                    results[label] = {
                        "success": success,
                        "output_path": output_path,
                        "validation_errors": validation_errors,
                        "stats": stats,
                    }
                    self.analyze_costs[job_info["log_name"]] = {
                        "cost_usd": stats.get("cost_usd"),
                        "cost_status": stats.get("cost_status", "unavailable"),
                        "duration_ms": stats.get("duration_ms", 0),
                        "reused": stats.get("reused", False),
                    }
                    if success:
                        log.info("[OK] %s", label)
                    else:
                        log.warning("[FAILED] %s", label)
                    if validation_errors:
                        self.message(
                            f"WARNING: Post-hoc validation failed for {label}:\n"
                            + "\n".join(f"  - {e}" for e in validation_errors)
                        )
                    for warning in stats.get("runtime_warnings", []):
                        self.message(f"WARNING: Analyzer runtime for {label}: {warning}")
                except Exception as exc:
                    self.message(f"ERROR: {label} raised exception: {exc}")
                    results[label] = {
                        "success": False, "output_path": None, "validation_errors": [],
                        "stats": {"cost_usd": None, "cost_status": "unavailable",
                                  "duration_ms": 0, "num_turns": 0,
                                  "correction_attempts": 0},
                    }

        succeeded = sum(1 for r in results.values() if r["success"])
        log.info("Analyze complete: %d/%d succeeded", succeeded, len(results))
        self._write_job_diagnostics(results)
        self._write_evidence_gaps(results)
        return succeeded > 0 or not results

    def _collect_jobs_to_analyze(self):
        """Build a list of job dicts to analyze from prepare-summary.json."""
        jobs = []
        summary = self.prepare_summary

        releases_info = summary.get("releases", [])
        for info in releases_info:
            release = info.get("release", "unknown")
            if info.get("error"):
                continue
            jobs_file = info.get("jobs_file")
            if not jobs_file:
                continue
            try:
                job_list = json.loads(Path(jobs_file).read_text())
            except (OSError, json.JSONDecodeError) as e:
                self.message(f"WARNING: Could not read {jobs_file}: {e}")
                continue
            for i, job in enumerate(job_list):
                if not isinstance(job, dict):
                    continue
                build_id = job.get("build_id", f"unknown-{i}")
                log_name = f"prow-job-analyzer-{release}-{build_id}.log"
                output_name = f"release-{release}-job-{i}-{build_id}.json"
                jobs.append({
                    "label": f"{release}/{build_id}",
                    "release": release,
                    "artifacts_dir": job.get("artifacts_dir", ""),
                    "job_url": job.get("url", ""),
                    "job_name": job.get("job", ""),
                    "build_id": build_id,
                    "log_name": log_name,
                    "output_name": output_name,
                    "graphs_dir": self._graphs_dir(build_id),
                    "source_dir": self._source_dir(release),
                    "is_pr": False,
                })

        pr_info = summary.get("prs", {})
        pr_jobs_file = pr_info.get("jobs_file")
        if pr_jobs_file:
            try:
                pr_job_list = json.loads(Path(pr_jobs_file).read_text())
            except (OSError, json.JSONDecodeError) as e:
                self.message(f"WARNING: Could not read {pr_jobs_file}: {e}")
                pr_job_list = []
            for i, job in enumerate(pr_job_list):
                if not isinstance(job, dict):
                    continue
                status = job.get("status", "").upper()
                if status != "FAILURE":
                    continue
                build_id = job.get("build_id", f"unknown-{i}")
                pr_number = job.get("pr_number", "unknown")
                job_name = job.get("job", "")
                log_name = f"prow-job-analyzer-pr{pr_number}-{build_id}.log"
                output_name = f"prs-job-{i}-pr{pr_number}-{build_id}.json"
                jobs.append({
                    "label": f"pr{pr_number}/{build_id}",
                    "release": "prs",
                    "artifacts_dir": job.get("artifacts_dir", ""),
                    "job_url": job.get("url", ""),
                    "job_name": job_name,
                    "build_id": build_id,
                    "log_name": log_name,
                    "output_name": output_name,
                    "graphs_dir": self._graphs_dir(build_id),
                    "source_dir": self._source_dir("main"),
                    "is_pr": True,
                })

        return jobs

    def _graphs_dir(self, build_id):
        d = self.workdir / "graphs" / build_id
        return str(d) if d.is_dir() else None

    def _source_dir(self, release):
        repo_name = self.args.repo.split("/")[-1] if self.args.repo else self.component
        if release == "main":
            d = self.workdir / "src" / repo_name
        else:
            d = self.workdir / "src" / f"{repo_name}-release-{release}"
        if not d.is_dir():
            d = self.workdir / "src" / repo_name
        return str(d) if d.is_dir() else None

    def bugs(self):
        log.info("=== Stage: bugs ===")
        sources = list(self.releases)
        sources_str = ",".join(sources)
        log_path = self.logs_dir / "bugs.log"
        limits = STAGE_LIMITS["bugs"]

        # Run search-bugs.py --pipeline (deterministic Jira search + categorization)
        search_bugs_py = Path(self.plugin_dir) / "scripts" / "search-bugs.py"
        cmd = [
            "python3", str(search_bugs_py),
            "--component", self.component,
            "--pipeline", sources_str,
            "--workdir", str(self.workdir),
        ]

        log.info("Running: search-bugs.py --pipeline %s", sources_str)
        try:
            with open(log_path, "w") as log_f:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    start_new_session=True,
                )
                _register_child(proc)
                timed_out = False
                def _kill():
                    nonlocal timed_out
                    timed_out = True
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except OSError:
                        pass
                timer = threading.Timer(limits["timeout"], _kill)
                timer.start()
                try:
                    for line in proc.stdout:
                        log_f.write(line)
                        log.info("[search-bugs.py] %s", line.rstrip())
                    proc.wait()
                finally:
                    timer.cancel()

                if timed_out:
                    self.message(f"ERROR: Bug search timed out after {limits['timeout']}s")
                    return False
                if proc.returncode != 0:
                    self.message(f"ERROR: Bug search failed with exit code {proc.returncode}")
                    return False

            log.info("Bug search completed successfully")
            return True
        except Exception as e:
            self.message(f"ERROR: Bug search raised exception: {e}")
            return False

    def finalize(self):
        log.info("=== Stage: finalize ===")
        extra = [",".join(self.releases)]

        closed_bugs_path = self.workdir / "close-stale-bugs" / "closed-bugs.json"
        if closed_bugs_path.exists():
            try:
                data = json.loads(closed_bugs_path.read_text())
                closed = data.get("closed", [])
                if closed:
                    extra.extend(["--ignore", ",".join(closed)])
                    log.info("Excluding %d closed bugs from report", len(closed))
            except (json.JSONDecodeError, OSError) as e:
                log.warning("Could not read %s: %s", closed_bugs_path, e)

        ok, _ = self.run_doctor_sh("finalize", extra, "finalize.log")
        return ok

    # ------------------------------------------------------------------
    # Cost tracking
    # ------------------------------------------------------------------

    def compute_costs(self):
        """Summarize session estimates and durations, including unpriced jobs."""
        costs = {"stages": {}, "total_duration_ms": 0}

        log_names = {p.name for p in self.logs_dir.glob("*.log")} | self.analyze_costs.keys()
        for log_name in sorted(log_names):
            log_file = self.logs_dir / log_name
            name = log_file.stem
            # Claude debug/hook logs are not independent analyzer sessions.
            if name.endswith(("-debug", "-hook")):
                continue
            cached = self.analyze_costs.get(log_file.name)
            if cached:
                cost_info = cached
            else:
                cost_info = self.extract_cost(log_file)
            if (name.startswith("prow-job-analyzer-")
                    or cost_info["cost_usd"] is not None):
                stage = "other"
                release = "all"
                if name.startswith("prow-job-analyzer"):
                    stage = "analyze"
                    # prow-job-analyzer-<release>-<build_id> or
                    # prow-job-analyzer-pr<N>-<suffix>
                    rest = name[len("prow-job-analyzer-"):]
                    if rest.startswith("pr"):
                        release = "PRs"
                    else:
                        release = rest.split("-")[0] if "-" in rest else rest
                if stage not in costs["stages"]:
                    costs["stages"][stage] = {
                        "releases": {},
                        "total_duration_ms": 0,
                    }
                stage_data = costs["stages"][stage]
                if release not in stage_data["releases"]:
                    stage_data["releases"][release] = {
                        "jobs": [], "duration_ms": 0,
                    }
                rel_data = stage_data["releases"][release]
                rel_data["jobs"].append({
                    "name": name,
                    "cost_usd": cost_info["cost_usd"],
                    "cost_status": cost_info.get("cost_status", "unavailable"),
                    "duration_ms": cost_info["duration_ms"],
                    "reused": cost_info.get("reused", False),
                })
                if cost_info.get("reused"):
                    continue
                merge_cost_stats(rel_data, cost_info)
                rel_data["duration_ms"] += cost_info["duration_ms"]
                merge_cost_stats(stage_data, cost_info)
                stage_data["total_duration_ms"] += cost_info["duration_ms"]
                merge_cost_stats(costs, cost_info)
                costs["total_duration_ms"] += cost_info["duration_ms"]

        for data in costs["stages"].values():
            for release in data["releases"].values():
                release.setdefault("cost_usd", 0)
                release.setdefault("cost_status", "reported")
            data["total_cost_usd"] = data.pop("cost_usd", 0)
            data.setdefault("cost_status", "reported")
        # No sessions means no analysis spend, unlike an unpriced session.
        costs["total_cost_usd"] = costs.pop("cost_usd", 0)
        costs.setdefault("cost_status", "reported")
        cost_path = self.workdir / "cost-summary.json"
        with open(cost_path, "w") as f:
            json.dump(costs, f, indent=2)

        self._print_cost_summary(costs)
        self._write_cost_diagnostics(costs)
        return costs

    @staticmethod
    def _format_cost_summary(costs):
        lines = ["Cost Summary:"]
        for stage, data in costs["stages"].items():
            lines.append(f"  {stage.capitalize()}:")
            for release, rel_data in sorted(data["releases"].items()):
                n = len(rel_data["jobs"])
                sessions = sum(not job.get("reused", False) for job in rel_data["jobs"])
                estimate = _format_cost(rel_data)
                if rel_data.get("cost_status") == "reported" and sessions:
                    avg = rel_data["cost_usd"] / sessions
                    estimate += f" (avg ${avg:.3f}/analyzed job)"
                if sessions != n:
                    estimate += f" ({n - sessions} reused, {sessions} analyzed)"
                duration = rel_data["duration_ms"] / 1000
                lines.append(
                    f"    {release}: {n} jobs, {estimate}, "
                    f"{duration:.1f}s summed session duration")
            total_jobs = sum(len(r["jobs"]) for r in data["releases"].values())
            lines.append(
                f"    Total: {total_jobs} jobs, {_format_cost(data, 'total_cost_usd')}")
        lines.append(f"  Grand Total: {_format_cost(costs, 'total_cost_usd')}")
        return lines

    def _print_cost_summary(self, costs):
        for line in self._format_cost_summary(costs):
            log.info(line)

    def _write_cost_diagnostics(self, costs):
        lines = self._format_cost_summary(costs)
        with open(self.diagnostics_file, "a") as f:
            f.write("\n".join(lines) + "\n")

    # ------------------------------------------------------------------
    # Main pipeline
    # ------------------------------------------------------------------

    def run(self):
        collection = None
        if getattr(getattr(self, "args", None), "presubmit_flakes", False) and "finalize" in self.stages:
            try:
                collection = DoctorCollection(
                    self.component, self.workdir, self.args.presubmit_flakes_timeout,
                    Path(__file__).resolve().with_name("flake-hunter.py"),
                    self.logs_dir / "presubmit-flakes.log", _register_child, _unregister_child,
                    days=self.args.presubmit_flakes_days)
                self.message("Collecting Presubmit Flakes; see logs/presubmit-flakes.log.")
            except OSError as exc:
                self.message(f"WARNING: Presubmit Flakes could not start: {exc}")

        collection_finished = False

        def finish_collection():
            nonlocal collection_finished
            if collection is None or collection_finished:
                return
            try:
                self.message(collection.finish())
            except OSError as exc:
                self.message(f"WARNING: Presubmit Flakes could not save its reports: {exc}")
            collection_finished = True

        try:
            status = self._run_stages(finish_collection)
            # An early stage failure can skip finalization. The collection's
            # original timeout still bounds the wait for any remaining results.
            finish_collection()
            return status
        finally:
            if collection is not None:
                try:
                    # On exceptions and signals, stop promptly but keep any
                    # complete results already written by the scanner.
                    collection.close(preserve=not collection_finished)
                except OSError as exc:
                    log.warning("Could not clean up Presubmit Flakes: %s", exc)

    def _run_stages(self, finish_collection):
        stage_funcs = {
            "prepare": self.prepare,
            "graphs": self.graphs,
            "analyze": self.analyze,
            "bugs": self.bugs,
            "finalize": self.finalize,
        }

        had_errors = False
        for stage in self.stages:
            func = stage_funcs.get(stage)
            if not func:
                self.message(f"ERROR: Unknown stage: {stage}")
                return 1

            # Compute costs before finalize so diagnostics.txt is complete
            # when create-report.py reads it for the HTML report.
            if stage == "finalize":
                finish_collection()
                self.compute_costs()

            ok = func()
            if not ok:
                had_errors = True
                if stage in ("prepare", "bugs"):
                    self.message(f"FATAL: Stage {stage} failed, aborting")
                    return 1
                self.message(f"WARNING: Stage {stage} had errors, continuing")

        if self.diagnostics_file.exists():
            content = self.diagnostics_file.read_text().strip()
            if content:
                log.info("Diagnostics written to %s", self.diagnostics_file)

        return 1 if had_errors else 0


# ----------------------------------------------------------------------
# Module-level helpers for ThreadPoolExecutor workers
# ----------------------------------------------------------------------

_validate_module = None


def _load_validate_module():
    """Import validate-rca-output.py via importlib (filename contains dashes)."""
    global _validate_module
    if _validate_module is None:
        import importlib.util
        script = Path(__file__).resolve().parent / "validate-rca-output.py"
        spec = importlib.util.spec_from_file_location("validate_rca_output", script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _validate_module = mod
    return _validate_module


def _run_validation(text):
    return _load_validate_module().validate_message(text)


def _parse_json_output(text):
    return _load_validate_module().parse_json_output(text)


def _build_correction_message(errors):
    """Build the in-session correction prompt for validation errors."""
    return (
        "RCA output validation failed:\n"
        + "\n".join(f"  - {e}" for e in errors)
        + "\n\nFix ONLY the cited errors and respond again with the complete"
        " corrected JSON array only."
    )


def _merge_session_stats(total, attempt):
    """Accumulate per-attempt harness stats into *total*."""
    merge_cost_stats(total, attempt, cumulative=attempt.get("cost_is_cumulative", False))
    total["max_attempt_turns"] = max(
        total.get("max_attempt_turns", 0), attempt.get("num_turns") or 0)
    for key in ("duration_ms", "num_turns", "subagent_turns",
                "permission_denials"):
        total[key] = total.get(key, 0) + (attempt.get(key) or 0)
    if attempt.get("context_exhausted"):
        total["context_exhausted"] = True


def _analyze_single_job(job_info, harness, agent_system_prompt, logs_dir,
                        workdir):
    """Analyze a single prow job via an AI harness session.

    Called in a ThreadPoolExecutor worker. Runs the analyzer session,
    validates its output against the RCA schema, and resumes the same
    session with the validation errors when the output is invalid. Only
    validated output is saved.
    """
    # Summaries from earlier runs may contain paths relative to the caller,
    # while harness processes run from their own project directory.
    job_info = dict(job_info)
    for key in ("artifacts_dir", "graphs_dir", "source_dir"):
        if job_info.get(key):
            job_info[key] = str(Path(job_info[key]).resolve())
    prompt_parts = [
        "Analyze this prow job:",
        f"artifacts_dir: {job_info['artifacts_dir']}",
        f"job_url: {job_info['job_url']}",
        f"job_name: {job_info['job_name']}",
    ]
    if job_info.get("graphs_dir"):
        prompt_parts.append(f"graphs_dir: {job_info['graphs_dir']}")
    if job_info.get("source_dir"):
        prompt_parts.append(f"source_dir: {job_info['source_dir']}")

    prompt = "\n".join(prompt_parts)
    log_path = Path(logs_dir) / job_info["log_name"]
    output_path = Path(workdir) / "jobs" / job_info["output_name"]
    if output_path.exists():
        log.info("[REUSE] Reused acquired predecessor analysis %s", output_path)
        return True, str(output_path), [], {"cost_usd": None, "cost_status": "unavailable",
                                            "reused": True,
                                            "duration_ms": 0,
                                            "num_turns": 0,
                                            "correction_attempts": 0}
    limits = STAGE_LIMITS["analyze"]

    add_dirs = [d for d in [
        job_info.get("artifacts_dir"),
        job_info.get("graphs_dir"),
        job_info.get("source_dir"),
    ] if d]

    deadline = time.monotonic() + limits["timeout"]
    result = harness.start(
        prompt=prompt,
        system_prompt=agent_system_prompt,
        log_path=log_path,
        max_turns=limits["max_turns"],
        timeout=limits["timeout"],
        add_dirs=add_dirs,
    )

    stats = {"duration_ms": 0, "num_turns": 0,
             "subagent_turns": 0, "permission_denials": 0,
             "correction_attempts": 0, "runtime_warnings": []}
    _merge_session_stats(stats, result.stats)
    validation_errors = []
    saved = False

    while True:
        notes = []
        if result.status == "timeout":
            stats["timed_out"] = True
            stats["runtime_warnings"].append(f"Timed out after {limits['timeout']}s")
        elif result.status == "failed":
            exit_code = result.stats.get("exit_code")
            if exit_code is not None:
                stats["runtime_warnings"].append(f"harness exited with code {exit_code}")
            if result.error:
                stats["runtime_warnings"].append(f"harness error: {result.error}")

        final_text = result.final_text
        data = None
        if final_text:
            errors = _run_validation(final_text)
            if not errors:
                data, parse_errors = _parse_json_output(final_text)
                if data is None:
                    errors = list(parse_errors)
        else:
            errors = ["No assistant text found in session log"]

        if data is not None:
            with open(output_path, "w") as f:
                json.dump(data, f, indent=2)
            saved = True
            break

        resumable = result.status != "timeout" and result.session_id
        if not resumable:
            if result.status != "timeout" and not result.session_id:
                notes.append("session could not be resumed for corrections")
            validation_errors = notes + errors
            break

        remaining = deadline - time.monotonic()
        if stats["correction_attempts"] >= MAX_CORRECTION_ATTEMPTS or remaining <= 0:
            if stats["correction_attempts"] >= MAX_CORRECTION_ATTEMPTS:
                notes.append(
                    "validation still failing after "
                    f"{stats['correction_attempts']} correction attempts")
            validation_errors = notes + errors
            break

        stats["correction_attempts"] += 1
        log.info("[CORRECT] %s: resume attempt %d with %d validation error(s)",
                 job_info["label"], stats["correction_attempts"], len(errors))
        if final_text:
            message = _build_correction_message(errors)
        else:
            message = (
                "No assistant response was captured from the session."
                " Respond again with the complete JSON array only."
            )
        result = harness.resume(
            session_id=result.session_id,
            message=message,
            log_path=log_path,
            max_turns=limits["max_turns"],
            timeout=max(int(remaining), 1),
            add_dirs=add_dirs,
            system_prompt=agent_system_prompt,
        )
        _merge_session_stats(stats, result.stats)

    return saved, str(output_path) if saved else None, validation_errors, stats


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    signal.signal(signal.SIGTERM, _kill_all_children)
    signal.signal(signal.SIGINT, _kill_all_children)
    args = parse_args()
    pipeline = DoctorPipeline(args)
    sys.exit(pipeline.run())


if __name__ == "__main__":
    main()
