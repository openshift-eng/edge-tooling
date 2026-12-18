#!/usr/bin/env python3
"""Z-stream release executor — part 2 of the autonomous release pipeline.

Watches for the MicroShift release-tracking tickets that part 1 creates
on Friday 09:00 IST (step 0a analysis → review →, when a release is
required, ``request_release-to-art.sh`` — human-driven, see the
schedule note below), polls for completed ART
builds, runs Prow release testing once (no retries — a failure is
posted for the team to debug), publishes results to S3, and notifies
Slack. It never decides whether to release and never requests builds —
part 1 owns that; this executor picks up from the moment the tracking
ticket exists.

Deterministic reconciler: each run derives what exists from
Jira/Brew/GitLab/Prow and, once artifacts validate, drives the existing
``microshift-release`` scripts serially within the same run —
validate → preflight → create-pr → trigger → wait for CI → scenarios →
download → upload → complete. The scripts own all the logic; this
executor only chains them, exactly as a human following the skill steps
would. Each version's chain is strictly sequential, but independent
versions advance concurrently — one worker per active version by
default (``--max-workers 0``, capped at 8), so one version's CI wait
does not delay the others. What the pipeline has said (notification
flags) lives in a small JSON state file; a crashed, timed-out or missed
run loses nothing — the next run re-derives external state and resumes
where the last one stopped.

Schedule (every run reconciles the same state; extra runs are safe):

    Friday 09:00 IST        part 1 — human-driven, not scheduled: the
                            release engineer runs the step 0a analysis
                            and review, then the
                            microshift-release:request-release-to-art
                            skill (request_release-to-art.sh), which
                            raises the ART/QE tracking tickets when a
                            release is required. No Prow job or timer
                            executes it in this phase; the only
                            scheduled piece is this executor's Prow
                            periodic (Mon-Thu 09:00 & 15:00 IST), which
                            picks up whatever tickets part 1 created
    Sunday                  build-cache jobs refresh the S3 RPM cache
    Mon-Thu 09:00 & 15:00   this executor, twice daily: Monday morning is
               IST          the main run; later runs reattempt versions
                            whose builds were not yet available or whose
                            steps hit transient errors, so a same-day
                            hiccup self-heals instead of waiting a day
                            (e.g. a cache refresh triggered at 09:00 is
                            used by the 15:00 run). Each stream's
                            artifact deadline is its release day at 09:00
                            IST, taken from the tracking ticket's due
                            date (a stream-weekday table is the fallback
                            for tickets without one) — at the
                            deadline a version with artifacts still
                            missing is handed over with a why-diagnosis
                            for human takeover. Runs with pending
                            versions post a summary: what was triggered,
                            what is pending and why, and that pending
                            versions are reattempted on the next run.

State machine per version:

    AWAITING_BUILDS ── artifacts pass ──► TESTING ── pass ──► PUBLISHING ──► DONE
        │  │                                │ fail (no retries)
        │  └─ built but invalid ──►         └──► FAILED (terminal)
        │     ARTIFACTS_FAILED (keep polling)
        └─ deadline (the stream's release day, 09:00 IST) ──► NEEDS_HUMAN (terminal)

Usage:
    zstream_executor.py run [--since YYYY-MM-DD] [--execute] [--state-file PATH]
                            [--ci-poll-interval SEC] [--ci-timeout SEC]
                            [--max-workers N]
    zstream_executor.py status [--state-file PATH] [--json]

Durable records: on hosts whose local disk does not persist between
runs (Prow pods), the invariants that must survive are carried by
records outside the pod, derived at the start of every run:
- a terminally failed version is never retriggered or re-notified —
  a ``[zstream-executor] TEST FAILED`` comment on the release PR
  (first-attempt failures are not terminal: the CI rebase-bot
  retries failed jobs, and the retry ledger is the job's
  build-attempt count in GCS)
- a completion retry does not repeat the multi-GB upload — the S3
  results object itself is the record
- a handed-over version never re-notifies — a DEADLINE HANDED OVER
  marker comment on the version's Jira tracking ticket
Completion itself is the closed PR carrying the completion comment.
The local state file remains the per-run working copy and the
pilot's persistent record.

Where results and status are posted — every state-machine outcome
lands somewhere a human can find without digging:
- Slack (#team-edge-notifications, SLACK_WEBHOOK_URL_NOTIFICATIONS):
  every attention event — artifacts failing validation, test failure
  (with links for the team to debug), download/upload/completion
  errors, deadline handover with the why-diagnosis, and the success
  handoff asking for the RPM advisory REL_PREP move and the docs
  ``docs_approved`` label — plus a run summary on every run with
  pending versions (what was triggered, what is pending and why,
  and that pending versions are reattempted on the next run).
- The release-testing PR (openshift/microshift): PR checks carry the
  live CI status; a ``[zstream-executor] TEST FAILED`` comment is the
  durable failure record; completion is the closed PR carrying the
  completion comment.
- The version's USHIFT tracking ticket: a
  ``[zstream-executor] DEADLINE HANDED OVER`` marker comment.
- The state file: per-version ``history`` (one line per state-machine
  step, via record_event) and notification ledger — in Prow, copied
  to the job's artifacts as state.json, next to the run summary JSON
  the job tees from stdout.
- The S3 results object is the published test result itself.

Credentials — the same methodology the sibling scripts in this plugin
already use; nothing new is invented here:

    JIRA_USERNAME, JIRA_API_TOKEN   Jira Cloud PAT (lib/jira_client.py)
    GITLAB_API_TOKEN                bootc shipment MR lookups (lib/artifacts.py)
    VPN                             Brew/GitLab/Errata reachability —
                                    lib/brew.py checks it by probing errata
    gh, aws, gsutil                 required by run_ci-testing.sh preflight
    SLACK_WEBHOOK_URL_NOTIFICATIONS all Slack posts (test failure, Monday
                                    deadline, success with the errata and
                                    docs asks); falls back to
                                    SLACK_WEBHOOK_URL

    Errata Tool (Kerberos via requests_gssapi, kinit/keytab) is only
    needed by the errata-promotion follow-up, not by this chain.

Mutating actions (create-pr, trigger, download, upload, complete,
record-failure) are
planned but not executed unless --execute is given, mirroring
run_ci-testing.sh's own safety convention — and plan-only runs never
write the state file, so a dry run cannot commit checkpoints (a later
--execute run re-derives and re-checks everything).
"""

import argparse
import fcntl
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lib import jira_client  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("zstream_executor")

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parents[2]
DEFAULT_STATE_FILE = REPO_ROOT / "_output" / "zstream_executor" / "state.json"

# --- Conventions from request_release-to-art.sh ---------------------------
# QE summary: "[QE] 4.21.8 MicroShift Release Testing (2026-Dec-04)".
# The patch must be >= 1: X.Y.0 is a GA (X/Y) release, not a z-stream.
_QE_SUMMARY_RE = re.compile(
    r"^\[QE\]\s+(\d+\.\d+\.[1-9]\d*)\s+MicroShift Release Testing",
    re.IGNORECASE
)

# --- Deadline --------------------------------------------------------------
# A version's artifact deadline is its stream's release day at 09:00 IST.
# The authoritative source is the tracking ticket's Jira due date: part 1
# (request_release-to-art.sh) stamps it with the release date the operator
# passed on the command line, so it always reflects the current schedule.
# The weekday table below is only a fallback for tickets that carry no
# due date (e.g. created outside the part 1 workflow) — it is a snapshot
# of the schedule at the time of writing and is allowed to go stale.
_DEADLINE_TZ = ZoneInfo("Asia/Kolkata")
_DEADLINE_HOUR = 9
_RELEASE_WEEKDAY = {  # fallback: Monday=0 ... Sunday=6
    (5, 0): 1, (4, 22): 1, (4, 21): 1,   # Tuesday
    (4, 20): 2, (4, 19): 2,              # Wednesday
    (4, 18): 3, (4, 16): 3,              # Thursday
}
_DEFAULT_RELEASE_WEEKDAY = 1  # unknown streams follow the earliest group

# --- CI job handling -------------------------------------------------------
_TERMINAL_JOB_STATUSES = {"SUCCESS", "FAILURE", "ABORTED", "ERROR"}
_MUTATING_CI_ACTIONS = {"create-pr", "trigger", "download", "upload",
                        "complete", "refresh-cache", "record-failure"}
# Seconds between retries of a CI status query that itself failed (e.g.
# expired credentials): short, unlike the job-poll interval, so a dead
# query is diagnosed within minutes instead of an hour of poll sleeps.
_QUERY_FAILURE_BACKOFF = 60
# Returned by wait_for_ci when the status query itself kept failing, as
# opposed to the jobs genuinely outliving the wait budget: the two need
# different messages, since one points at credentials or GCS and the
# other at slow CI.
_QUERY_FAILED = object()

# --- Concurrency -----------------------------------------------------------
# Auto mode (--max-workers 0) gives each active version its own worker,
# with this ceiling as a guardrail against pathological discovery (a
# too-wide --since window matching a pile of old tickets).
_MAX_CONCURRENCY = 8

# --- Version statuses ------------------------------------------------------
AWAITING_BUILDS = "AWAITING_BUILDS"
ARTIFACTS_FAILED = "ARTIFACTS_FAILED"   # non-terminal: keep polling
TESTING = "TESTING"
PUBLISHING = "PUBLISHING"
DONE = "DONE"
FAILED = "FAILED"                        # terminal (first failure: no retries)
NEEDS_HUMAN = "NEEDS_HUMAN"              # terminal (deadline breach)
_TERMINAL_STATUSES = {DONE, FAILED, NEEDS_HUMAN}

_MAX_HISTORY = 50
_SCRIPT_TIMEOUT = 7200

# --- Durable record: the deadline handover ---------------------------------
# Each invariant that must survive a stateless run is carried by the
# system that already owns the fact: terminal test failure by a marker
# comment on the release PR, a completed upload by the S3 results
# object, completion by the closed PR's comment. The deadline handover
# is the exception — it happens before any PR exists, so its record is
# a marker comment on the version's Jira tracking ticket, the same
# ticket discovery already watches.
_MARKER_PREFIX = "[zstream-executor] "
_DEADLINE_MARKER = _MARKER_PREFIX + "DEADLINE HANDED OVER"


def now_iso():
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# Pure logic (unit-tested)
# ---------------------------------------------------------------------------

def default_since(today):
    """Discovery window start: the most recent Friday at or before ``today``.

    Part 1 runs Friday 09:00 IST and this executor runs Monday through
    Thursday 09:00 IST, so "created since the most recent Friday" covers
    every ticket of the current cycle on each run. Tickets created
    before Friday belong to a cycle this executor has already processed
    (or to a part 1 that ran early — pass ``--since`` to widen the
    window in that case).
    """
    days_back = (today.weekday() - 4) % 7  # Monday=0 ... Friday=4
    return today - timedelta(days=days_back)


# Prow release testing supports 4.21+ only; older streams release-test
# on Jenkins. A pre-4.21 ticket would otherwise sit inconclusive forever
# (bootc checks do not apply below 4.19) until its deadline.
_MIN_SUPPORTED_STREAM = (4, 21)


def supported_stream(version):
    """True when the stream can be release-tested on Prow (4.21+)."""
    try:
        parts = tuple(int(x) for x in version.split(".")[:2])
    except (ValueError, AttributeError):
        return False
    return parts >= _MIN_SUPPORTED_STREAM


def extract_qe_version(summary):
    """Extract the X.Y.Z version from a QE tracking ticket summary.

    Returns None for anything that is not a z-stream tracking ticket
    (schedule stories, EC/RC tickets, template clones with edited titles).
    """
    match = _QE_SUMMARY_RE.match(summary or "")
    return match.group(1) if match else None


def extract_art_key(issuelinks):
    """Find the linked ART ticket key in a QE ticket's issue links."""
    for link in issuelinks or []:
        for side in ("inwardIssue", "outwardIssue"):
            key = (link.get(side) or {}).get("key", "")
            if key.startswith("ART-"):
                return key
    return None


def release_weekday(version):
    """Fallback weekday (Monday=0) for a stream without a ticket due
    date: a snapshot of the shipping schedule (5.0/4.22/4.21 Tuesday,
    4.20/4.19 Wednesday, 4.18/4.16 Thursday) that may go stale as
    streams EOL and new ones appear. Unknown streams default to the
    earliest group.
    """
    try:
        major, minor = (int(x) for x in version.split(".")[:2])
    except (ValueError, AttributeError):
        return _DEFAULT_RELEASE_WEEKDAY
    return _RELEASE_WEEKDAY.get((major, minor), _DEFAULT_RELEASE_WEEKDAY)


def deadline_for(created_str, version, due_date=None):
    """Artifact deadline: the stream's release day at 09:00 IST.

    ``due_date`` is the tracking ticket's Jira due date (YYYY-MM-DD),
    stamped by part 1 with the release date the operator supplied —
    always the current schedule, unlike the fallback table. Without it,
    the deadline is the first of the stream's usual weekdays after the
    ticket's creation (part 1 creates tickets Friday, so a Tuesday
    stream is due the following Tuesday, and so on)."""
    if due_date:
        try:
            due = date.fromisoformat(str(due_date)[:10])
        except ValueError:
            logger.warning("Unparseable due date %r for %s; falling back "
                           "to the stream weekday table", due_date, version)
        else:
            return datetime(due.year, due.month, due.day, _DEADLINE_HOUR,
                            tzinfo=_DEADLINE_TZ)
    created = date.fromisoformat(created_str[:10])
    due = created + timedelta(days=1)
    while due.weekday() != release_weekday(version):
        due += timedelta(days=1)
    return datetime(due.year, due.month, due.day, _DEADLINE_HOUR,
                    tzinfo=_DEADLINE_TZ)


def classify_validation(out):
    """Classify a validate_artifacts.py --json result.

    Returns one of:
        "not_ready"     builds or shipment MR not there yet — keep waiting
        "inconclusive"  infrastructure degraded (VPN/GitLab) or WARNs —
                        do not advance, do not fail, retry next run
        "failed"        builds exist but checks failed — notify immediately
        "ready"         all checks pass — trigger testing
    """
    if not isinstance(out, dict):
        return "inconclusive"

    build_found = out.get("build_found")
    shipment_found = out.get("shipment_found")

    # Connectivity first: when the VPN is down the producer reports
    # build_found=False because it cannot query Brew — that is an
    # unavailable lookup, not a confirmed absence, and must not be
    # classified as "not built yet".
    if out.get("vpn_ok") is False or build_found is None:
        return "inconclusive"

    # A confirmed missing build is decided before any unavailable
    # shipment lookup: "no Brew build" is knowable on its own, and
    # letting a flaky GitLab lookup downgrade it to "inconclusive"
    # would keep the version retrying past its deadline instead of
    # handing it over with the right diagnosis.
    if build_found is False:
        return "not_ready"
    if shipment_found is None:
        return "inconclusive"

    # Flags next, before FAIL statuses: a missing shipment MR produces
    # FAIL checks, but the flag says "wait", not "broken".
    if shipment_found is False:
        return "not_ready"

    statuses = [c.get("status") for c in
                out.get("rpm_checks", []) + out.get("bootc_checks", [])
                if isinstance(c, dict)]
    if "FAIL" in statuses:
        return "failed"
    if "WARN" in statuses:
        return "inconclusive"
    return "ready"


def failing_checks(out):
    """List of failing check IDs from a validation result, for messages."""
    if not isinstance(out, dict):
        return []
    return [c.get("check", "?") for c in
            out.get("rpm_checks", []) + out.get("bootc_checks", [])
            if isinstance(c, dict) and c.get("status") == "FAIL"]


def diagnose(entry):
    """Human-readable reason why a version is not testable, for the
    deadline handover. Points at who to chase."""
    lv = entry.get("last_validation") or {}
    if lv.get("vpn_ok") is False:
        # The lookups could not run: an unreachable Brew is not a missing
        # build, and chasing ART would point at the wrong team.
        return ("Brew/GitLab unreachable (VPN down) — connectivity "
                "issue, not a missing build")
    if "build_found" in lv and lv["build_found"] is None:
        # The lookup ran but did not complete — distinct from having no
        # validation data at all.
        return "build status unknown (Brew lookup did not complete)"
    if lv.get("build_found") is False:
        return "no Brew build found — chase ART"
    if lv.get("shipment_found") is False:
        nvr = lv.get("build_nvr") or "build exists"
        return f"Brew build ({nvr}) exists but the bootc shipment MR is missing"
    fails = lv.get("failing") or []
    if fails:
        return "builds exist but validation failed: " + ", ".join(fails)
    return "builds not validated in time"


def scenario_failure_details(scen):
    """Job and scenario names behind a failed scenario validation.

    Builds the actionable detail for the test-failed notification:
    each job with failures, plus up to three of its failed scenario
    names, so a debugger knows where to look before opening the PR.
    Returns "" when no per-job failures are present.
    """
    parts = []
    for job in (scen or {}).get("jobs") or []:
        if not isinstance(job, dict) or not job.get("failed"):
            continue
        names = job.get("failed_scenarios") or []
        detail = ", ".join(names[:3])
        if len(names) > 3:
            detail += f" (+{len(names) - 3} more)"
        parts.append(f"{job.get('job', '?')}: {detail}" if detail
                     else job.get("job", "?"))
    return "; ".join(parts)


def _preflight_cache_miss(preflight_json):
    """True when a failed preflight blames the S3 build cache."""
    return any(
        isinstance(c, dict)
        and c.get("check") == "s3_rpms"
        and c.get("status") == "FAIL"
        for c in (preflight_json or {}).get("checks", [])
    )


def job_statuses_all_terminal(status_json):
    """True when every CI job for the release PR has finished."""
    jobs = (status_json or {}).get("jobs", [])
    if not jobs:
        return False
    return all(j.get("status") in _TERMINAL_JOB_STATUSES for j in jobs)


def unretried_failed_jobs(jobs):
    """Failed jobs that have not been retried yet.

    A failed job with a single build attempt has not been retried —
    the CI rebase-bot's automatic retry (or any manual retrigger)
    creates a second attempt in GCS. Two or more attempts on a failed
    job means the retry ran and failed too. A missing attempt count
    reads as unretried: wait for evidence of a retry rather than
    declaring terminal failure on incomplete data.
    """
    return [
        j for j in jobs or []
        if isinstance(j, dict)
        and j.get("status") != "SUCCESS"
        and (j.get("attempts") or 0) <= 1
    ]


def active_versions(state):
    """Sorted (version, entry) pairs for versions still being worked.

    Terminal versions are excluded; the rest are returned in version
    order so worker submission (and the logs of a serial run) read
    deterministically.
    """
    return [(v, state["versions"][v]) for v in sorted(state["versions"])
            if state["versions"][v]["status"] not in _TERMINAL_STATUSES]


def worker_count(requested, active_count):
    """Resolve the worker-pool size.

    ``requested <= 0`` means auto: one worker per active version, so
    every release advances in parallel and a small week uses a small
    pool. ``_MAX_CONCURRENCY`` caps the auto mode as a guardrail
    against pathological discovery. An explicit ``requested > 0`` is
    honored as-is (the pool itself idles unused workers, so a cap above
    the active count costs nothing).
    """
    if requested > 0:
        return requested
    return min(active_count, _MAX_CONCURRENCY) or 1


def has_deadline_handover(bodies):
    """True when a tracking ticket already records a deadline handover.

    The marker must open the comment: a comment merely discussing the
    handover is not a record of one.
    """
    return any(isinstance(body, str) and body.startswith(_DEADLINE_MARKER)
               for body in bodies or [])


def post_marker(entry, marker, text):
    """Record a durable marker comment on the version's tracking ticket.

    Idempotent: an existing marker counts as recorded. Returns True
    when the record exists (posted now or earlier); False when it could
    not be established — the caller retries on the next run rather than
    advancing on an unrecorded event.
    """
    key = entry.get("ushift_key")
    if not key:
        return False
    comments = jira_client.get_issue_comments(key)
    if comments is None:
        return False
    if any(c.get("body", "").startswith(marker) for c in comments):
        return True
    # The posted body must start with the marker: that prefix is what
    # has_deadline_handover matches on, so a body without it is not a
    # record at all and every later run would repeat the action.
    body = text if text.startswith(marker) else f"{marker}\n{text}"
    return jira_client.add_comment(key, body)


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

def load_state(path):
    if os.path.exists(path):
        with open(path) as f:
            state = json.load(f)
    else:
        state = {}
    state.setdefault("versions", {})
    state.setdefault("run_errors", {})
    return state


def save_state(state, path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def record_event(entry, event):
    entry.setdefault("history", []).append({"ts": now_iso(), "event": event})
    entry["history"] = entry["history"][-_MAX_HISTORY:]


def new_entry(ticket):
    return {
        "version": ticket["version"],
        "ushift_key": ticket["ushift_key"],
        "art_key": ticket.get("art_key"),
        "created": ticket.get("created") or date.today().isoformat(),
        "due_date": ticket.get("due_date"),
        "status": AWAITING_BUILDS,
        "first_seen": now_iso(),
        "last_checked": None,
        "last_validation": None,
        "pr_created": False,
        "pr_url": None,
        "s3_url": None,
        "upload_done": False,
        "notifications": {},
        "history": [],
    }


def _acquire_lock(state_path):
    lock_file = Path(state_path).parent / "run.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_file, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        logger.warning("Another run holds the lock; exiting.")
        sys.exit(0)
    return fh


# ---------------------------------------------------------------------------
# External actions
# ---------------------------------------------------------------------------

def discover_tickets(since_date):
    """Find QE tracking tickets created since ``since_date`` (YYYY-MM-DD)."""
    jql = ('project = USHIFT AND summary ~ "MicroShift Release Testing" '
           f'AND created >= "{since_date}" ORDER BY created ASC')
    issues = jira_client.search_jql(
        jql, fields="summary,status,created,duedate,labels,issuelinks",
        max_results=100,
    )
    if issues is None:
        raise RuntimeError("Jira discovery failed (credentials or API)")

    tickets = []
    for issue in issues:
        fields = issue.get("fields", {})
        version = extract_qe_version(fields.get("summary", ""))
        if not version:
            continue
        if not supported_stream(version):
            # Older streams release-test on Jenkins, not Prow: skip them
            # instead of letting them sit inconclusive until a deadline.
            logger.info("Skipping %s (%s): Prow release testing supports "
                        "4.21+ only", version, issue.get("key", "?"))
            continue
        tickets.append({
            "ushift_key": issue.get("key", ""),
            "version": version,
            "created": (fields.get("created") or "")[:10],
            "due_date": fields.get("duedate"),
            "art_key": extract_art_key(fields.get("issuelinks", [])),
        })
    return tickets


def _run_script(cmd, timeout=_SCRIPT_TIMEOUT):
    """Run a wrapper script, killing its whole process group on timeout.

    The wrapper spawns children of its own (python, aws, gsutil), and
    killing only the shell would leave a multi-GB upload running after
    this run exits and releases the lock — where it could still be
    writing while the next run reads. ``start_new_session`` puts the
    wrapper in its own process group so the timeout can take the
    children with it.
    """
    logger.info("$ %s", " ".join(cmd))
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True,
                            start_new_session=True)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        logger.warning("timed out after %ss: %s", timeout,
                       " ".join(cmd)[:120])
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except OSError:
            proc.kill()
        try:
            proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.communicate()
        return 124, "", "timed out"
    if proc.returncode != 0:
        logger.warning("exit %d: %s", proc.returncode,
                       (stderr or "").strip()[-500:])
    return proc.returncode, stdout, stderr


def _warm_script_venv():
    """Bootstrap the shared release_testing venv before concurrent use.

    check_artifacts.sh and run_ci-testing.sh lazily create the same venv
    (``_output/release_testing``); two simultaneous first-run pip
    installs into one venv can corrupt it, so create it once up front
    when more than one worker will invoke scripts concurrently.

    Returns True when the venv is ready for concurrent use.
    """
    rc, _, _ = _run_script(
        ["bash", str(SCRIPTS_DIR / "check_artifacts.sh"), "--help"],
        timeout=600,
    )
    if rc != 0:
        logger.warning("venv warm-up failed; falling back to serial "
                       "advancement so dependency setup cannot race")
        return False
    return True


def run_validation(version):
    """Run check_artifacts.sh and return its parsed JSON (or None)."""
    rc, out, _ = _run_script(
        ["bash", str(SCRIPTS_DIR / "check_artifacts.sh"), version, "--json"]
    )
    try:
        return json.loads(out)
    except (json.JSONDecodeError, ValueError):
        logger.warning("Validation output for %s was not JSON", version)
        return None


def run_ci(action, version, execute, timeout=None, jobs=None, message=None):
    """Run a run_ci-testing.sh action. Returns (rc, parsed_json_or_None)."""
    cmd = ["bash", str(SCRIPTS_DIR / "run_ci-testing.sh"), action, version,
           "--json"]
    if action in _MUTATING_CI_ACTIONS and execute:
        cmd.append("--execute")
    if jobs:
        cmd += ["--jobs", ",".join(jobs)]
    if message:
        cmd += ["--message", message]
    rc, out, _ = _run_script(cmd, timeout=timeout or _SCRIPT_TIMEOUT)
    try:
        return rc, (json.loads(out) if out.strip() else None)
    except (json.JSONDecodeError, ValueError):
        return rc, None


def wait_for_ci(version, poll_interval, timeout, max_query_failures=3):
    """Poll CI job statuses until every job is terminal or ``timeout`` hits.

    Returns the status JSON when all jobs finished, else None (the caller
    resumes waiting on its next run — job state is re-derived, so nothing
    is lost by giving up mid-wait).

    A failed status query is not evidence that jobs are still running:
    from the return code alone, an expired token reads the same as a
    pending job. After ``max_query_failures`` consecutive query failures
    the wait gives up for this run (the next run re-derives job state
    and resumes) instead of sleeping away the whole budget on a poll
    that cannot succeed. Failed queries retry on a short backoff rather
    than the job-poll interval, so a persistent failure is detected in
    minutes, not after hours of poll sleeps.
    """
    deadline = time.monotonic() + timeout
    failures = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        # Cap the status call by the remaining budget so a slow call
        # cannot outlive it.
        rc, status_json = run_ci("status", version, execute=False,
                                 timeout=max(remaining, 1))
        if rc != 0:
            failures += 1
            # The action reports its error as JSON on stdout (e.g.
            # "gh pr list failed: ..."); surface it, never discard it.
            reason = (status_json or {}).get("message") or "unknown error"
            logger.warning("%s: CI status query failed (%d in a row): %s",
                           version, failures, reason)
            if failures >= max_query_failures:
                logger.warning("%s: CI status query keeps failing; "
                               "stopping this run's wait — the next run "
                               "re-derives job state and resumes", version)
                return _QUERY_FAILED
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(_QUERY_FAILURE_BACKOFF, remaining))
            continue
        failures = 0
        if job_statuses_all_terminal(status_json):
            return status_json
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        logger.info("%s: CI jobs still running; next poll in %ss",
                    version, poll_interval)
        # Never sleep past the budget: return control to the reconciler
        # rather than waiting or polling again.
        time.sleep(min(poll_interval, remaining))


# Notifications are delivered only by --execute runs; plan-only runs log
# them instead, so a dry run can never post to the team channel.
_DELIVER_NOTIFICATIONS = True


def notify(text):
    """Post to Slack (#team-edge-notifications webhook).

    Returns True when posted; when no webhook is configured (or this is
    a plan-only run) the message is logged instead, and callers should
    not record it as sent."""
    if not _DELIVER_NOTIFICATIONS:
        logger.info("[dry run — not delivered] %s", text)
        return False
    url = (os.environ.get("SLACK_WEBHOOK_URL_NOTIFICATIONS", "").strip()
           or os.environ.get("SLACK_WEBHOOK_URL", "").strip())
    if not url:
        logger.info("[slack not configured] %s", text)
        return False
    try:
        resp = requests.post(url, json={"text": text}, timeout=30)
        resp.raise_for_status()
        return True
    except requests.RequestException as exc:
        # The exception text can embed the webhook URL, which carries the
        # secret in its path — log only the exception class and a safe
        # status code, never the exception itself.
        status = getattr(exc.response, "status_code", None)
        logger.warning("Slack post failed: %s (status: %s)",
                       type(exc).__name__, status)
        return False


def notify_once(entry, key, text):
    """Send a notification once per version (dedup via state)."""
    if key in entry.get("notifications", {}):
        return False
    if notify(text):
        entry.setdefault("notifications", {})[key] = now_iso()
        return True
    return False


def _deliver_or_queue(entry, key, text):
    """Deliver a notification, or queue it for retry on a later run.

    Used at terminal transitions (test failure, completion): the status
    change stands regardless — tests are not rerun — but an undelivered
    notification is retried by ``_retry_pending_notifications`` instead
    of being silently lost.
    """
    if notify_once(entry, key, text):
        entry["pending_notification"] = None
        return True
    if key in entry.get("notifications", {}):
        return False  # already delivered earlier
    entry["pending_notification"] = {"key": key, "text": text}
    return False


def _retry_pending_notifications(state):
    """Retry notifications that failed to deliver in earlier runs.

    Terminal versions are skipped by normal advancement, so their
    pending deliveries are retried here rather than in advance_version.
    A delivered ``success`` handover completes the version (DONE) in the
    same update; a delivered ``test_failed`` message leaves the already
    terminal FAILED status untouched.
    """
    for entry in state.get("versions", {}).values():
        pend = entry.get("pending_notification")
        if not pend:
            continue
        if notify(pend["text"]):
            entry.setdefault("notifications", {})[pend["key"]] = now_iso()
            entry["pending_notification"] = None
            if pend["key"] == "success" and entry.get("status") == PUBLISHING:
                entry["status"] = DONE
                record_event(entry, "published → DONE (handover delivered)")
            else:
                record_event(entry, "pending notification delivered")


# ---------------------------------------------------------------------------
# Reconcile one version
# ---------------------------------------------------------------------------

def advance_version(entry, execute, poll_interval, ci_timeout):
    """Drive one tracked version as far as it can go in this run.

    Artifact-phase versions get one validation per run; once artifacts
    validate, the whole testing→publishing chain runs serially in this
    same run, waiting for CI jobs in between. A CI wait that times out
    simply resumes on the next run.
    """
    version = entry["version"]
    status = entry["status"]

    if status in _TERMINAL_STATUSES:
        return

    # Durable records: stateless runs derive what must survive the
    # ephemeral pod from records outside it — the deadline handover
    # from its Jira marker comment (still posted on the tracking
    # ticket), terminal test failure from the TEST FAILED comment on
    # the release PR (checked in the testing phase below), and upload
    # progress from the S3 results object itself (checked in the
    # publishing phase). Without readable ticket comments, do not act.
    comments = jira_client.get_issue_comments(entry.get("ushift_key") or "")
    if comments is None:
        logger.warning("%s: tracking-ticket comments unreadable; "
                       "retrying on the next run", version)
        return
    if has_deadline_handover([c.get("body", "") for c in comments]):
        if entry["status"] != NEEDS_HUMAN:
            entry["status"] = NEEDS_HUMAN
            record_event(entry, "durable record: deadline handed over "
                                "(Jira marker)")
        return

    # --- Artifact phase ----------------------------------------------------
    if status in (AWAITING_BUILDS, ARTIFACTS_FAILED):
        out = run_validation(version)
        entry["last_validation"] = {
            "vpn_ok": (out or {}).get("vpn_ok"),
            "build_found": (out or {}).get("build_found"),
            "build_nvr": (out or {}).get("build_nvr"),
            "shipment_found": (out or {}).get("shipment_found"),
            "failing": failing_checks(out),
        }
        outcome = classify_validation(out)
        logger.info("%s: artifacts %s", version, outcome)

        # The deadline is judged on a fresh check: a deadline-day run
        # with artifacts that landed overnight proceeds with testing
        # rather than handing over on stale information.
        deadline = deadline_for(entry["created"], version,
                                entry.get("due_date"))
        deadline_reached = datetime.now(_DEADLINE_TZ) >= deadline

        if outcome == "ready":
            entry["status"] = TESTING
            record_event(entry, "artifacts validated → TESTING")
            # fall through to the testing phase below
        elif deadline_reached and outcome == "inconclusive":
            # Infrastructure failure (VPN, degraded lookups) at the
            # deadline stays retryable: handing over on it would exclude
            # the version on a connectivity problem the next run may not
            # have. Only a confirmed blocker escalates.
            logger.warning("%s: validation inconclusive at deadline; "
                           "retrying on the next run", version)
            return
        elif deadline_reached:
            # not ready (or broken) at the deadline — hand over, with the
            # diagnosis drawn from the validation we just ran. The Jira
            # marker is the durable record; Slack delivery on top of it
            # is retried by the pending-notification sweep.
            handover = (
                f"MicroShift {version}: builds are still not available "
                f"(deadline {deadline:%A %Y-%m-%d %H:%M %Z} reached).\n"
                f"Diagnosis: {diagnose(entry)}.\n"
                f"Tracking: {entry['ushift_key']}"
                + (f" / {entry['art_key']}" if entry.get("art_key") else "")
                + ". Please take action — pipeline will not act further.")
            if not execute:
                # Plan-only runs must not write to Jira: the marker is a
                # mutating, externally-visible action like any other.
                logger.info("%s: deadline reached; would hand over "
                            "(plan only): %s", version, handover)
                return
            if not post_marker(entry, _DEADLINE_MARKER, handover):
                # The durable record could not be written (e.g. the Jira
                # account cannot comment on the tracking ticket). Stalling
                # here would hide a breached deadline from everyone, so
                # deliver the handover anyway and warn that a stateless
                # run may repeat it.
                logger.warning("%s: deadline handover not recorded on the "
                               "tracking ticket; delivering it anyway — "
                               "later runs may repeat it until the record "
                               "can be written", version)
            _deliver_or_queue(entry, "deadline", handover)
            entry["status"] = NEEDS_HUMAN
            record_event(entry, "deadline breached → NEEDS_HUMAN")
            return
        elif outcome == "failed":
            entry["status"] = ARTIFACTS_FAILED
            record_event(entry, "artifacts failed: " + ", ".join(failing_checks(out)))
            notify_once(
                entry, "artifacts_failed",
                f"MicroShift {version}: ART builds exist but failed validation: "
                + ", ".join(failing_checks(out))
                + f". Tracking: {entry['ushift_key']}. "
                  "Pipeline keeps polling; a fixed rebuild will be picked up."
            )
            return
        else:  # not_ready / inconclusive — wait for the next run
            return

    # --- Testing phase -----------------------------------------------------
    if entry["status"] == TESTING:
        if not entry.get("pr_created"):
            rc, pre = run_ci("preflight", version, execute)
            if rc != 0:
                if _preflight_cache_miss(pre):
                    # The cache jobs run on the release-testing PR, so the
                    # PR must exist before they can be retriggered. With
                    # more than one tag the cached brew-rpms.tar can be
                    # stale: refresh-cache runs manage_build_cache.sh
                    # 'dellast' for both arches (deleting the stale entry
                    # the 'last' marker points at, repointing it to this
                    # version's build) and posts the /test cache comments
                    # — the same procedure a human follows. Testing
                    # resumes on the next run.
                    rc2, out = run_ci("create-pr", version, execute)
                    if rc2 == 0 and (out or {}).get("status") == "completed":
                        # The release already finished: do not refresh a
                        # cache on a closed PR or restart anything.
                        entry["status"] = DONE
                        record_event(entry, "already completed (durable "
                                     "record: "
                                     + (out or {}).get("pr", {}).get(
                                         "url", "closed PR") + ")")
                        return
                    pr_url = ((out or {}).get("url")
                              or (out or {}).get("pr", {}).get("url"))
                    if pr_url:
                        entry["pr_url"] = pr_url
                        # Note: pr_created stays unset — the PR exists, but
                        # the test jobs were not submitted (only the cache
                        # jobs were retriggered). The next run re-enters
                        # preflight with the fresh cache, reuses this PR
                        # ("exists") and triggers the tests then.
                        record_event(entry, f"release-testing PR: {pr_url}")
                        rc3, _ = run_ci("refresh-cache", version, execute)
                        if rc3 == 0:
                            record_event(entry, "cache refresh triggered; "
                                         "testing resumes on the next run")
                            notify_once(
                                entry, "cache_refresh",
                                f"MicroShift {version}: RPMs not in the S3 "
                                f"build cache — cache jobs retriggered on "
                                f"{pr_url}. Testing will be reattempted on "
                                "the next run.")
                        else:
                            record_event(entry, "cache refresh failed")
                            notify_once(
                                entry, "error_cache_refresh",
                                f"MicroShift {version}: refreshing the "
                                f"stale S3 build cache failed. PR: {pr_url}. "
                                "The pipeline will retry on the next run — "
                                "someone may want to take a look.")
                    else:
                        if execute:
                            notify_once(
                                entry, "error_create_pr",
                                f"MicroShift {version}: creating the "
                                "release-testing PR failed. Tracking: "
                                f"{entry['ushift_key']}. The pipeline will "
                                "retry on the next run — someone may want "
                                "to take a look.")
                        logger.warning("%s: create-pr did not produce a PR",
                                       version)
                    return
                # Log the failing checks for diagnosis: the preflight
                # JSON carries the specific reason but is otherwise
                # discarded by the executor.
                for check in (pre or {}).get("checks", []):
                    if isinstance(check, dict) and check.get("status") == "FAIL":
                        logger.warning("%s: preflight %s FAILED: %s", version,
                                       check.get("check", "?"),
                                       check.get("reason", "?"))
                notify_once(
                    entry, "preflight_blocked",
                    f"MicroShift {version}: release-testing preflight failed — "
                    "check gh/aws/gsutil credentials and the S3 RPM cache. "
                    "Pipeline will retry."
                )
                return
            rc, out = run_ci("create-pr", version, execute)
            # A fresh create reports {"status": "created", "url": ...}; an
            # already-existing PR reports {"status": "exists", "pr": {url}}.
            # The latter must be treated as success, or a run that lost its
            # state (e.g. an ephemeral Prow pod) would loop on create-pr.
            if rc == 0 and (out or {}).get("status") == "completed":
                # Durable completion record: a closed PR carrying the
                # completion comment. A stateless run that rediscovers the
                # Jira ticket must not recreate the PR and resubmit tests
                # for an already-completed release.
                entry["status"] = DONE
                record_event(entry, "already completed (durable record: "
                             + (out or {}).get("pr", {}).get("url", "closed PR") + ")")
                return
            pr_url = ((out or {}).get("url")
                      or (out or {}).get("pr", {}).get("url"))
            if rc != 0 or not pr_url:
                if execute:
                    notify_once(
                        entry, "error_create_pr",
                        f"MicroShift {version}: creating the release-testing "
                        f"PR failed. Tracking: {entry['ushift_key']}. "
                        "The pipeline will retry on the next run — someone "
                        "may want to take a look.")
                # A dry-run plan carries no URL; nothing was created yet.
                logger.warning("%s: create-pr did not produce a PR", version)
                return
            entry["pr_url"] = pr_url
            record_event(entry, f"release-testing PR: {entry['pr_url']}")

            # Recover the prior job-attempt state before triggering: a
            # stateless run that finds an existing PR must not re-submit
            # jobs that already ran — retrying confirmed failures is a
            # human decision, not the pipeline's.
            rc, pre_status = run_ci("status", version, execute)
            failure_record = (pre_status or {}).get("failure_record")
            if failure_record:
                # Durable terminal record: a TEST FAILED comment on the
                # PR means a previous run declared failure after the
                # retry — neither retrigger nor re-notify.
                entry["status"] = FAILED
                record_event(entry, "durable record: test failed "
                                    "(PR marker comment)")
                return
            if failure_record is None:
                # The record could not be read (or the status call
                # failed): an unknown terminal state must not be acted
                # on — triggering here could resubmit a failed release.
                logger.warning("%s: could not read the PR's failure "
                               "record; retrying on the next run", version)
                return
            prior_builds = any(
                isinstance(j, dict) and j.get("build_id")
                for j in (pre_status or {}).get("jobs") or [])
            if prior_builds:
                # Submit only jobs confirmed as unstarted; running,
                # completed and failed jobs are left untouched —
                # retrying confirmed failures is a human decision.
                unstarted = [
                    j.get("short_name")
                    for j in (pre_status or {}).get("jobs") or []
                    if isinstance(j, dict) and j.get("status") == "--"]
                if unstarted:
                    logger.info("%s: submitting unstarted jobs on the "
                                "existing PR: %s", version,
                                ", ".join(unstarted))
                    rc, trig = run_ci("trigger", version, execute,
                                      jobs=unstarted)
                    if rc != 0:
                        if execute:
                            notify_once(
                                entry, "error_trigger",
                                f"MicroShift {version}: triggering the "
                                f"release tests failed on {entry['pr_url']}. "
                                "The pipeline will retry on the next run — "
                                "someone may want to take a look.")
                        logger.warning("%s: trigger failed", version)
                        return
                else:
                    logger.info("%s: existing PR already has job attempts; "
                                "not retriggering", version)
                entry["pr_created"] = True
            else:
                rc, trig = run_ci("trigger", version, execute)
                if rc != 0:
                    # The /test comments failed: the jobs were never
                    # submitted. Keep the submission pending (pr_created
                    # unset) so the next run reuses the existing PR
                    # ("exists") and triggers again, instead of waiting
                    # on jobs that never started.
                    if execute:
                        notify_once(
                            entry, "error_trigger",
                            f"MicroShift {version}: triggering the release "
                            f"tests failed on {entry['pr_url']}. The "
                            "pipeline will retry on the next run — "
                            "someone may want to take a look.")
                    logger.warning("%s: trigger failed", version)
                    return
                # Success: the jobs were submitted, or CI confirmed that
                # no submission was needed (the "skip" case).
                entry["pr_created"] = True
            if not execute:
                return  # jobs were only planned; wait for a real run

        # CI-wait budget for this run; an exhausted budget resumes on the
        # next run (state is re-derived from Prow).
        ci_deadline = time.monotonic() + ci_timeout

        # Wait for the jobs, then validate scenarios. A first-attempt
        # failure is not terminal (the CI rebase-bot retries failed
        # jobs); a failure that persists after the retry is, and is
        # posted for the team to debug.
        rc, status_json = run_ci("status", version, execute)
        if rc != 0 or not job_statuses_all_terminal(status_json):
            if not execute:
                logger.info("%s: CI jobs not all terminal "
                            "(dry-run: not waiting)", version)
                return
            status_json = wait_for_ci(version, poll_interval,
                                      ci_deadline - time.monotonic())
            if status_json is _QUERY_FAILED:
                # Not a slow CI run: the status lookup itself failed
                # repeatedly (credentials, GCS). Say so, rather than
                # blaming jobs that may well have finished.
                notify_once(
                    entry, "error_ci_status_query",
                    f"MicroShift {version}: could not read CI job status "
                    f"(PR: {entry['pr_url']}) — check the gh/GCS "
                    "credentials. Resuming on the next run.")
                logger.warning("%s: CI status unreadable; resuming on the "
                               "next run", version)
                return
            if status_json is None:
                notify_once(
                    entry, "error_ci_budget",
                    f"MicroShift {version}: CI jobs did not finish within "
                    f"the {ci_timeout // 3600}h wait budget "
                    f"(PR: {entry['pr_url']}). Resuming on the next run — "
                    "someone may want to take a look at the jobs.")
                logger.warning("%s: CI wait budget exhausted; "
                               "resuming on the next run", version)
                return

        # Publishing requires every required job to have succeeded: an
        # aborted or errored job is skipped by scenario validation and
        # must not be published over. The terminal check above only
        # stopped polling; this is the decision to publish. A job whose
        # status is ERROR without a build ID is an unresolved lookup
        # (GCS glitch), not a confirmed failure — retry it next run.
        jobs = [j for j in (status_json or {}).get("jobs") or []
                if isinstance(j, dict)]
        unresolved = [j.get("short_name") or "?"
                      for j in jobs
                      if not j.get("build_id") and j.get("status") == "ERROR"]
        if unresolved:
            logger.warning("%s: job status unresolved (no build for %s); "
                           "retrying on the next run", version,
                           ", ".join(unresolved))
            return
        unsuccessful = [
            j.get("short_name") or j.get("job") or "?"
            for j in jobs if j.get("status") != "SUCCESS"
        ]
        if unsuccessful:
            # The CI doctor (rebase-bot) automatically retries failed
            # jobs on open PRs once daily, so a first-attempt failure is
            # not terminal: notify that it will be reattempted and wait.
            # The retry ledger is the job's build-attempt count in GCS.
            unretried = unretried_failed_jobs(jobs)
            if unretried:
                notify_once(
                    entry, "test_failed_first_attempt",
                    f"MicroShift {version}: release testing failed on "
                    f"first attempt.\nFailed: {', '.join(unsuccessful)} "
                    f"did not succeed.\nPR: {entry['pr_url']}. "
                    "The failed jobs will be reattempted (the CI "
                    "rebase-bot retries failed runs); the pipeline "
                    "re-checks on the next run.")
                record_event(entry, "jobs failed (first attempt): "
                             + ", ".join(unsuccessful)
                             + " — awaiting automatic retry")
                return
            msg = (f"MicroShift {version}: release testing failed."
                   f"\nFailed: {', '.join(unsuccessful)} did not succeed "
                   "after retry."
                   f"\nPR: {entry['pr_url']}. Tracking: {entry['ushift_key']}. "
                   "Please debug — pipeline will not act further.")
            rc, _ = run_ci("record-failure", version, execute,
                           message=(f"MicroShift {version}: "
                                    f"{', '.join(unsuccessful)} did not "
                                    "succeed after retry. Tracking: "
                                    f"{entry['ushift_key']}."))
            if rc != 0:
                logger.warning("%s: failure record could not be posted "
                               "on the PR; retrying on the next run",
                               version)
                return
            _deliver_or_queue(entry, "test_failed", msg)
            entry["status"] = FAILED
            record_event(entry, "jobs not successful after retry → FAILED: "
                         + ", ".join(unsuccessful))
            return

        rc, scen = run_ci("scenarios", version, execute)
        if rc == 0:
            # A job whose results could not be retrieved (status error)
            # or parsed zero scenarios (total 0) is unavailable, not a
            # confirmed pass — retry validation next run without
            # retriggering CI.
            retrieval_errors = [
                j.get("job", "?")
                for j in (scen or {}).get("jobs") or []
                if isinstance(j, dict)
                and (j.get("status") == "error" or not j.get("total"))]
            if retrieval_errors:
                # Results could not be retrieved for these jobs: not a
                # confirmed pass — retry validation next run without
                # retriggering CI.
                logger.warning("%s: scenario results unavailable for %s; "
                               "retrying on the next run", version,
                               ", ".join(retrieval_errors))
                return
            entry["status"] = PUBLISHING
            record_event(entry, "scenarios passed → PUBLISHING")
            # fall through to the publishing phase below
        else:
            details = scenario_failure_details(scen)
            summary = (scen or {}).get("message", "scenario validation failed")
            msg = (f"MicroShift {version}: release testing failed."
                   + (f"\nFailed: {details}." if details else f" ({summary})")
                   + f"\nPR: {entry['pr_url']}. Tracking: {entry['ushift_key']}. "
                   "Please debug — pipeline will not act further.")
            rc, _ = run_ci("record-failure", version, execute,
                           message=(f"Scenario validation failed for "
                                    f"{version}: {details or summary}. "
                                    f"Tracking: {entry['ushift_key']}."))
            if rc != 0:
                logger.warning("%s: failure record could not be posted "
                               "on the PR; retrying on the next run",
                               version)
                return
            _deliver_or_queue(entry, "test_failed", msg)
            entry["status"] = FAILED
            record_event(entry, f"test failure → FAILED ({summary})"
                                   + (f" — {details}" if details else ""))
            return

    # --- Publishing phase ---------------------------------------------------
    if entry["status"] == PUBLISHING:
        # download/upload/complete, then the handoff notification asking
        # for the errata REL_PREP move and the docs docs_approved label —
        # both human actions by design (Errata enforces its own entry
        # criteria; docs owns the label). The upload is durably recorded
        # by the S3 object itself, so a stateless completion retry does
        # not repeat it; DONE is only reached once the PR completion
        # succeeded.
        if not entry.get("upload_done"):
            # The S3 object is the durable upload record: a stateless
            # run that finds it already present skips the multi-GB
            # re-download and re-upload entirely.
            rc, chk = run_ci("check-upload", version, execute=False)
            if rc != 0:
                # The lookup failed, so whether the archive is already
                # in S3 is unknown: retry next run rather than repeating
                # a multi-GB download and upload on a guess.
                logger.warning("%s: could not determine whether the "
                               "results are already uploaded; retrying "
                               "on the next run", version)
                return
            if (chk or {}).get("exists"):
                entry["s3_url"] = ((chk or {}).get("url")
                                   or entry.get("s3_url"))
                entry["upload_done"] = True
                record_event(entry, "durable record: results uploaded "
                             f"(S3 object present: {entry['s3_url']})")
            else:
                rc, dl = run_ci("download", version, execute)
                dl_status = (dl or {}).get("status")
                if rc != 0 or (execute and dl_status != "completed"):
                    # A 'partial' download exits 0 but must not be
                    # uploaded: only a fully successful attempt proceeds.
                    # Each retry starts from a clean download directory
                    # (cmd_download), so the archive holds only that
                    # attempt's files.
                    notify_once(
                        entry, "error_download",
                        f"MicroShift {version}: downloading the CI "
                        f"artifacts failed (PR: {entry['pr_url']}"
                        + (f", status: {dl_status}" if dl_status else "")
                        + "). The pipeline will retry on the next run — "
                        "someone may want to take a look.")
                    logger.warning("%s: artifact download failed "
                                   "(status: %s)", version, dl_status)
                    return
                rc, up = run_ci("upload", version, execute)
                if rc != 0:
                    notify_once(
                        entry, "error_upload",
                        f"MicroShift {version}: uploading results to S3 "
                        f"failed (PR: {entry['pr_url']}). The pipeline "
                        "will retry on the next run — someone may want "
                        "to take a look.")
                    logger.warning("%s: S3 upload failed", version)
                    return
                entry["s3_url"] = (up or {}).get("public_url")
                if execute:
                    entry["upload_done"] = True
                record_event(entry, f"results uploaded "
                             f"(s3: {entry['s3_url']})")
        rc, comp = run_ci("complete", version, execute)
        if rc != 0:
            if execute:
                notify_once(
                    entry, "error_complete",
                    f"MicroShift {version}: closing the release-testing PR "
                    f"failed ({entry['pr_url']}). The pipeline will retry "
                    "on the next run — someone may want to take a look.")
            logger.warning("%s: PR completion failed", version)
            return
        success_msg = (
            f"MicroShift {version}: release testing passed. "
            f"Results: {entry['s3_url']}. PR: {entry['pr_url']}. "
            f"Tracking: {entry['ushift_key']}.\n"
            "Next steps: please move the RPM advisory to REL_PREP. "
            "cc docs team: please add the docs_approved label to the "
            "release ticket."
        )
        if not notify(success_msg):
            # The completion itself succeeded (idempotent on retry), but
            # the handoff was not delivered: stay in PUBLISHING so the
            # next run redelivers without repeating the upload.
            entry["pending_notification"] = {"key": "success",
                                             "text": success_msg}
            logger.warning("%s: success handover not delivered; "
                           "retrying on the next run", version)
            return
        entry["pending_notification"] = None
        entry["status"] = DONE
        record_event(entry, f"published → DONE (s3: {entry['s3_url']})")


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_run(args):
    global _DELIVER_NOTIFICATIONS
    _DELIVER_NOTIFICATIONS = args.execute

    since = args.since
    if since:
        try:
            # Canonicalize: a valid calendar date only — invalid input
            # must fail here, not as a confusing Jira search error.
            since = date.fromisoformat(since).isoformat()
        except ValueError:
            raise ValueError(f"Invalid --since date: {args.since!r} "
                             "(expected YYYY-MM-DD)")
    else:
        since = default_since(date.today()).isoformat()
    # Acquire the run lock before loading state: a run that loads before
    # locking can reconcile from stale state and clobber a concurrent
    # run's saved changes.
    lock = _acquire_lock(args.state_file)
    state = load_state(args.state_file)

    if args.execute:
        # Retry pending notifications (and persist the results) before
        # discovery: a discovery failure must not lose the delivery.
        _retry_pending_notifications(state)
        save_state(state, args.state_file)

    try:
        tickets = discover_tickets(since)
    except RuntimeError as exc:
        state["run_errors"]["last"] = f"{now_iso()}: {exc}"
        _heartbeat_run_error(state, args.execute)
        if args.execute:
            save_state(state, args.state_file)
        logger.error("%s", exc)
        sys.exit(1)

    added = 0
    for ticket in tickets:
        existing = state["versions"].get(ticket["version"])
        if existing:
            # Backfill fields discovered later (e.g. ART link on a re-run).
            for field in ("ushift_key", "art_key", "created", "due_date"):
                if not existing.get(field) and ticket.get(field):
                    existing[field] = ticket[field]
            continue
        state["versions"][ticket["version"]] = new_entry(ticket)
        added += 1
        logger.info("Tracking %s (%s)", ticket["version"], ticket["ushift_key"])

    advanced = 0
    active = active_versions(state)
    workers = worker_count(args.max_workers, len(active))
    submitted_now = set()

    def _advance(entry):
        """Advance one version (in a worker thread); True if it moved."""
        before = entry["status"]
        before_pr = bool(entry.get("pr_created"))
        advance_version(entry, args.execute,
                        args.ci_poll_interval, args.ci_timeout)
        entry["last_checked"] = now_iso()
        if not before_pr and entry.get("pr_created"):
            submitted_now.add(entry["version"])
        return entry["status"] != before

    # Concurrent script invocations share one lazily-created venv: make
    # sure it exists before the pool starts; if setup cannot be
    # verified, fall back to serial advancement rather than letting
    # dependency setup race.
    if active and workers > 1:
        if not _warm_script_venv():
            workers = 1

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_advance, entry): version
                   for version, entry in active}
        for future in as_completed(futures):
            version = futures[future]
            try:
                if future.result():
                    advanced += 1
            except Exception:  # one version must not kill the run
                logger.exception("advance failed for %s", version)

    _notify_run_summary(active, submitted_now)

    if args.execute:
        # Retry notifications that earlier runs failed to deliver
        # (terminal versions are skipped by normal advancement).
        _retry_pending_notifications(state)
        save_state(state, args.state_file)
    else:
        # Plan-only runs must not commit authoritative checkpoints: a
        # dry run must never mark a version NEEDS_HUMAN / FAILED / DONE
        # and thereby block a later --execute run from processing it.
        # Planned transitions stay in memory only.
        logger.info("dry run: state not saved")
    lock.close()

    summary = {
        "since": since,
        "discovered": len(tickets),
        "newly_tracked": added,
        "tracked": len(state["versions"]),
        "advanced": advanced,
        "execute": args.execute,
    }
    if args.json_output:
        print(json.dumps(summary, indent=2))
    else:
        mode = "EXECUTE" if args.execute else "dry-run (plan only)"
        print(f"[{mode}] window since {since}: {summary['discovered']} ticket(s), "
              f"{added} new, {advanced} advanced; "
              f"{len(state['versions'])} tracked total")


def _heartbeat_run_error(state, execute):
    """Notify run-level failures at most once per day (a dead job should be
    visible the same day — with a sparse schedule, silence is ambiguous)."""
    today = date.today().isoformat()
    if state["run_errors"].get("last_notified_date") == today:
        return
    if notify(f"zstream executor run error: "
              f"{state['run_errors'].get('last', 'unknown')}"):
        state["run_errors"]["last_notified_date"] = today


def _notify_run_summary(active, submitted_now=None):
    """Post a summary when versions are still pending.

    The summary answers "what happened this run" at a glance: which
    versions had their testing submitted *this run*, which are still
    waiting on earlier submissions (CI running or wait budget
    exhausted), which are pending and why, and that pending versions
    are reattempted on the next run. Posted on every run with pending
    versions — twice daily under the Mon-Thu 09:00/15:00 IST schedule,
    where the afternoon post doubles as a status update.
    """
    submitted_now = submitted_now or set()
    triggered, pending = [], []
    for version, entry in active:
        if entry.get("pending_notification"):
            pending.append(f"{version} — notification delivery pending")
        elif entry["status"] == PUBLISHING:
            pending.append(f"{version} — publishing "
                           "(upload/completion in progress)")
        elif entry.get("pr_created"):
            if version in submitted_now:
                triggered.append(f"{version} ({entry.get('pr_url')})")
            else:
                pending.append(f"{version} — tests submitted earlier, "
                               "awaiting CI results")
        elif entry["status"] == TESTING:
            pending.append(f"{version} — release-testing not yet started "
                           "(preflight, cache or /test trigger issue)")
        elif entry["status"] in (AWAITING_BUILDS, ARTIFACTS_FAILED):
            pending.append(f"{version} — {diagnose(entry)}")
    if not pending:
        return
    now = datetime.now(_DEADLINE_TZ)
    lines = [f"MicroShift z-stream executor run summary "
             f"({now:%Y-%m-%d %H:%M} IST):"]
    if triggered:
        lines.append("Triggered: " + ", ".join(triggered))
    lines.append("Pending: " + "; ".join(pending))
    lines.append("Pending versions are reattempted on the next run.")
    notify("\n".join(lines))


def cmd_status(args):
    state = load_state(args.state_file)
    if args.json_output:
        print(json.dumps(state, indent=2, sort_keys=True))
        return
    versions = state.get("versions", {})
    if not versions:
        print("No versions tracked yet.")
        return
    print(f"{'VERSION':<12} {'STATUS':<18} {'TICKET':<14} NOTES")
    for version in sorted(versions):
        e = versions[version]
        notes = []
        if e.get("pr_url"):
            notes.append("PR " + e["pr_url"].rsplit("/", 1)[-1])
        if e.get("s3_url"):
            notes.append("results uploaded")
        if e.get("notifications"):
            notes.append("notified: " + ", ".join(sorted(e["notifications"])))
        print(f"{version:<12} {e['status']:<18} "
              f"{e.get('ushift_key') or '?':<14} {'; '.join(notes)}")


def main():
    parser = argparse.ArgumentParser(
        description="MicroShift z-stream release executor (pipeline part 2)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Reconcile: discover, poll, advance")
    p_run.add_argument("--since", metavar="YYYY-MM-DD",
                       help="Discovery window start "
                            "(default: most recent Friday)")
    p_run.add_argument("--execute", action="store_true",
                       help="Execute mutating actions (default: plan only)")
    p_run.add_argument("--state-file", default=str(DEFAULT_STATE_FILE))
    p_run.add_argument("--ci-poll-interval", type=int, default=1200,
                       metavar="SEC",
                       help="Seconds between CI status polls while waiting "
                            "(default: 1200 = 20m)")
    p_run.add_argument("--ci-timeout", type=int, default=14400,
                       metavar="SEC",
                       help="CI-wait budget per version per run; an "
                            "exhausted budget resumes on the next run "
                            "(default: 14400 = 4h)")
    p_run.add_argument("--max-workers", type=int, default=0, metavar="N",
                       help="Workers for concurrent version advancement; "
                            "each version's chain is still sequential. "
                            "0 = auto: one worker per active version, "
                            "capped at 8 (default); 1 = serial")
    p_run.add_argument("--json", action="store_true", dest="json_output")

    p_status = sub.add_parser("status", help="Show tracked versions and state")
    p_status.add_argument("--state-file", default=str(DEFAULT_STATE_FILE))
    p_status.add_argument("--json", action="store_true", dest="json_output")

    args = parser.parse_args()
    if args.command == "run":
        if args.ci_poll_interval < 0:
            parser.error("--ci-poll-interval must be zero or positive")
        cmd_run(args)
    else:
        cmd_status(args)


if __name__ == "__main__":
    main()
