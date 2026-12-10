#!/usr/bin/env python3
"""Prow CI release testing workflow for MicroShift.

Manages the lifecycle of release testing PRs: create PR, trigger CI jobs,
check status, download artifacts. Supports 4.21+ only.

Usage: prow_testing.py <action> <version> [options]
"""

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile

import requests

from lib import brew, git_ops, prow

logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger(__name__)


def _require_pr(version_info):
    """Find the release testing PR or exit with an error."""
    pr = prow.find_release_testing_pr(version_info["pr_title"])
    if pr is None:
        print(json.dumps({
            "action": "error",
            "message": (
                f"No release testing PR found for {version_info['version']}. "
                f"Run 'create-pr' to create one first."
            ),
        }))
        sys.exit(1)
    if isinstance(pr, list):
        print(json.dumps({
            "action": "error",
            "message": "Multiple matching PRs found.",
            "prs": pr,
        }))
        sys.exit(1)
    return pr


def _require_job_listing(action, pr_number):
    """List the PR's GCS jobs, or exit with an error.

    A failed listing must never read as "no jobs have run": callers use
    it to decide whether to submit jobs, and an empty-looking failure
    would resubmit jobs that are already running.
    """
    gcs_jobs = prow.list_pr_jobs(pr_number)
    if gcs_jobs is None:
        print(json.dumps({
            "action": action,
            "status": "error",
            "message": (f"Could not list CI jobs for PR #{pr_number} "
                        "(GCS listing failed); retry later."),
        }))
        sys.exit(1)
    return gcs_jobs


def _format_status_table(version_info, pr, statuses):
    """Format job statuses as a human-readable table."""
    lines = [
        f"Release Testing CI Status for {version_info['version']}",
        f"PR: #{pr['number']} ({pr['url']})",
        "",
    ]

    col_job = max(len(s["short_name"]) for s in statuses)
    col_job = max(col_job, len("Job"))
    status_icons = {
        "SUCCESS": "✅",
        "FAILURE": "❌",
        "ABORTED": "❌",
        "PENDING": "\U0001f7e0",
    }
    col_status = 9

    header = f"{'Job':<{col_job}} | {'Status':<{col_status}} | Prow URL"
    sep = f"{'-' * col_job}-|-{'-' * col_status}-|{'-' * 50}"
    lines.append(header)
    lines.append(sep)

    for s in statuses:
        url_display = s["url"] if s["url"] else "(not started)"
        icon = status_icons.get(s["status"], "")
        display = f"{icon} {s['status']}" if icon else s["status"]
        lines.append(f"{s['short_name']:<{col_job}} | {display:<{col_status}} | {url_display}")

    lines.append("")

    counts = {}
    for s in statuses:
        counts[s["status"]] = counts.get(s["status"], 0) + 1
    summary_parts = [
        f"{v} {status_icons.get(k, '')} {k}".strip() for k, v in counts.items()
    ]
    lines.append(f"Summary: {', '.join(summary_parts)}")

    if counts.get("SUCCESS", 0) == len(statuses):
        lines.append("")
        lines.append(
            "All CI jobs passed. Run 'download' to download artifacts."
        )

    return "\n".join(lines)


_BUILD_CACHE_ARCHES = ["x86_64", "aarch64"]


def _check_s3_rpms(v):
    """Check if RPMs exist in the S3 build cache for the target version."""
    if not shutil.which("aws"):
        return {
            "check": "s3_rpms",
            "status": "FAIL",
            "reason": "aws CLI not found. Install and configure AWS CLI.",
        }

    minor = v["minor"]
    version = v["version"]

    failures = []
    details = []
    tar_path_for_version_check = None

    for arch in _BUILD_CACHE_ARCHES:
        base = f"{prow.S3_BUILD_CACHE}/release-{minor}/{arch}"

        last_result = subprocess.run(
            ["aws", "s3", "cp", f"{base}/last", "-"],
            capture_output=True, text=True,
        )
        if last_result.returncode != 0 or not last_result.stdout.strip():
            failures.append(f"{arch}: 'last' marker not found at {base}/last")
            continue

        date = last_result.stdout.strip()
        tar_path = f"{base}/{date}/brew-rpms.tar"

        ls_result = subprocess.run(
            ["aws", "s3", "ls", tar_path],
            capture_output=True, text=True,
        )
        if ls_result.returncode != 0 or not ls_result.stdout.strip():
            failures.append(f"{arch}: brew-rpms.tar not found at {tar_path}")
            continue

        details.append(f"{arch}: brew-rpms.tar found (date={date})")
        if tar_path_for_version_check is None:
            tar_path_for_version_check = tar_path

    if failures:
        return {
            "check": "s3_rpms",
            "status": "FAIL",
            "reason": f"Build cache check failed for {len(failures)} arch(es)",
            "details": failures + details,
        }

    if tar_path_for_version_check:
        brew_version = version.replace("-", "~")
        try:
            proc = subprocess.Popen(
                f"aws s3 cp '{tar_path_for_version_check}' - 2>/dev/null"
                f" | tar tf - 2>/dev/null | grep -m1 '{brew_version}'",
                shell=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
            stdout, _ = proc.communicate(timeout=300)
            match = stdout.decode().strip()
        except subprocess.TimeoutExpired:
            if proc.poll() is None:
                proc.kill()
            match = None
        except OSError:
            match = None

        if match:
            details.append(f"Version match: found {brew_version} RPMs in tar")
        elif match is None:
            details.append(
                f"Version check timed out (tar is large) — "
                f"could not confirm {brew_version} RPMs"
            )
        else:
            return {
                "check": "s3_rpms",
                "status": "FAIL",
                "reason": (
                    f"brew-rpms.tar does not contain RPMs for {version} "
                    f"(searched for '{brew_version}')"
                ),
                "details": details,
            }

    return {
        "check": "s3_rpms",
        "status": "PASS",
        "reason": "brew-rpms.tar found in build cache for both arches",
        "details": details,
    }


def _check_gh_auth():
    """Check that the gh CLI is installed and can make API calls.

    Uses ``gh api /rate_limit`` rather than ``gh auth status``: the
    latter does not reliably pass with GitHub App installation tokens
    (the Prow pod's credential), while the former works with personal
    tokens, OAuth tokens and App tokens alike — and it verifies the
    thing that actually matters: the token can reach the GitHub API.
    """
    if not shutil.which("gh"):
        return {
            "check": "gh_auth",
            "status": "FAIL",
            "reason": "gh CLI not found. Install and authenticate the gh CLI.",
        }

    try:
        result = subprocess.run(
            ["gh", "api", "/rate_limit", "-q", ".resources.core.limit"],
            capture_output=True, text=True, timeout=30,
        )
    except subprocess.TimeoutExpired:
        return {
            "check": "gh_auth",
            "status": "FAIL",
            "reason": "gh authentication check timed out after 30 seconds.",
        }
    if result.returncode != 0 or not result.stdout.strip():
        return {
            "check": "gh_auth",
            "status": "FAIL",
            "reason": "gh cannot authenticate to the GitHub API. "
                      "Run 'gh auth login' or set GH_TOKEN.",
        }

    return {
        "check": "gh_auth",
        "status": "PASS",
        "reason": "gh CLI can authenticate to the GitHub API",
    }


def _check_aws_auth():
    """Validate credentials using the AWS CLI's normal provider chain."""
    if not shutil.which("aws"):
        return {
            "check": "aws_auth",
            "status": "FAIL",
            "reason": "aws CLI not found. Install the AWS CLI.",
        }

    try:
        result = subprocess.run(
            ["aws", "sts", "get-caller-identity"],
            capture_output=True, text=True, timeout=30,
        )
    except subprocess.TimeoutExpired:
        return {
            "check": "aws_auth",
            "status": "FAIL",
            "reason": "AWS authentication check timed out after 30 seconds.",
        }
    if result.returncode != 0:
        return {
            "check": "aws_auth",
            "status": "FAIL",
            "reason": (
                "AWS authentication check failed. Check the AWS CLI credential "
                "configuration, selected profile and network access; run "
                "'aws sts get-caller-identity' to diagnose."
            ),
        }

    return {
        "check": "aws_auth",
        "status": "PASS",
        "reason": "AWS credentials valid",
    }


def _check_gsutil_auth():
    """Check that gsutil can read the public GCS bucket.

    Only needed later, by `download` — reported as WARN (not FAIL) so it
    doesn't block PR creation/triggering, but surfaces early enough that it
    can be fixed in parallel with the ~1-3h CI run instead of being
    discovered only after jobs finish. gcloud/gsutil reauth status lives
    entirely in the local credential store, not an env var, so this needs
    an actual call rather than a presence check.
    """
    if not shutil.which("gsutil"):
        return {
            "check": "gsutil_auth",
            "status": "WARN",
            "reason": "gsutil not found. Needed later for the 'download' step.",
        }

    # Hardcoded rather than derived from lib.prow's bucket constants: this
    # check must work regardless of which bucket those point at, since its
    # whole purpose is verifying anonymous-capable access to the known-public
    # bucket specifically.
    try:
        result = subprocess.run(
            ["gsutil", "ls", "gs://test-platform-results-public/"],
            capture_output=True, text=True, timeout=30,
        )
    except subprocess.TimeoutExpired:
        return {
            "check": "gsutil_auth",
            "status": "WARN",
            "reason": (
                "gsutil authentication check timed out after 30 seconds. "
                "Needed later for the 'download' step."
            ),
        }
    if result.returncode != 0:
        return {
            "check": "gsutil_auth",
            "status": "WARN",
            "reason": (
                "gsutil authentication check failed. Run 'gcloud auth login' "
                "interactively before the 'download' step."
            ),
        }

    return {
        "check": "gsutil_auth",
        "status": "PASS",
        "reason": "gsutil can access the public GCS bucket",
    }


_GCSWEB_BASE = "https://gcsweb-ci.apps.ci.l2s4.p1.openshiftapps.com/gcs/test-platform-results-public"
_SCENARIO_ROW_RE = re.compile(
    r'<tr class="(status-pass|status-fail|status-skip)">'
)
_SCENARIO_NAME_RE = re.compile(
    r'<a class="scenario-link"[^>]*>([^<]+)</a>'
)
_VERSION_BADGE_RE = re.compile(
    r'<span class="version-badge">([^<]+)</span>'
)


def _parse_scenarios(html):
    """Parse custom-link-tools.html and extract scenario results."""
    scenarios = []
    rows = html.split("<tr ")
    for row in rows:
        status_match = _SCENARIO_ROW_RE.search("<tr " + row)
        if not status_match:
            continue

        status_class = status_match.group(1)
        if status_class == "status-pass":
            status = "pass"
        elif status_class == "status-fail":
            status = "fail"
        else:
            status = "skip"

        name_match = _SCENARIO_NAME_RE.search(row)
        name = name_match.group(1) if name_match else "unknown"

        version_match = _VERSION_BADGE_RE.search(row)
        version = version_match.group(1) if version_match else "-"

        scenarios.append({"name": name, "status": status, "version": version})

    return scenarios


def _custom_link_url(pr_number, full_job_name, build_id, short_name):
    """Construct the custom-link-tools.html URL for a job."""
    return (
        f"{_GCSWEB_BASE}/{prow.GCS_PR_PREFIX}/{pr_number}/"
        f"{full_job_name}/{build_id}/artifacts/{short_name}/"
        "openshift-microshift-e2e-metal-tests/artifacts/custom-link-tools.html"
    )


def cmd_scenarios(args):
    """Validate scenarios in completed jobs: check for skips and version mismatches."""
    v = prow.parse_version(args.version)
    pr = _require_pr(v)
    pr_number = pr["number"]

    gcs_jobs = _require_job_listing("scenarios", pr_number)
    matched = prow.match_ci_jobs(gcs_jobs, v["minor"])
    statuses = prow.fetch_all_job_statuses(pr_number, matched, v["minor"])

    brew_version = v["version"].replace("-", "~")
    job_results = []
    has_version_mismatch = False

    for s in statuses:
        if s["status"] not in ("SUCCESS", "FAILURE") or not s.get("build_id"):
            continue

        short = s["short_name"]
        full = matched.get(short)
        if not full:
            continue

        url = _custom_link_url(pr_number, full, s["build_id"], short)

        try:
            resp = requests.get(url, timeout=30)
            if resp.status_code != 200:
                job_results.append({
                    "job": short,
                    "status": "error",
                    "reason": f"HTTP {resp.status_code} fetching custom-link-tools.html",
                })
                continue
        except requests.RequestException as e:
            job_results.append({
                "job": short,
                "status": "error",
                "reason": str(e),
            })
            continue

        scenarios = _parse_scenarios(resp.text)
        skipped = [sc for sc in scenarios if sc["status"] == "skip"]
        failed = [sc for sc in scenarios if sc["status"] == "fail"]
        mismatches = [
            sc for sc in scenarios
            if sc["version"] not in ("-", brew_version)
            and "nightly" not in sc["version"]
        ]

        versions_seen = [
            sc["version"] for sc in scenarios if sc["version"] != "-"
        ]
        if versions_seen:
            release_under_test = max(set(versions_seen), key=versions_seen.count)
        else:
            release_under_test = "-"

        job_entry = {
            "job": short,
            "release_under_test": release_under_test,
            "total": len(scenarios),
            "passed": sum(1 for sc in scenarios if sc["status"] == "pass"),
            "failed": len(failed),
            "skipped": len(skipped),
        }

        if skipped:
            job_entry["skipped_scenarios"] = [sc["name"] for sc in skipped]
        if failed:
            job_entry["failed_scenarios"] = [sc["name"] for sc in failed]
        if mismatches:
            has_version_mismatch = True
            job_entry["version_mismatches"] = [
                {"name": sc["name"], "version": sc["version"]}
                for sc in mismatches
            ]

        job_results.append(job_entry)

    has_failed = any(j.get("failed", 0) > 0 for j in job_results)
    has_wrong_release = any(
        j.get("release_under_test") not in ("-", brew_version)
        for j in job_results
    )

    if has_version_mismatch or has_failed or has_wrong_release:
        overall = "fail"
    else:
        overall = "pass"

    output = {
        "action": "scenarios",
        "status": overall,
        "version": v["version"],
        "jobs": job_results,
    }

    total_jobs = len(job_results)
    total_scenarios = sum(j.get("total", 0) for j in job_results)
    total_passed = sum(j.get("passed", 0) for j in job_results)
    total_failed = sum(j.get("failed", 0) for j in job_results)
    total_skipped = sum(j.get("skipped", 0) for j in job_results)

    parts = [f"{total_jobs} jobs, {total_scenarios} scenarios"]
    parts.append(f"{total_passed} passed")
    if total_failed:
        parts.append(f"{total_failed} failed")
    if total_skipped:
        parts.append(f"{total_skipped} skipped")

    errors = []
    if has_wrong_release:
        wrong = [
            f"{j['job']}={j['release_under_test']}"
            for j in job_results
            if j.get("release_under_test") not in ("-", brew_version)
        ]
        errors.append(f"release mismatch ({', '.join(wrong)})")
    if has_version_mismatch:
        errors.append("scenario version mismatch")

    summary = ", ".join(parts)
    if errors:
        summary += " — " + "; ".join(errors)

    output["message"] = summary

    print(json.dumps(output))

    if overall == "fail":
        sys.exit(1)


def cmd_preflight(args):
    """Run pre-flight checks before creating the release testing PR."""
    v = prow.parse_version(args.version)

    checks = []

    logger.info("Checking gh CLI authentication...")
    checks.append(_check_gh_auth())

    logger.info("Checking AWS credentials...")
    aws_auth = _check_aws_auth()
    checks.append(aws_auth)

    logger.info("Verifying RPMs exist in build cache...")
    if aws_auth["status"] == "PASS":
        checks.append(_check_s3_rpms(v))
    else:
        checks.append({
            "check": "s3_rpms",
            "status": "SKIP",
            "reason": "Build cache check skipped because AWS authentication failed.",
        })

    logger.info("Checking gsutil/gcloud authentication...")
    checks.append(_check_gsutil_auth())

    has_fail = any(c["status"] == "FAIL" for c in checks)
    has_warn = any(c["status"] == "WARN" for c in checks)

    if has_fail:
        overall = "fail"
    elif has_warn:
        overall = "warn"
    else:
        overall = "pass"

    output = {
        "action": "preflight",
        "status": overall,
        "version": v["version"],
        "checks": checks,
    }

    if has_fail:
        output["message"] = "Pre-flight checks failed. Fix issues before creating PR."
    elif has_warn:
        output["message"] = "Pre-flight checks passed with warnings. Review before proceeding."
    else:
        output["message"] = "All pre-flight checks passed. Ready to create PR."

    print(json.dumps(output))

    if has_fail:
        sys.exit(1)


def _completion_comment_body(version):
    """The durable completion marker comment for a release version."""
    return (f"Automated release testing for {version} completed. "
            "Artifacts uploaded to S3.")


def _pr_comments(pr_number):
    """Fetch a PR's comments via the REST API, GraphQL-shaped.

    REST reports GitHub App actors with their ``[bot]``-suffixed login
    (e.g. ``microshift-rebase-script[bot]``); GraphQL — what
    ``gh pr view --json comments`` returns — reports the bare app
    slug. The completion record's trust rule matches on the ``[bot]``
    suffix, so comment fetches that feed it must use REST. Comments
    are normalized to ``{"author": {"login": ...}, "body": ...}`` so
    GraphQL-shaped consumers are unaffected.

    Returns:
        list[dict] or None on fetch/parse failure.
    """
    result = subprocess.run(
        ["gh", "api", "--paginate", "--slurp",
         f"repos/{prow.GH_REPO}/issues/{pr_number}/comments?per_page=100"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        return None
    try:
        pages = json.loads(result.stdout)
    except ValueError:
        return None
    # --slurp wraps each page's array in an outer array; every page must
    # be read before concluding a marker is absent, since the markers
    # this feeds are posted last and would fall on the final page.
    if not isinstance(pages, list):
        return None
    comments = []
    for page in pages:
        if not isinstance(page, list):
            return None
        comments.extend(c for c in page if isinstance(c, dict))
    return [{"author": {"login": (c.get("user") or {}).get("login", "")},
             "body": c.get("body", "")}
            for c in comments]


def _is_trusted_author(comment, trusted_login=None):
    """True when a comment was authored by release automation.

    Trusted identities are GitHub App bots (login ending in ``[bot]``)
    and the given trusted login (the current user). Every durable
    record read from PR comments uses this rule, so a human's comment
    can never stand in for one the pipeline wrote.
    """
    author = (comment.get("author") or {}).get("login", "")
    return bool(author) and (
        author.endswith("[bot]") or author == trusted_login)


def _trusted_login():
    """The current user's login when gh runs as a user, else None."""
    identity, detail = git_ops.gh_identity()
    return detail if identity == "user" else None


def _has_trusted_completion_record(comments, version, trusted_login=None):
    """True when a completion-marker comment has a trusted author.

    A matching comment from any other author must not mark a release
    completed.
    """
    marker = f"Automated release testing for {version} completed"
    return any(marker in (c.get("body") or "")
               and _is_trusted_author(c, trusted_login)
               for c in comments)


def _completed_release_pr(pr_title, version, trusted_login=None):
    """Durable completion record: a closed PR with our completion comment.

    A stateless run that rediscovers the Jira ticket must not recreate
    the PR and resubmit tests for an already-completed release. Every
    matching closed PR is inspected; the marker comment counts only
    when authored by a trusted release-automation identity (the current
    user, or a GitHub App bot) — a human's comment must not mark a
    release completed.

    Returns:
        ("completed", pr) — a completion record exists
        ("none", None) — the search succeeded, no record exists
        ("error", reason) — the check itself failed (unresolved)
    """
    closed = prow.find_release_testing_pr(pr_title, state="closed")
    if not closed:
        return "none", None
    candidates = closed if isinstance(closed, list) else [closed]
    for pr in candidates:
        comments = _pr_comments(pr["number"])
        if comments is None:
            return "error", (f"comment fetch failed for PR "
                             f"#{pr['number']}")
        if _has_trusted_completion_record(comments, version, trusted_login):
            return "completed", pr
    return "none", None


def _reusable_remote_branch(repo_dir, branch, version):
    """Reuse a branch pushed by a prior failed attempt, if it is ours.

    A prior attempt may have pushed the branch but failed to create the
    PR; not reusing it would wedge create-pr (pushing a recreated
    branch is a non-fast-forward). The branch is reused only after
    verifying its tip commit is this version's empty commit. The lookup
    follows the confirmed identity — a user's fork for users, the
    upstream repository for bots — and an unknown identity is an error,
    mirroring the identity guard in push_branch(). Returns the gh
    --head argument, or None.
    """
    identity, detail = git_ops.gh_identity()
    if identity == "user":
        candidates = [(f"https://github.com/{detail}/microshift.git", detail)]
    elif identity == "bot":
        candidates = [("origin", None)]
    else:
        raise RuntimeError(
            f"Cannot determine the GitHub identity ({detail}); refusing "
            "branch reuse")

    # A ref private to this version: the shared clone's FETCH_HEAD can
    # be overwritten by a concurrent worker's fetch between this
    # worker's fetch and its log check.
    check_ref = f"refs/zstream-reuse/{version}"
    for remote_url, owner in candidates:
        ls = subprocess.run(
            ["git", "ls-remote", remote_url, f"refs/heads/{branch}"],
            cwd=repo_dir, capture_output=True, text=True,
        )
        if ls.returncode != 0 or not ls.stdout.strip():
            continue
        subprocess.run(
            ["git", "fetch", "--quiet", remote_url,
             f"refs/heads/{branch}:{check_ref}"],
            cwd=repo_dir, capture_output=True, text=True, check=True,
        )
        subj = subprocess.run(
            ["git", "log", "-1", "--format=%s", check_ref],
            cwd=repo_dir, capture_output=True, text=True,
        )
        # The tip must be this version's empty commit: same subject and
        # an identical tree to its parent (no smuggled changes).
        empty = subprocess.run(
            ["git", "diff", "--quiet", f"{check_ref}^", check_ref],
            cwd=repo_dir, capture_output=True, text=True,
        )
        if (subj.returncode == 0
                and subj.stdout.strip() == f"Release testing for {version}"
                and empty.returncode == 0):
            if owner:
                return f"{owner}:{branch}"
            return branch
    return None


def cmd_create_pr(args):
    """Create a draft PR with an empty commit for release testing."""
    v = prow.parse_version(args.version)
    existing = prow.find_release_testing_pr(v["pr_title"])

    if existing and not isinstance(existing, list):
        print(json.dumps({
            "action": "create-pr",
            "status": "exists",
            "pr": existing,
            "message": (
                f"Release testing PR already exists: "
                f"PR #{existing['number']}: {existing['title']} — {existing['url']}"
            ),
        }))
        return

    if isinstance(existing, list):
        print(json.dumps({
            "action": "create-pr",
            "status": "error",
            "message": "Multiple matching PRs found.",
            "prs": existing,
        }))
        sys.exit(1)

    head_branch = f"release-testing-{v['version']}"

    gh_username = _trusted_login()

    record_status, record = _completed_release_pr(
        v["pr_title"], v["version"], trusted_login=gh_username)
    if record_status == "completed":
        print(json.dumps({
            "action": "create-pr",
            "status": "completed",
            "pr": record,
            "message": (f"Release testing for {v['version']} already "
                        f"completed (PR #{record['number']})."),
        }))
        return
    if record_status == "error":
        # Unresolved completion check: block creation rather than risk
        # resubmitting tests for a completed release.
        print(json.dumps({
            "action": "create-pr",
            "status": "error",
            "message": (f"Could not verify whether release testing for "
                        f"{v['version']} already completed: {record}"),
        }))
        sys.exit(1)

    if not args.execute:
        print(json.dumps({
            "action": "create-pr",
            "status": "plan",
            "version": v["version"],
            "repo": prow.GH_REPO,
            "base_branch": v["branch"],
            "head_branch": head_branch,
            "fork": (f"{gh_username}/microshift" if gh_username
                     else f"{prow.GH_REPO} (bot: same-repo branch)"),
            "pr_title": v["pr_title"],
            "mode": "draft",
        }))
        return

    logger.info("Ensuring MicroShift repo clone exists...")
    repo_dir = git_ops.ensure_microshift_repo()
    git_ops.fetch_branch(v["branch"])

    # One lock across checkout/commit/push: concurrent workers share the
    # clone, and interleaved checkouts would push the wrong version's
    # branch.
    with git_ops.clone_mutation_lock():
        head_arg = _reusable_remote_branch(repo_dir, head_branch, v["version"])
        if head_arg:
            logger.info("Reusing existing remote branch %s", head_arg)
        else:
            logger.info("Creating branch %s from origin/%s...",
                        head_branch, v["branch"])
            subprocess.run(
                ["git", "checkout", "-B", head_branch,
                 f"origin/{v['branch']}"],
                cwd=repo_dir, capture_output=True, text=True, check=True,
            )

            logger.info("Creating empty commit...")
            subprocess.run(
                ["git", "commit", "--allow-empty",
                 "-m", f"Release testing for {v['version']}"],
                cwd=repo_dir, capture_output=True, text=True, check=True,
            )

            logger.info("Pushing %s...", head_branch)
            try:
                head_arg = git_ops.push_branch(head_branch)
            except RuntimeError as exc:
                print(json.dumps({
                    "action": "create-pr",
                    "status": "error",
                    "message": str(exc),
                }))
                sys.exit(1)

    logger.info("Creating draft PR...")
    body = (
        f"Release testing PR for MicroShift {v['version']}. Do not merge.\n\n"
        "Created by /microshift-release:run-ci-testing"
    )
    pr_result = subprocess.run(
        [
            "gh", "pr", "create",
            "--repo", prow.GH_REPO,
            "--base", v["branch"],
            "--head", head_arg,
            "--title", v["pr_title"],
            "--body", body,
            "--draft",
        ],
        capture_output=True, text=True,
    )
    if pr_result.returncode != 0:
        print(json.dumps({
            "action": "create-pr",
            "status": "error",
            "message": f"gh pr create failed: {pr_result.stderr.strip()}",
        }))
        sys.exit(1)

    pr_url = pr_result.stdout.strip()
    print(json.dumps({
        "action": "create-pr",
        "status": "created",
        "url": pr_url,
        "message": f"Draft PR created: {pr_url}",
    }))


_CACHE_JOBS = ["e2e-aws-tests-cache", "e2e-aws-tests-cache-arm"]


_MARKER_READ_ERROR = "marker-read-error"  # sentinel: the read itself failed


def _cache_last_marker(cache_base):
    """Read a build-cache 'last' marker.

    Returns the marker value, None when the marker is confirmed absent
    (key not found), or _MARKER_READ_ERROR when the read itself failed
    (e.g. access denied) — the caller must not treat that as an absent
    marker.
    """
    result = subprocess.run(
        ["aws", "s3", "cp", f"{cache_base}/last", "-"],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        err = (result.stderr or "").lower()
        if ("404" in err or "nosuchkey" in err or "not found" in err
                or "keydoesnotexist" in err):
            return None
        return _MARKER_READ_ERROR
    return result.stdout.strip() or None


def cmd_refresh_cache(args):
    """Clear the stale build-cache entry and retrigger the cache jobs.

    Follows the manual procedure: run ``manage_build_cache.sh dellast``
    from the MicroShift repo — it deletes the data the 'last' marker
    points at and repoints 'last' to the current version's Brew build —
    then post the /test cache-job comments on the release-testing PR so
    the cache is rebuilt from current tags. Idempotent per
    architecture: an arch whose 'last' already points at this build (a
    previous attempt, or the cache job itself) is skipped, so a retry
    resumes the unfinished arch without repeating — and re-deleting — a
    successful deletion. A failed deletion fails the command, naming
    the affected architecture, before any /test comments are posted.
    """
    v = prow.parse_version(args.version)
    pr = _require_pr(v)

    if not shutil.which("aws"):
        print(json.dumps({
            "action": "refresh-cache",
            "status": "error",
            "message": "aws CLI not found. Install and configure AWS CLI.",
        }))
        sys.exit(1)

    logger.info("Looking up the Brew build ID for %s...", v["version"])
    build_id = brew.get_build_id(v["version"], v["release_type"])
    if not build_id:
        print(json.dumps({
            "action": "refresh-cache",
            "status": "error",
            "message": (f"Could not determine the Brew build ID for "
                        f"{v['version']} — is the build complete?"),
        }))
        sys.exit(1)

    repo_dir = git_ops.ensure_microshift_repo()
    script = os.path.join(repo_dir, "test", "bin", "manage_build_cache.sh")
    if not os.path.isfile(script):
        print(json.dumps({
            "action": "refresh-cache",
            "status": "error",
            "message": f"manage_build_cache.sh not found at {script}",
        }))
        sys.exit(1)

    env = dict(os.environ,
               AWS_BUCKET_NAME=prow.S3_BUILD_CACHE.removeprefix("s3://"))

    cache_log = []
    failed_archs = []
    for arch in _BUILD_CACHE_ARCHES:
        base = f"{prow.S3_BUILD_CACHE}/release-{v['minor']}/{arch}"
        current = _cache_last_marker(base)
        if current is _MARKER_READ_ERROR:
            # The read failed (e.g. access denied): skipping deletion
            # here would report a refresh that never happened.
            failed_archs.append(arch)
            cache_log.append(f"{arch}: could not read the 'last' marker "
                             "(aws error); refresh aborted for this arch")
            continue
        if current == build_id:
            # Already deleted and repointed by a previous attempt (or
            # the cache job already set it): repeating dellast would
            # delete the current, correct data.
            cache_log.append(f"{arch}: 'last' already points at "
                             f"{build_id}; nothing to delete")
            continue
        if current is None:
            # No marker at all: nothing to delete, and the retriggered
            # cache job creates it.
            cache_log.append(f"{arch}: no 'last' marker; the cache job "
                             "will create it")
            continue
        cmd = ["bash", script, "dellast",
               "-b", v["branch"], "-t", build_id, "-a", arch]
        if not args.execute:
            cache_log.append(f"{arch}: would run '{' '.join(cmd)}'")
            continue
        result = subprocess.run(cmd, capture_output=True, text=True,
                                cwd=repo_dir, env=env)
        if result.returncode == 0:
            cache_log.append(f"{arch}: stale entry deleted (was "
                             f"{current}), last -> {build_id}")
        else:
            failed_archs.append(arch)
            cache_log.append(f"{arch}: dellast failed: "
                             f"{result.stderr.strip()[-200:]}")

    if failed_archs:
        # The cache for these architectures was not repaired: do not
        # post /test comments or report a refresh.
        print(json.dumps({
            "action": "refresh-cache",
            "status": "error",
            "message": ("build-cache deletion failed for: "
                        + ", ".join(failed_archs)),
            "build_id": build_id,
            "cache": cache_log,
        }))
        sys.exit(1)

    comment_body = "\n".join(f"/test {job}" for job in _CACHE_JOBS)

    if not args.execute:
        print(json.dumps({
            "action": "refresh-cache",
            "status": "plan",
            "pr_number": pr["number"],
            "pr_url": pr["url"],
            "build_id": build_id,
            "comment": comment_body,
            "cache": cache_log,
        }))
        return

    result = subprocess.run(
        ["gh", "pr", "comment", str(pr["number"]),
         "--repo", prow.GH_REPO, "--body", comment_body],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(json.dumps({
            "action": "refresh-cache",
            "status": "error",
            "message": f"gh pr comment failed: {result.stderr.strip()}",
            "build_id": build_id,
            "cache": cache_log,
        }))
        sys.exit(1)

    print(json.dumps({
        "action": "refresh-cache",
        "status": "triggered",
        "pr_number": pr["number"],
        "pr_url": pr["url"],
        "build_id": build_id,
        "jobs": _CACHE_JOBS,
        "cache": cache_log,
        "message": f"Cache cleared (last -> {build_id}) and cache jobs "
                   f"retriggered on PR #{pr['number']}.",
    }))


def cmd_trigger(args):
    """Post /test comments to trigger failed CI jobs only."""
    v = prow.parse_version(args.version)
    pr = _require_pr(v)

    logger.info("Fetching job statuses for PR #%s...", pr["number"])
    gcs_jobs = _require_job_listing("trigger", pr["number"])
    matched = prow.match_ci_jobs(gcs_jobs, v["minor"])
    statuses = prow.fetch_all_job_statuses(pr["number"], matched, v["minor"])

    failed_statuses = {"FAILURE", "ABORTED", "ERROR"}
    not_started = [s for s in statuses if s["status"] == "--"]
    failed = [s for s in statuses if s["status"] in failed_statuses]
    jobs_to_trigger = not_started + failed

    if args.jobs:
        # Restricted mode (used by the z-stream executor's recovery
        # path): submit only the named jobs — e.g. confirmed-unstarted
        # ones — without retrying confirmed failures.
        allowed = {j.strip() for j in args.jobs.split(",") if j.strip()}
        jobs_to_trigger = [s for s in jobs_to_trigger
                           if s["short_name"] in allowed]

    if not jobs_to_trigger:
        print(json.dumps({
            "action": "trigger",
            "status": "skip",
            "pr_number": pr["number"],
            "pr_url": pr["url"],
            "message": "No failed jobs to retrigger. All jobs are successful or in progress.",
            "jobs": [{"job": s["short_name"], "status": s["status"]} for s in statuses],
        }))
        return

    trigger_names = [s["short_name"] for s in jobs_to_trigger]
    comment_body = "\n".join(f"/test {job}" for job in trigger_names)

    if not args.execute:
        print(json.dumps({
            "action": "trigger",
            "status": "plan",
            "pr_number": pr["number"],
            "pr_url": pr["url"],
            "comment": comment_body,
            "jobs": trigger_names,
            "skipped": [
                {"job": s["short_name"], "status": s["status"]}
                for s in statuses if s not in jobs_to_trigger
            ],
        }))
        return

    logger.info("Posting /test comment on PR #%s...", pr["number"])
    result = subprocess.run(
        [
            "gh", "pr", "comment", str(pr["number"]),
            "--repo", prow.GH_REPO,
            "--body", comment_body,
        ],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        print(json.dumps({
            "action": "trigger",
            "status": "error",
            "message": f"gh pr comment failed: {result.stderr.strip()}",
        }))
        sys.exit(1)

    print(json.dumps({
        "action": "trigger",
        "status": "triggered",
        "pr_number": pr["number"],
        "jobs": trigger_names,
        "message": f"{len(trigger_names)} failed job(s) retriggered on PR #{pr['number']}.",
    }))


def cmd_status(args):
    """Check and display CI job statuses."""
    v = prow.parse_version(args.version)
    pr = _require_pr(v)

    logger.info("Fetching job list from GCS for PR #%s...", pr["number"])
    gcs_jobs = _require_job_listing("status", pr["number"])
    matched = prow.match_ci_jobs(gcs_jobs, v["minor"])

    logger.info("Fetching build statuses...")
    statuses = prow.fetch_all_job_statuses(pr["number"], matched, v["minor"])

    # Durable failure record: a TEST FAILED marker comment on the PR
    # makes the terminal state survive stateless runs.
    failure_record = _pr_has_failure_record(pr["number"])

    if args.json_output:
        print(json.dumps({
            "action": "status",
            "pr": pr,
            "jobs": statuses,
            "failure_record": failure_record,
        }))
    else:
        print(_format_status_table(v, pr, statuses))
        if failure_record:
            logger.info("PR carries a TEST FAILED record comment.")


def cmd_complete(args):
    """Post completion comment, close PR, and delete branch (idempotent).

    Retries after a partially-successful completion are tolerated: a PR
    that is already closed is reported as completed, and a close that
    raced with another attempt is re-checked before failing.
    """
    v = prow.parse_version(args.version)
    pr = prow.find_release_testing_pr(v["pr_title"])
    if pr is None:
        # A retry whose close already succeeded: the PR is no longer
        # open. Reconcile the durable completion record (the trusted
        # marker comment) before reporting success — a closed PR without
        # it would be recreated by a stateless create-pr.
        closed = prow.find_release_testing_pr(v["pr_title"], state="closed")
        if closed and not isinstance(closed, list):
            trusted_login = _trusted_login()
            comments = _pr_comments(closed["number"])
            if comments is None:
                # Unresolved read: posting the completion record now
                # could duplicate one already there.
                print(json.dumps({
                    "action": "complete",
                    "status": "error",
                    "message": (f"could not read comments on PR "
                                f"#{closed['number']}; retry later"),
                }))
                sys.exit(1)
            has_record = _has_trusted_completion_record(
                comments, v["version"], trusted_login)
            if not has_record:
                if not args.execute:
                    print(json.dumps({
                        "action": "complete",
                        "status": "plan",
                        "pr_number": closed["number"],
                        "pr_url": closed["url"],
                        "actions": [
                            (f"Post completion-record comment on the "
                             f"already-closed PR #{closed['number']}"),
                        ],
                    }))
                    return
                comment_result = subprocess.run(
                    ["gh", "pr", "comment", str(closed["number"]),
                     "--repo", prow.GH_REPO,
                     "--body", _completion_comment_body(v["version"])],
                    capture_output=True, text=True,
                )
                if comment_result.returncode != 0:
                    print(json.dumps({
                        "action": "complete",
                        "status": "error",
                        "message": ("PR is closed without a completion "
                                    "record and posting it failed: "
                                    f"{comment_result.stderr.strip()}"),
                    }))
                    sys.exit(1)
            print(json.dumps({
                "action": "complete",
                "status": "completed",
                "pr_number": closed["number"],
                "url": closed["url"],
                "message": (f"PR #{closed['number']} is already closed — "
                            "completion already done."),
            }))
            return
        print(json.dumps({
            "action": "error",
            "message": (f"No release testing PR found for {v['version']} "
                        "(open or closed). Run 'create-pr' to create one "
                        "first."),
        }))
        sys.exit(1)
    if isinstance(pr, list):
        print(json.dumps({
            "action": "error",
            "message": "Multiple matching PRs found.",
            "prs": pr,
        }))
        sys.exit(1)
    head_branch = f"release-testing-{v['version']}"

    if not args.execute:
        print(json.dumps({
            "action": "complete",
            "status": "plan",
            "pr_number": pr["number"],
            "pr_url": pr["url"],
            "actions": [
                f"Post completion comment on PR #{pr['number']}",
                f"Close PR #{pr['number']}",
                f"Delete remote branch {head_branch}",
            ],
        }))
        return

    logger.info("Posting completion comment on PR #%s...", pr["number"])
    comment_result = subprocess.run(
        [
            "gh", "pr", "comment", str(pr["number"]),
            "--repo", prow.GH_REPO,
            "--body", _completion_comment_body(v["version"]),
        ],
        capture_output=True, text=True,
    )
    if comment_result.returncode != 0:
        print(json.dumps({
            "action": "complete",
            "status": "error",
            "message": f"gh pr comment failed: {comment_result.stderr.strip()}",
        }))
        sys.exit(1)

    def _pr_state():
        state_result = subprocess.run(
            ["gh", "pr", "view", str(pr["number"]),
             "--repo", prow.GH_REPO, "--json", "state", "-q", ".state"],
            capture_output=True, text=True,
        )
        if state_result.returncode == 0:
            return state_result.stdout.strip()
        return ""

    def _head_ref_absent():
        """True only when the API confirms the head branch is gone.

        False when it is present (after a deletion attempt). None when
        the verification itself failed — a connection error is a
        retryable unknown, not a confirmed absence, so the release must
        not be marked complete on it.
        """
        info = subprocess.run(
            ["gh", "pr", "view", str(pr["number"]), "--repo", prow.GH_REPO,
             "--json", "headRepositoryOwner,headRepository,headRefName",
             "-q", '.headRepositoryOwner.login + " " '
                   '+ .headRepository.name + " " + .headRefName'],
            capture_output=True, text=True,
        )
        if info.returncode != 0:
            return None
        parts = info.stdout.split()
        if len(parts) != 3 or "null" in parts:
            return None
        owner, repo_name, ref_name = parts
        # Reading a single ref is the singular route; deleting one is
        # the plural route. Using the singular path for DELETE 404s,
        # which would leave the branch behind and report it as
        # undeletable. The slash in "heads/…" is percent-encoded.
        ref = f"repos/{owner}/{repo_name}/git/ref/heads%2F{ref_name}"
        ref_delete = f"repos/{owner}/{repo_name}/git/refs/heads%2F{ref_name}"

        def _absent(check):
            err = (check.stderr or "")
            return "404" in err or "Not Found" in err

        check = subprocess.run(["gh", "api", ref],
                               capture_output=True, text=True)
        if check.returncode == 0:
            # Branch present: delete it, then confirm.
            subprocess.run(["gh", "api", "-X", "DELETE", ref_delete],
                           capture_output=True, text=True)
            recheck = subprocess.run(["gh", "api", ref],
                                     capture_output=True, text=True)
            if recheck.returncode == 0:
                return False  # still present
            return True if _absent(recheck) else None
        return True if _absent(check) else None

    if _pr_state() == "CLOSED":
        # A previous attempt (or a human) already closed it.
        logger.info("PR #%s is already closed; skipping close", pr["number"])
    else:
        logger.info("Closing PR #%s and deleting branch %s...",
                    pr["number"], head_branch)
        close_result = subprocess.run(
            [
                "gh", "pr", "close", str(pr["number"]),
                "--repo", prow.GH_REPO,
                "--delete-branch",
            ],
            capture_output=True, text=True,
        )
        if close_result.returncode != 0 and _pr_state() != "CLOSED":
            # Tolerate a close that raced with another attempt: if the
            # PR is now closed, the outcome is what we wanted.
            print(json.dumps({
                "action": "complete",
                "status": "error",
                "message": f"gh pr close failed: {close_result.stderr.strip()}",
            }))
            sys.exit(1)

    absent = _head_ref_absent()
    if absent is not True:
        detail = ("could not be deleted" if absent is False
                  else "could not be verified (API error)")
        print(json.dumps({
            "action": "complete",
            "status": "error",
            "message": (f"PR #{pr['number']} is closed but branch "
                        f"{head_branch} {detail}."),
        }))
        sys.exit(1)

    print(json.dumps({
        "action": "complete",
        "status": "completed",
        "pr_number": pr["number"],
        "url": pr["url"],
        "message": (
            f"PR #{pr['number']} commented, closed, "
            f"and branch {head_branch} deleted."
        ),
    }))


def cmd_download(args):
    """Download job artifacts from GCS."""
    v = prow.parse_version(args.version)
    pr = _require_pr(v)

    if not shutil.which("gsutil"):
        print(json.dumps({
            "action": "download",
            "status": "error",
            "message": "gsutil not found. Install Google Cloud SDK.",
        }))
        sys.exit(1)

    logger.info("Checking job statuses for PR #%s...", pr["number"])
    gcs_jobs = _require_job_listing("download", pr["number"])
    matched = prow.match_ci_jobs(gcs_jobs, v["minor"])
    statuses = prow.fetch_all_job_statuses(pr["number"], matched, v["minor"])

    completed = [
        s for s in statuses
        if s["status"] in ("SUCCESS", "FAILURE") and s["job"]
    ]

    if not completed:
        print(json.dumps({
            "action": "download",
            "status": "error",
            "message": "No completed jobs to download.",
            "jobs": statuses,
        }))
        sys.exit(1)

    download_dir = os.path.join(
        git_ops._get_edge_tooling_root(),
        "_output",
        f"release-testing-{v['version']}",
    )

    if not args.execute:
        print(json.dumps({
            "action": "download",
            "status": "plan",
            "pr_number": pr["number"],
            "pr_url": pr["url"],
            "download_dir": download_dir,
            "jobs": [s["short_name"] for s in completed],
        }))
        return

    # Each attempt downloads into a fresh staging directory and replaces
    # the final one only when every copy succeeds: a partial attempt
    # must not destroy the previous complete download, and the staging
    # directory must not contaminate a later archive.
    staging_dir = f"{download_dir}.staging"
    if os.path.isdir(staging_dir):
        shutil.rmtree(staging_dir)
    os.makedirs(staging_dir, exist_ok=True)

    results = []
    for s in completed:
        gcs_path = (
            f"gs://test-platform-results-public/{prow.GCS_PR_PREFIX}/"
            f"{pr['number']}/{s['job']}/{s['build_id']}/"
        )
        job_dir = os.path.join(staging_dir, s["short_name"])
        os.makedirs(job_dir, exist_ok=True)
        logger.info("Downloading %s → %s", s["short_name"], job_dir)

        dl_result = subprocess.run(
            ["gsutil", "-q", "-m", "cp", "-r", gcs_path, job_dir],
            capture_output=True, text=True,
        )
        results.append({
            "job": s["short_name"],
            "status": s["status"],
            "path": os.path.join(download_dir, s["short_name"]),
            "success": dl_result.returncode == 0,
            "error": dl_result.stderr.strip() if dl_result.returncode != 0 else None,
        })

    all_ok = all(r["success"] for r in results)
    if all_ok:
        if os.path.isdir(download_dir):
            shutil.rmtree(download_dir)
        os.replace(staging_dir, download_dir)
    output = {
        "action": "download",
        "status": "completed" if all_ok else "partial",
        "download_dir": download_dir,
        "jobs": results,
    }

    if args.json_output:
        print(json.dumps(output))
    else:
        print(f"Artifacts downloaded to: {download_dir}/")
        print()
        for r in results:
            marker = "OK" if r["success"] else "FAIL"
            print(f"  [{marker}] {r['job']} → {r['path']}")
            if r["error"]:
                print(f"       Error: {r['error']}")
        print()
        print(f"Run 'upload {v['version']}' to compress and upload to S3.")


def cmd_upload(args):
    """Compress artifacts into tar.gz and upload to S3."""
    v = prow.parse_version(args.version)

    if not shutil.which("aws"):
        print(json.dumps({
            "action": "upload",
            "status": "error",
            "message": "aws CLI not found. Install and configure AWS CLI.",
        }))
        sys.exit(1)

    download_dir = os.path.join(
        git_ops._get_edge_tooling_root(),
        "_output",
        f"release-testing-{v['version']}",
    )

    if not os.path.isdir(download_dir) or not os.listdir(download_dir):
        print(json.dumps({
            "action": "upload",
            "status": "error",
            "message": (
                f"No artifacts found at {download_dir}. "
                "Run 'download' first."
            ),
        }))
        sys.exit(1)

    tar_name = f"{v['version']}_prow_ci_release_testing_logs.tar.gz"
    tar_path = os.path.join(
        git_ops._get_edge_tooling_root(), "_output", tar_name,
    )
    s3_dest = f"{prow.S3_BUCKET}/{v['version']}/{tar_name}"

    if not args.execute:
        print(json.dumps({
            "action": "upload",
            "status": "plan",
            "source_dir": download_dir,
            "tar_path": tar_path,
            "s3_destination": s3_dest,
            "actions": [
                f"Compress {download_dir}/ → {tar_name}",
                f"Upload {tar_name} → {s3_dest}",
            ],
        }))
        return

    logger.info("Compressing %s → %s...", download_dir, tar_path)
    with tarfile.open(tar_path, "w:gz") as tar:
        tar.add(download_dir, arcname=f"release-testing-{v['version']}")

    tar_size_mb = os.path.getsize(tar_path) / (1024 * 1024)
    logger.info("Created %s (%.1f MB)", tar_name, tar_size_mb)

    logger.info("Uploading to %s...", s3_dest)
    upload_result = subprocess.run(
        ["aws", "s3", "cp", tar_path, s3_dest],
        capture_output=True, text=True,
    )
    if upload_result.returncode != 0:
        print(json.dumps({
            "action": "upload",
            "status": "error",
            "message": f"aws s3 cp failed: {upload_result.stderr.strip()}",
        }))
        sys.exit(1)

    public_url = s3_dest.replace(
        "s3://release-testing-results",
        "https://release-testing-results.s3.us-west-2.amazonaws.com",
    )

    print(json.dumps({
        "action": "upload",
        "status": "uploaded",
        "tar_path": tar_path,
        "s3_destination": s3_dest,
        "public_url": public_url,
        "size_mb": round(tar_size_mb, 1),
        "message": f"Uploaded {tar_name} ({tar_size_mb:.1f} MB) to {public_url}",
    }))


def _results_s3_location(version):
    """The canonical S3 key and public URL for a version's results."""
    tar_name = f"{version}_prow_ci_release_testing_logs.tar.gz"
    s3_dest = f"{prow.S3_BUCKET}/{version}/{tar_name}"
    public_url = s3_dest.replace(
        "s3://release-testing-results",
        "https://release-testing-results.s3.us-west-2.amazonaws.com",
    )
    bucket = prow.S3_BUCKET.split("/")[2]
    key = f"{prow.S3_BUCKET.split('/', 3)[3]}/{version}/{tar_name}"
    return bucket, key, s3_dest, public_url


def _s3_key_absent(stderr):
    """True when an aws s3api failure means the key is confirmed absent.

    Mirrors ``_cache_last_marker``: only a not-found response proves
    absence; any other failure (access denied, expired credentials,
    network) leaves the question unanswered.
    """
    # Match the AWS CLI's own error-code phrasing rather than a bare
    # "404" anywhere in the text: an endpoint or proxy error that
    # happens to contain "404" must stay unresolved so the caller
    # retries instead of re-uploading.
    err = (stderr or "").lower()
    return ("an error occurred (404)" in err
            or "an error occurred (nosuchkey)" in err
            or "an error occurred (notfound)" in err)


def cmd_check_upload(args):
    """Check whether the release-testing results archive exists in S3.

    The S3 object is the durable upload record: a stateless run that
    finds it knows the multi-GB upload already happened and must not
    be repeated. Read-only; exits 0 whether or not the object exists.
    """
    v = prow.parse_version(args.version)

    if not shutil.which("aws"):
        print(json.dumps({
            "action": "check-upload",
            "status": "error",
            "message": "aws CLI not found. Install and configure AWS CLI.",
        }))
        sys.exit(1)

    bucket, key, s3_dest, public_url = _results_s3_location(v["version"])
    head = subprocess.run(
        ["aws", "s3api", "head-object", "--bucket", bucket, "--key", key],
        capture_output=True, text=True,
    )
    if head.returncode != 0 and not _s3_key_absent(head.stderr):
        # An unavailable lookup is not a confirmed miss: reporting it as
        # "not uploaded" would send the caller into a redundant multi-GB
        # download and re-upload.
        print(json.dumps({
            "action": "check-upload",
            "status": "error",
            "version": v["version"],
            "message": ("could not determine whether the results archive "
                        f"exists: {head.stderr.strip()[-200:]}"),
        }))
        sys.exit(1)
    print(json.dumps({
        "action": "check-upload",
        "version": v["version"],
        "exists": head.returncode == 0,
        "s3_destination": s3_dest,
        "url": public_url,
    }))


def cmd_record_failure(args):
    """Post the durable TEST FAILED record comment on the release PR.

    The marker comment is what makes the terminal failure state survive
    stateless runs (a later run derives FAILED from it and neither
    retriggers nor re-notifies). Idempotent: an existing marker counts
    as recorded.
    """
    v = prow.parse_version(args.version)
    pr = _require_pr(v)

    if not args.execute:
        print(json.dumps({
            "action": "record-failure",
            "status": "plan",
            "pr": pr,
            "marker": prow.FAILURE_MARKER,
            "message": args.message,
        }))
        return

    existing = _pr_has_failure_record(pr["number"])
    if existing is None:
        # Unresolved: posting now could duplicate a record already there.
        print(json.dumps({
            "action": "record-failure",
            "status": "error",
            "message": (f"could not read comments on PR #{pr['number']} "
                        "to check for an existing failure record"),
        }))
        sys.exit(1)
    if existing:
        print(json.dumps({
            "action": "record-failure", "status": "exists", "pr": pr,
        }))
        return

    body = f"{prow.FAILURE_MARKER} — {args.message}"
    comment = subprocess.run(
        ["gh", "pr", "comment", str(pr["number"]), "--repo", prow.GH_REPO,
         "--body", body],
        capture_output=True, text=True,
    )
    if comment.returncode != 0:
        print(json.dumps({
            "action": "record-failure",
            "status": "error",
            "message": f"gh pr comment failed: {comment.stderr.strip()}",
        }))
        sys.exit(1)
    print(json.dumps({
        "action": "record-failure", "status": "recorded", "pr": pr,
    }))


def _pr_has_failure_record(pr_number):
    """Whether the PR carries a trusted TEST FAILED marker comment.

    Returns True / False, or None when the lookup itself failed — an
    unreadable comment list is not evidence that no record exists, and
    treating it as False would let a later run re-record and re-notify
    a failure that was already reported.
    """
    comments = _pr_comments(pr_number)
    if comments is None:
        return None
    candidates = [c for c in comments
                  if (c.get("body") or "").startswith(prow.FAILURE_MARKER)]
    if not candidates:
        # The common case on a healthy PR: answered without the extra
        # API round trip that resolving the current identity costs.
        return False
    trusted = _trusted_login()
    return any(_is_trusted_author(c, trusted) for c in candidates)


def main():
    parser = argparse.ArgumentParser(
        description="MicroShift Prow CI release testing",
    )
    subparsers = parser.add_subparsers(dest="action", required=True)

    for name, handler, mutating, help_text in [
        ("preflight", cmd_preflight, False, "Run pre-flight checks"),
        ("create-pr", cmd_create_pr, True, "Create draft PR with empty commit"),
        ("refresh-cache", cmd_refresh_cache, True,
         "Clear stale build-cache markers and retrigger cache jobs"),
        ("trigger", cmd_trigger, True, "Trigger CI jobs via /test comment"),
        ("status", cmd_status, False, "Check CI job statuses"),
        ("scenarios", cmd_scenarios, False, "Validate scenarios and versions in completed jobs"),
        ("check-upload", cmd_check_upload, False, "Check if results are uploaded to S3"),
        ("download", cmd_download, True, "Download artifacts from GCS"),
        ("upload", cmd_upload, True, "Compress and upload artifacts to S3"),
        ("complete", cmd_complete, True, "Post comment, close PR, delete branch"),
        ("record-failure", cmd_record_failure, True, "Post the TEST FAILED record on the release PR"),
    ]:
        sp = subparsers.add_parser(name, help=help_text)
        sp.add_argument("version", help="MicroShift version (X.Y.Z, X.Y.Z-rc.N, X.Y.Z-ec.N)")
        sp.add_argument("--json", action="store_true", dest="json_output", help="JSON output")
        if name == "trigger":
            sp.add_argument("--jobs", default="",
                            help="Comma-separated job short names to submit "
                                 "(default: all not-started and failed)")
        if name == "record-failure":
            sp.add_argument("--message", required=True,
                            help="Failure summary recorded alongside the marker")
        if mutating:
            sp.add_argument("--execute", action="store_true", help="Execute (default: dry-run)")
        sp.set_defaults(func=handler)

    args = parser.parse_args()

    try:
        args.func(args)
    except (ValueError, RuntimeError) as e:
        print(json.dumps({"action": "error", "message": str(e)}))
        sys.exit(1)
    except Exception as e:
        print(json.dumps({"action": "error", "message": str(e)}))
        sys.exit(1)


if __name__ == "__main__":
    main()
