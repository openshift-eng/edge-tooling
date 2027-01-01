"""Validate Flake Hunter reports and expose only presentation data to Doctor."""

import json
import re
from collections import Counter
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import BUCKET, PROW_VIEW, REPOSITORIES, SCHEMA_VERSION
from .deep_dive import VERSION, job_architecture
from .overrides import comment_url, job_url

CATEGORIES = ("test", "ci_step", "build", "setup", "infrastructure", "teardown", "interrupted")
TEST_CATEGORIES = {"test", "interrupted"}
STATUSES = {"complete", "partial", "unavailable"}
RUN_ID = re.compile(r"[0-9]{1,30}")
JOB = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
COMMIT = re.compile(r"[0-9a-fA-F]{40}")
GINKGO_PREFIX = re.compile(r"^(?:\[[^]]+\]\s*)*(?:STORAGE\s+)?Author:[^[]+(?:\[[^]]+\]\s*)+")
LVMS_AREAS = tuple((name, re.compile(pattern, re.IGNORECASE)) for name, pattern in (
    ("RAID", r"\braid\b"),
    ("LVMCluster", r"\blvm\s*cluster\b"),
    ("Device Management", r"device\s*selector|\bdevices?\b|\bdisks?\b|optional paths"),
    ("Thin Provisioning", r"thin\s*pool|thin provisioning|over\s*provision"),
    ("Snapshots", r"snapshot|\bclone\b|\brestore\b"),
    ("Volume Management", r"\bpvcs?\b|\bvolumes?\b|\bresize\b"),
    ("Scheduling", r"affinity|toleration|placement|schedul"),
    ("Operator Lifecycle", r"\binstall|upgrade|subscription"),
    ("Monitoring", r"metrics|alert|telemetry|monitoring"),
))


def _test_group(component, name, scenario, suite=""):
    if component == "microshift":
        return scenario.rsplit("@", 1)[-1] or "Other"
    # Prefer the Ginkgo suite or context, then the test name.
    return next((area for value in (suite, name) for area, pattern in LVMS_AREAS if pattern.search(value)), "Other")


def _read(path):
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    return value


def _text(value):
    return value if isinstance(value, str) else ""


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _run_key(item):
    pr, job, commit, build = (item.get(field) for field in ("pr", "job", "commit", "build_id"))
    if (type(pr) is not int or pr <= 0 or not JOB.fullmatch(_text(job))
            or (commit is not None and not COMMIT.fullmatch(_text(commit)))
            or not RUN_ID.fullmatch(_text(build))):
        raise ValueError("invalid failed build identity")
    return pr, job, commit, build


def _artifact_url(value, prefix):
    url = urlsplit(_text(value))
    path = unquote(url.path)
    if (url.scheme == "https" and url.netloc == "storage.googleapis.com"
            and path.startswith(f"/{BUCKET}/{prefix}/")
            and not any(part in {".", ".."} for part in path.split("/"))):
        return value
    return ""


def _coverage(run):
    # Early snapshots marked a run partial even when the only issue was an
    # explicitly recorded interruption. A real artifact gap still wins.
    status, tests = run.get("status"), run.get("test_evidence")
    if (status == tests == "partial" and run.get("gaps") == []
            and any(item.get("category") == "interrupted" for item in run.get("findings", []))):
        return "complete", "available"
    return status, tests


def _repeated_run_keys(scan):
    jobs = scan["suspects"] if scan["schema_version"] == 4 else scan["repeated_jobs"]
    return {_run_key({**job, "build_id": run["build_id"]})
            for job in jobs for run in job["failed_runs"]}


def _presentation(deep, scan, component, repo):
    if (deep["schema_version"] not in {1, 2, VERSION} or deep["repo"] != repo or deep["component"] != component
            or deep["window"] != scan["window"] or deep["scan_status"] != scan["status"]
            or deep["status"] not in STATUSES):
        raise ValueError("scan and investigation reports do not match")
    repeated_only = deep["schema_version"] == 1 or deep.get("run_selection") == "repeated_jobs_only"
    expected = (_repeated_run_keys(scan) if repeated_only
                else {_run_key(run) for run in scan["failed_runs"]})
    runs = {_run_key(run): run for run in deep["runs"]}
    if runs.keys() != expected:
        raise ValueError("scan and investigation failed builds do not match")
    findings = []
    tests = {}
    for finding in deep.get("candidate_findings", []) if deep["schema_version"] == VERSION else []:
        category, name = finding.get("category"), _text(finding.get("name"))
        if category not in CATEGORIES or not name:
            raise ValueError("invalid finding")
        is_test = category in TEST_CATEGORIES
        cleaned = GINKGO_PREFIX.sub("", name).strip() if component == "lvm-operator" else name
        display = {
            "name": cleaned or name, "category": "test" if is_test else category,
            "reason": "" if is_test else _text(finding.get("reason")),
            "scenario": _text(finding.get("scenario")), "test_case": _text(finding.get("test_case")),
        }
        if is_test:
            group = _test_group(component, display["name"], display["scenario"],
                                _text(finding.get("suite")))
            # Collapse identical tests within a family, not across families.
            # The original scenario and suite remain on each observation.
            identity = (group, name, display["test_case"],
                        _text(finding.get("suite")) if component == "lvm-operator" else "")
            display["group"] = group
            display.pop("scenario")
            _, rows = tests.setdefault(identity, (display, {}))
        else:
            rows = {}
        for item in finding["evidence"]:
            key = _run_key(item)
            if key not in runs:
                raise ValueError("finding references an unknown run")
            pr, job, _commit, build = key
            prefix = f"pr-logs/pull/{repo.replace('/', '_')}/{pr}/{job}/{build}"
            branch = _text(item.get("branch")) or _text(runs[key].get("branch"))
            row = rows.setdefault(key, {
                "pr": pr, "pr_url": f"https://github.com/{repo}/pull/{pr}",
                "job": job.removeprefix(f"pull-ci-{repo.replace('/', '-')}-"),
                "branch": branch,
                "architecture": _text(item.get("architecture")) or job_architecture(component, job, branch) or "unknown",
                "prow_url": f"{PROW_VIEW}/{prefix}",
                "observations": [],
            })
            observation = {
                "artifact_url": _artifact_url(item.get("artifact_url"), prefix),
                "detail": _text(item.get("detail")),
            }
            if item.get("related"):
                observation["related"] = [{
                    "name": _text(related.get("name")), "detail": _text(related.get("detail")),
                    "artifact_url": _artifact_url(related.get("artifact_url"), prefix),
                } for related in item["related"]]
            for passing in item.get("passing_evidence", []):
                passed_build = _text(passing.get("build_id"))
                if passed_build == build or not RUN_ID.fullmatch(passed_build):
                    continue
                passed_prefix = f"pr-logs/pull/{repo.replace('/', '_')}/{pr}/{job}/{passed_build}"
                link = _artifact_url(passing.get("artifact_url"), passed_prefix)
                if link:
                    observation.setdefault("passing_artifacts", []).append(link)
            override = item.get("override_evidence")
            if isinstance(override, dict):
                link = _text(override.get("url"))
                if comment_url(repo, pr, link) or job_url(repo, pr, job, link):
                    observation["override_url"] = link
            if is_test:
                observation["failure_type"] = "interrupted" if category == "interrupted" else "failed"
                observation["scenario"] = _text(finding.get("scenario"))
                observation["suite"] = _text(finding.get("suite"))
            for field in ("source", "hook", "test_phase", "test_scope"):
                if _text(item.get(field) or finding.get(field)):
                    observation[field] = _text(item.get(field) or finding.get(field))
            if observation not in row["observations"]:
                row["observations"].append(observation)
        if rows and not is_test:
            findings.append({**display, "evidence": list(rows.values())})
    findings.extend({**display, "evidence": list(rows.values())}
                    for display, rows in tests.values() if rows)
    if "run_selection" not in deep:
        # Older reports left wrapper filtering to the HTML adapter.
        specific = {row["prow_url"] for finding in findings if finding["category"] != "ci_step"
                    for row in finding["evidence"]}
        wrappers = {"Run multi-stage test test phase",
                    "Run multi-stage step openshift-microshift-e2e-metal-tests"}
        for finding in findings:
            if finding["category"] == "ci_step" and finding["name"] in wrappers:
                finding["evidence"] = [row for row in finding["evidence"] if row["prow_url"] not in specific]
    stats = deep["statistics"]
    coverage = [_coverage(run) for run in runs.values()]
    build_counts = Counter(status for status, _ in coverage)
    test_counts = Counter(status for _, status in coverage)
    evidence_status = deep["status"]
    if repeated_only and evidence_status == "complete":
        evidence_status = "partial"
    elif (not repeated_only and scan["status"] == "complete"
            and len(runs) == build_counts["complete"]):
        evidence_status = "complete"
    return {
        "evidence_status": evidence_status,
        "findings": [finding for finding in findings if finding["evidence"]],
        "comparison_status": deep.get("comparison_status", "unavailable"),
        "metrics": {
            "affected_prs": _count(stats.get("affected_prs")),
            "failed_builds": _count(stats.get("failed_builds")),
            **{f"{status}_builds": build_counts[status] for status in STATUSES},
        },
        "test_coverage": {status: test_counts[status] for status in ("available", "partial", "unavailable")},
    }


def load_presubmit_flakes(workdir, component):
    """Missing or invalid optional input never breaks HTML generation."""
    root = Path(workdir) / "flakes"
    result = {"component": component, "scan_status": "not_collected",
              "evidence_status": "unavailable", "window": {}, "metrics": {},
              "test_coverage": {}, "findings": []}
    try:
        marker = root / "collection.json"
        if marker.exists():
            collection = _read(marker)
            generation = collection.get("generation")
            if not re.fullmatch(r"run-[a-zA-Z0-9_-]+", _text(generation)):
                raise ValueError("invalid collection generation")
            if collection.get("incomplete"):
                result["notice"] = "Flake Hunter did not finish in this Doctor run."
            root = root / generation
        if not (root / "flakes.json").exists():
            if marker.exists() or (root / "deep-dive.json").exists():
                result["scan_status"] = "unavailable"
            return result
        scan = _read(root / "flakes.json")
        repo = REPOSITORIES[component]
        if (scan["schema_version"] not in {4, 5, SCHEMA_VERSION} or scan["component"] != component
                or scan["repo"] != repo or scan["status"] not in STATUSES
                or not all(isinstance(scan["window"][key], str) for key in ("start", "end"))):
            raise ValueError("invalid scan data")
        result.update(scan_status=scan["status"], window={
            key: scan["window"][key] for key in ("start", "end")})
        result["metrics"].update({key: _count(scan["statistics"].get(key)) for key in (
            "merged_prs", "presubmit_attempts", "failed_attempts", "failed_runs")})
        if scan["status"] != "unavailable":
            legacy = scan["schema_version"] == 4
            if legacy:
                result["metrics"]["failed_runs"] = result["metrics"]["failed_attempts"]
                result["comparison_status"] = "unavailable"
                result.setdefault("notice", "This older scan lacks the comparison evidence needed to qualify flakes. "
                                            "Run a fresh scan.")
            attempts = result["metrics"]["presubmit_attempts"]
            result["no_attempts"] = scan["status"] == "complete" and attempts == 0
            result["no_failures"] = scan["status"] == "complete" and bool(attempts) and (
                result["metrics"]["failed_attempts"] == 0 if legacy else not scan["failed_runs"])
            if (root / "deep-dive.json").exists():
                deep = _read(root / "deep-dive.json")
                presentation = _presentation(deep, scan, component, repo)
                result["metrics"].update(presentation.pop("metrics"))
                result.update(presentation)
                if deep.get("run_selection") == "repeated_jobs_only":
                    result.setdefault("notice", "This investigation covered only repeated job failures. "
                                                "Run a fresh scan for full coverage.")
    except (OSError, KeyError, TypeError, ValueError, AttributeError, OverflowError):
        if result["scan_status"] == "not_collected":
            result["scan_status"] = "unavailable"
        result["notice"] = "Some saved Flake Hunter data is invalid or does not match this report."
    return result
