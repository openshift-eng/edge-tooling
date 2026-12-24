#!/usr/bin/env python3
"""Bounded, resumable scan manager for the OCPEDGE innovation-label eligibility check.

The **eligibility criteria** live in the reviewed policy document fetched by
``load_policy.py`` (``procedures/innovation-labeling.md`` in edge-context,
PR #123) — this module contains none of them. What this module does, fully
deterministically:

* **select** — from a pool of OCPEDGE tickets (fetched via MCP ``jira_search``),
  pick the next bounded batch of tickets that lack the ``OCPEDGE:Innovation``
  label and are not in a done-ish status, in a *stable, oldest-first* order
  (never "newest 25 every week"), skipping tickets already evaluated **at the
  same ticket revision and policy version** — so a changed ticket or a changed
  policy becomes a candidate again. Tickets awaiting recheck (carried forward
  past the label cap, or with failed writes) are always re-selected.
* **apply** — validate agent verdicts and produce a **write plan**. Always a
  pure dry run: never touches the state file. Eligible verdicts must state the
  matched criterion and quote supporting ticket text; ``apply`` verifies the
  quote actually appears in the ticket.
* **commit** — run **after** the Jira writes, with the actual outcomes
  (``{"labeled": [...], "failed": [...]}``): record progress only for tickets
  whose outcome is known. Not-eligible and insufficient-evidence verdicts are
  marked evaluated only at commit time; eligible tickets whose write was not
  attempted or failed stay retryable (carried forward, recheck required) and
  are never skipped by a later scan.

Verdicts (produced by the agent, applying the policy text to each ticket):

    eligible | not-eligible | insufficient-evidence

Usage:

    python3 innovation_scan.py select --tickets pool.json --state state.json \
        [--batch-size 25] [--policy-version <stamp>] [--output batch.json]
    python3 innovation_scan.py apply --tickets pool.json --state state.json \
        --verdicts verdicts.json [--label-cap 5] [--output write_plan.json]
    python3 innovation_scan.py commit --tickets pool.json --state state.json \
        --verdicts verdicts.json --outcomes outcomes.json [--label-cap 5]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from typing import Dict, List, Optional

INNOVATION_LABEL = "OCPEDGE:Innovation"
# The label exists per project (edge-context innovation-labeling policy, "Scope"):
# USHIFT (MicroShift) uses USHIFT:Innovation. An idea is labeled exactly once,
# in exactly one project; pass --label to scan the USHIFT variant.
VERDICTS = ("eligible", "not-eligible", "insufficient-evidence")
DEFAULT_BATCH_SIZE = 25          # pilot size per run (a working budget, not a Jira limit)
DEFAULT_LABEL_CAP = 5            # production cap on label additions per run

# Policy "Scope": only the team's issue types can carry the innovation label;
# Bugs never qualify. ("Ticket" is not a team type.)
IN_SCOPE_TYPES = {"Epic", "Spike", "Story", "Task"}

# Done-ish statuses across OCPEDGE issue types (Edge Scrum Law 07).
DONE_STATUSES = {"Closed", "Dev Complete", "Testing", "Release Pending"}


class ScanError(Exception):
    """Raised on invalid inputs or state corruption."""


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def load_json(path: str):
    if not os.path.exists(path):
        raise ScanError(f"file not found: {path}")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (json.JSONDecodeError, OSError) as exc:
        raise ScanError(f"cannot read {path}: {exc}") from exc


def write_json(path: str, data) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle, indent=2, ensure_ascii=False)
        handle.write("\n")


def as_issue(raw) -> Dict:
    """Normalize a Jira issue dict from an MCP jira_search dump."""
    if not isinstance(raw, dict) or "key" not in raw:
        raise ScanError(f"ticket without a key: {raw!r}")
    fields = raw.get("fields") or {}
    return {
        "key": raw["key"],
        "summary": fields.get("summary") or "",
        "description": fields.get("description") or "",
        "status": (fields.get("status") or {}).get("name") or "",
        "issuetype": (fields.get("issuetype") or {}).get("name") or "",
        "parent": (fields.get("parent") or {}).get("key") or "",
        "labels": fields.get("labels") or [],
        "created": fields.get("created") or "",
        "updated": fields.get("updated") or fields.get("created") or "",
    }


def ticket_text(issue: Dict) -> str:
    """Candidate body for evidence-quote verification."""
    return f"{issue['summary']}\n{issue['description']}"


def _quote_found(quote: str, issue: Dict) -> bool:
    """Check the supporting quote appears in the ticket, ignoring whitespace."""
    normalize = lambda s: re.sub(r"\s+", " ", s).strip()
    return normalize(quote) in normalize(ticket_text(issue))


def load_state(path: str) -> Dict:
    state = load_json(path) if os.path.exists(path) else {}
    for key in ("evaluated", "carried_forward", "recheck_required"):
        state.setdefault(key, [])
    state.setdefault("revisions", {})
    if any(not isinstance(state[key], list) for key in
           ("evaluated", "carried_forward", "recheck_required")) \
            or not isinstance(state["revisions"], dict):
        raise ScanError(f"corrupt state file {path}: expected lists and a revisions map")
    return state


def policy_changed(state: Dict, policy_version: Optional[str]) -> bool:
    """True when a given policy version differs from the recorded one.

    A policy revision invalidates earlier verdicts: every in-scope ticket
    becomes a candidate again for rescanning.
    """
    if not policy_version:
        return False
    recorded = state.get("policy_version")
    return recorded is not None and recorded != policy_version


def is_candidate(issue: Dict, state: Dict, policy_version: Optional[str] = None,
                label: str = INNOVATION_LABEL) -> bool:
    if label in issue["labels"]:
        return False
    if issue["issuetype"] not in IN_SCOPE_TYPES:  # Bugs (and Ticket) are out of scope
        return False
    if issue["status"] in DONE_STATUSES:
        return False
    if issue["key"] in state["recheck_required"]:
        return True  # carried forward or a failed write — always retryable
    if policy_changed(state, policy_version):
        return True  # criteria changed — rescan affected tickets
    if issue["key"] not in state["evaluated"]:
        return True
    # Evaluated at an older ticket revision — the ticket changed; re-evaluate.
    return state["revisions"].get(issue["key"]) != issue["updated"]


def sort_candidates(issues: List[Dict]) -> List[Dict]:
    """Oldest-first stable order, so the initial pass covers the whole backlog
    across runs instead of re-reading the newest slice every time."""
    return sorted(issues, key=lambda issue: (issue["created"], issue["key"]))


def select_batch(pool: List[Dict], state: Dict, batch_size: int,
                 policy_version: Optional[str] = None,
                 label: str = INNOVATION_LABEL) -> Dict:
    issues = [as_issue(raw) for raw in pool]
    candidates = sort_candidates(
        [i for i in issues if is_candidate(i, state, policy_version, label)])
    batch = candidates[:batch_size]
    remaining = len(candidates) - len(batch)
    return {
        "batch": batch,
        "policy_changed": policy_changed(state, policy_version),
        "recheck_due": sorted(set(state["recheck_required"]) &
                              {i["key"] for i in issues}),
        "scanned_so_far": len(state["evaluated"]),
        "remaining_after_batch": remaining,
        "complete": remaining == 0,
    }


def validate_verdict(verdict: Dict, issues: Dict[str, Dict],
                    label: str = INNOVATION_LABEL) -> Dict:
    key = verdict.get("key")
    if key not in issues:
        raise ScanError(f"verdict for unknown ticket {key!r}")
    result = verdict.get("verdict")
    if result not in VERDICTS:
        raise ScanError(f"verdict for {key} must be one of {VERDICTS}, got {result!r}")
    out = {
        "key": key,
        "verdict": result,
        "criterion": (verdict.get("criterion") or "").strip(),
        "evidence_quote": (verdict.get("evidence_quote") or "").strip(),
        "rationale": (verdict.get("rationale") or "").strip(),
    }
    if result == "eligible":
        if not out["criterion"]:
            raise ScanError(f"eligible verdict for {key} must state the matched criterion")
        if not out["evidence_quote"]:
            raise ScanError(f"eligible verdict for {key} must quote supporting ticket text")
        if not _quote_found(out["evidence_quote"], issues[key]):
            raise ScanError(
                f"evidence quote for {key} does not appear in the ticket summary/description — "
                f"re-read the ticket before claiming eligibility"
            )
        if issues[key]["issuetype"] not in IN_SCOPE_TYPES:
            raise ScanError(f"{key} is a {issues[key]['issuetype']} — the policy scope "
                            f"covers only {sorted(IN_SCOPE_TYPES)} (Bugs never qualify)")
        if issues[key]["status"] in DONE_STATUSES or label in issues[key]["labels"]:
            raise ScanError(f"{key} is done-ish or already labeled — out of scan scope")
        # Policy "Scope": child issues skip the label when their parent has it.
        # (When the parent is not in this pool, the agent fetches the parent chain;
        # the write plan's `parent` field lets the pre-write re-check confirm it.)
        parent = issues[key]["parent"]
        if parent and parent in issues and label in issues[parent]["labels"]:
            raise ScanError(f"{key} must skip the label: parent {parent} already carries it "
                            f"(label the single most senior issue exactly once)")
    return out


def apply_verdicts(pool: List[Dict], state: Dict, raw_verdicts: List[Dict], label_cap: int,
                   label: str = INNOVATION_LABEL) -> Dict:
    """Validate verdicts and produce the write plan. Pure: never touches state."""
    issues = {issue["key"]: issue for issue in (as_issue(raw) for raw in pool)}
    verdicts = [validate_verdict(v, issues, label) for v in raw_verdicts]

    eligible = [v for v in verdicts if v["verdict"] == "eligible"]
    # Policy "Scope": label the single most senior issue. If a parent and its
    # child are both eligible this run, the parent wins and the child is
    # demoted (relabeled when the parent chain does not carry it).
    eligible_keys = {v["key"] for v in eligible}
    demoted = [v for v in eligible if issues[v["key"]]["parent"] in eligible_keys]
    eligible = [v for v in eligible if v not in demoted]
    for v in demoted:
        v["verdict"] = "not-eligible"
        v["rationale"] = (v["rationale"] +
                          " — deferred: the most senior issue of this innovation "
                          f"({issues[v['key']]['parent']}) is labeled instead").strip(" ")
    # Eldest-first within the run, matching the overall scan order.
    eligible.sort(key=lambda v: (issues[v["key"]]["created"], v["key"]))

    to_label, carried = eligible[:label_cap], eligible[label_cap:]
    return {
        "verdicts": verdicts,
        "stats": {
            "batch_size": len(verdicts),
            "eligible": len(eligible),
            "not_eligible": sum(1 for v in verdicts if v["verdict"] == "not-eligible"),
            "insufficient_evidence": sum(
                1 for v in verdicts if v["verdict"] == "insufficient-evidence"),
            "labels_this_run": len(to_label),
            "cap": label_cap,
            "carried_forward": len(carried),
            "demoted_parent_wins": len(demoted),
        },
        "to_label": to_label,          # the ONLY tickets allowed a label write this run
        "carried_forward": carried,    # eligible past the cap — recheck before writing
    }


def commit_outcomes(pool: List[Dict], state: Dict, raw_verdicts: List[Dict],
                    outcomes: Dict, label_cap: int,
                    label: str = INNOVATION_LABEL) -> Dict:
    """Record progress only after the Jira write outcome is known.

    Runs AFTER the writer attempted the writes from the ``to_label`` plan.
    ``outcomes`` is ``{"labeled": [keys], "failed": [keys]}`` — keys the
    authorized writer actually labeled or failed to label.

    * ``not-eligible`` / ``insufficient-evidence`` → evaluated (cleared from
      every carry list).
    * eligible + write succeeded → evaluated, cleared from carry lists.
    * eligible + write failed or never attempted → NOT evaluated; carried
      forward and marked recheck-required so a later scan retries it.
    * eligible past the cap → stays carried forward / recheck-required.

    Ticket revisions (the Jira ``updated`` timestamp at write time, re-read by
    the writer) and the policy version are recorded so a changed ticket or a
    changed policy is re-evaluated instead of skipped.
    """
    plan = apply_verdicts(pool, state, raw_verdicts, label_cap, label)
    issues = {issue["key"]: issue for issue in (as_issue(raw) for raw in pool)}
    verdicts = {v["key"]: v for v in plan["verdicts"]}

    labeled = {k for k in outcomes.get("labeled", []) if k in verdicts}
    failed = {k for k in outcomes.get("failed", []) if k in verdicts}
    unexpected = ({k for k in outcomes.get("labeled", []) + outcomes.get("failed", [])}
                  - set(verdicts))
    if unexpected:
        raise ScanError(
            f"outcomes name tickets with no verdict this run: {sorted(unexpected)}")

    resolved = set()      # decided this run; never scan again at this revision
    retryable = set()     # eligible but unlabeled — retryable, never skipped
    for key, verdict in verdicts.items():
        issue = issues[key]
        if verdict["verdict"] != "eligible":
            resolved.add(key)
        elif key in labeled:
            resolved.add(key)
        elif key in failed or key in {v["key"] for v in plan["to_label"]}:
            # Write failed or was planned but outcome unknown — retryable.
            retryable.add(key)
        else:
            # Eligible past the cap: stays pending a recheck.
            retryable.add(key)

    carried_keys = set(state["carried_forward"])
    for key in resolved:
        carried_keys.discard(key)  # resolved verdicts clear any stale carry state

    revisions = dict(state["revisions"])
    for key in resolved:
        revisions[key] = issues[key]["updated"]

    new_state = {
        "evaluated": sorted(set(state["evaluated"]) | resolved,
                            key=lambda k: (issues[k]["created"], k) if k in issues else ("", k)),
        "revisions": revisions,
        "carried_forward": sorted(carried_keys | retryable),
        "recheck_required": sorted((set(state["recheck_required"]) - resolved) | retryable),
        "policy_version": state.get("policy_version"),
        "label_cap_per_run": label_cap,
        "updated_at": _now(),
    }
    return {
        "stats": {
            "resolved": len(resolved),
            "labeled": len(labeled),
            "failed_writes": len(failed & {v["key"] for v in plan["to_label"]}),
            "retryable": len(retryable),
            **plan["stats"],
        },
        "resolved": sorted(resolved),
        "retryable": sorted(retryable),
        "new_state": new_state,
    }


def _pool(args) -> List[Dict]:
    return load_json(args.tickets)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p_select = sub.add_parser("select", help="pick the next bounded batch")
    p_select.add_argument("--tickets", required=True, help="JSON pool from jira_search")
    p_select.add_argument("--state", required=True)
    p_select.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    p_select.add_argument("--policy-version", default=None,
                          help="version stamp from load_policy.py; a difference triggers a rescan")
    p_select.add_argument("--label", default=INNOVATION_LABEL,
                      help="project label variant, e.g. USHIFT:Innovation")
    p_select.add_argument("--output", help="write batch JSON here (default: stdout)")

    p_apply = sub.add_parser("apply", help="validate verdicts, produce the capped write plan")
    p_apply.add_argument("--tickets", required=True)
    p_apply.add_argument("--state", required=True)
    p_apply.add_argument("--verdicts", required=True, help="JSON list of agent verdicts")
    p_apply.add_argument("--label-cap", type=int, default=DEFAULT_LABEL_CAP)
    p_apply.add_argument("--label", default=INNOVATION_LABEL,
                      help="project label variant, e.g. USHIFT:Innovation")
    p_apply.add_argument("--output", help="write plan JSON here (default: stdout)")

    p_commit = sub.add_parser(
        "commit", help="record progress after the Jira writes, using actual outcomes")
    p_commit.add_argument("--tickets", required=True)
    p_commit.add_argument("--state", required=True)
    p_commit.add_argument("--verdicts", required=True)
    p_commit.add_argument("--outcomes", required=True,
                          help='JSON object: {"labeled": [keys], "failed": [keys]}')
    p_commit.add_argument("--label-cap", type=int, default=DEFAULT_LABEL_CAP)
    p_commit.add_argument("--policy-version", default=None,
                          help="policy version this run evaluated under")
    p_commit.add_argument("--label", default=INNOVATION_LABEL,
                      help="project label variant, e.g. USHIFT:Innovation")
    p_commit.add_argument("--output", help="write result JSON here (default: stdout)")

    args = parser.parse_args(argv)
    try:
        if args.command == "select":
            if args.batch_size < 1:
                raise ScanError("--batch-size must be >= 1")
            result = select_batch(_pool(args), load_state(args.state), args.batch_size,
                                  args.policy_version, args.label)
        elif args.command == "apply":
            if args.label_cap < 1:
                raise ScanError("--label-cap must be >= 1")
            raw_verdicts = load_json(args.verdicts)
            if not isinstance(raw_verdicts, list):
                raise ScanError("--verdicts must be a JSON list")
            # apply is always a pure dry run: it never writes the state file.
            result = apply_verdicts(_pool(args), load_state(args.state), raw_verdicts,
                                    args.label_cap, args.label)
        else:
            if args.label_cap < 1:
                raise ScanError("--label-cap must be >= 1")
            raw_verdicts = load_json(args.verdicts)
            if not isinstance(raw_verdicts, list):
                raise ScanError("--verdicts must be a JSON list")
            outcomes = load_json(args.outcomes)
            if not isinstance(outcomes, dict):
                raise ScanError('--outcomes must be a JSON object like '
                                '{"labeled": [...], "failed": [...]}')
            result = commit_outcomes(_pool(args), load_state(args.state), raw_verdicts,
                                    outcomes, args.label_cap, args.label)
            if args.policy_version:
                result["new_state"]["policy_version"] = args.policy_version
            # Only commit persists — and only after write outcomes are known.
            write_json(args.state, result["new_state"])
    except ScanError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.output:
        write_json(args.output, result)
    else:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
