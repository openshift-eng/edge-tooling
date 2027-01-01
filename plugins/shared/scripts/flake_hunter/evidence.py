"""Extract explicit failures from supported Prow artifacts."""

import json
import re
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import PurePosixPath

OPERATOR_JUNIT = "artifacts/junit_operator.xml"
JOB_JUNIT = "artifacts/junit_job.xml"
OPERATOR_LOG = "artifacts/ci-operator.log"
ROBOT_JUNIT = re.compile(
    r"artifacts/[^/]+/openshift-microshift-e2e-metal-tests/artifacts/scenario-info/"
    r"(?P<scenario>[^/]+)/(?:phase_[^/]+/)?junit\.xml"
)
CONFORMANCE_JUNIT = re.compile(
    r"artifacts/[^/]+/openshift-microshift-e2e-origin-conformance/"
    r"artifacts/junit/junit_e2e[^/]*\.xml"
)
LVMS_LOG = re.compile(r"artifacts/[^/]+/lvms-(?:sno|mno)-integration-test/build-log\.txt")
GINKGO_TEXT = re.compile(r"artifacts/[^/]+/e2e-test(?:-aws)?/build-log\.txt")
GO_TEST_LOG = re.compile(r"artifacts/(?:test|test-unit)/build-log\.txt")
ANSI_CODES = re.compile(r"\x1b\[[0-9;]*m")
# Ginkgo text summary: "[FAIL] <suite> [BeforeAll] <spec> [Serial]" then the source line.
GINKGO_SUMMARY_ENTRY = re.compile(r"^\s*\[FAIL\]\s+(.+)$")
GINKGO_NODE = re.compile(
    r"\[(BeforeSuite|AfterSuite|BeforeAll|BeforeEach|JustBeforeEach|JustAfterEach|AfterEach|AfterAll|It)\]"
)
GINKGO_DECORATOR = re.compile(r"\[(?:Serial|Ordered|FlakeAttempts:\d+)\]")
GINKGO_SOURCE = re.compile(r"^\s*(?P<source>\S+:\d+)\s*$")
GINKGO_FAILED_IN = re.compile(r"\[FAILED\] in \[\w+\] - (\S+:\d+) @")
GINKGO_BULLET = re.compile(r"^\s*\u2022\s*\[FAILED\]")
GINKGO_MESSAGE = re.compile(r"^\s*\[FAILED\] (?!in )(?P<message>.+)$")
GINKGO_DETAIL_SOURCE = re.compile(r"^\s*In \[\w+\] at: (\S+:\d+)(?: @|$)")
GINKGO_RAN = re.compile(r"^Ran \d+ of \d+ Specs in ", re.MULTILINE)
GINKGO_FAILED_COUNT = re.compile(r"(?m)^FAIL! -- \d+ Passed \| (\d+) Failed\b")
GINKGO_SUCCESS = re.compile(r"(?m)^SUCCESS! -- \d+ Passed \| 0 Failed\b")
GINKGO_PASSED_SPEC = re.compile(r"^• \[[\d.]+ seconds?\]$")
GINKGO_TOOLCHAIN = re.compile(r"(?m)^go: [^\n]*github\.com/onsi/ginkgo/[^\n]* requires go >= [^\n]+")
GINKGO_SUITE_HOOKS = {"BeforeSuite", "AfterSuite", "BeforeAll", "AfterAll"}
GO_TEST_RESULT = re.compile(r"^--- (PASS|FAIL|SKIP): (\S+) \(([^)\n]+)\)")
GO_PACKAGE_RESULT = re.compile(r"^(?:ok *|FAIL)\t(\S+)\t", re.MULTILINE)
IMAGE_BUILD = re.compile(r"Build image (?P<image>.+?) from the repository")
BUILD_FAILED = re.compile(r"\bfailed\b")
BUILD_REASON = re.compile(r"\bwith reason ([\w.-]+):")
ROBOT_INTERRUPTED = re.compile(
    r"^(?:(?:Parent suite )?(?:setup|teardown) failed:\s*)?"
    r"(?:Execution terminated by signal|Test execution stopped due to a fatal error)\b",
    re.IGNORECASE,
)
ROBOT_LIFECYCLE = re.compile(r"^(?P<parent>Parent suite )?(?P<phase>setup|teardown) failed:\s*", re.IGNORECASE)
ROBOT_ALSO_LIFECYCLE = re.compile(r"\s+Also (?=(?:Parent suite )?(?:setup|teardown) failed:)", re.IGNORECASE)
TEST_CASE = re.compile(r"-(\d+)-(?=\[OTP\]|\[LVMS\])")
STATE_REASON = re.compile(r"^Reporting job state 'failed' with reason '([^']+)'$")
INFRA_REASONS = {
    "initializing_namespace": "Namespace initialization failed",
    "pod_pending": "Pod did not start",
}
SETUP_REASONS = {"building_graph": "CI step graph construction failed"}
SETUP_STEPS = {
    "lvms-catalogsource", "operatorhub-subscribe-lvm-operator",
    "storage-create-lvm-cluster", "storage-create-aws-extra-disks", "ipi-install-install",
    "lvms-upgrade", "hypershift-hostedcluster-create-hostedcluster",
}
TEST_EXECUTION_STEPS = {
    "openshift-microshift-e2e-metal-tests", "openshift-microshift-e2e-origin-conformance",
    "e2e-test", "e2e-test-aws", "lvms-sno-integration-test", "lvms-mno-integration-test",
}
POD_REASONS = {
    "Evicted": "Pod evicted",
    "NodeLost": "Pod node lost",
    "OOMKilled": "CI runner exceeded its memory limit",
}


def artifact_match(component, path):
    if component == "microshift":
        return (ROBOT_JUNIT.fullmatch(path) or CONFORMANCE_JUNIT.fullmatch(path)
                or GO_TEST_LOG.fullmatch(path))
    return LVMS_LOG.fullmatch(path) or GINKGO_TEXT.fullmatch(path)


def _text(value):
    # Failure details are evidence, not keys. Keep reports small and readable.
    return " ".join(value.split())[:600] if isinstance(value, str) else ""


class _JunitTree(ET.TreeBuilder):
    def doctype(self, name, public_id, system_id):
        raise ValueError("JUnit artifacts must not declare a DTD")


def _junit_cases(data):
    root = ET.fromstring(data, parser=ET.XMLParser(target=_JunitTree()))
    if root.tag not in {"testsuite", "testsuites"}:
        raise ValueError("expected JUnit testsuite or testsuites")

    stack = [(root, ())]
    while stack:
        element, suites = stack.pop()
        if element.tag == "testsuite" and element.get("name"):
            suites = (*suites, element.get("name"))
        if element.tag == "testcase" and element.get("name"):
            yield element, suites
        elif element.tag in {"testsuite", "testsuites"}:
            stack.extend((child, suites) for child in reversed(element))


def _junit_failures(data):
    for element, suites in _junit_cases(data):
        failed = next((child for child in element if child.tag in {"failure", "error"}), None)
        if failed is not None and element.find("skipped") is None:
            yield element, suites, (failed.get("message") or "").strip(), "".join(failed.itertext()).strip()


def junit_outcomes(data):
    states = defaultdict(set)
    for element, suites in _junit_cases(data):
        passed = (not any(child.tag in {"failure", "error", "skipped"} for child in element)
                  and element.get("status", "passed").lower() in {"passed", "pass", "run"})
        states[(element.get("name"), element.get("classname") or ".".join(suites))].add(passed)
    return states


def junit_passes(data):
    """Require an actual, non-skipped testcase, not merely a successful job."""
    yield from (key for key, outcomes in junit_outcomes(data).items() if outcomes == {True})


def robot_failures(path, data):
    scenario = ROBOT_JUNIT.fullmatch(path)["scenario"]
    phase = PurePosixPath(path).parent.name
    for case, suites, message, body in _junit_failures(data):
        name = case.get("name")
        detail = _text(message or body)
        if phase.startswith("phase_"):
            # The wrapper echoes the suite result. SOS collection is secondary.
            if name != "scenario_run_tests":
                yield {"category": "teardown" if name == "sos-report" else "setup",
                       "name": name, "scenario": scenario, "detail": detail,
                       "case_suite": case.get("classname") or ".".join(suites)}
        else:
            suite = case.get("classname") or ".".join(suites)
            text = message or body
            if ROBOT_INTERRUPTED.match(message) or ROBOT_INTERRUPTED.match(body):
                yield {"category": "interrupted", "name": name, "scenario": scenario,
                       "suite": suite, "detail": detail}
                continue
            for part in ROBOT_ALSO_LIFECYCLE.split(text):
                lifecycle = ROBOT_LIFECYCLE.match(part)
                phase = lifecycle["phase"].lower() if lifecycle else ""
                shared = lifecycle and lifecycle["parent"]
                finding = {"category": "test", "name": name, "scenario": scenario,
                           "suite": suite, "detail": _text(part if shared or not lifecycle else part[lifecycle.end():])}
                if phase:
                    finding["test_phase"] = phase
                if shared:
                    finding["test_scope"] = "suite"
                yield finding


def conformance_failures(data):
    for case, suites, message, body in _junit_failures(data):
        suite = case.get("classname") or ".".join(suites)
        yield {"category": "test", "name": case.get("name"), "scenario": "conformance",
               "suite": suite, "detail": _text(message or body)}


def _lvms_results(data):
    text = data.decode("utf-8")
    decoder = json.JSONDecoder()
    found = False
    end = 0
    for start in re.finditer(r"(?m)^[ \t]*(\[)", text):
        if start.start(1) < end:
            continue
        try:
            entries, end = decoder.raw_decode(text, start.start(1))
        except ValueError:
            continue
        if not isinstance(entries, list) or not entries or not all(
            isinstance(entry, dict) and isinstance(entry.get("name"), str)
            and isinstance(entry.get("result"), str) for entry in entries
        ):
            continue
        found = True
        yield from entries
    if not found:
        raise ValueError("no LVMS test result array found")


def lvms_failures(data):
    for entry in _lvms_results(data):
        if entry["result"] != "failed" or not entry["name"].strip():
            continue
        case = TEST_CASE.search(entry["name"])
        result = {"category": "test", "name": entry["name"],
                  "detail": _text(entry.get("error")) or _text(entry.get("output"))}
        if case:
            result["test_case"] = case[1]
        yield result


def lvms_passes(data):
    results = defaultdict(set)
    for entry in _lvms_results(data):
        results[entry["name"]].add(entry["result"])
    return (name for name, statuses in results.items() if statuses == {"passed"} and name.strip())


def ginkgo_text_failures(data, *, on_gap=None):
    """Parse standard Ginkgo console output from e2e-test/build-log.txt.

    Uses the trailing "Summarizing N Failures" block for spec names and
    sources, matched with the detailed failure blocks for failure messages.
    Skipped specs never count as failures.
    """
    text = ANSI_CODES.sub("", data.decode("utf-8", errors="replace"))
    ran = bool(GINKGO_RAN.search(text))
    mismatch = GINKGO_TOOLCHAIN.search(text)
    if not ran and mismatch and not re.search(r"(?m)^Running Suite:", text):
        return [{"category": "setup", "name": "Ginkgo requires a newer Go version",
                 "reason": "ginkgo_toolchain", "detail": _text(mismatch[0])}]
    named, anonymous = _ginkgo_messages(text)
    summary = re.search(r"(?m)^[ \t]*Summarizing (\d+) Failures?:[ \t]*$", text)
    specs = []
    if summary:
        lines = text[summary.end():].splitlines()
        entry = None
        for line in lines:
            if line.startswith(("Ran ", "FAIL!", "---")):
                break
            match = GINKGO_SUMMARY_ENTRY.match(line)
            if match:
                entry = _ginkgo_spec(match[1])
                continue
            source = GINKGO_SOURCE.match(line)
            if entry and source:
                specs.append((*entry, source["source"]))
                entry = None
    footer = GINKGO_FAILED_COUNT.search(text)
    expected = max(int(summary[1]) if summary else 0, int(footer[1]) if footer else 0)
    summary_specs = set(specs)
    # Named details can recover tests omitted by a truncated summary.
    specs.extend(spec for spec in named if spec not in summary_specs)
    missing = not ran or expected > len(set(specs)) or (not specs and anonymous)
    if missing:
        message = "no Ginkgo spec summary found" if not ran else "incomplete Ginkgo failure summary"
        if not specs:
            raise ValueError(message)
        if on_gap is not None:
            on_gap(message)
    counts = Counter(spec[-1] for spec in specs)
    named_sources = {spec[-1] for spec in named}
    failures = []
    for spec in dict.fromkeys(specs):
        suite, hook, name, source = spec
        candidates = named.get(spec, set())
        if not candidates and counts[source] == 1 and source not in named_sources:
            candidates = anonymous.get(source, set())
        detail = next(iter(candidates)) if len(candidates) == 1 else ""
        finding = {"category": "test", "name": name, "suite": suite, "source": source, "detail": _text(detail)}
        if hook:
            finding["hook"] = hook
        if hook and hook != "It":
            finding["test_phase"] = "setup" if "Before" in hook else "teardown"
            if hook in GINKGO_SUITE_HOOKS:
                finding["test_scope"] = "suite"
        failures.append(finding)
    return failures


def _ginkgo_description(text):
    words = text.split()
    while words and GINKGO_DECORATOR.fullmatch(words[-1]):
        words.pop()
    return " ".join(words)


def _ginkgo_spec(text):
    description = _ginkgo_description(text)
    node = GINKGO_NODE.search(description)
    if node:
        return description[:node.start()].strip(), node[1], description[node.end():].strip() or description
    return "", "", description


def ginkgo_passes(data):
    """Read named passes from a completed verbose Ginkgo run."""
    text = ANSI_CODES.sub("", data.decode("utf-8", errors="replace"))
    if not (GINKGO_SUCCESS.search(text) or GINKGO_FAILED_COUNT.search(text)) or not GINKGO_RAN.search(text):
        return
    outcomes = defaultdict(set)
    for block in re.split(r"(?m)^-{10,}[ \t]*$", text):
        lines = block.strip().splitlines()
        if len(lines) < 3:
            continue
        if GINKGO_SOURCE.fullmatch(lines[1]) and not lines[0].startswith(("[", "•", "S ")):
            name = _ginkgo_description(lines[0])
            outcomes[name].add(bool(GINKGO_PASSED_SPEC.fullmatch(lines[-1])))
    yield from (name for name, states in outcomes.items() if states == {True})


def _ginkgo_messages(text):
    """Correlate details by full spec and source, never by source alone for shared hooks."""
    named, anonymous = defaultdict(set), defaultdict(set)
    anchor, source, spec, detail = None, None, None, None
    in_block = False

    def save():
        location = source or anchor
        if location:
            if spec:
                messages = named[(*spec, location)]
                if detail:
                    messages.add(detail)
            elif detail:
                anonymous[location].add(detail)

    for line in text.splitlines():
        if match := GINKGO_FAILED_IN.search(line):
            save()
            anchor, source, spec, detail = match[1], None, None, None
            in_block = False
        elif GINKGO_BULLET.match(line):
            save()
            source, spec, detail = None, None, None
            in_block = True
        elif in_block:
            if re.match(r"^\s*(?:-{10,}|Summarizing |Ran \d+ of )", line):
                save()
                anchor, source, spec, detail, in_block = None, None, None, None, False
            elif match := GINKGO_DETAIL_SOURCE.match(line):
                source = match[1]
            elif match := GINKGO_MESSAGE.match(line):
                detail = match["message"].strip()
            elif not spec and GINKGO_NODE.search(line) and line and not line[0].isspace():
                spec = _ginkgo_spec(line)
    save()
    return named, anonymous


def _go_test_outcomes(text):
    """Go buffers each package's test output before emitting its result line."""
    pending = []
    for line in text.splitlines():
        if match := GO_TEST_RESULT.match(line):
            pending.append(match.groups())
        elif match := GO_PACKAGE_RESULT.match(line):
            yield from ((match[1], *result) for result in pending)
            pending.clear()
    yield from (("", *result) for result in pending)


def go_test_failures(data):
    """Parse named failures, retaining incomplete logs without inventing a package."""
    text = ANSI_CODES.sub("", data.decode("utf-8", errors="replace"))
    failures = {}
    for package, status, name, duration in _go_test_outcomes(text):
        if status == "FAIL":
            finding = {"category": "test", "name": name, "detail": f"failed after {duration}"}
            if package:
                finding["suite"] = package
            failures.setdefault((package, name), finding)
    if not failures and not GO_PACKAGE_RESULT.search(text):
        raise ValueError("no go test output found")
    return list(failures.values())


def go_test_passes(data):
    """An `ok` package line alone does not identify which tests ran."""
    outcomes = defaultdict(set)
    text = ANSI_CODES.sub("", data.decode("utf-8", errors="replace"))
    for package, status, name, _ in _go_test_outcomes(text):
        if package:
            outcomes[(name, package)].add(status)
    yield from (key for key, states in outcomes.items() if states == {"PASS"})


def job_failures(data):
    """Parse junit_job.xml: job initialization and dependency failures."""
    for case, suites, message, body in _junit_failures(data):
        name = case.get("name") or "job"
        yield {"category": "setup", "name": name, "case_suite": case.get("classname") or ".".join(suites),
               "detail": _text(message or body)}


def _build_reason(text):
    normalized = " ".join(text.split())
    failed = BUILD_FAILED.search(normalized)
    if failed and (reason := BUILD_REASON.search(normalized, failed.end())):
        return reason[1]
    return ""


def operator_failures(data):
    for case, suites, message, body in _junit_failures(data):
        name = case.get("name")
        suite = case.get("classname") or ".".join(suites)
        image = IMAGE_BUILD.fullmatch(name)
        detail = _text(message or body)
        if image:
            reason = _build_reason(body) or _build_reason(message) or "image_build"
            yield {"category": "build", "name": image["image"], "case_name": name, "case_suite": suite,
                   "detail": detail,
                   "reason": reason}
            continue
        category = "ci_step"
        prefix = name.lower()
        step = prefix.removeprefix("run multi-stage step ")
        reason = ""
        if "pod pending for more than" in f"{message} {body}".lower():
            category, reason = "infrastructure", "pod_pending"
        elif (step in SETUP_STEPS or step.startswith("baremetal-lab-pre-") or prefix.startswith((
                "clone ", "import the release payload", "initialize ", "provision ", "deploy ", "install "))
                or prefix == "run multi-stage test pre phase"):
            category = "setup"
        elif (step.startswith(("baremetal-lab-post-", "aws-deprovision-"))
              or prefix.startswith(("cleanup ", "clean up ", "deprovision ", "gather "))
              or prefix == "run multi-stage test post phase"):
            category = "teardown"
        result = {"category": category, "name": name, "case_suite": suite, "detail": detail}
        if reason:
            result["reason"] = reason
        if reason == "pod_pending" and (
                step in SETUP_STEPS or step in TEST_EXECUTION_STEPS or step.startswith("baremetal-lab-pre-")
                or prefix.startswith("run test ")
                or prefix in {"run multi-stage test pre phase", "run multi-stage test test phase"}):
            result["invalidates_tests"] = True
        yield result


def _json_object(data):
    obj = json.loads(data)
    if not isinstance(obj, dict):
        raise ValueError("expected a JSON object")
    return obj


def pod_failures(data):
    pod = _json_object(data).get("pod")
    if not isinstance(pod, dict) or not isinstance(pod.get("status"), dict):
        raise ValueError("missing pod status")
    status = pod["status"]
    reason = status.get("reason")
    if reason in POD_REASONS:
        yield {"category": "infrastructure", "name": POD_REASONS[reason],
               "reason": reason, "detail": _text(status.get("message")), "invalidates_tests": True}
    for container in status.get("containerStatuses") or []:
        if container.get("name") != "test":
            continue
        termination = (container.get("state") or {}).get("terminated") or {}
        if termination.get("reason") == "OOMKilled" and reason != "OOMKilled":
            yield {"category": "infrastructure", "name": POD_REASONS["OOMKilled"],
                   "reason": "OOMKilled", "detail": _text(termination.get("message")), "invalidates_tests": True}


def operator_log_failures(data):
    """Use recognized structured reasons; a later 'unknown' adds no evidence."""
    reasons = set()
    for line in data.splitlines():
        if b"Reporting job state " not in line:
            continue
        try:
            message = _json_object(line).get("msg")
        except ValueError:
            continue
        match = STATE_REASON.fullmatch(message) if isinstance(message, str) else None
        if match:
            reasons.add(match[1].rsplit(":", 1)[-1])
    for reason in sorted(reasons):
        if reason in INFRA_REASONS:
            yield {"category": "infrastructure", "name": INFRA_REASONS[reason],
                   "reason": reason, "detail": "",
                   **({"invalidates_tests": True} if reason == "initializing_namespace" else {})}
        elif reason in SETUP_REASONS:
            yield {"category": "setup", "name": SETUP_REASONS[reason],
                   "reason": reason, "detail": ""}
