"""Group related test and CI symptoms without changing qualification."""

import re
from collections import defaultdict

from . import evidence

TEST_CATEGORIES = {"test", "interrupted"}
PHASE = re.compile(r"Run multi-stage test (?:pre|test|post) phase")
STEP = "Run multi-stage step "
POD = re.compile(r'\bpod "([^"]+)"')
SSH_TIMEOUT = re.compile(r"ssh: connect to host (\S+) port (\d+): Connection timed out")


def _attach(primary, related):
    primary.setdefault("related", []).append({
        "name": related["name"], "detail": related["detail"],
        "artifact_url": related.get("artifact_url", ""),
    })
    primary["related"].extend(related.get("related", []))


def candidates(findings):
    """Only link known wrappers, identical suite failures, and evidenced cascades."""
    selected = [f.copy() for f in findings if f["classification"] == "flake_candidate"]
    ci = [f for f in selected if f["category"] not in TEST_CATEGORIES]
    removed = set()
    steps = [f for f in ci if f["artifact"] == evidence.OPERATOR_JUNIT and f["name"].startswith(STEP)]

    for wrapper in ci:
        if wrapper["artifact"] != evidence.OPERATOR_JUNIT or not PHASE.fullmatch(wrapper["name"]):
            continue
        pods = POD.findall(wrapper["detail"])
        if not pods:
            continue
        matches = [f for f in steps if pods[0].endswith("-" + f["name"].removeprefix(STEP))]
        if len(matches) == 1:
            _attach(matches[0], wrapper)
            removed.add(id(wrapper))

    # Cleanup steps from the same bare-metal workflow can fail because they
    # cannot reach the same host as reservation. Require the identical SSH
    # endpoint and symptom; unrelated cleanup failures stay independent.
    reservations = [f for f in steps if f["name"] == STEP + "baremetal-lab-pre-reserve-nodes"]
    if len(reservations) == 1:
        primary = reservations[0]
        timeout = SSH_TIMEOUT.search(primary["detail"])
        if timeout:
            for child in steps:
                if child["name"].startswith(STEP + "baremetal-lab-post-") and (
                        timeout.groups() in SSH_TIMEOUT.findall(child["detail"])):
                    _attach(primary, child)
                    removed.add(id(child))

    initialization = [f for f in ci if f["artifact"] == evidence.JOB_JUNIT and f["name"] == "initialize"]
    if initialization:
        for wrapper in ci:
            if wrapper.get("reason") == "building_graph":
                _attach(initialization[0], wrapper)
                removed.add(id(wrapper))

    suites = defaultdict(list)
    for item in selected:
        if item.get("test_scope") == "suite":
            suites[(item["artifact"], item["suite"], item["test_phase"], item["detail"])].append(item)
    for (_, suite, phase, detail), entries in suites.items():
        original = entries[0]
        scenario = original.get("scenario", "")
        short_suite = suite.removeprefix(scenario + ".") if suite != scenario else ""
        name = f"{short_suite} — suite {phase}" if short_suite else f"Suite {phase}"
        primary = {**original, "name": name, "incident": detail}
        for item in entries:
            _attach(primary, item)
            removed.add(id(item))
        selected.append(primary)
    return [f for f in selected if id(f) not in removed]
