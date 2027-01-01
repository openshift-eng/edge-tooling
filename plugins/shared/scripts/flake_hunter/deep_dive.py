"""Enrich failed Flake Hunter runs with replayable, structured evidence."""

import json
import re
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from . import BUCKET, PROW_VIEW, REPOSITORIES, SCHEMA_VERSION
from . import ci_incidents, classification, evidence, report
from .collector import ARTIFACT_LIMIT, CollectionError, GcsClient

SNAPSHOT_FILE = "manifest.json"
VERSION = 3
JOB = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
BUILD = re.compile(r"[0-9]{1,30}")
SHA = re.compile(r"[a-fA-F0-9]{40}")
ARTIFACT_ERRORS = (OSError, ValueError, ET.ParseError, LookupError, AttributeError, TypeError, RecursionError)
ARCH = re.compile(r"(?:^|[-_])(arm64|arm|amd64|ppc64le|s390x)(?:$|[-_])")
LVMS_AMD64_TARGET = re.compile(
    r"e2e-aws(?:-single-node(?:-integration-tests)?|-(?:disc-)?(?:sno|mno)-qe-integration-tests)?"
)
BASE_FILES = (evidence.OPERATOR_JUNIT, evidence.JOB_JUNIT, evidence.OPERATOR_LOG,
              "podinfo.json", "prowjob.json")
TEST_PHASE = "Run multi-stage test test phase"
TEST_RESULT_STEPS = {
    "Run multi-stage step openshift-microshift-e2e-metal-tests": evidence.ROBOT_JUNIT,
    "Run multi-stage step openshift-microshift-e2e-origin-conformance": evidence.CONFORMANCE_JUNIT,
    "Run multi-stage step e2e-test": evidence.GINKGO_TEXT,
    "Run multi-stage step e2e-test-aws": evidence.GINKGO_TEXT,
    "Run multi-stage step lvms-sno-integration-test": evidence.LVMS_LOG,
    "Run multi-stage step lvms-mno-integration-test": evidence.LVMS_LOG,
    "Run test test-unit - container test": evidence.GO_TEST_LOG,
    "Run test test-unit": evidence.GO_TEST_LOG,
    "Run test test - container test": evidence.GO_TEST_LOG,
}


def _run_key(run):
    return run["pr"], run["job"], run["build_id"]


def _run_prefix(repo, run):
    if (type(run["pr"]) is not int or run["pr"] <= 0 or not JOB.fullmatch(run["job"])
            or not BUILD.fullmatch(run["build_id"])):
        raise ValueError("invalid PR, job or build ID in deep-dive input")
    return f"pr-logs/pull/{repo.replace('/', '_')}/{run['pr']}/{run['job']}/{run['build_id']}"


def _runs(source, field="failed_runs"):
    """Use source identities, never arbitrary run URLs supplied in a report."""
    repo = source.get("repo")
    if not repo or REPOSITORIES.get(source.get("component")) != repo:
        raise ValueError("unsupported component or repository in flakes.json")
    runs = {}
    for failed in source.get(field, []):
        run = {**{field: failed[field] for field in ("pr", "job", "build_id")},
               "commit": failed.get("commit"), "base_commit": failed.get("base_commit")}
        if any(value is not None and not SHA.fullmatch(value)
               for value in (run["commit"], run["base_commit"])):
            raise ValueError("invalid commit in flakes.json")
        if field == "comparison_runs" and (failed.get("result") != "SUCCESS" or not run["commit"]):
            raise ValueError("comparison runs must be successful and attributable")
        _run_prefix(repo, run)
        key = _run_key(run)
        if key in runs and runs[key] != run:
            raise ValueError("conflicting commits for a failed build in flakes.json")
        runs[key] = run
    return [runs[key] for key in sorted(runs)]


def _artifact_path(root, repo, run, name):
    """Use only relative evidence paths inside the snapshot."""
    parts = PurePosixPath(name).parts
    if any(part in {"..", "/", "."} for part in parts) or name != "/".join(parts):
        raise ValueError("invalid artifact path in deep-dive snapshot")
    path = root / _run_prefix(repo, run) / name
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("artifact path escapes the deep-dive snapshot")
    return path


def _collect_run(client, root, component, repo, run, wanted=None):
    prefix = _run_prefix(repo, run) + "/"
    files, gaps = [], []
    required = set()
    try:
        patterns = (("**/junit*.xml", "**/build-log.txt") if component == "microshift"
                    else ("**/build-log.txt",))
        if wanted is not None and wanted <= set(BASE_FILES):
            patterns = ()
        for pattern in patterns:
            for path in client.object_paths(prefix + "artifacts/", prefix + "artifacts/" + pattern):
                if path.startswith(prefix):
                    name = path[len(prefix):]
                    if evidence.artifact_match(component, name) and (
                            wanted is None or classification.artifact_key(name) in wanted):
                        required.add(name)
    except CollectionError as exc:
        gaps.append({"artifact": "artifacts/", "error": str(exc)})

    def save(name, listed=False):
        try:
            target = _artifact_path(root, repo, run, name)
            data = client.artifact(prefix + name)
        except (CollectionError, ValueError) as exc:
            gaps.append({"artifact": name, "error": str(exc)})
            return None
        if data is None:
            if listed:
                gaps.append({"artifact": name, "error": "listed artifact unavailable"})
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        files.append(name)
        return data

    for name in sorted(required):
        save(name, listed=True)
    # A failed setup step in JUnit can coexist with a more specific
    # infrastructure reason in ci-operator's structured log.
    for name in BASE_FILES:
        if wanted is None or name in wanted:
            save(name, listed=wanted is not None)
        elif wanted - set(BASE_FILES) and name in {evidence.OPERATOR_JUNIT, "podinfo.json"}:
            # Test comparison runs can publish partial reports even when
            # their infrastructure prevented test execution.
            save(name)
    if wanted is not None and wanted - set(BASE_FILES) - {classification.artifact_key(name) for name in required}:
        gaps.append({"artifact": "artifacts/", "error": "comparison test artifact not published"})
    return {**run, "artifacts": sorted(files), "gaps": gaps}


def collect(source, root, *, jobs=8, client=None, progress=print):
    """Collect artifacts of every failed run the scan recorded."""
    if not isinstance(source, dict) or source.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("expected a current Flake Hunter flakes.json")
    runs = _runs(source)
    try:
        root.mkdir(parents=True)
    except FileExistsError as exc:
        raise FileExistsError(f"deep-dive snapshot already exists: {root}; use a fresh --workdir") from exc
    component, repo = source["component"], source["repo"]
    client = client or GcsClient()
    progress(f"Inspecting {len(runs)} distinct failed presubmit runs")
    with ThreadPoolExecutor(jobs) as pool:
        pending = [pool.submit(_collect_run, client, root, component, repo, run) for run in runs]
        results = []
        for count, task in enumerate(as_completed(pending), 1):
            results.append(task.result())
            if count % 50 == 0:
                progress(f"Collected artifacts for {count}/{len(runs)} failed presubmit runs")
        comparisons = []
        heads = source.get("pr_heads", {})
        wanted = defaultdict(set)
        comparison_heads = set()
        if source.get("comparison_runs"):
            for saved in results:
                failed = _findings(root, component, repo, saved)
                for item in failed["findings"]:
                    path = classification.comparison_artifact(item)
                    if item["category"] == "interrupted" or not classification.supports_passes(path):
                        continue
                    key = classification.artifact_key(path)
                    wanted[classification.revision(saved)].add(key)
                    comparison_heads.add((saved["pr"], saved["job"], saved["commit"]))
                    head = heads.get(str(saved["pr"]))
                    if saved["commit"] and head and head != saved["commit"]:
                        wanted[(saved["pr"], saved["job"], head)].add(key)
        pending = []
        for run in _runs(source, "comparison_runs"):
            head_key = run["pr"], run["job"], run["commit"]
            keys = wanted.get(classification.revision(run), set()) | wanted.get(
                head_key, set())
            if keys:
                pending.append(pool.submit(_collect_run, client, root, component, repo, run, keys))
            elif not run["base_commit"] and head_key in comparison_heads:
                comparisons.append({**run, "artifacts": [], "gaps": []})
        if pending:
            progress(f"Checking explicit pass evidence in {len(pending)} successful comparison runs")
        comparisons.extend(task.result() for task in as_completed(pending))
    manifest = {
        "snapshot_version": VERSION, "component": component, "repo": repo,
        "window": source["window"], "scan_status": source["status"],
        "failed_run_count": len(runs), "runs": sorted(results, key=_run_key),
        "pr_heads": heads, "comparisons": sorted(comparisons, key=_run_key),
        "overrides": source.get("overrides", []),
    }
    (root / SNAPSHOT_FILE).write_text(report.canonical_json(manifest), encoding="utf-8")
    progress(f"Saved artifact snapshot: {root}")


def _artifact_error(path, exc):
    message = (exc.strerror or "could not read saved artifact") if isinstance(exc, OSError) else str(exc)
    return {"artifact": path, "error": message}


def _findings(root, component, repo, run):
    prefix = _run_prefix(repo, run)
    run_url = f"{PROW_VIEW}/{prefix}"
    gaps = list(run["gaps"])
    results = []
    branch = None
    test_files = []
    bootstrap_files = []
    for name in sorted(set(run["artifacts"])):
        if name not in BASE_FILES and not evidence.artifact_match(component, name):
            raise ValueError(f"unsupported artifact in deep-dive snapshot: {name}")
        test_artifact = artifact_is_test(component, name)
        try:
            with _artifact_path(root, repo, run, name).open("rb") as stream:
                data = stream.read(ARTIFACT_LIMIT + 1)
            if len(data) > ARTIFACT_LIMIT:
                raise ValueError(f"artifact exceeds {ARTIFACT_LIMIT} bytes")
            if name == "prowjob.json":
                prowjob = json.loads(data)
                value = prowjob.get("spec", {}).get("refs", {}).get("base_ref")
                branch = value if isinstance(value, str) else None
                continue
            if name == "podinfo.json":
                found = evidence.pod_failures(data)
            elif name == evidence.OPERATOR_JUNIT:
                found = evidence.operator_failures(data)
            elif name == evidence.JOB_JUNIT:
                found = evidence.job_failures(data)
            elif name == evidence.OPERATOR_LOG:
                found = evidence.operator_log_failures(data)
            elif component == "microshift":
                if evidence.GO_TEST_LOG.fullmatch(name):
                    found = evidence.go_test_failures(data)
                elif evidence.CONFORMANCE_JUNIT.fullmatch(name):
                    found = evidence.conformance_failures(data)
                else:
                    found = evidence.robot_failures(name, data)
            elif evidence.GINKGO_TEXT.fullmatch(name):
                found = evidence.ginkgo_text_failures(
                    data, on_gap=lambda error, artifact=name: gaps.append({"artifact": artifact, "error": error}))
            else:
                found = evidence.lvms_failures(data)
            entries = list(found)
        except ARTIFACT_ERRORS as exc:
            gaps.append(_artifact_error(name, exc))
            continue
        if test_artifact:
            if entries and all(item.get("reason") == "ginkgo_toolchain" for item in entries):
                bootstrap_files.append(name)
            else:
                test_files.append(name)
        results.extend({**item, "artifact": name, "artifact_url": (
            f"https://storage.googleapis.com/{BUCKET}/{quote(f'{prefix}/{name}', safe='/')}")}
                       for item in entries)
    for step in {item["name"] for item in results if item["category"] == "ci_step"} & TEST_RESULT_STEPS.keys():
        pattern = TEST_RESULT_STEPS[step]
        if not any(pattern.fullmatch(name) for name in (*test_files, *bootstrap_files)):
            gaps.append({"artifact": "artifacts/", "error": f"{step}: no readable test results"})
    incomplete_tests = any(
        gap["artifact"] == "artifacts/" or artifact_is_test(component, gap["artifact"]) for gap in gaps)
    return {
        **{field: run.get(field) for field in ("pr", "job", "commit", "base_commit", "build_id")},
        "run_url": run_url, "branch": branch, "architecture": job_architecture(component, run["job"], branch),
        "test_evidence": "partial" if incomplete_tests else "available" if test_files else "unavailable",
        "test_execution_invalidated": any(item.get("invalidates_tests") for item in results),
        "status": ("partial" if gaps or incomplete_tests else "complete") if results else "unavailable",
        "findings": sorted(results, key=report.canonical_json),
        "gaps": sorted(gaps, key=lambda gap: (gap["artifact"], gap["error"])),
    }


def _comparison(root, repo, run):
    prefix = _run_prefix(repo, run)
    gaps = list(run["gaps"])
    missing = [field for field in ("commit", "base_commit") if not run.get(field)]
    if missing:
        gaps.append({"artifact": "prowjob.json", "error": f"Missing revision metadata: {', '.join(missing)}"})
    passes = []
    conformance = defaultdict(set)
    conformance_links = {}
    invalidated = False
    for path in sorted(set(run["artifacts"])):
        if not classification.supports_passes(path) and path != "podinfo.json":
            raise ValueError(f"unsupported comparison artifact: {path}")
        try:
            with _artifact_path(root, repo, run, path).open("rb") as stream:
                data = stream.read(ARTIFACT_LIMIT + 1)
            if len(data) > ARTIFACT_LIMIT:
                raise ValueError(f"artifact exceeds {ARTIFACT_LIMIT} bytes")
            if path == "podinfo.json":
                invalidated |= any(item.get("invalidates_tests") for item in evidence.pod_failures(data))
                continue
            if path == evidence.OPERATOR_JUNIT:
                invalidated |= any(item.get("invalidates_tests") for item in evidence.operator_failures(data))
            if evidence.CONFORMANCE_JUNIT.fullmatch(path):
                outcomes = classification.conformance_outcomes(path, data)
                keys = []
            else:
                outcomes = {}
                keys = list(classification.passes(path, data))
        except ARTIFACT_ERRORS as exc:
            gaps.append(_artifact_error(path, exc))
            continue
        link = {"build_id": run["build_id"],
                "artifact_url": f"https://storage.googleapis.com/{BUCKET}/{quote(f'{prefix}/{path}', safe='/')}"}
        passes.extend((key, link) for key in keys)
        for key, states in outcomes.items():
            conformance[key].update(states)
            if True in states:
                conformance_links.setdefault(key, link)
    # Timestamped files for the same conformance target share testcase keys.
    passes.extend((key, conformance_links[key]) for key, states in conformance.items() if states == {True})
    return {**run, "passes": passes, "gaps": gaps, "test_execution_invalidated": invalidated}


def job_architecture(component, job, base_ref):
    """Identify the intended test architecture, not the CI runner's CPU."""
    if not base_ref:
        return None
    prefix = f"pull-ci-{REPOSITORIES[component].replace('/', '-')}-{base_ref.replace('/', '-')}-"
    if not job.startswith(prefix):
        return None
    # Branch names can contain both "e2e-" and architecture tokens.
    target = re.search(r"(?:^|-)e2e-[\w.-]+$", job[len(prefix):])
    if not target:
        return None
    name = target[0].removeprefix("-")
    if "multi-arch" in name or "multiarch" in name:
        return None
    match = ARCH.search(name)
    if match:
        return "arm64" if match[1] == "arm" else match[1]
    # The MicroShift AWS scenario jobs use x86 instance types unless their
    # target specifies ARM. The standard LVMS AWS IPI workflows default
    # OCP_ARCH to amd64; do not apply that default to build or HyperShift jobs.
    if ((component == "microshift" and re.match(r"e2e-aws-tests(?:-|$)", name))
            or (component == "lvm-operator" and LVMS_AMD64_TARGET.fullmatch(name))):
        return "amd64"
    return None


def artifact_is_test(component, name):
    if component == "microshift":
        # Phase JUnit is scenario orchestration, not individual test results.
        return bool(evidence.GO_TEST_LOG.fullmatch(name)
                    or evidence.CONFORMANCE_JUNIT.fullmatch(name)
                    or (evidence.ROBOT_JUNIT.fullmatch(name)
                        and not PurePosixPath(name).parent.name.startswith("phase_")))
    return bool(evidence.LVMS_LOG.fullmatch(name) or evidence.GINKGO_TEXT.fullmatch(name))


def _aggregate(runs, *, candidates_only=False):
    groups = defaultdict(dict)
    dimensions = ("category", "name", "scenario", "suite", "test_case", "source", "reason", "incident")
    for run in runs:
        findings = ci_incidents.candidates(run["findings"]) if candidates_only else run["findings"]
        test_artifacts = {item["artifact"] for item in findings
                          if item["category"] in {"test", "interrupted"} or item.get("hook")
                          or item.get("reason") == "ginkgo_toolchain"
                          or (item.get("suite") and item.get("scenario"))}
        has_test_step = any(item["name"].startswith("Run multi-stage step ")
                            for item in findings)
        for finding in findings:
            if finding["category"] == "ci_step":
                step = finding["name"]
                pattern = TEST_RESULT_STEPS.get(step)
                if ((step == TEST_PHASE and (test_artifacts or has_test_step))
                        or (pattern and any(pattern.fullmatch(name) for name in test_artifacts))):
                    continue
            key = tuple(finding.get(field, "") for field in dimensions)
            observation = {field: finding[field] for field in (
                "artifact_url", "detail", "source", "hook", "test_phase", "test_scope",
                "classification", "passing_evidence",
                "override_evidence", "related")
                           if field in finding}
            observation_key = (_run_key(run), report.canonical_json(observation))
            groups[key].setdefault(observation_key, {
                **{field: run[field] for field in (
                    "pr", "job", "commit", "build_id", "branch", "architecture", "run_url")},
                **observation,
            })
    findings = []
    for key, matches in groups.items():
        items = [matches[observation_key] for observation_key in sorted(matches)]
        findings.append({
            **{field: value for field, value in zip(dimensions, key) if value and field != "incident"},
            "affected_pr_count": len({match["pr"] for match in items}),
            "failed_run_count": len({_run_key(match) for match in items}),
            "branches": sorted({match["branch"] for match in items if match["branch"]}),
            "evidence": items,
        })
    findings.sort(key=lambda item: (
        -item["affected_pr_count"], -item["failed_run_count"],
        item["name"], tuple(item.get(field, "") for field in dimensions)))
    return findings


def analyze(root):
    manifest = json.loads((root / SNAPSHOT_FILE).read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("unsupported deep-dive artifact snapshot")
    component, repo = manifest.get("component"), manifest.get("repo")
    version = manifest.get("snapshot_version")
    if (version not in {1, 2, VERSION} or not repo
            or REPOSITORIES.get(component) != repo):
        raise ValueError("unsupported deep-dive artifact snapshot")
    runs = [_findings(root, component, repo, run)
            for run in sorted(manifest["runs"], key=_run_key)]
    overrides = {_run_key(event): event for event in manifest.get("overrides", [])}
    for run in runs:
        event = overrides.get(_run_key(run))
        if run["commit"] and event:
            run["override"] = event
            if not any(finding["category"] != "interrupted" for finding in run["findings"]):
                run["findings"].append({"category": "ci_step", "name": run["job"],
                                        "artifact": "", "detail": "Presubmit failed before an applied Prow override."})
    comparisons = [_comparison(root, repo, run) for run in sorted(manifest.get("comparisons", []), key=_run_key)]
    failed_comparisons = [
        _comparison(root, repo, {**run, "artifacts": [path for path in run["artifacts"]
                                                     if classification.supports_passes(path)], "gaps": []})
         for run in sorted(manifest["runs"], key=_run_key)
    ]
    failures_by_key = {_run_key(run): run for run in runs}
    for comparison in failed_comparisons:
        if comparison["gaps"]:
            failures_by_key[_run_key(comparison)]["comparison_gaps"] = comparison["gaps"]
    classification.classify(runs, comparisons + failed_comparisons, manifest.get("pr_heads", {}))
    counts = Counter(run["status"] for run in runs)
    candidates = _aggregate(runs, candidates_only=True)
    return {
        "schema_version": VERSION, "component": component, "repo": repo,
        "window": manifest["window"], "scan_status": manifest["scan_status"],
        "run_selection": "repeated_jobs_only" if version == 1 else "all_failed_runs",
        "status": ("unavailable" if manifest["scan_status"] == "unavailable"
                   or runs and counts["unavailable"] == len(runs)
                   else "partial" if version == 1 or manifest["scan_status"] != "complete"
                   or counts["partial"] or counts["unavailable"]
                   else "complete"),
        "statistics": {
            "failed_builds": len(runs),
            "affected_prs": len({run["pr"] for run in runs}),
            "complete_builds": counts["complete"], "partial_builds": counts["partial"],
            "unavailable_builds": counts["unavailable"],
        },
        "findings": _aggregate(runs), "runs": runs,
        "candidate_findings": candidates,
        "comparison_status": ("unavailable" if version < VERSION and not candidates else
                              "partial" if version < VERSION or any(
                                  run["gaps"] for run in (*comparisons, *failed_comparisons)) else "complete"),
        "comparisons": [{key: value for key, value in run.items() if key != "passes"} for run in comparisons],
    }


def check_output(output, root, source=None):
    protected = ([Path(source)] if source is not None else [])
    if (output.resolve().is_relative_to(root.resolve()) or any(
        output.resolve() == path.resolve() or (output.exists() and path.exists() and output.samefile(path))
        for path in protected
    )):
        raise ValueError("deep-dive report must not overwrite its source or artifact snapshot")
    if output.exists() or output.is_symlink():
        raise FileExistsError(f"deep-dive report already exists: {output}; choose a fresh --output")


def write_output(output, result, root, source=None):
    check_output(output, root, source)
    # Refuse to clobber a scan report or previous deep dive through an alias.
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as stream:
        stream.write(report.canonical_json(result))
