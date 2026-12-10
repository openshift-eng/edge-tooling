#!/usr/bin/env python3
"""Bounded, resumable scan manager for the OCPEDGE innovation-label eligibility check.

The **eligibility criteria** live in the reviewed policy document fetched by
``load_policy.py`` (``procedures/innovation-labeling.md`` in edge-context,
PR #123) — this module contains none of them. What this module does, fully
deterministically:

* **select** — from a pool of OCPEDGE tickets (fetched via MCP ``jira_search``),
  pick the next bounded batch of tickets that lack the ``OCPEDGE:Innovation``
  label and are not in a done-ish status, in a *stable, oldest-first* order
  (never "newest 25 every week"), skipping tickets already evaluated in
  earlier passes. The cursor lives in a state file, so a pass that does not
  fit the run's budget resumes where it stopped.
* **apply** — validate agent verdicts, enforce the per-run label-write cap
  (default 5, so a bad classification rule cannot mislabel the whole backlog
  at once), carry matches beyond the cap forward with a recheck requirement,
  and update the state file.

Verdicts (produced by the agent, applying the policy text to each ticket):

    eligible | not-eligible | insufficient-evidence

Eligible verdicts must state the matched criterion and quote supporting ticket
text; ``apply`` verifies the quote actually appears in the ticket before it can
be labeled.

Usage:

    python3 innovation_scan.py select --tickets pool.json --state state.json \
        [--batch-size 25] [--output batch.json]
    python3 innovation_scan.py apply --tickets pool.json --state state.json \
        --verdicts verdicts.json [--label-cap 5] [--output write_plan.json]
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
VERDICTS = ("eligible", "not-eligible", "insufficient-evidence")
DEFAULT_BATCH_SIZE = 25          # pilot size per run (a working budget, not a Jira limit)
DEFAULT_LABEL_CAP = 5            # production cap on label additions per run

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
        "labels": fields.get("labels") or [],
        "created": fields.get("created") or "",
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
    if any(not isinstance(state[key], list) for key in
           ("evaluated", "carried_forward", "recheck_required")):
        raise ScanError(f"corrupt state file {path}: expected lists")
    return state


def is_candidate(issue: Dict, evaluated: set) -> bool:
    if INNOVATION_LABEL in issue["labels"]:
        return False
    if issue["status"] in DONE_STATUSES:
        return False
    return issue["key"] not in evaluated


def sort_candidates(issues: List[Dict]) -> List[Dict]:
    """Oldest-first stable order, so the initial pass covers the whole backlog
    across runs instead of re-reading the newest slice every time."""
    return sorted(issues, key=lambda issue: (issue["created"], issue["key"]))


def select_batch(pool: List[Dict], state: Dict, batch_size: int) -> Dict:
    issues = [as_issue(raw) for raw in pool]
    evaluated = set(state["evaluated"])
    candidates = sort_candidates([i for i in issues if is_candidate(i, evaluated)])
    batch = candidates[:batch_size]
    remaining = len(candidates) - len(batch)
    return {
        "batch": batch,
        "scanned_so_far": len(state["evaluated"]),
        "remaining_after_batch": remaining,
        "complete": remaining == 0,
        "state_snapshot": {
            "evaluated": len(state["evaluated"]),
            "carried_forward": state["carried_forward"],
            "recheck_required": state["recheck_required"],
        },
    }


def validate_verdict(verdict: Dict, issues: Dict[str, Dict]) -> Dict:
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
        if issues[key]["status"] in DONE_STATUSES or INNOVATION_LABEL in issues[key]["labels"]:
            raise ScanError(f"{key} is done-ish or already labeled — out of scan scope")
    return out


def apply_verdicts(pool: List[Dict], state: Dict, raw_verdicts: List[Dict], label_cap: int) -> Dict:
    issues = {issue["key"]: issue for issue in (as_issue(raw) for raw in pool)}
    verdicts = [validate_verdict(v, issues) for v in raw_verdicts]

    eligible = [v for v in verdicts if v["verdict"] == "eligible"]
    # Eldest-first within the run, matching the overall scan order.
    eligible.sort(key=lambda v: (issues[v["key"]]["created"], v["key"]))

    to_label, carried = eligible[:label_cap], eligible[label_cap:]
    carried_keys = {v["key"] for v in carried}
    resolved = {v["key"] for v in verdicts if v["verdict"] != "eligible"} | {
        v["key"] for v in to_label}  # labeled this run — no longer waiting
    # A previously carried ticket leaves the list when it is resolved; new matches
    # past the cap join the list and MUST be rechecked before a later run writes them.
    still_carried = (set(state["carried_forward"]) - resolved) | carried_keys
    new_state = {
        "evaluated": sorted(set(state["evaluated"]) | {v["key"] for v in verdicts},
                            key=lambda k: (issues[k]["created"], k) if k in issues else ("", k)),
        "carried_forward": sorted(still_carried),
        "recheck_required": sorted(set(state["recheck_required"]) | carried_keys),
        "label_cap_per_run": label_cap,
        "updated": _now(),
    }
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
        },
        "to_label": to_label,          # the ONLY tickets allowed a label write this run
        "carried_forward": carried,    # eligible past the cap — recheck before writing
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
    p_select.add_argument("--output", help="write batch JSON here (default: stdout)")

    p_apply = sub.add_parser("apply", help="validate verdicts, enforce the cap, update state")
    p_apply.add_argument("--tickets", required=True)
    p_apply.add_argument("--state", required=True)
    p_apply.add_argument("--verdicts", required=True, help="JSON list of agent verdicts")
    p_apply.add_argument("--label-cap", type=int, default=DEFAULT_LABEL_CAP)
    p_apply.add_argument("--output", help="write plan JSON here (default: stdout)")
    p_apply.add_argument("--write-state", action="store_true",
                         help="persist new_state to --state (dry run without it)")

    args = parser.parse_args(argv)
    try:
        if args.command == "select":
            if args.batch_size < 1:
                raise ScanError("--batch-size must be >= 1")
            result = select_batch(_pool(args), load_state(args.state), args.batch_size)
        else:
            if args.label_cap < 1:
                raise ScanError("--label-cap must be >= 1")
            raw_verdicts = load_json(args.verdicts)
            if not isinstance(raw_verdicts, list):
                raise ScanError("--verdicts must be a JSON list")
            result = apply_verdicts(_pool(args), load_state(args.state), raw_verdicts,
                                    args.label_cap)
            if args.write_state:
                write_json(args.state, result["new_state"])
    except ScanError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    text = json.dumps(result, indent=2, ensure_ascii=False)
    if args.output:
        write_json(args.output, result)
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
