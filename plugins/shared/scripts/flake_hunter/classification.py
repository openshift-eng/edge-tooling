"""Classify observations using explicit passes and applied Prow overrides."""

from collections import defaultdict
from pathlib import PurePosixPath

from . import evidence

INITIALIZE = "CI graph initialized"


def artifact_key(path):
    # Conformance JUnit names include the execution timestamp.
    return str(PurePosixPath(path).parent) if evidence.CONFORMANCE_JUNIT.fullmatch(path) else path


def supports_passes(path):
    return (path in {evidence.OPERATOR_JUNIT, evidence.JOB_JUNIT}
            or evidence.ROBOT_JUNIT.fullmatch(path) or evidence.CONFORMANCE_JUNIT.fullmatch(path)
            or evidence.GO_TEST_LOG.fullmatch(path)
            or evidence.LVMS_LOG.fullmatch(path) or evidence.GINKGO_TEXT.fullmatch(path))


def _case_key(path, name, suite=""):
    return artifact_key(path), name, suite


def comparison_artifact(finding):
    path = finding["artifact"]
    if (path == evidence.OPERATOR_LOG and finding.get("reason") == "building_graph"
            or path == evidence.JOB_JUNIT and finding["name"] == "initialize"):
        return evidence.OPERATOR_JUNIT
    return path


def outcome_key(finding):
    path = comparison_artifact(finding)
    if path != finding["artifact"]:
        return _case_key(evidence.OPERATOR_JUNIT, INITIALIZE)
    if evidence.GINKGO_TEXT.fullmatch(path):
        return _case_key(path, " ".join(filter(None, (finding.get("suite"), finding["name"]))))
    return _case_key(path, finding.get("case_name", finding["name"]),
                     finding.get("case_suite", finding.get("suite", "")))


def passes(path, data):
    if evidence.LVMS_LOG.fullmatch(path):
        yield from (_case_key(path, name) for name in evidence.lvms_passes(data))
    elif evidence.GINKGO_TEXT.fullmatch(path):
        yield from (_case_key(path, name) for name in evidence.ginkgo_passes(data))
    elif evidence.GO_TEST_LOG.fullmatch(path):
        yield from (_case_key(path, name, package) for name, package in evidence.go_test_passes(data))
    else:
        passed = list(evidence.junit_passes(data))
        if path == evidence.OPERATOR_JUNIT and any(
                evidence.IMAGE_BUILD.fullmatch(name) or name.startswith(("Run multi-stage step ", "Run test "))
                for name, _ in passed):
            # These are executed graph nodes, so initialization must have
            # completed. Successful jobs need not emit junit_job.xml.
            yield _case_key(path, INITIALIZE)
        for name, suite in passed:
            yield _case_key(path, name, suite)


def revision(run):
    return run["pr"], run["job"], run["commit"], run.get("base_commit")


def classify(runs, comparisons, heads):
    same_revision = defaultdict(list)
    final_revision = defaultdict(list)
    failures = defaultdict(set)
    final_failures = set()
    failed_cases = defaultdict(set)
    for run in runs:
        for finding in run["findings"]:
            key = outcome_key(finding)
            failed_cases[(*revision(run), run["build_id"])].add(key)
            failures[(*revision(run), finding["category"], finding.get("test_phase"),
                      finding.get("test_scope"), key)].add(run["build_id"])
            if run["commit"] and run["commit"] == heads.get(str(run["pr"])):
                final_failures.add((run["pr"], run["job"], key))

    for run in comparisons:
        run_revision = revision(run)
        for key, link in run["passes"]:
            if key in failed_cases[(*run_revision, run["build_id"])]:
                continue
            same_revision[(*run_revision, key)].append(link)
            if run["commit"] == heads.get(str(run["pr"])):
                final_revision[(run["pr"], run["job"], key)].append(link)

    for run in runs:
        for finding in run["findings"]:
            key = outcome_key(finding)
            category = finding["category"]
            passing = []
            # A clean run does not establish that an interrupted test executed.
            if run["commit"] and category != "interrupted":
                passing = [link for link in same_revision.get((*revision(run), key), [])
                           if link["build_id"] != run["build_id"]]
            head = heads.get(str(run["pr"]))
            final_key = run["pr"], run["job"], key
            override = run.get("override") if category != "interrupted" else None
            if passing or override:
                label = "flake_candidate"
            elif (run["commit"] and head and run["commit"] != head and category != "interrupted"
                    and final_key not in final_failures and (passing := final_revision.get(final_key, []))):
                label = "likely_wip"
            elif run["commit"] and len(failures[(*revision(run), category, finding.get("test_phase"),
                                                finding.get("test_scope"), key)]) > 1:
                label = "repeated_failure"
            else:
                label = "undetermined"
            finding["classification"] = label
            if passing:
                finding["passing_evidence"] = passing
            if override:
                finding["override_evidence"] = override
