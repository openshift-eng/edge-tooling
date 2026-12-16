#!/usr/bin/env python3
"""Team-level figures and Slack text for the chai-bot weekly health report.

Pure functions used by ``weekly_report_files.py`` (the chai-bot ``weekly-report``
skill, edge-context decision 0018) inside ``sandbox_exec``. Inputs are the outputs of the existing edge-scrum scripts
(``scrum_context.py``, ``transform-*.py``, ``compute-velocity.py``,
``run-checks.py``); nothing here fetches data. The feature and sprint checks
themselves live in ``_scrum_rules.py`` (shared with the Claude Code skills);
this module selects them by phase and formats the Slack text.

Output is **team-level only**: no per-person load, SP or PTO. A person's name
appears only as the owner of a specific action item (decision 0018).
"""

import copy
import math
import os
import re
import sys

sys.path.insert(0, os.path.dirname(__file__))
import _scrum_rules as rules  # noqa: E402
from _jira_transforms import (  # noqa: E402
    DONE_STATUSES_SPRINT,
    build_roster_index,
    normalize_name,
    roster_match,
    sprint_day_counts,
)
from scrum_context import (  # noqa: E402
    NOT_SCHEDULED,
    PHASE_LOOKUP_FAILED,
    sprint_weeks,
    to_date,
    working_days,
)

NOT_PTO_ADJUSTED = "not PTO-adjusted"
REFINEMENT, RELEASE_HEALTH = "refinement", "release-health"
DEV_PHASES = ("development", "pencils-down sprint", "pre-branch-cut")
SKIP_PHASES = ("not started", "finished")
REFINEMENT_NOT_PLACED = "refinement sprint could not be placed on a sprint"
# The release gate: Edge Features (OCPSTRAT, type Feature, not Closed, an Edge label)
# per Target Version "openshift-X.Y".
EDGE_FEATURE_LABELS = ("ocpedge-plan", "microshift")
GATE_INCOMPLETE = "release Feature gate incomplete"
SPRINT_HEALTH = "Sprint health"
NOT_POSTED = "Weekly health report not posted"
_TARGET_RELEASE_RE = re.compile(r"^openshift-(\d+\.\d+)$", re.IGNORECASE)
RED, YELLOW, GREEN = "🔴", "🟡", "🟢"


def _num(value):
    """A real number (not bool), else None."""
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


# ---------------------------------------------------------------- mode and capacity


def weekly_sprint_mode(current):
    """The weekly report's sprint-health mode: capacity when the context says week 2 still
    owes it (``capacity_due``, after a sprint-change Monday that showed the ending
    sprint), else :func:`sprint_mode` of the week."""
    if isinstance(current, dict) and current.get("capacity_due"):
        return "capacity"
    return sprint_mode(current.get("week") if isinstance(current, dict) else None)


def sprint_mode(week):
    """Sprint-health mode for a sprint week: week 1 → capacity, later → mid-sprint."""
    week = _num(week)
    if week is None:
        return None
    return "capacity" if week <= 1 else "mid-sprint"


def sprint_capacity(velocity, availability):
    """Current sprint capacity = velocity × availability (decision 0018).

    When availability is unknown (a "not available …" string or None), capacity
    is the velocity unadjusted and labelled "not PTO-adjusted".
    """
    velocity = _num(velocity)
    if velocity is None:
        return {"capacity_sp": None, "pto_adjusted": False,
                "label": "not available (velocity not measured)"}
    avail = _num(availability)
    if avail is None:
        return {"capacity_sp": round(velocity, 1), "pto_adjusted": False, "label": NOT_PTO_ADJUSTED}
    avail = max(0.0, min(1.0, avail))
    return {"capacity_sp": round(velocity * avail, 1), "pto_adjusted": True,
            "label": f"velocity {velocity:g} × availability {avail:.2f}"}


def remaining_share(sprint, today):
    """Share of a sprint's working days (Mon–Fri, start day to the day before the
    end day) still ahead on ``today``, today included: 1 for a sprint that has not
    started, 0 for one that has ended."""
    start, end, day = to_date(sprint.get("start")), to_date(sprint.get("end")), to_date(today)
    if day is None or start is None or end is None or day < start:
        return 1.0
    if day >= end:
        return 0.0
    total = working_days(start, end)
    return len(working_days(day, end)) / len(total) if total else 0.0


def release_capacity(velocity, sprints, today=None):
    """Capacity over the remaining sprints = velocity × Σ (availability × share left).

    ``sprints`` are scrum-context ``sprint_availability`` entries (current sprint
    through the branch-cut sprint). The current sprint counts only for its
    remaining working days (velocity × availability × remaining working days ÷
    sprint working days); upcoming sprints count in full. A sprint with unknown
    availability counts as 1.0 and is listed in ``not_adjusted``.
    ``availability_csv`` is the ``--availability`` value for ``run-checks.py``.
    """
    values, not_adjusted, current = [], [], None
    for s in sprints or []:
        avail = _num(s.get("availability"))
        if avail is None:
            not_adjusted.append(s.get("number"))
            avail = 1.0
        share = remaining_share(s, today) if today else 1.0
        if share < 1.0 and current is None:
            start, end = to_date(s.get("start")), to_date(s.get("end"))
            current = {"number": s.get("number"), "share": round(share, 4),
                       "days_left": len(working_days(max(to_date(today), start), end)) if end > to_date(today) else 0,
                       "days": len(working_days(start, end))}
        values.append(round(max(0.0, min(1.0, avail)) * share, 4))
    velocity = _num(velocity)
    capacity = round(velocity * sum(values)) if velocity is not None else None
    if not values:
        label = "no sprints remaining"
    elif not not_adjusted:
        label = f"PTO-adjusted ({sum(values):.2f} effective sprints)"
    elif len(not_adjusted) == len(values):
        label = NOT_PTO_ADJUSTED
    else:
        label = f"{NOT_PTO_ADJUSTED} for sprint(s) {', '.join(str(n) for n in not_adjusted)}"
    if current:
        label += (f"; current sprint {current['days_left']} of {current['days']} working days left")
    return {"capacity_sp": capacity, "remaining_sprints": len(values), "current_sprint": current,
            "effective_sprints": round(sum(values), 2), "availability_csv": ",".join(f"{v:g}" for v in values),
            "pto_adjusted": bool(values) and not not_adjusted, "not_adjusted": not_adjusted, "label": label}


def usable_velocity(velocity_data):
    """``(team_velocity, None)`` from compute-velocity output, or ``(None, reason)``.

    Velocity is not used when it was averaged over fewer than 3 closed sprints, or
    when done team-owned issues were skipped for missing sprint and resolution
    data: either would understate it (decision 0018: never estimate).
    """
    data = velocity_data or {}
    value = _num(data.get("team_velocity"))
    if value is None or value <= 0:
        return None, "velocity not measured"
    if (data.get("sprint_count") or 0) < 3:
        return None, f"only {data.get('sprint_count') or 0} closed sprint(s) measured, 3 needed"
    skipped = data.get("skipped_no_sprint_data") or 0
    if skipped:
        return None, f"{skipped} done team issue(s) had no sprint or resolution data"
    return value, None


# ---------------------------------------------------------------- sections


def _version_key(version):
    """Numeric sort key for "X.Y" (9.10 after 9.9); anything else sorts last."""
    try:
        major, minor = str(version).split(".")
        return (int(major), int(minor))
    except ValueError:
        return (9999, 9999)


def _readable_name(field):
    """The non-blank ``name`` string of a ``{"name": ...}`` field, or None (missing or malformed)."""
    name = field.get("name") if isinstance(field, dict) else None
    return name.strip() if isinstance(name, str) and name.strip() else None


GATE_FIELDS = ("labels", "customfield_10855")  # the gate's whole-value fields: labels, Target Version
_KEYED_PROBLEM_RE = re.compile(r"^([A-Z][A-Z0-9_]*-\d+): (.*)$")
_SHORTENED_PROBLEM_RE = re.compile(r"^(.*) value shortened \(not read whole\)$")


def _scoped_problems(problems, keys=None, fields=None):
    """The fetch problems that concern a part of it: the page-level ones, and the
    problems of single issues only for ``keys`` (when given), and a shortened value only
    when one of ``fields`` (when given) is among the shortened fields."""
    out = []
    for problem in problems or []:
        m = _KEYED_PROBLEM_RE.match(str(problem))
        if m is None:
            out.append(problem)
            continue
        if keys is not None and m.group(1) not in keys:
            continue
        cut = _SHORTENED_PROBLEM_RE.match(m.group(2))
        if fields is not None and cut and not {f.strip() for f in cut.group(1).split(",")} & set(fields):
            continue
        out.append(problem)
    return out


def release_feature_gate(gate_fetch):
    """Releases with at least one Edge Feature, from the gate query's ``adapt_fetch`` output.

    The gate query (``weekly_report_files.GATE_JQL``) asks for every non-Closed
    OCPSTRAT Feature or Initiative with an Edge label and a Target Version (the
    Initiatives are for the refinement section, :func:`gate_features`). Counted here,
    rechecked per issue: type Feature (Initiatives do not count), status not
    Closed, an :data:`EDGE_FEATURE_LABELS` label (any case), once per Target Version
    ``openshift-X.Y``. Returns ``{"complete", "counts", "releases", "why"}``:
    ``releases`` are the releases with a count, the candidates the report
    reads. A failed, cut-off or unreadable fetch is unknown (``complete``
    False, ``counts`` None, ``why`` the reason), never zero Features.
    """
    status = gate_fetch.get("fetch") if isinstance(gate_fetch, dict) else None
    issues = gate_fetch.get("issues") if isinstance(gate_fetch, dict) else None
    # The gate also brings the features' fields (shared fetch plan); a shortened value in
    # a field the gate does not read leaves the gate complete (that feature's section
    # sees it, as its own features fetch did).
    problems = _scoped_problems(status.get("problems"), fields=GATE_FIELDS) if isinstance(status, dict) else []
    # An Initiative's unread label or Target Version changes no Feature count (an unreadable
    # issue type still fails the gate below).
    others = {i.get("key") for i in issues or [] if isinstance(i, dict)
              and _readable_name(i.get("issue_type")) not in (None, "Feature")}
    problems = [p for p in problems if not ((m := _KEYED_PROBLEM_RE.match(str(p))) and m.group(1) in others
                                            and _SHORTENED_PROBLEM_RE.match(m.group(2)))]
    if (not isinstance(status, dict) or not isinstance(issues, list)
            or (status.get("complete") is not True and (problems or not status.get("problems")))):
        why = "; ".join(problems) if isinstance(status, dict) else ""
        return {"complete": False, "counts": None, "releases": [], "why": why or "fetch status missing"}
    counts = {}
    for issue in issues:
        key = issue.get("key") if isinstance(issue, dict) else "?"
        if not isinstance(issue, dict) or "customfield_10855" not in issue:
            return {"complete": False, "counts": None, "releases": [], "why": f"{key}: Target Version not returned"}
        kind, status_name = _readable_name(issue.get("issue_type")), _readable_name(issue.get("status"))
        if kind is None or status_name is None:  # unknown is not "not a Feature" or "Closed"
            what = "issue type" if kind is None else "status"
            return {"complete": False, "counts": None, "releases": [], "why": f"{key}: {what} not readable"}
        labels = {str(label).casefold() for label in issue.get("labels") or []}
        if not labels:  # the query asks for an Edge label: none means the field was not returned
            return {"complete": False, "counts": None, "releases": [], "why": f"{key}: labels not returned"}
        if kind != "Feature" or status_name == "Closed" or not labels & set(EDGE_FEATURE_LABELS):
            continue
        releases = {m.group(1) for v in issue["customfield_10855"] or []
                    if isinstance(v, dict) and (m := _TARGET_RELEASE_RE.match(str(v.get("name") or "").strip()))}
        for release in releases:
            counts[release] = counts.get(release, 0) + 1
    return {"complete": True, "counts": counts, "releases": sorted(counts, key=_version_key), "why": None}


NO_SCHEDULE_YET = "no Product Pages schedule yet"


def _not_scheduled_reason(window):
    """Why a release has no refinement sprint: no schedule at all, a schedule
    without the refinement milestone, or a milestone no sprint starts near."""
    milestones = window.get("milestones")
    if not isinstance(milestones, dict) or not milestones:
        return NO_SCHEDULE_YET
    if milestones.get("development_branch_opens") not in (None, NOT_SCHEDULED):
        return REFINEMENT_NOT_PLACED
    return (f'Product Pages schedule has no readable "Development Branch opens" milestone '
            f'(nor a previous release\'s "Main Branch Open for {window.get("release")}")')


def _milestone_not_placed(window):
    """Which release milestone could not be placed on a sprint, and its Product Pages name, so
    a renamed or missing milestone is visible from the report itself."""
    milestones = window.get("milestones")
    if not isinstance(milestones, dict) or not milestones:  # no schedule read for it at all
        return "a release milestone could not be placed on a sprint"
    if not isinstance(window.get("branch_cut_sprint"), dict):
        if milestones.get("master_branch_open") in (None, NOT_SCHEDULED):
            return ('the branch-cut milestone ("Main Branch Open for <next release>") is not in the '
                    f'{window.get("release")} Product Pages schedule')
        return f'the branch-cut milestone ({milestones["master_branch_open"]}) could not be placed on a sprint'
    return "the refinement sprint could not be placed on a sprint"


def select_sections(context, windows=(), gate=None):
    """Release sections for the report, from scrum-context results (decision 0018).

    ``context`` is the no-argument scrum-context result; ``windows`` are
    release-mode results, one per candidate release. ``gate`` is
    :func:`release_feature_gate` output: when given, only releases with at
    least one Edge Feature are reported, a release with none is left out
    silently (no section, nothing under Left out, whatever Product Pages
    says), and an incomplete gate reports no release section and says why
    (unknown, never zero). A complete gate with no Edge Feature at all adds
    nothing to ``missing``: no release was expected. Returns ``(sections, missing)``:

    * refinement phase → a ``refinement`` section;
    * development, pencils-down sprint, pre-branch-cut → a ``release-health``
      section, with ``pencils_down`` set in the pencils-down sprint;
    * not scheduled yet (no schedule, or no refinement milestone in it), an
      anchor that could not be placed on a sprint, a failed Product Pages
      lookup ("release phase unknown: Product Pages lookup failed"), or an
      unknown phase → listed in ``missing`` with the reason;
    * not started / finished → no section.

    When nothing is in progress, ``missing`` says so, unless a complete gate
    found no Edge Feature for any release.
    """
    # Accept a full release-mode scrum-context result as well as its "release" window.
    windows = [w["release"] if isinstance(w, dict) and isinstance(w.get("release"), dict) else w
               for w in windows or []]
    windows = [w for w in windows if isinstance(w, dict) and isinstance(w.get("release"), str)]
    by_release = {w["release"]: w for w in windows}
    in_progress = context.get("release_in_progress") if isinstance(context, dict) else None
    for entry in in_progress if isinstance(in_progress, list) else []:
        by_release.setdefault(entry.get("release"), entry)
    if gate is not None:
        if not isinstance(gate, dict) or gate.get("complete") is not True or not isinstance(gate.get("counts"), dict):
            why = gate.get("why") if isinstance(gate, dict) else None
            return [], [{"what": "Release sections", "why": f"{GATE_INCOMPLETE}: {why or 'result not readable'}"}]
        counts = gate["counts"]
        by_release = {r: w for r, w in by_release.items() if (counts.get(r) or 0) > 0}
        for release in counts:
            if (counts.get(release) or 0) > 0:
                by_release.setdefault(release, {"release": release, "phase": None})  # no window read
    sections, missing = [], []
    for release in sorted(by_release, key=_version_key):
        w = by_release[release]
        phase = w.get("phase")
        label = f"{release} release section"
        if phase in SKIP_PHASES:
            continue
        if phase == PHASE_LOOKUP_FAILED:  # with the lookup's own error when it gave one
            error = " ".join(str(w.get("lookup_error") or "").split())
            missing.append({"what": label, "why": f"{PHASE_LOOKUP_FAILED}: {error}" if error else PHASE_LOOKUP_FAILED})
        elif phase == NOT_SCHEDULED:
            missing.append({"what": label, "why": _not_scheduled_reason(w)})
        elif phase == REFINEMENT:
            if not isinstance(w.get("refinement_sprint"), dict):
                missing.append({"what": label, "why": REFINEMENT_NOT_PLACED})
                continue
            sections.append({"release": release, "phase": phase, "kind": REFINEMENT,
                             "pencils_down": False, "window": w})
        elif phase in DEV_PHASES:
            if not isinstance(w.get("branch_cut_sprint"), dict) or not isinstance(w.get("refinement_sprint"), dict):
                missing.append({"what": label, "why": _milestone_not_placed(w)})
                continue
            sections.append({"release": release, "phase": phase, "kind": RELEASE_HEALTH,
                             "pencils_down": phase == "pencils-down sprint", "window": w})
        else:
            missing.append({"what": label, "why": f"phase unknown ({phase or 'not available'})"})
    expected = gate is None or any((n or 0) > 0 for n in gate["counts"].values())
    if not sections and not missing and expected:
        missing.append({"what": "Release section", "why": "no release in progress"})
    return sections, missing


# ---------------------------------------------------------------- sprint health


def _days(sprint, today):
    """(days elapsed, days remaining, total days): the shared ``sprint_day_counts`` definition."""
    return sprint_day_counts(sprint.get("start"), sprint.get("end"), today)


def _owner(issue):
    """An issue's assignee display name, or None when unassigned."""
    return rules.person(issue.get("assignee_display"))


# Open sprint issues by stage in the final week. Every open status of the sprint issue
# types in OCPEDGE, USHIFT and OCPBUGS has a stage (their workflows, read 2026-11-26):
# OCPEDGE/USHIFT To Do, In Progress, Code Review, Review; OCPBUGS New, ASSIGNED, POST,
# MODIFIED, ON_QA. Any other open status is counted as "other status", never guessed.
REVIEW_STATUSES = ("Code Review", "Review", "POST", "MODIFIED", "ON_QA")
WORK_STATUSES = ("To Do", "In Progress", "New", "ASSIGNED")


def final_week(sprint):
    """Whether ``sprint["week"]`` is the sprint's last week, by its dates (as scrum-context
    numbers the weeks, so any sprint length works); False when either is not readable."""
    week = _num(sprint.get("week"))
    try:
        weeks = sprint_weeks(sprint)
    except (KeyError, TypeError, ValueError):
        return False
    return week is not None and week >= weeks


def _still_open(open_issues):
    """The final week's open issues and SP: all, in review or testing, in progress or to
    do, and any other status. The buckets add up to the totals (unpointed issues count
    with 0 SP)."""
    def sp(items):
        return round(sum(i.get("sp") or 0 for i in items), 1)
    review = [i for i in open_issues if _status_is(i, *REVIEW_STATUSES)]
    work = [i for i in open_issues if _status_is(i, *WORK_STATUSES)]
    other = [i for i in open_issues if not _status_is(i, *REVIEW_STATUSES, *WORK_STATUSES)]
    out = {"review_issues": len(review), "review_sp": sp(review), "work_issues": len(work), "work_sp": sp(work),
           "other_issues": len(other), "other_sp": sp(other)}
    # The total is the sum of the shown buckets, so the figures always add up.
    return {"open_issues": len(open_issues), "open_sp": round(out["review_sp"] + out["work_sp"] + out["other_sp"], 1),
            **out}


OVERLOAD_SP = 3  # SP over what fits in the days left before a person's open work is shown
DEFAULT_SP_TARGET = 8  # SP per person per sprint when the roster has no target (as run-checks)


def _overloaded(open_issues, roster, remaining, total_days):
    """How many people have to-do and in-progress work (not in review) at least :data:`OVERLOAD_SP`
    more than their ``sp_target`` covers in the sprint's days left (calendar share; absences are
    not used; :data:`DEFAULT_SP_TARGET` for a roster member with no target, as :func:`_wont_fit`;
    a target of 0 is kept). A count only: decision 0018 shows no per-person load. On the sprint's last day the
    day itself is what is left (one day). None (not shown) with no roster."""
    if not roster or total_days <= 0:
        return None
    remaining = max(remaining, 1)
    index, left, members = build_roster_index(roster), {}, {}
    for i in open_issues:
        if not _status_is(i, *WORK_STATUSES):
            continue
        m = roster_match(i.get("assignee"), i.get("assignee_display"), index)
        if not m:
            continue
        who = m.get("username") or m.get("display_name")  # one row per roster member, never per name
        target = _num(m.get("sp_target"))
        members[who] = DEFAULT_SP_TARGET if target is None else target
        left[who] = left.get(who, 0) + (i.get("sp") or 0)
    return sum(sp - members[who] * remaining / total_days >= OVERLOAD_SP for who, sp in left.items())


def _wont_fit(open_issues, roster, remaining, total_days):
    """The To Do or New tickets too big for the sprint's days left: more SP than the assignee's
    ``sp_target`` covers in them (calendar share; :data:`DEFAULT_SP_TARGET` for anyone not on the
    roster, unassigned or with no target; a target of 0 flags every pointed ticket). A ticket that still fits can start later in the sprint; an unpointed one
    can't be judged and is left out."""
    index = build_roster_index(roster) if roster else None
    out = []
    for i in open_issues:
        if not _status_is(i, "To Do", "New") or not _num(i.get("sp")):
            continue
        m = roster_match(i.get("assignee"), i.get("assignee_display"), index) if index else None
        target = (m or {}).get("sp_target")  # an explicit 0 stays 0 (no capacity this sprint)
        pace = DEFAULT_SP_TARGET if _num(target) is None else _num(target)
        if total_days <= 0 or i["sp"] > pace * max(remaining, 0) / total_days:
            out.append(i)
    return out


def _problems(value):
    """``links_problems`` as a list of non-empty strings (a single string is one problem)."""
    items = [value] if isinstance(value, str) else list(value or ())
    return [str(p) for p in items if str(p).strip()]


def sprint_health(sprint_issues, sprint, today, mode, velocity=None, availability=None,
                  skipped_signals=(), links_complete=True, goal=None, velocity_reason=None, links_problems=(),
                  roster=None, next_sprint=None):
    """Team-level sprint health for capacity or mid-sprint mode.

    ``sprint_issues`` is ``transform-sprint-issues.py`` output; ``sprint`` is
    scrum-context's ``current_sprint`` (with ``week``); ``velocity`` is
    ``team_velocity`` from ``compute-velocity.py``. Returns figures, ``risks``,
    ``items`` (``_scrum_rules`` findings, one per issue and problem: capacity →
    unpointed, no epic; mid-sprint → explicit blocks only, i.e. open "is
    blocked by" links and ``Blocked`` / ``Parked`` labels) and ``team_items``
    (re-plan / re-scope the sprint, owned by the Scrum Master). In the sprint's
    final week (:func:`final_week`, by its dates) mid-sprint mode adds ``final_week``
    and ``still_open``: the issues and SP still open, by stage (:func:`_still_open`);
    there are no carry-over items, no re-scope item and no projected finish.
    ``velocity_reason`` is :func:`usable_velocity`'s reason when velocity was
    rejected; it is shown as the reason capacity is left out. ``goal`` is an
    optional ``{"rating", "note"}`` shown in the sprint reply. ``links_problems``
    names the blocked-by fetches that failed and their errors (the blocked items
    query, or ``attach_issue_links`` problems): the Left out reason when the links
    are incomplete; any problem makes them incomplete. Mid-sprint mode also says why the sprint is
    where it is: ``not_started`` (from week 2, the To Do or New tickets too big for the days left,
    :func:`_wont_fit`), ``blocked`` and ``parked`` counts, and ``overloaded`` (:func:`_overloaded`, with ``roster``: a count; in capacity
    mode too, against the whole sprint).
    ``next_sprint`` (``{"name", "availability"}``) is shown in the final week: the coming sprint's
    absences (a holiday week) don't change this sprint's availability.
    """
    links_problems = _problems(links_problems)
    links_complete = links_complete and not links_problems
    issues = sprint_issues.get("issues", [])
    skipped = list(skipped_signals)
    out = {"mode": mode, "sprint": sprint.get("name"), "week": sprint.get("week"),
           "committed_sp": sprint_issues.get("total_sp", 0), "issues": len(issues),
           "risks": [], "items": [], "team_items": [], "left_out": [], "goal": goal,
           "links_complete": links_complete, "velocity": _num(velocity),
           "availability": _num(availability),  # both shown on the page; only capacity uses availability
           "next_sprint": None}
    if mode not in ("capacity", "mid-sprint"):
        # sprint_mode() returned None (week missing or not numeric): run neither
        # analysis; the section is left out with the reason.
        out.update(mode=None, skipped=True)
        out["left_out"].append({"what": SPRINT_HEALTH, "why": "sprint week unknown"})
        return out
    if mode == "capacity":
        by_type = {}
        for i in issues:
            t = by_type.setdefault(i["type"], {"issues": 0, "sp": 0})
            t["issues"] += 1
            t["sp"] += i["sp"]
        cap = sprint_capacity(velocity, availability)
        out.update(by_type=by_type, velocity=_num(velocity), capacity=cap)
        out["items"] = rules.sprint_findings(issues, "capacity")
        out["unpointed"] = [f["key"] for f in out["items"] if f["check"] == "unpointed"]
        out["no_epic"] = [f["key"] for f in out["items"] if f["check"] == "no_epic"]
        out["ready"] = len({i["key"] for i in issues} - {f["key"] for f in out["items"]})
        # At the sprint's start the whole sprint is left: who has committed more than their target.
        out["overloaded"] = _overloaded([i for i in issues if i.get("status") not in DONE_STATUSES_SPRINT],
                                        roster, 1, 1)
        if cap["capacity_sp"] is not None and out["committed_sp"] > cap["capacity_sp"]:
            over = round(out["committed_sp"] - cap["capacity_sp"], 1)
            out["risks"].append({"severity": RED, "text": (
                f"Sprint committed {out['committed_sp']} SP vs capacity {cap['capacity_sp']:g} SP "
                f"({cap['label']}): {over:g} SP over")})
            out["team_items"].append(f"re-plan the sprint ({over:g} SP over capacity)")
        elif cap["capacity_sp"] is None:
            out["left_out"].append({"what": "sprint capacity", "why": velocity_reason or "velocity not measured"})
        for label, keys in (("unpointed", out["unpointed"]), ("without an epic", out["no_epic"])):
            if keys:
                out["risks"].append({"severity": YELLOW, "text": f"{len(keys)} sprint issue(s) {label}"})
    else:
        final = final_week(sprint)
        elapsed, remaining, total_days = _days(sprint, today)
        total = sprint_issues.get("total_sp", 0)
        done = sprint_issues.get("total_done_sp", 0)
        left = sprint_issues.get("total_remaining_sp", total - done)
        burndown = {"total_sp": total, "done_sp": done, "days_elapsed": elapsed, "total_days": total_days}
        if total == 0:
            burndown["status"] = "No SP committed"
        elif elapsed == 0:
            burndown["status"] = "Sprint not yet started"
        else:
            expected = round(total * elapsed / total_days, 1)
            delta = round(done - expected, 1)
            status = ("On Track" if delta >= 0 else
                      "Slightly Behind" if abs(delta) <= total * 0.1 else "Behind")
            if done == 0:
                finish = "unknown (no completed SP yet)"
            else:
                need = left / (done / elapsed)
                over = math.ceil(need - remaining) if need > remaining else 0
                finish = ("on time" if over == 0 else
                          f"{over} day{'s' if over != 1 else ''} after the sprint ends")
            burndown.update(expected_done_sp=expected, delta_sp=delta, status=status)
            if not final:  # the final week ends with the sprint: no projected finish
                burndown["projected_finish"] = finish
            if status != "On Track":
                out["risks"].append({"severity": RED if status == "Behind" else YELLOW, "text": (
                    f"Burndown {status.lower()}: {done} of {total} SP done, {expected:g} expected"
                    + ("" if final else f"; projected to finish {finish}"))})
                if status == "Behind" and not final:  # too late to re-scope in the final week
                    out["team_items"].append(f"re-scope the sprint ({left} SP left, burndown behind)")
        out["burndown"] = burndown
        out["items"] = rules.sprint_findings(issues, "mid-sprint", links_complete=links_complete)
        blocks = {}
        for f in out["items"]:
            blocks.setdefault(f["key"], []).append(f["label"])
        out["blockers"] = [{"key": k, "reasons": v} for k, v in blocks.items()]
        open_issues = [i for i in issues if i.get("status") not in DONE_STATUSES_SPRINT]
        out["ready"] = len(open_issues) - len(blocks)
        parked = {k for k, why in blocks.items() if rules.LABEL_PARKED in why}
        out["blocked"], out["parked"] = len(blocks) - len(parked), len(parked)
        # Past the first week: To Do work that no longer fits. Not in the final week: the sprint-end
        # check-in lists every ticket still open then (2026-12-20).
        if (_num(sprint.get("week")) or 0) >= 2 and not final:
            waiting = _wont_fit(open_issues, roster, remaining, total_days)
            out["not_started"] = {"issues": len(waiting), "sp": round(sum(i.get("sp") or 0 for i in waiting), 1),
                                  "keys": [i["key"] for i in waiting]}
        out["overloaded"] = _overloaded(open_issues, roster, remaining, total_days)
        if final and isinstance(next_sprint, dict) and _num(next_sprint.get("availability")) is not None:
            out["next_sprint"] = {"name": next_sprint.get("name"), "availability": _num(next_sprint["availability"])}
        if final:
            out["final_week"] = True
            out["still_open"] = _still_open(open_issues)
        if not links_complete:
            why = "; ".join(links_problems) or "issue link details incomplete (get_jira_issue)"
            out["left_out"].append({"what": "blocked-by links", "why": why})
        if goal and goal.get("rating") == GREEN and not links_complete:
            # No visible blocker is not proof the goal work is unblocked when links are missing.
            out["goal"] = {"rating": None,
                           "note": f"{goal.get('note') or 'goal on track'} (not rated: blocked-by links not available)"}
        if blocks:
            out["risks"].append({"severity": RED, "text": f"{len(blocks)} sprint issue(s) blocked"})
    out["left_out"].extend({"what": s.split(" (")[0] + " signal", "why": s[s.find("(") + 1:-1]
                            if "(" in s else "not available"} for s in skipped)
    return out


# ---------------------------------------------------------------- release and refinement health

FEATURE_TYPES = ("Feature", "Initiative")  # Initiatives only once refined (:func:`checked_and_listed`)
INITIATIVE = "Initiative"
LISTED_INITIATIVE = "listed, not checked"


def checked_and_listed(features, spikes, phase):
    """``(features to check, initiatives only listed)`` (2026-12-21). Every Feature is checked. An
    Initiative is checked once it is refined: in the refinement sprint when its status is
    Refinement; later also when a refinement spike blocks it (it went through refinement). The
    others (ongoing activities such as Z-stream releases, CI or tech debt, and New ones nobody
    refined) are only listed on the page, never checked or counted, as stale features are."""
    if not isinstance(features, dict):
        return features, []
    spike_map = (spikes.get("spike_map") or {}) if isinstance(spikes, dict) else {}
    keep, listed = [], []
    for f in features.get("features") or []:
        s = spike_map.get(f.get("key")) or {}
        refined = f.get("status") == "Refinement" or (
            phase != "refinement" and bool(s.get("spike_key")) and not s.get("spike_missing"))
        (listed if f.get("type") == INITIATIVE and f.get("status") != "Closed" and not refined else keep).append(f)
    return dict(features, features=keep), listed


def initiative_needs_spike_check(issue):
    """A gate issue that is an Initiative past Refinement (not New, not Closed): checked only
    when a spike blocks it (one small query decides, before its epics and stories are fetched)."""
    return (_readable_name(issue.get("issue_type")) == INITIATIVE
            and _readable_name(issue.get("status")) not in (None, "New", "Refinement", "Closed"))


def initiative_fetched(issue, refined):
    """Whether a release issue's epics, stories, spikes and links are fetched: every Feature; an
    Initiative in Refinement, or past it with a blocking spike (``refined`` keys). The others are
    only listed (:func:`checked_and_listed`), so nothing more is read for them."""
    if _readable_name(issue.get("issue_type")) != INITIATIVE:
        return True
    status = _readable_name(issue.get("status"))
    return status == "Refinement" or (status != "Closed" and issue.get("key") in refined)


def listed_entry(f, tag):
    """A page entry for an Initiative only listed: New ones with the stale features ("Not
    started"), the others in their own group; neither sets the colour nor counts."""
    new = f.get("status") in rules.NEW_FEATURE_STATUSES
    reason = f"Initiative, {f.get('status') or 'no status'}: not refined for {tag}, so not checked"
    entry = _feature_entry(f, None, [], "grey", "not checked: initiative not refined", (True, reason))
    entry["listed"] = not new
    return entry


def _window_number(section, name):
    sprint = (section.get("window") or {}).get(name)
    return sprint.get("number") if isinstance(sprint, dict) else None


def _window_sprint_numbers(section):
    """The development window's sprint numbers in board order, for counting by
    position: scrum-context's ``development_window`` (the board's sprints after
    the refinement sprint through the branch-cut sprint). None when it is not
    known; ``expected_pct`` then counts from the refinement and branch-cut
    anchors."""
    window = section.get("window") or {}
    sprints = window.get("development_window")
    if not isinstance(sprints, list):
        return None
    numbers = [s["number"] for s in sprints if isinstance(s, dict) and isinstance(s.get("number"), int)]
    return numbers or None


def _feature_risks(tag, findings):
    """Risk lines for feature findings: 🔴 for schedule, blocks, missing or
    overdue refinement; 🟡 for the rest."""
    by_check = {}
    for f in findings:
        by_check.setdefault(f["check"], set()).add(f["key"])
    out = []
    for checks, text, severity in (
            (("no_sme",), "have no SME", RED),
            (("no_refinement_spike", "refinement_overdue"), "with a missing or overdue refinement spike", RED),
            (("behind_schedule",), "behind schedule", RED),
            (("blocked", "epic_blocked", "blocked_label", "parked_label"), "blocked", RED)):
        keys = set().union(*(by_check.get(c, set()) for c in checks))
        if keys:
            out.append({"severity": severity, "text": f"{tag}: {len(keys)} feature(s) {text}"})
    red = {"no_sme", "no_refinement_spike", "refinement_overdue", "behind_schedule", "blocked", "epic_blocked",
           "blocked_label", "parked_label", "below_cut_line"}
    rest = {f["key"] for f in findings if f["check"] not in red and _gap(f)}  # info: owner only
    if rest:
        out.append({"severity": YELLOW, "text": f"{tag}: {len(rest)} feature(s) with other gaps"})
    return out


DOTS = {"red": RED, "yellow": YELLOW, "green": GREEN}
PENCILS_PHASES = ("pencils-down sprint", "pre-branch-cut")
# The refinement checklist on the HTML page: item → the checks that mean it is not done.
# To-dos that never make a refined feature yellow (2026-12-21): closing a spike whose work is done.
# Shown with a warning sign and given to their owner, outside the colour. A needed test plan with no
# spike or no PR stays a yellow gap in refinement.
NON_BLOCKING = frozenset({"close_refinement_spike", "close_test_plan_spike", "finish_test_plan_spike"})
# Epics whose stories are not refinement evidence: docs (OSDOCS, "Docs for ..."), created empty
# for every feature. A testing epic's stories count (2026-12-21: OCPSTRAT-3967's work is all in
# its "Quality coverage" epic), and a testing epic is never required.
_NOT_DEVELOPMENT_EPIC = re.compile(r"^\s*(\[docs?\]|docs? for\b|documentation for\b)", re.I)


TEST_PLAN_NOT_JUDGED = "test_plan_not_judged"  # the spike unread or chai-bot unsure: not checked, no action


def _gap(finding):
    """A finding that counts against its feature: not informational, not a non-blocking to-do, not
    a check that could not be made."""
    return rules.is_gap(finding) and finding.get("check") not in NON_BLOCKING | {TEST_PLAN_NOT_JUDGED}


def development_epic_with_stories(feature_key, epics, counts):
    """The feature's first epic with stories or tasks (not OSDOCS, not a docs epic by its title; a
    testing epic counts), or None: a feature with one is refined in practice, its spike open or not
    (2026-12-21: having the stories is enough). ``counts`` maps epic key to issue count."""
    if not isinstance(epics, dict) or not counts:
        return None
    by_key = {e.get("key"): e for e in epics.get("epics") or [] if isinstance(e, dict)}
    for key in (epics.get("feature_to_epics") or {}).get(feature_key) or []:
        summary = (by_key.get(key) or {}).get("summary") or ""
        if not key.startswith("OSDOCS-") and not _NOT_DEVELOPMENT_EPIC.search(summary) and (counts.get(key) or 0) > 0:
            return key
    return None


def close_spike_finding(feature, spike_key, epic):
    """Refined in practice, the refinement spike still open: a to-do for the SME, not a gap."""
    return rules._finding(feature["key"], rules.feature_owner(feature),
                          f"refined (stories in {epic}): close refinement spike {spike_key}", "close_refinement_spike")


SPIKE_OPEN = ("still_in_refinement", "still_in_refinement_late")  # the spike exists, still open
SPIKE_BAD = ("no_refinement_spike", "refinement_overdue", *SPIKE_OPEN)
# A spike that exists but sits outside the refinement sprint: the spike item stays done and this
# item, shown only then, is the one to fix (2026-12-20: a ✗ "still in refinement" read as no spike).
SPIKE_SPRINT_ITEM = ("Refinement spike in the refinement sprint", "spike_not_in_refinement_sprint")
CHECKLIST = (("SME", ("no_sme",)),
             ("Refinement spike", SPIKE_BAD),
             ("Test plan spike", ("test_plan_spike_missing", "test_plan_no_pr")),
             ("Epics", ("no_epics", "empty_epic")),
             ("Size", ("unsized",)),
             ("QA Contact", ("no_qa_contact",)))


def development_end(section):
    """The last development sprint's number: pencils down, or branch cut when pencils down is not
    known or comes after it (the one end for sprint counts, expected progress and capacity)."""
    pd, bc = _window_number(section, "pencils_down_sprint"), _window_number(section, "branch_cut_sprint")
    return pd if isinstance(pd, int) and not (isinstance(bc, int) and pd > bc) else bc


def development_capacity_sprints(section, sprints):
    """The sprints (``{"number", ...}``) that count toward the release's capacity: through
    :func:`development_end`, the same end as the sprint counts and expected progress."""
    end = development_end(section)
    return [s for s in sprints or () if end is None or s["number"] <= end]


def development_sprints(section, current):
    """``(total, done, left)`` development sprints: the window's sprints through
    :func:`development_end`; the current sprint is not done. Nones when the window or the
    current sprint is not known."""
    numbers = _window_sprint_numbers(section) or []
    end = development_end(section)
    ref = _window_number(section, "refinement_sprint")
    if not numbers and isinstance(ref, int) and isinstance(end, int):  # as expected_pct: consecutive numbers
        numbers = list(range(ref + 1, end + 1))
    dev = [n for n in numbers if end is None or n <= end]
    if not dev or not isinstance(current, int):
        return None, None, None
    done = sum(1 for n in dev if n < current)
    return len(dev), done, len(dev) - done


def _feature_entry(f, progress, findings, colour, label, dormant=(False, ""), checklist=()):
    pct = (progress or {}).get("done_pct")
    return {"key": f["key"], "summary": f.get("summary") or "", "status": f.get("status") or "",
            "priority": f.get("priority") or "Undefined", "owner": rules.feature_owner(f),
            "in_focus": rules.in_focus(f), "dormant": bool(dormant[0]), "dormant_reason": dormant[1] or "",
            "colour": colour, "label": label, "done_pct": pct,
            "issues": (progress or {}).get("issues", 0), "unpointed": (progress or {}).get("unpointed", 0),
            "color_status": f.get("color_status") or "",
            "findings": [dict(x, colour="todo" if x["check"] in NON_BLOCKING else "info"
                              if x["check"] == TEST_PLAN_NOT_JUDGED else rules.finding_colour(x)) for x in findings],
            "epics": (progress or {}).get("epics", []), "excluded": (progress or {}).get("excluded", []),
            "checklist": list(checklist)}


def _sets_colour(entry):
    """Whether a feature's findings set the release colour and raise risks: in focus, active and
    not finished (a Release Pending feature's leftover findings stay owner actions only)."""
    return entry["in_focus"] and not entry["dormant"] and entry.get("status") not in rules.FEATURE_DONE_STATUSES


def _view(tag, phase, entries, release_checks, not_run, extra):
    # A finished feature still counts among the features, with no gap.
    # A refinement checklist item to do with no finding (a spike needed this week) still keeps the
    # release from green: a yellow status for the roll-up, no owner action.
    results = [{"key": e["key"], "in_focus": e["in_focus"] and not e["dormant"],
                "findings": ([x for x in e["findings"] if x["check"] not in NON_BLOCKING]
                             + ([{"key": e["key"], "check": "checklist_todo"}]
                                              if phase == REFINEMENT and e["colour"] == "yellow"
                                              and not any(map(_gap, e["findings"])) else []))
                if _sets_colour(e) else []} for e in entries]
    other = "with refinement items to do" if phase == REFINEMENT else "with other items to fix"
    colour, reason = rules.release_colour(results, release_checks, not_run, other)
    why = release_why(colour, phase, results, release_checks, not_run)
    focus = [r for r in results if r["in_focus"]]
    counts = (rules._group_counts(focus, rules._RED_GROUPS, lambda f: False)
              + rules._group_counts(focus, rules._YELLOW_GROUPS, lambda f: rules.finding_colour(f) == "yellow", other))
    short = {"red": rules.red_feature_count(focus), "need": rules.red_feature_threshold(len(focus)),
             "counts": [[n, _short_group(text)] for n, text in counts],
             "fits": (False if any(c == "red" and "capacity" in label for c, label in release_checks) else
                      True if any(c == "green" and "capacity" in label for c, label in release_checks) else None),
             "not_run": list(not_run)}
    return dict({"release": tag, "phase": phase, "colour": colour, "reason": reason, "why": why, "features": entries,
                 "short": short,
                 "in_focus": sum(r["in_focus"] for r in results),
                 "release_checks": [[c, label] for c, label in release_checks if c in ("red", "yellow")],
                 "expected_pct": None, "dev_left": None, "dev_total": None, "capacity_line": "", "left_out": []},
                **extra)


def release_why(colour, phase, results, release_checks, not_run):
    """Why the release has its colour, one sentence per line (the top post and the page): the
    serious problems against the red mark (a third of the active features), then whether the open
    work fits the development sprints left (2026-12-21: the user's layout, no "not red")."""
    focus = [r for r in results if r["in_focus"]]
    total, red = len(focus), rules.red_feature_count(focus)
    need = rules.red_feature_threshold(total)
    over = any(c == "red" and "capacity" in label for c, label in release_checks)
    fits = any(c == "green" and "capacity" in label for c, label in release_checks)
    unchecked = next((x for x in not_run if x.startswith("scope vs capacity")), None)
    mark = f"a third of the {plural(total, 'active feature')}"
    if red >= need and total:
        serious = f"{red} of {plural(total, 'active feature')} have a serious problem ({need} or more, {mark}, make it red)"
    elif red:
        serious = f"{plural(red, 'feature')} with a serious problem, fewer than the {need} that would make it red ({mark})"
    else:
        serious = "no feature has a serious problem"
    work = ("The open work is more than the team can finish in the development sprints left." if over else
            "The open work fits the development sprints left." if fits else
            f"{_cap(unchecked)} was not checked." if unchecked else "")
    if colour == "red":
        if over and not (red >= need and total):  # red from the open work alone
            lines = ["Red: the open work is more than the team can finish in the development sprints left.",
                     _cap(serious) + "." if red else ""]
        else:
            lines = [f"Red: {serious}.", work]
    elif colour == "yellow":
        lines = [f"Yellow: {serious}."]
        gaps = any(_gap(f) for r in focus for f in r.get("findings") or ())
        if not gaps and not_run:  # yellow only for a check that did not run
            lines.append(f"Not checked: {', '.join(not_run)}.")
        elif phase == REFINEMENT:
            lines.append("Features still have refinement work to finish.")
        else:
            lines.append(work)
    elif colour == "green":
        lines = ["Green: every active feature is on track.", work if fits else ""]
    else:
        lines = []
    return "\n".join(x for x in lines if x)


def spike_keys(spike):
    """A feature's own refinement and test plan spike keys (``transform-spikes`` spike map entry)."""
    spike = spike or {}
    return {k for k in [*(spike.get("spike_keys") or []), *(spike.get("test_plan_spike_keys") or []),
                        spike.get("spike_key"), spike.get("test_plan_spike_key")] if k}


def still_refining(feature, spike_map, pencils):
    """Whether a feature in development still has its refinement spike open (before pencils down,
    which says "not finished" for every unfinished feature)."""
    spike = spike_map.get(feature.get("key")) or {}
    return (not pencils and feature.get("status") not in rules.FEATURE_DONE_STATUSES and bool(spike.get("spike_key"))
            and not spike.get("spike_missing") and spike.get("spike_status") not in (None, "Closed"))


def refinement_finding(feature, spike, done):
    """"Still in refinement": yellow in the first development sprint, red from the second (the
    refinement sprint is over; the feature's development has not started). In the refinement
    sprint itself, ``done`` 1 marks its final week (red: the spike should close this week)."""
    late = isinstance(done, int) and done >= 1
    return rules._finding(feature["key"], rules.feature_owner(feature),
                          f"still in refinement ({spike['spike_key']} open)",
                          "still_in_refinement_late" if late else "still_in_refinement")


def development_view(out, section, features, epics, stories, spikes, exact, current, today=None, members=None):
    """The HTML Features section and the release line for a release in development, pencils
    down or before branch cut (OCPEDGE-3114 sections 2 and 3): per feature its progress and its
    epics, the schedule tier, and every finding (``development_findings`` plus the checks shared
    with the Claude Code skills in ``_scrum_rules``); the release colour from the in-focus
    features. Never raises on missing data: a check without its input is not run. ``today``
    (the report date) and the window from the refinement sprint through :func:`development_end`
    give the dormancy rule run-checks' activity signals (a recent update, a sprint placement).
    ``members`` (roster usernames) limits "no contributors" to roster people, as run-checks does."""
    tag, phase = out["release"], out["phase"]
    ref, end = _window_number(section, "refinement_sprint"), development_end(section)
    window = (ref, end) if isinstance(ref, int) and isinstance(end, int) else None
    pencils = phase in PENCILS_PHASES
    total, done, left = development_sprints(section, current)
    entries, progress_by_key, replaced, dropped = [], {}, {}, set()
    spike_map = (spikes or {}).get("spike_map") or {} if isinstance(spikes, dict) else {}
    for f in (features or {}).get("features") or []:
        if f.get("type") and f["type"] not in FEATURE_TYPES:
            continue
        # Issue-based progress needs the issues: without them it would read 0% done.
        progress = (rules.feature_progress(f["key"], epics, stories, release=tag)
                    if epics is not None and stories is not None else None)
        progress_by_key[f["key"]] = progress
        have = [x for x in out["items"] if x["key"] == f["key"]]
        # From the epic records, so an epic out of scope (done, or of another release) is left out
        # without its issues: it sets no late-epic finding. The blocker of an epic of another release
        # doesn't set this release's health either (a done epic of this release keeps its blocker).
        scoped = rules.excluded_epics(f, epics, tag) if epics is not None else []
        out_of_scope = ([e["key"] for e in progress.get("excluded") or []] if progress is not None
                        else [x["key"] for x in scoped if x["excluded"]])
        other_release = [e["key"] for e in rules._epics_of(f["key"], epics)[0]
                         if rules.targets_other_release(e, tag)] if epics is not None else []
        have = [x for x in have if not (x["check"] == "epic_blocked" and any(
            x["label"].startswith(rules.epic_blocked_by(k, "")) for k in other_release))]
        refining, gone = still_refining(f, spike_map, pencils), []
        own = spike_keys(spike_map.get(f["key"]))
        # The feature's own refinement and test plan spikes are its refinement, not blockers; while
        # refinement is open, "still in refinement" replaces "refinement overdue" (2026-12-17).
        gone = [x for x in have if (x["check"] == "blocked" and any(x["label"] == rules.blocked_by(k) for k in own))
                or (refining and x["check"] == "refinement_overdue")]
        dropped |= {(x["key"], x["check"], x["label"]) for x in gone}
        have = [x for x in have if x not in gone]
        new = []
        # A finished feature adds no development findings; a feature with no SME only "no SME".
        if f.get("status") not in rules.FEATURE_DONE_STATUSES and not any(x["check"] == "no_sme" for x in have):
            if progress is not None and stories is not None and (exact is not None or pencils):
                # One schedule result for the badge and the release reason: the tier's finding
                # replaces the shared checks' "behind schedule" (kept when the tier is not computed).
                have = [h for h in have if h["check"] != "behind_schedule"]
                replaced[f["key"]] = rules.schedule_findings(f, progress, exact, left, total, done, pencils)
                new += replaced[f["key"]]
            if progress is not None and stories is not None:
                new += rules.data_quality_findings(f, progress, stories)
                new += rules.no_contributors(f, progress, stories, members)
                if not pencils and isinstance(members, dict):  # roster usernames → sprint SP targets
                    new += rules.may_not_fit(f, progress, stories, members, left, tag)
            if epics is not None:
                new += rules.epic_staffing(f, epics, progress)
                if left is not None:
                    new += (rules.late_large_epics(f, epics, left, out_of_scope)
                            + rules.no_epics_in_development(f, epics, left))
        if refining and f.get("status") not in rules.FEATURE_DONE_STATUSES and not any(
                x["check"] == "no_sme" for x in have):
            # No epics yet is what refinement still has to produce: said once, as "still in refinement".
            new = [x for x in new if x["check"] != "no_epics_in_development"
                   and not (x["check"] == "data_quality" and x["label"] == rules.LABEL_DQ_NO_EPICS)]
            counts = {e["key"]: e.get("delivery_issues") or 0 for e in (progress or {}).get("epics") or []}
            epic = development_epic_with_stories(f["key"], epics, counts)
            # Stories in a development epic: refined in practice, the spike only needs closing.
            new.append(close_spike_finding(f, spike_map[f["key"]]["spike_key"], epic) if epic
                       else refinement_finding(f, spike_map[f["key"]], done))
        s = spike_map.get(f["key"]) or {}
        refined = (s.get("spike_status") == "Closed"
                   or any(x["check"] == "close_refinement_spike" for x in new))
        if (refined and s.get("test_plan_spike_key") and s.get("test_plan_spike_status") not in (None, "Closed")
                and f.get("status") not in rules.FEATURE_DONE_STATUSES
                and not any(x["check"] == "no_sme" for x in have)):
            # Refined, its test plan spike still open: a to-do for the QE, never a gap (2026-12-21).
            new.append(rules._finding(f["key"], rules.person(f.get("qa_contact")) or rules.feature_owner(f),
                                      f"refined: finish test plan spike {s['test_plan_spike_key']}",
                                      "finish_test_plan_spike"))
        if any(x["check"] == "no_epics_in_development" for x in new):  # says it already, in red
            new = [x for x in new if not (x["check"] == "data_quality" and x["label"] == rules.LABEL_DQ_NO_EPICS)]
        seen, findings = set(), []
        for x in have + new:
            if (x["check"], x["label"], x.get("epic")) not in seen:
                seen.add((x["check"], x["label"], x.get("epic")))
                findings.append(x)
        if f.get("status") in rules.FEATURE_DONE_STATUSES:  # finished by its status: green
            colour, label = rules.pencils_down_tier(f, progress)
        elif progress is None:
            colour, label = "grey", "epics not fetched" if epics is None else "epic issues not fetched"
        elif pencils:
            colour, label = rules.pencils_down_tier(f, progress)
        else:
            colour, label = rules.schedule_tier(rules.schedule_pct(progress), exact, left, total, done)
        dormant = (rules.is_dormant(f, progress, stories, today=today, window=window)
                   if progress is not None and not refining else (False, ""))  # refining is work started
        entries.append(_feature_entry(f, progress, findings, colour, label, dormant))
    items = [x for x in out["items"] if (x["key"], x["check"], x["label"]) not in dropped]
    if replaced:  # the owner actions get the same schedule result as the badge, in its place
        items, placed = [], set()
        for x in [x for x in out["items"] if (x["key"], x["check"], x["label"]) not in dropped]:
            if x["check"] != "behind_schedule" or x["key"] not in replaced:
                items.append(x)
            elif x["key"] not in placed:
                placed.add(x["key"])
                items += replaced[x["key"]]
        items += [x for k, found in replaced.items() if k not in placed for x in found]
    # The view's other findings (no contributors, data quality, epic staffing, late epics) are owner
    # actions too: the release colour, the actions and the on-track count read the same findings.
    # An epic's missing QA Contact is an owner action too; build_report drops it only where the Epic
    # fields reply lists that epic's missing QA Contact (shown once).
    items = list(items)
    listed = {(x["key"], x["check"], x["label"], x.get("epic")) for x in items}
    for e in entries:
        for x in e["findings"]:
            if (x["key"], x["check"], x["label"], x.get("epic")) not in listed:
                listed.add((x["key"], x["check"], x["label"], x.get("epic")))
                items.append({k: v for k, v in x.items() if k != "colour"})
    checks = []
    comparison = rules.scope_vs_capacity(out.get("scope_sp"), out.get("capacity_sp"))
    if comparison[0] != "grey":
        checks.append(comparison)
    # Refinement coverage is the refinement report's (2026-12-18): development reports progress
    # against the sprints left; a feature still refining says so on its own card.
    scope = out.get("scope_sp")
    if pencils and scope is not None:
        capacity = f"{scope} story points still open at pencils down"
    elif scope is not None and out.get("capacity_sp") is not None:
        capacity = f"{scope} story points open; the team can do about {out['capacity_sp']} in the sprints left"
    else:
        capacity = ""
    not_run = list(dict.fromkeys(out.get("not_checked") or []))
    if comparison[0] == "grey":  # scope or capacity unknown: the release can't be green, and says why
        why = (next((x["why"] for x in out.get("left_out") or [] if "capacity" in x.get("what", "")), None)
               or ("open story points not known" if out.get("scope_sp") is None else "capacity not known"))
        not_run.append(f"scope vs capacity ({why})")
    blocks = out.get("blocks_unchecked")
    if blocks:  # unread blocks keep the release from green (a confirmed red finding still wins)
        not_run.append("blocks" if blocks == "all" else f"blocks of {plural(blocks, 'issue')}")
    return _view(tag, phase, entries, checks, not_run,
                 {"expected_pct": out.get("expected_pct"), "dev_left": left, "dev_total": total,
                  "capacity_line": capacity, "owner_items": items,
                  "left_out": ["Status Summary: its last update can't be read in chai-bot, so it is not shown"]})


def refinement_view(out, features, spike_needed=(), unchecked=None):
    """The HTML Features section and the release line for a release in its refinement sprint: the
    refinement checklist per feature, no progress bars (nothing is expected to be built yet).
    ``spike_needed``: features whose refinement spike is expected this week (week 1): that item is
    not done, without making the feature red. Findings no checklist item covers are one "Other" item.
    ``unchecked`` maps a checklist item whose check was not run to why: with no finding it shows as
    not checked (never done), and a feature with nothing else to do is not "ready"."""
    unchecked = unchecked or {}
    mapped = {c for _, bad in CHECKLIST for c in bad} | {"close_refinement_spike", "close_test_plan_spike",
                                                         TEST_PLAN_NOT_JUDGED}
    entries = []
    for f in (features or {}).get("features") or []:
        if f.get("type") and f["type"] not in FEATURE_TYPES:
            continue
        findings = [x for x in out["items"] if x["key"] == f["key"]]
        checks = {x["check"] for x in findings}
        checklist = [{"item": item, "ok": not (checks & set(bad)),
                      "note": "; ".join(x["label"] for x in findings if x["check"] in bad)}
                     for item, bad in CHECKLIST]
        spike = next(c for c in checklist if c["item"] == "Refinement spike")
        if f["key"] in spike_needed:
            spike["ok"], spike["note"] = False, spike["note"] or "needed this sprint"
        elif checks & set(SPIKE_BAD) and checks & set(SPIKE_BAD) <= set(SPIKE_OPEN):
            # The spike exists and is still open: its progress colour, not "to do" (a later week
            # is yellow, the final week red; the first week has no finding, so it shows done).
            spike["ok"] = "progress"
            spike["colour"] = "red" if "still_in_refinement_late" in checks else "yellow"
        for c in checklist:
            if c["ok"] and c["item"] in unchecked:
                c["ok"], c["note"] = None, "not checked: " + unchecked[c["item"]]
            elif c["ok"] and c["item"] != "SME" and "no_sme" in checks:  # a feature with no SME gets no other check
                c["ok"], c["note"] = None, "not checked until the feature has an SME"
        # Work done, a spike still open: close it (⚠️, a to-do that keeps the feature refined).
        for item, check in (("Refinement spike", "close_refinement_spike"), ("Test plan spike", "close_test_plan_spike")):
            c = next(c for c in checklist if c["item"] == item)
            if check in checks and c["ok"] is not False:
                c["ok"], c["note"] = "close", "; ".join(x["label"] for x in findings if x["check"] == check)
        plan = next(c for c in checklist if c["item"] == "Test plan spike")
        if TEST_PLAN_NOT_JUDGED in checks and plan["ok"] is True:  # never "done" unread
            plan["ok"], plan["note"] = None, "; ".join(x["label"] for x in findings if x["check"] == TEST_PLAN_NOT_JUDGED)
        if SPIKE_SPRINT_ITEM[1] in checks:  # its finding says it all: "Refinement spike X is not in ..."
            label = "; ".join(x["label"] for x in findings if x["check"] == SPIKE_SPRINT_ITEM[1])
            checklist.insert(2, {"item": label[:1].upper() + label[1:] if label else SPIKE_SPRINT_ITEM[0],
                                 "ok": False, "note": ""})
        other = [x for x in findings if x["check"] not in mapped | {SPIKE_SPRINT_ITEM[1]} and _gap(x)]
        if other:
            checklist.append({"item": "Other", "ok": False, "note": "; ".join(x["label"] for x in other)})
        todo = sum(c["ok"] is False and not c.get("finish") for c in checklist)
        finish = sum(c["ok"] == "close" or bool(c.get("finish")) for c in checklist)
        unknown = any(c["ok"] is None for c in checklist)
        refining = spike["ok"] == "progress"
        worst = ("red" if any(rules.finding_colour(x) == "red" for x in findings) else "yellow" if todo or refining
                 else "grey" if unknown else "green")
        state = "todo" if todo else "spike" if refining else "unchecked" if unknown else "ready"
        entries.append(_feature_entry(f, None, findings, worst, "refinement: " + (
            f"{todo} item(s) to do" if todo else "refinement spike in progress" if refining
            else "not fully checked" if unknown else f"refined, {finish} spike(s) to close" if finish
            else "ready"), checklist=checklist))
        entries[-1]["refinement_state"] = state
        entries[-1]["finish"] = finish
    # A check that did not run keeps the release from green (a red finding still wins): a global one,
    # or the test plan PR of features that set the colour, unread or not judged.
    not_run = [item.lower() for item in unchecked]
    unjudged = sum(_sets_colour(e) and any(x["check"] == TEST_PLAN_NOT_JUDGED for x in e["findings"]) for e in entries)
    if unjudged:
        not_run.append(f"test plan PR of {unjudged} feature{'' if unjudged == 1 else 's'}")
    view = _view(out["release"], out["phase"], entries, [], not_run, {})
    # The reason in groups that add up (2026-12-20: "2 still in refinement, 13 with items to do"
    # overlapped and read as nonsense next to "1 of 14 ready"): each feature in play is in one.
    focus = [e for e in entries if _sets_colour(e)]
    if focus:
        count = {k: sum(e["refinement_state"] == k for e in focus) for k in ("ready", "spike", "todo", "unchecked")}
        finishing = sum(e["refinement_state"] == "ready" and bool(e.get("finish")) for e in focus)  # features, not items
        parts = [f"{count['ready']} of {len(focus)} features refinement-ready"
                 + (f" ({finishing} with a spike to close)" if finishing else "")]
        parts += [text.format(count[k]) for k, text in (("spike", "{} with only the refinement spike still open"),
                                                 ("todo", "{} with refinement items to do"),
                                                 ("unchecked", "{} not fully checked")) if count[k]]
        view["reason"] = ", ".join(parts + ([f"not checked: {', '.join(not_run)}"] if not_run else []))
        # The same groups, compact, for the top post (2026-12-21).
        view["short"]["refine"] = (
            [f"{count['ready']} of {len(focus)} refinement-ready" + (f" ({finishing} with a spike to close)" if finishing else "")]
            + [text.format(count[k]) for k, text in (("spike", "{} only the spike open"), ("todo", "{} with items to do"),
                                                     ("unchecked", "{} not fully checked")) if count[k]]
            + ([f"not checked: {', '.join(not_run)}"] if not_run else []))
    return view


def _short_group(text):
    """A release reason group as the compact top post says it: "with no SME" → "no SME"."""
    text = {"with nobody assigned to the remaining work": "nobody assigned",
            "with unestimated or unrefined work": "unestimated",
            "with other items to fix": "other fixes", "0% done late in development": "0% done late",
            "0% done with 4 or fewer development sprints left": "0% done, 4 or fewer sprints left",
            "that may not fit in the development sprints left": "may not fit"}.get(text, text)
    return text.removeprefix("with ")


def release_line(view):
    """The top post's lines for one release in progress, compact (2026-12-21, the user's pick):
    the colour, the active features (and how many more are inactive), the development sprints left
    and whether the open work fits; then the serious problems against the red mark and each kind
    of problem, worst first. The page and the thread explain the rest. No feature keys."""
    colour = view["colour"] if view["colour"] in ("red", "yellow", "green") else "yellow"
    every = len(view.get("features") or [])
    counted = view.get("in_focus", every)
    short = view.get("short") or {}
    head = [f"{plural(counted, 'active feature')}" + (f" ({every - counted} more inactive)" if every > counted else "")]
    left = view.get("dev_left")
    if left is not None and view["phase"] == "development":
        head.append(f"{plural(left, 'sprint')} left")
    fits = short.get("fits")
    unchecked = next((x for x in short.get("not_run") or [] if x.startswith("scope vs capacity")), None)
    if fits is not None or unchecked:
        head.append("open work fits" if fits else "open work doesn't fit" if fits is False else "capacity not checked")
    lines = [f"{DOTS.get(colour, YELLOW)} {view['release']}: " + " · ".join(head)]
    if view["phase"] == REFINEMENT:
        detail = short.get("refine") or ([view["reason"]] if view.get("reason") else [])
    else:
        red, need = short.get("red") or 0, short.get("need")
        detail = [f"{red} serious (red at {need})"] if red and need else []
        detail += [f"{n} {text}" for n, text in short.get("counts") or []]
        detail += [f"not checked: {x}" for x in short.get("not_run") or [] if x != unchecked]
    if detail:
        lines.append("    " + " · ".join(detail))
    return "\n".join(lines)


def short_sprint_name(name):
    """"Sprint 299" from "OpenShift Edge Sprint 299"; another name as it is."""
    found = re.search(r"\bSprint\s+\d+\s*$", str(name or ""))
    return found.group(0).strip() if found else str(name or "Sprint")


def _tickets(n):
    return f"{n} ticket" if n == 1 else f"{n} tickets"


def _sprint_parts(sprint):
    """What is wrong with the sprint, compact: "118 SP committed, capacity 51 SP (67 over)",
    "27 tickets need points", "3 tickets blocked"; checks left out last."""
    parts = []
    if sprint.get("mode") == "capacity":
        cap, committed = (sprint.get("capacity") or {}).get("capacity_sp"), sprint.get("committed_sp") or 0
        if cap is not None and committed > cap:
            parts.append(f"{committed:g} SP committed, capacity {round(cap, 1):g} SP ({round(committed - cap, 1):g} over)")
        for keys, what in ((sprint.get("unpointed"), "points"), (sprint.get("no_epic"), "an epic")):
            if keys:
                parts.append(f"{_tickets(len(keys))} need{'s' if len(keys) == 1 else ''} {what}")
    else:
        for r in sorted(sprint.get("risks") or [], key=lambda r: r["severity"] != RED):
            m = re.fullmatch(r"(\d+) sprint issue\(s\) (.*)", r["text"])
            parts.append(f"{_tickets(int(m.group(1)))} {m.group(2)}" if m else r["text"])
    return parts + [f"not checked: {x['what']}" for x in sprint.get("left_out") or []]


def sprint_line(sprint):
    """The top post's sprint health line: its colour from the sprint's risks (yellow also for a
    check left out) and why, or its figures when nothing is wrong."""
    risks = sprint.get("risks") or []
    colour = ("red" if any(r["severity"] == RED for r in risks) else
              "yellow" if risks or sprint.get("left_out") else "green")
    why = " · ".join(_sprint_parts(sprint))
    return f"{DOTS[colour]} {short_sprint_name(sprint.get('sprint'))}: {why or _sprint_figures(sprint)}"


def rank_order_available(features_fetch):
    """Whether the features fetch (``adapt_fetch`` output) is in PM rank order: a
    complete fetch checked as rank-ordered (``"order": "rank"``) with exactly one
    page in all. Several parts of one page each are complete but give no global
    rank, and the key-ordered fetch used when the features do not fit on one page
    is not rank order either: :func:`release_health` must leave the cut line out."""
    status = features_fetch.get("fetch") if isinstance(features_fetch, dict) else None
    return (isinstance(status, dict) and status.get("complete") is True and status.get("order") == "rank"
            and status.get("pages") == 1)


def planning_features(features, spikes=None, phase="development"):
    """``transform-features.py`` output without the finished features (``FEATURE_DONE_STATUSES``)
    and the Initiatives only listed (:func:`checked_and_listed`, from ``spikes``): run-checks'
    input, so their open stories never count in the scope, the capacity risk or the cut line
    (neither sets the release colour). The Features view keeps every feature."""
    checked, _ = checked_and_listed(features, spikes, phase)
    return dict(features, features=[f for f in checked.get("features") or []
                                    if f.get("status") not in rules.FEATURE_DONE_STATUSES])


def release_health(checks, section, capacity=None, rank_available=True, velocity_reason=None,
                   features=None, epics=None, spikes=None, stories=None, links=None, current_sprint_number=None,
                   links_unread=(), links_problems=(), today=None, members=None):
    """Team-level release health for development, pencils-down and pre-branch-cut.

    Scope vs capacity and the cut line come from ``run-checks.py`` output
    (``checks``). When ``features`` (``transform-features.py``), ``epics``,
    ``spikes`` (computed with the refinement sprint closed), ``stories`` and
    ``links`` ({feature or epic key: open blocker keys}) are given, the feature
    checks of ``_scrum_rules.development_findings`` run: refinement overdue,
    behind schedule (``_scrum_rules.expected_pct`` from the refinement and
    branch-cut sprints and ``current_sprint_number``), blocked, epic blocked,
    Blocked / Parked label, below the cut line, no QA Contact, no Doc Contact,
    epic with no owner. ``epics``, ``spikes`` or ``stories`` None means the
    checks needing them did not run: they are left out, and the header's
    on-track count says what was not checked (``not_checked``).
    ``links=None`` means the block check did not run, and
    ``links_unread`` lists the keys whose links could not be read: both are left
    out, and the header's on-track count says the blocks were not checked.
    ``links_problems`` names the failed fetches and their errors (the block
    candidates query, or ``attach_issue_links`` problems): the Left out reason;
    a problem with no unread key still leaves the blocks unchecked.
    ``capacity`` is :func:`release_capacity` output, for its
    label. ``rank_available=False`` leaves the cut line out, since key order is
    not PM rank: pass :func:`rank_order_available` of the features fetch.
    ``velocity_reason`` is shown when velocity is not available.
    """
    meta = checks.get("meta", {})
    scope, cap = meta.get("total_remaining_sp"), meta.get("total_capacity_sp")
    tag = section["release"]
    out = {"kind": RELEASE_HEALTH, "release": tag, "phase": section["phase"],
           "pencils_down": section.get("pencils_down", False),
           "scope_sp": scope, "capacity_sp": cap, "capacity_basis": meta.get("capacity_basis"),
           "capacity_label": (capacity or {}).get("label"),
           "effective_sprints": (capacity or {}).get("effective_sprints"),
           "velocity_reason": velocity_reason, "velocity": meta.get("team_velocity"),
           "remaining_sprints": meta.get("remaining_sprints"), "gap_sp": meta.get("gap_sp"),
           # A count, never an SP estimate (decision 0018).
           "unpointed_items": (meta.get("total_unpointed_stories") or 0) + (meta.get("unpointed_bugs") or 0),
           "below_cut_line": [], "items": [], "checked": None, "clean": None, "expected_pct": None,
           "blocks_unchecked": None, "not_checked": [],
           "risks": [], "left_out": []}
    velocity_ok = meta.get("capacity_basis") == "velocity"
    if not velocity_ok:
        # Roster-sum capacity is an estimate (decision 0018: never estimate).
        out["capacity_sp"] = None
        out["left_out"].append({"what": f"{tag} capacity and cut line", "why": velocity_reason or "velocity not available"})
    elif not rank_available:
        out["left_out"].append({"what": f"{tag} cut line",
                                "why": "features did not fit on one rank-ordered page, so PM rank order is not available"})
    else:
        out["below_cut_line"] = [r["feature_key"] for r in checks.get("cut_line", [])
                                 if r.get("fits") in ("partial", "over")]
    if velocity_ok and scope is not None and cap is not None and scope > cap:
        out["risks"].append({"severity": RED, "text": (
            f"{tag}: scope {scope} SP vs capacity {cap} SP ({out['capacity_label'] or meta.get('capacity_basis')}): "
            f"{scope - cap} SP over")})
    drift = checks.get("process_gaps", {}).get("roster_drift", [])
    out["roster_drift"] = {"people": len(drift), "sp": sum(d.get("assigned_sp", 0) for d in drift)}
    if drift and sum(d.get("assigned_sp", 0) for d in drift):  # 0 SP changes nothing: not worth a line
        out["left_out"].append({"what": f"{tag}: capacity from {len(drift)} assignee(s) not on the roster",
                                "why": f"their {sum(d.get('assigned_sp', 0) for d in drift)} SP counts as scope, not capacity"})
    features, listed = checked_and_listed(features, spikes, section["phase"])
    listed_keys = {f["key"] for f in listed}
    out["below_cut_line"] = [k for k in out["below_cut_line"] if k not in listed_keys]
    if features is None:
        # Cut line only (no feature data): owner is the row's SME.
        out["items"] = [{"key": r["feature_key"], "owner": rules.person(r.get("sme")),
                         "label": rules.LABEL_CUT_LINE, "check": "below_cut_line"}
                        for r in checks.get("cut_line", []) if r.get("feature_key") in out["below_cut_line"]]
    else:
        # Development ends at pencils down (branch cut when it is unknown): expected progress is the
        # share of development sprints finished before the current one, so it reaches 100% once the
        # pencils-down sprint is over. During that sprint the features get the pencils-down tier
        # (red unless finished), not the schedule tier, so being behind can't look on track.
        end = development_end(section)
        exact = rules.expected_pct(_window_number(section, "refinement_sprint"), end, current_sprint_number,
                                   _window_sprint_numbers(section), exact=True)
        out["expected_pct"] = None if exact is None else round(exact)  # for display; compared unrounded
        if exact is None:
            out["not_checked"].append("schedule")
            out["left_out"].append({"what": f"{tag} schedule check", "why": "development window not known"})
        # A check whose input was not given did not run: left out, and named in the header.
        if epics is None:
            skipped = (["epic owner"] + (["epic blocks"] if links is not None else [])
                       + (["schedule"] if exact is not None else []))
            out["not_checked"] += ["epics"] + (["schedule"] if exact is not None else [])
            out["left_out"].append({"what": f"{tag} epic checks ({', '.join(skipped)})", "why": "epics not fetched"})
        elif stories is None and exact is not None:
            out["not_checked"].append("schedule")
            out["left_out"].append({"what": f"{tag} schedule check", "why": "epic issues not fetched"})
        if spikes is None:
            out["not_checked"].append("refinement spikes")
            out["left_out"].append({"what": f"{tag} refinement-overdue check", "why": "refinement spikes not fetched"})
        problems = _problems(links_problems)
        if links is None or (problems and not links_unread):
            out["blocks_unchecked"] = "all"
            out["left_out"].append({"what": f"{tag} feature and epic blocks",
                                    "why": "; ".join(problems) or "issue links not read"})
        elif links_unread:
            out["blocks_unchecked"] = len(links_unread)
            out["left_out"].append({"what": f"{tag} blocks of {', '.join(links_unread)}",
                                    "why": "; ".join(problems) or "issue links could not be read"})
        result = rules.development_findings(features, epics, spikes, stories, links, exact,
                                            out["below_cut_line"], FEATURE_TYPES)
        out.update(items=result["findings"], checked=result["checked"], clean=result["clean"])
        out["left_out"] += [dict(x, what=f"{tag} {x['what']}") for x in result["left_out"]]
        try:  # the page's Features section and the release line: never stops the report
            view = development_view(out, section, features, epics, stories, spikes, exact, current_sprint_number,
                                    today, members)
            # Only once the view is built: its owner actions, and the on-track count from them (one
            # definition of "on track": a checked feature with no owner action and no finding).
            out["items"] = view.pop("owner_items")
            acted = ({x["key"] for x in out["items"] if _gap(x)}
                     | {e["key"] for e in view["features"] if any(map(_gap, e["findings"]))})
            counted = [e for e in view["features"] if e["status"] != "Closed"]
            out.update(view=view, checked=len(counted), clean=sum(e["key"] not in acted for e in counted))
            focus = [e for e in counted if _sets_colour(e)]  # the cards count the features in play
            out["focus"] = {"checked": len(focus), "clean": sum(e["key"] not in acted for e in focus)}
            view["features"] += [listed_entry(f, tag) for f in listed]  # listed after every count
        except Exception as exc:  # noqa: BLE001 — shown under Left out, the rest still posted
            out["left_out"].append({"what": f"{tag} Features section", "why": f"{type(exc).__name__}: {exc}"})
    out["risks"] += _feature_risks(tag, [f for f in _risk_findings(out) if f["check"] != "below_cut_line"])
    if out["below_cut_line"] and not any(r["severity"] == RED and "SP over" in r["text"] for r in out["risks"]):
        out["risks"].append({"severity": RED, "text": f"{tag}: {len(out['below_cut_line'])} feature(s) below the cut line"})
    _view_risk(out)
    return out


def _risk_findings(out):
    """The findings that raise the release's risks: the view's when it was built (one schedule
    result per feature, as its badge and the release line show), of the features that set the
    release colour (:func:`_sets_colour`); the shared checks' findings otherwise."""
    if not out.get("view"):
        return out["items"]
    return [x for e in out["view"]["features"] if _sets_colour(e) for x in e["findings"]]


def _view_risk(out):
    """The release line's colour as a risk when no risk of that release is as severe: the top
    post never says "No risks this week" while a release line is red or yellow (its view has
    checks, such as a late large epic, the risk list does not name)."""
    view = out.get("view") or {}
    if view.get("colour") not in ("red", "yellow"):
        return
    severity = RED if view["colour"] == "red" else YELLOW
    if any(r["text"].startswith(f"{out['release']}") and (r["severity"] == RED or severity == YELLOW)
           for r in out["risks"]):
        return
    out["risks"].append({"severity": severity, "text": f"{out['release']} release: {view['reason']}"})


def _still_refining(items, features, spikes, section, week, sprint_closed):
    """"Still in refinement (KEY open)" for each checked feature whose refinement spike is open, as
    in development: from the refinement sprint's second week (nothing is expected to close in the
    first), yellow, red in its final week. A spike planned outside the refinement sprint keeps its
    own (yellow) finding, which then names it the same way."""
    spike_map = (spikes.get("spike_map") or {}) if isinstance(spikes, dict) else {}
    window = (section.get("window") or {}).get("refinement_sprint")
    try:
        final = isinstance(window, dict) and _num(week) is not None and _num(week) >= sprint_weeks(window)
    except (KeyError, TypeError, ValueError):
        final = False
    no_sme = {x["key"] for x in items if x["check"] == "no_sme"}
    by_key = {f.get("key"): f for f in (features or {}).get("features") or []
              if not (f.get("type") and f["type"] not in FEATURE_TYPES)}
    for x in items:
        s = spike_map.get(x["key"]) or {}
        if x["check"] == "spike_not_in_refinement_sprint" and s.get("spike_key"):
            x["label"] = f"refinement spike {s['spike_key']} is not in the refinement sprint"
    if sprint_closed or (_num(week) or 0) < 2:  # "refinement overdue" says it; week 1 is too early
        return
    for key, f in by_key.items():
        s = spike_map.get(key) or {}
        if (key not in no_sme and f.get("status") not in rules.FEATURE_DONE_STATUSES and s.get("spike_key")
                and not s.get("spike_missing") and s.get("spike_status") not in (None, "Closed")
                and s.get("spike_in_ref_sprint")):
            items.append(refinement_finding(f, s, 1 if final else 0))


# Spike findings that a feature refined in practice no longer has: its spike only needs closing.
REFINED_REPLACES = ("still_in_refinement", "still_in_refinement_late", "spike_not_in_refinement_sprint",
                    "refinement_overdue")


def refined_and_test_plan(items, features, spikes, epics, epic_issue_counts, test_plan_prs):
    """Rewrite the spike and test plan findings from what the work shows (2026-12-21):

    - a feature with a development epic that has stories is refined in practice: its open
      refinement spike becomes one "close refinement spike" to-do, never "still in refinement";
    - an open test plan spike with this feature's test plan PR (``test_plan_prs``: feature key →
      ``{"spike", "pr", "why"}``, chai-bot's judgement) becomes "close test plan spike"; with no
      PR, "no test plan PR yet"; a PR that could not be read changes nothing;
    - a comment on the open test plan spike explaining why no test plan is needed (chai-bot's
      judgement, ``"not_needed"``) becomes "close test plan spike" too: the QE rule (2026-12-21)
      is a comment with the reason on the spike, never a label or a QA Contact value, so neither
      a blank nor an ``unassigned_jira`` QA Contact skips the test plan check any more.
    Features with no SME keep only "no SME"."""
    spike_map = (spikes.get("spike_map") or {}) if isinstance(spikes, dict) else {}
    no_sme = {x["key"] for x in items if x["check"] == "no_sme"}
    out = list(items)
    for f in (features or {}).get("features") or []:
        key = f.get("key")
        if key in no_sme or (f.get("type") and f["type"] not in FEATURE_TYPES) or f.get("status") == "Closed":
            continue
        s = spike_map.get(key) or {}
        epic = development_epic_with_stories(key, epics, epic_issue_counts)
        if epic and s.get("spike_key") and not s.get("spike_missing") and s.get("spike_status") != "Closed":
            out = [x for x in out if not (x["key"] == key and x["check"] in REFINED_REPLACES)]
            out.append(close_spike_finding(f, s["spike_key"], epic))
        qa = rules.person(f.get("qa_contact")) or rules.feature_owner(f)
        if s.get("test_plan_spike_missing") and s.get("test_plan_check_skipped"):
            out.append(rules._finding(key, qa, rules.LABEL_TEST_PLAN, "test_plan_spike_missing"))
        judged = (test_plan_prs or {}).get(key) or {}
        tp = s.get("test_plan_spike_key")
        if tp and s.get("test_plan_spike_status") != "Closed" and judged.get("why"):
            out.append(rules._finding(key, qa, f"test plan spike {tp}: not checked ({judged['why']})",
                                      TEST_PLAN_NOT_JUDGED))
        elif tp and s.get("test_plan_spike_status") != "Closed":
            if judged.get("not_needed"):
                out.append(rules._finding(key, qa, f"test plan not needed (comment on {tp} says why): close test "
                                          f"plan spike {tp}", "close_test_plan_spike"))
            elif judged.get("pr"):
                out.append(rules._finding(key, qa, f"test plan PR {judged['pr']}: close test plan spike {tp}",
                                          "close_test_plan_spike"))
            elif key in (test_plan_prs or {}):
                out.append(rules._finding(key, qa, f"test plan spike {tp}: no test plan PR yet", "test_plan_no_pr"))
    return out


def refinement_gaps(features, spikes, section, refinement_sprint_closed=False, epics=None, epic_issue_counts=None,
                    week=None, epic_issue_counts_why=None, test_plan_prs=None, epic_delivery_counts=None):
    """Feature checks for the release in its refinement sprint (``_scrum_rules.refinement_findings``).

    ``features`` is ``transform-features.py`` output for every non-Closed
    feature targeting the release (any status); ``spikes`` is
    ``transform-spikes.py`` output; ``epics`` is ``transform-epics.py`` output
    (None leaves the epic checks out); ``epic_issue_counts`` maps epic key →
    issue count (None leaves "empty epic" out, with ``epic_issue_counts_why``, the
    failed fetch and its error, as the reason). Owners: the SME, the QE Lead
    for test plan spikes; features with no SME only count as "no SME".
    Features are checked, and Initiatives in Refinement (:func:`checked_and_listed`). In the refinement
    sprint's first ``week`` "no refinement spike" is expected: it becomes one
    count (``spike_needed``), not owner items, and never a risk.
    """
    tag = section["release"]
    features, listed = checked_and_listed(features, spikes, section["phase"])
    result = rules.refinement_findings(features, epics, spikes, epic_issue_counts, refinement_sprint_closed,
                                       FEATURE_TYPES)
    items, spike_needed, spike_keys = result["findings"], 0, set()
    _still_refining(items, features, spikes, section, week, refinement_sprint_closed)
    items = refined_and_test_plan(items, features, spikes, epics,
                                  epic_issue_counts if epic_delivery_counts is None else epic_delivery_counts,
                                  test_plan_prs)
    if week == 1:
        spike_keys = {f["key"] for f in items if f["check"] == "no_refinement_spike"}
        spike_needed = len(spike_keys)
        items = [f for f in items if f["check"] != "no_refinement_spike"]
    out = {"kind": REFINEMENT, "release": tag, "phase": section["phase"],
           "refinement_sprint": _window_number(section, "refinement_sprint"),
           "items": items, "spike_needed": spike_needed, "checked": result["checked"], "clean": result["clean"],
           "risks": [],
           "left_out": [dict(x, what=f"{tag} {x['what']}") for x in result["left_out"]]}
    unchecked = {}
    if epics is None:
        out["left_out"].append({"what": f"{tag} epic checks", "why": "epics not fetched"})
        unchecked["Epics"] = "epics not fetched"
    elif epic_issue_counts is None:
        out["left_out"].append({"what": f"{tag} empty-epic check",
                                "why": epic_issue_counts_why or "epic issues not fetched"})
        unchecked["Epics"] = "empty epics (" + (epic_issue_counts_why or "epic issues not fetched") + ")"
    try:  # the page's Features section and the release line: never stops the report
        spike_map = (spikes.get("spike_map") or {}) if isinstance(spikes, dict) else {}
        out["view"] = refinement_view(out, features, spike_keys, unchecked)
        # "Ready" from the page's own checklist, so the reply and the cards agree with it (a spike
        # still open is not ready, even before it becomes an owner action).
        out["clean"] = sum(e["colour"] == "green" and e["status"] != "Closed" for e in out["view"]["features"])
        # A spike still open before the final week shows on the page only: not an owner action yet;
        # neither is a test plan that could not be judged (the release line names it).
        out["items"] = [x for x in out["items"] if x["check"] not in ("still_in_refinement", TEST_PLAN_NOT_JUDGED)]
        # The cards count the features in play (in focus, active), as the release line does.
        focus = [e for e in out["view"]["features"] if _sets_colour(e)]
        refined = 0
        for e in focus:
            s = spike_map.get(e["key"]) or {}
            pre = s.get("feature_pre_refined", e["status"] in ("New", "Refinement"))
            refined += s.get("spike_status") == "Closed" or bool(
                s.get("spike_missing") and not pre and (s.get("spike_on_epic") or s.get("epics_appear_refined"))) or any(
                x["check"] == "close_refinement_spike" for x in e["findings"])  # refined in practice
        out["focus"] = {"checked": len(focus), "clean": sum(e["colour"] == "green" for e in focus),
                        "refined": refined}
        out["view"]["features"] += [listed_entry(f, tag) for f in listed]  # listed after every count
    except Exception as exc:  # noqa: BLE001 — shown under Left out, the rest still posted
        out["left_out"].append({"what": f"{tag} Features section", "why": f"{type(exc).__name__}: {exc}"})
    out["risks"] = _feature_risks(tag, _risk_findings(out))  # in-focus features, as the release colour
    _view_risk(out)
    return out

# ---------------------------------------------------------------- epic Target Version and QA Contact

EPIC_FIELDS = "epic-fields"
# Parent statuses flagged by decision 0024, by their exact OCPSTRAT names.
PARENT_FLAGGED_STATUSES = ("Backlog", "Closed")
# Epic statuses, by their exact law 04 names (decision 0024): active epics are
# "To Do" through "Release Pending" (refinement done, not Closed; New and
# Planning are still being refined). Drift is flagged only before work is done.
ACTIVE_EPIC_STATUSES = ("To Do", "In Progress", "Dev Complete", "Testing", "Release Pending")
DRIFT_EPIC_STATUSES = ("To Do", "In Progress")
NO_QA_CONTACT = ("unassigned_jira",)  # the account law 12 sets for "no QE needed" (deliberate, not missing)
DRIFT_LABEL = "Target Version \u2260 feature"  # the epic's Target Version differs from its parent's
DRIFT_QUESTION = "retarget, split or keep?"
# (check id, label in the section header), in the order labels are listed for an epic.
EPIC_CHECKS = (
    ("no_target_version", "no Target Version"),
    ("no_qa_contact", "no QA Contact"),
    ("target_version_differs", DRIFT_LABEL),
    ("parent_backlog_or_closed", "feature closed or in backlog"),
)
# Not a decision 0024 check, but listed with the epic; the epic goes on the Scrum Master's line.
NO_ASSIGNEE = ("no_assignee", "no assignee")
_EPIC_SECTION = "Epic Target Version and QA Contact checks"
_EPIC_NO_QA = dict(EPIC_CHECKS)["no_qa_contact"]  # its label in the Epic fields reply


def _text(value):
    """A field value as stripped text: a dict's ``name`` / ``display_name`` /
    ``displayName`` / ``value``, a plain string; None when empty or unreadable."""
    if isinstance(value, dict):
        value = next((value.get(k) for k in ("name", "display_name", "displayName", "value")
                      if isinstance(value.get(k), str) and value.get(k).strip()), None)
    if not isinstance(value, str) or not value.strip() or value.strip() in ("None", "Unassigned"):
        return None
    return value.strip()


def _versions(value):
    """Target Version names: from the adapter's ``[{"name": ...}]`` list, a list of
    strings, or a comma-separated string. A missing field is an empty list."""
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, list):
        value = [value] if isinstance(value, dict) else []
    return [name for name in (_text(v) for v in value) if name]


def _qa_contact(issue):
    """QA Contact display name, or None when unset or the ``unassigned_jira`` placeholder."""
    name = _text(issue.get("customfield_10470"))
    return None if name is None or name.casefold() in NO_QA_CONTACT else name


def _status_is(issue, *names):
    """Whether the issue's status is one of ``names`` (case-insensitive)."""
    status = _text(issue.get("status"))
    return status is not None and status.casefold() in {n.casefold() for n in names}


def _issues_of(fetch):
    """``(issues, problem, rejected)`` from an ``adapt_fetch`` result.

    ``problem`` is None when the fetch is complete. ``rejected`` counts the
    records that are not a dict or have no string ``key``: they are skipped, the
    valid ones are still returned.
    """
    if not isinstance(fetch, dict):
        return [], "result not readable", 0
    status = fetch.get("fetch")
    if not isinstance(status, dict) or not isinstance(fetch.get("issues"), list):
        return [], "fetch status missing", 0
    if not status.get("complete"):
        problems = status.get("problems")
        why = "; ".join(str(p) for p in problems) if isinstance(problems, list) and problems else None
        return [], f"fetch incomplete ({why or 'reason not given'})", 0
    issues = [i for i in fetch["issues"] if isinstance(i, dict) and isinstance(i.get("key"), str)]
    return issues, None, len(fetch["issues"]) - len(issues)


def _read_parents(parent_batches):
    """Parent issues by key, and the reason each unreadable requested key was not read.

    Each batch is ``{"keys": [requested keys], "result": adapt_fetch output}`` or
    ``{"keys": [...], "error": "<why>"}``. A failed or incomplete batch makes all
    its keys unread; a requested key a complete batch did not return is unread
    (restricted, deleted or no permission).
    """
    parents, unread = {}, {}
    if isinstance(parent_batches, dict):
        parent_batches = [parent_batches]
    if not isinstance(parent_batches, (list, tuple)):
        return parents, unread, "parent results not readable"
    for batch in parent_batches:
        if not isinstance(batch, dict):
            continue
        keys = [k for k in batch.get("keys") or [] if isinstance(k, str)] \
            if isinstance(batch.get("keys"), list) else []
        if batch.get("error"):
            unread.update({k: f"query failed ({batch['error']})" for k in keys})
            continue
        issues, problem, _ = _issues_of(batch.get("result"))  # a rejected record's key stays unread
        if problem:
            unread.update({k: problem for k in keys})
            continue
        parents.update({i["key"]: i for i in issues})
        unread.update({k: "not returned by Jira (restricted, deleted or no permission)"
                       for k in keys if k not in parents})
    for key in parents:
        unread.pop(key, None)  # read in another batch
    return parents, unread, None


def epic_field_gaps(epics, parent_batches=(), previous_flagged=None):
    """Decision 0024 flags for active OCPEDGE epics with a parent.

    ``epics`` is the ``adapt_fetch`` output of the active-epics query (fields
    summary, status, assignee, parent, Target Version ``customfield_10855``, QA
    Contact ``customfield_10470``); ``parent_batches`` holds the parent lookups
    (see :func:`_read_parents`). Only active epics are checked
    (:data:`ACTIVE_EPIC_STATUSES`: To Do through Release Pending; New, Planning
    and Closed are ignored):

    1. ``target_version_differs`` — To Do or In Progress only, and only when the
       parent has a Target Version: the epic's Target Version is not among the
       parent's (a parent with several versions matches any of them). From Dev
       Complete on, finished work keeps its release.
    2. ``no_target_version`` — any active epic with no Target Version.
    3. ``no_qa_contact`` — any active epic whose QA Contact is blank (``unassigned_jira``
       is law 12's "no QE needed", set on purpose, so it is not flagged): "no QA Contact" when the parent
       has one, "no QA Contact, feature has none", or "no QA Contact, feature
       could not be read" (decision 0024; never the parent's QA Contact name).
    4. ``parent_backlog_or_closed`` — any active epic whose parent is in Backlog
       or Closed.

    An active epic with no assignee also gets ``no_assignee`` and goes on the
    Scrum Master's line (``build_report``'s ``team_owner``).

    ``checks`` keeps each check's items (counts). ``epics`` merges them into one
    entry per flagged epic (``key``, ``summary``, ``owner``, ``problems``: labels
    in check order, ``new``), sorted by number of problems (most first), then
    key. ``previous_flagged`` is the previous report's flagged epic keys, from
    persona memory: when given, ``new`` marks epics not in it (🆕); when None,
    ``new`` is None and no marker is shown. ``flagged_keys`` is this run's set,
    to store for next time, but only when ``complete`` is True: every epic was
    read and checked (no failed or cut-off fetch, no unreadable parent or
    record). An incomplete set stored as last week's would mark returning flags
    🆕; ``[]`` from a complete run with no flags is a valid set.

    An epic whose parent could not be read skips the checks that need the
    parent (1 and 4) and is listed as left out with the reason. An incomplete epic fetch computes nothing. Never
    raises on malformed input: what cannot be read is left out.

    Informational: ``risks`` and ``actions`` stay empty, so the flags never change
    the report's colour, risk line or action count; the count is in the section
    header only.
    """
    out = {"kind": EPIC_FIELDS, "epics_checked": 0, "flagged": 0,
           "checks": {cid: [] for cid, _ in EPIC_CHECKS + (NO_ASSIGNEE,)}, "epics": [], "flagged_keys": [], "complete": False,
           "risks": [], "actions": [], "left_out": []}
    issues, problem, rejected = _issues_of(epics)
    if problem:
        out["left_out"].append({"what": _EPIC_SECTION, "why": f"open-epic {problem}"})
        return out
    parents, unread, parents_problem = _read_parents(parent_batches)
    no_parent, skipped = [], {}
    for epic in issues:
        if not _status_is(epic, *ACTIVE_EPIC_STATUSES):
            continue
        parent_key = _text(epic.get("parent")) if not isinstance(epic.get("parent"), dict) \
            else _text(epic["parent"].get("key"))
        if not parent_key:
            no_parent.append(epic["key"])
            continue
        out["epics_checked"] += 1
        parent = parents.get(parent_key)
        versions, owner = _versions(epic.get("customfield_10855")), _owner_of(epic)
        p_versions = _versions(parent.get("customfield_10855")) if parent else []
        base = {"key": epic["key"], "summary": _text(epic.get("summary")) or "", "owner": owner}
        if not versions:
            out["checks"]["no_target_version"].append(dict(base, detail="no Target Version"))
        if parent is None:
            skipped.setdefault(parent_key, []).append(epic["key"])
        # A parent with no Target Version is not drift (nothing to differ from).
        if (parent and versions and p_versions and _status_is(epic, *DRIFT_EPIC_STATUSES)
                and any(v not in p_versions for v in versions)):
            out["checks"]["target_version_differs"].append(dict(base, detail=DRIFT_LABEL))
        if _text(epic.get("customfield_10470")) is None:  # blank; unassigned_jira is "no QE needed" (law 12)
            # Decision 0024: note when the parent (feature) has none too. Never its QA Contact's name.
            note = ("" if parent and _qa_contact(parent) else ", feature has none" if parent
                    else ", feature could not be read")
            out["checks"]["no_qa_contact"].append(dict(base, detail=f"no QA Contact{note}"))
        if parent and _status_is(parent, *PARENT_FLAGGED_STATUSES):
            closed = _status_is(parent, "Closed")
            out["checks"]["parent_backlog_or_closed"].append(
                dict(base, detail="feature closed" if closed else "feature in backlog"))
        if owner is None:
            out["checks"][NO_ASSIGNEE[0]].append(dict(base, detail=NO_ASSIGNEE[1]))
    by_key = {}
    for cid, _ in EPIC_CHECKS + (NO_ASSIGNEE,):
        out["checks"][cid].sort(key=lambda i: _key_number(i["key"]))
        for item in out["checks"][cid]:
            entry = by_key.setdefault(item["key"], {"key": item["key"], "summary": item["summary"],
                                                    "owner": item["owner"], "problems": [], "new": None})
            entry["problems"].append(item["detail"])
    previous = ({k for k in previous_flagged if isinstance(k, str)}
                if isinstance(previous_flagged, (list, tuple, set, frozenset)) else None)
    for entry in by_key.values():
        entry["new"] = None if previous is None else entry["key"] not in previous
    out["epics"] = sorted(by_key.values(), key=lambda e: (-len(e["problems"]), _key_number(e["key"])))
    out["flagged"] = len(out["epics"])
    out["flagged_keys"] = sorted(by_key, key=_key_number)
    by_reason = {}
    for key in sorted(skipped, key=_key_number):
        why = unread.get(key) or parents_problem or "not fetched"
        by_reason.setdefault(why, []).append(key)
    for why, keys in by_reason.items():
        count = sum(len(skipped[k]) for k in keys)
        out["left_out"].append({"what": f"Target Version and parent status checks for {count} epic(s) "
                                        f"under {', '.join(keys)}",
                                "why": f"parent could not be read: {why}"})
    if no_parent:
        out["left_out"].append({"what": f"{len(no_parent)} epic(s) returned without a parent",
                                "why": "not checked: " + ", ".join(sorted(no_parent, key=_key_number))})
    if rejected:
        out["left_out"].append({"what": f"{rejected} epic record(s) could not be read",
                                "why": "not an issue record or no issue key; not checked"})
    out["complete"] = not (skipped or no_parent or rejected)
    unchecked = {k for keys in skipped.values() for k in keys}  # parent checks skipped
    out["clean"] = out["epics_checked"] - len(set(by_key) | unchecked)
    return out


def _owner_of(issue):
    """An adapted issue's assignee display name, or None when unassigned."""
    return _text(issue.get("assignee"))


def _key_number(key):
    """Sort key for an issue key: (project, number); ``(key, 0)`` when the suffix is
    not a plain decimal number (``isdigit`` alone accepts "²", which ``int`` rejects)."""
    project, _, num = str(key).rpartition("-")
    if num.isdecimal():
        try:
            return (project, int(num))
        except ValueError:
            pass
    return (str(key), 0)


# ---------------------------------------------------------------- report

OWNER_LINE_LIMIT = 6  # owners per reply; the HTML report lists everyone
ISSUE_LINES = 8  # issue lines under one owner, then "+N more issue(s) in the attached file"
LINE_KEYS = 8  # keys on one issue line, then "+N more in the attached file" (Slack caps a message at 40,000 characters)
SME_KEYS = 10  # feature keys on the "assign SMEs" line
REST_NAMES = 10  # names on the "+N more people" line
LEFT_OUT_CHARS = 2000  # the "Left out" line; the HTML report lists everything left out
REPLY_CHARS = 39000  # one Slack message (Slack's limit is 40,000 characters)
JIRA_BROWSE = "https://redhat.atlassian.net/browse/"
IN_FILE = "in the attached file"
SPRINT_ICON, REFINEMENT_ICON, RELEASE_ICON, EPIC_ICON = ":dart:", ":clipboard:", ":rocket:", ":books:"


def mention(owner, mentions):
    """Slack mention for an owner when mapped (``<@U…>``), else the plain name."""
    if not owner:
        return "no owner set"
    key = normalize_name(owner)
    return next((v for k, v in (mentions or {}).items() if normalize_name(k) == key), None) or owner


def jira_link(key):
    """A Jira key as a Slack link to the issue: ``<https://…/browse/KEY|KEY>``."""
    return f"<{JIRA_BROWSE}{key}|{key}>"


def plural(n, word):
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _cap(text):
    return text[:1].upper() + text[1:]


def _entries(findings, team_owner, team_items=(), new_keys=None):
    """Findings → {owner: [entry]}, one entry per key with its labels in order.

    Owner None goes to the Scrum Master (``team_owner``), else stays None
    ("no owner set"). Team items (``team_items`` texts) are owned by the Scrum
    Master; they are entries without a key.
    """
    groups = {}
    for text in team_items:
        groups.setdefault(team_owner, []).append({"key": None, "labels": [text], "new": False})
    index = {}
    for f in findings:
        owner = f.get("owner") or team_owner
        entry = index.get((owner, f["key"]))
        if entry is None:
            entry = {"key": f["key"], "labels": [], "new": bool(new_keys and f["key"] in new_keys)}
            index[(owner, f["key"])] = entry
            groups.setdefault(owner, []).append(entry)
        if f["label"] not in entry["labels"]:
            entry["labels"].append(f["label"])
    for owner, items in groups.items():
        items.sort(key=lambda e: (e["key"] is not None, -len(e["labels"]), _key_number(e["key"] or "")))
    return groups


def _issue_lines(entries):
    """An owner's issues below their name: ``    ◦ KEY, KEY: label, label``, one line per set of
    problems (issues with the same problems share a line), at most ``ISSUE_LINES`` lines."""
    sets = {}
    for e in entries:
        if e["key"]:
            sets.setdefault(tuple(e["labels"]), []).append(e)
    order = sorted(sets.items(), key=lambda kv: (-len(kv[0]), min(_key_number(e["key"]) for e in kv[1])))
    lines = []
    for labels, es in order:
        es = sorted(es, key=lambda e: _key_number(e["key"]))
        keys = ", ".join(("🆕 " if e.get("new") else "") + jira_link(e["key"]) for e in es[:LINE_KEYS])
        if len(es) > LINE_KEYS:
            keys += f", +{len(es) - LINE_KEYS} more {IN_FILE}"
        lines.append(f"    ◦ {keys}: {', '.join(labels)}")
    if len(lines) > ISSUE_LINES:
        more = sum(len(es) for _, es in order[ISSUE_LINES - 1:])
        lines = lines[:ISSUE_LINES - 1] + [f"    ◦ +{plural(more, 'more issue')} {IN_FILE}"]
    return lines


def _owner_block(groups, mentions, limit=OWNER_LINE_LIMIT):
    """``(lines, owners)``: the owners with the most issues first, at most ``limit`` of them,
    each ``• owner`` with their issues below; one more line names the rest, whose items are in
    the HTML report. Team items (entries without a key) are not owner lines (:func:`_team_lines`)."""
    owners = sorted((o for o in groups if any(e["key"] for e in groups[o])),
                    key=lambda o: (-sum(1 for e in groups[o] if e["key"]), o is None, str(o or "").casefold()))
    lines = []
    for o in owners[:limit]:
        lines.append(f"• {mention(o, mentions)}")
        lines += _issue_lines(groups[o])
    rest = owners[limit:]
    if rest:
        who = "person" if len(rest) == 1 else "people"
        names = ", ".join(o or "no owner set" for o in rest[:REST_NAMES])
        more = f", +{len(rest) - REST_NAMES} more" if len(rest) > REST_NAMES else ""
        lines.append(f"+ {len(rest)} more {who} {IN_FILE}: {names}{more}")
    return lines, owners


def _team_lines(groups, team_owner, mentions):
    """Team items (re-plan or re-scope the sprint), each with the Scrum Master."""
    who = mention(team_owner, mentions)
    return [f"• {_cap(label)} ({who})" for e in groups.get(team_owner, []) if e["key"] is None
            for label in e["labels"]]


def _sme_wanted(sec, key):
    """Whether a feature with no SME is asked for one: an active feature of its release (one that
    sets the colour), or any feature when the release has no Features view to tell."""
    view = sec.get("view")
    if not view:
        return True
    return any(e["key"] == key and _sets_colour(e) for e in view.get("features") or [])


def _sme_line(keys, who):
    """``• Assign SMEs to N features (who): KEY, KEY``, at most ``SME_KEYS`` keys."""
    shown = ", ".join(jira_link(k) for k in keys[:SME_KEYS])
    more = f", +{len(keys) - SME_KEYS} more {IN_FILE}" if len(keys) > SME_KEYS else ""
    return f"• Assign SMEs to {plural(len(keys), 'feature')}{f' ({who})' if who else ''}: {shown}{more}"


def _quote(lines):
    return [f"> {line}" for line in lines if line]


def _sprint_when(s):
    """``week N``; ``final week`` in the sprint's last week."""
    return "final week" if s.get("final_week") else f"week {s['week']}"


def _still_open_text(end):
    """``N still open (X SP): A in review or testing (B SP), C in progress or to do (D SP)``,
    plus ``E other status (F SP)`` when any open issue has another status."""
    text = f"{end['open_issues']} still open ({end['open_sp']:g} SP)"
    if not end["open_issues"]:
        return text
    parts = [f"{end['review_issues']} in review or testing ({end['review_sp']:g} SP)",
             f"{end['work_issues']} in progress or to do ({end['work_sp']:g} SP)"]
    if end["other_issues"]:
        parts.append(f"{end['other_issues']} other status ({end['other_sp']:g} SP)")
    return f"{text}: {', '.join(parts)}"


def _capacity_text(s):
    cap = s.get("capacity") or {}
    if cap.get("capacity_sp") is None:
        return "capacity not available"
    return f"capacity *{cap['capacity_sp']:g} SP* ({cap['label']})"


def _sprint_lines(s):
    """The sprint health reply's title and summary figures."""
    lines = [f"*{SPRINT_ICON} Sprint health · {s['sprint']}, {_sprint_when(s)}*"]
    figures = []
    if s["mode"] == "capacity":
        line = f"Committed *{s['committed_sp']} SP* in {plural(s['issues'], 'issue')} · {_capacity_text(s)}"
        cap = (s.get("capacity") or {}).get("capacity_sp")
        if cap is not None and s["committed_sp"] > cap:
            line += f" · *{round(s['committed_sp'] - cap, 1):g} SP over*"
        figures += [line, f"{s.get('ready', 0)} of {plural(s['issues'], 'issue')} ready"]
    else:
        b = s.get("burndown", {})
        figures.append(f"*{b['done_sp']} of {b['total_sp']} SP* done, {b['expected_done_sp']:g} expected ({b['status']})"
                       if "expected_done_sp" in b
                       else f"{s['committed_sp']} SP committed ({b.get('status', 'burndown not available')})")
        still_open = s.get("still_open")
        if still_open:
            figures.append(_cap(_still_open_text(still_open)))
        else:
            figures.append(f"{plural(s.get('ready', 0), 'open issue')} not blocked" if s.get("links_complete", True)
                           else "Blocked-by links not checked")
    goal = s.get("goal")
    if goal:
        figures.append(f"Goal: {(goal.get('rating') + ' ') if goal.get('rating') else ''}{goal.get('note') or ''}".rstrip())
    return lines + _quote(figures)


def _sprint_figures(s):
    """Short sprint figures for the "No risks" top line."""
    if s["mode"] == "capacity":
        cap = s.get("capacity") or {}
        cap_txt = (f"{cap['capacity_sp']:g} SP ({cap['label']})" if cap.get("capacity_sp") is not None
                   else "not available")
        return f"committed {s['committed_sp']} SP in {plural(s['issues'], 'issue')}; capacity {cap_txt}"
    b = s.get("burndown", {})
    if "expected_done_sp" in b:
        return f"{b['done_sp']} of {b['total_sp']} SP done, {b['expected_done_sp']:g} expected ({b['status']})"
    return f"{s['committed_sp']} SP committed ({b.get('status', 'burndown not available')})"


def section_name(sec):
    """A release section's name: ``5.2 refinement`` or ``5.1 release health``."""
    return f"{sec['release']} refinement" if sec.get("kind") == REFINEMENT else f"{sec['release']} release health"


def _section_lines(sec):
    """One release section's title and summary figures."""
    if sec.get("kind") == REFINEMENT:
        where = f"refinement sprint {sec['refinement_sprint']}" if sec.get("refinement_sprint") else "refinement"
        parts = [f"{plural(sec['checked'], 'feature')} checked", f"{sec['clean']} ready"]
        if sec.get("spike_needed"):
            parts.append(f"{sec['spike_needed']} need a refinement spike this sprint")
        return [f"*{REFINEMENT_ICON} {section_name(sec)} · {where}*"] + _quote([" · ".join(parts)])
    phase = "pencils-down sprint" if sec.get("pencils_down") else sec["phase"]
    if sec.get("capacity_sp") is not None:
        first = f"Scope *{sec['scope_sp']} SP* vs capacity *{sec['capacity_sp']} SP*"
    else:
        first = (f"Scope *{sec['scope_sp']} SP* · capacity not available "
                 f"({sec.get('velocity_reason') or 'velocity not measured'})")
    if sec.get("unpointed_items"):
        first += f" · {plural(sec['unpointed_items'], 'unpointed item')} not counted"
    if sec.get("expected_pct") is not None:
        first += f" · {sec['expected_pct']}% of development expected done"
    figures = [first]
    if sec.get("checked") is not None:
        not_checked = [c for c in sec.get("not_checked") or [] if c != "schedule"]
        if "schedule" in (sec.get("not_checked") or []):
            second = "Schedule not checked"  # no on-track count without the schedule check
        else:
            second = f"{sec['clean']} of {plural(sec['checked'], 'feature')} on track"
        unchecked = sec.get("blocks_unchecked")
        if unchecked:
            second += " (blocks not checked)" if unchecked == "all" else f" (blocks not checked for {unchecked})"
        if not_checked:
            second += f" ({', '.join(not_checked)} not checked)"
        figures.append(second)
    return [f"*{RELEASE_ICON} {section_name(sec)} · {phase}*"] + _quote(figures)


def _epic_lines(sec):
    """The epic fields reply's title and summary figures; None when there is nothing to say."""
    n = sec["flagged"]
    title = f"*{EPIC_ICON} Epic fields*"
    if not n:  # "all complete" only when epics were actually checked
        return [title] + _quote([f"All {plural(sec['epics_checked'], 'active epic')} complete"]) \
            if sec["epics_checked"] else None
    counts = [f"{len(sec['checks'][cid])} {label}" for cid, label in EPIC_CHECKS + (NO_ASSIGNEE,)
              if sec["checks"].get(cid)]
    figures = [f"{n} of {plural(sec['epics_checked'], 'epic')} need fixes: {' · '.join(counts)}"]
    if sec["checks"].get("target_version_differs"):
        figures.append(f'"{DRIFT_LABEL}": {DRIFT_QUESTION}')
    return [title] + _quote(figures)


def _left_out_line(entries):
    """``_Left out:_ what: why; …``, at most ``LEFT_OUT_CHARS``: the rest is counted and is in the
    HTML report."""
    parts = [f"{x['what']}: {x['why']}" for x in entries]
    line = "_Left out:_ " + "; ".join(parts)
    if len(line) <= LEFT_OUT_CHARS:
        return line
    shown = []
    for part in parts:
        if len("_Left out:_ " + "; ".join(shown + [part])) > LEFT_OUT_CHARS - 60:
            break
        shown.append(part)
    if not shown:  # one very long reason: cut, and say where it is whole
        shown = [parts[0][:LEFT_OUT_CHARS - 120].rstrip() + f"… (the full reason is {IN_FILE})"]
    rest = len(parts) - len(shown)
    return "_Left out:_ " + "; ".join(shown) + (f"; +{rest} more {IN_FILE}" if rest else "")


def cc_replies(names, attached=False, tail=None):
    """The CC line: "CC: " and every name, in as many replies as Slack's message limit needs
    (none when nobody has items). Every name is kept; a short line is one reply. ``tail`` ends
    the last reply (by default, with ``attached``, where the items are)."""
    if not names:
        return []
    if tail is None:
        tail = " · your items are in the attached report: pick your name" if attached else ""
    out, line = [], "CC: "
    for name in names:
        piece = name if line in ("CC: ", "CC (continued): ") else ", " + name
        if len(line) + len(piece) + len(tail) > REPLY_CHARS:
            out.append(line)
            line, piece = "CC (continued): ", name
        line += piece
    return out + [line + tail]


def _bounded(text, note=f"… (cut here: the rest is {IN_FILE})"):
    """One reply within Slack's message limit: cut at a line, ending with ``note``."""
    if len(text) <= REPLY_CHARS:
        return text
    cut = text[:REPLY_CHARS - len(note) - 1]
    return cut[:cut.rfind("\n")] + "\n" + note if "\n" in cut else cut + note


def _group(title, lines):
    return ["", f"*{title}*"] + lines if lines else []


def sprint_health_failure(sprint, missing=()):
    """The weekly report's one-line run status when sprint health is not complete, else None.

    ``sprint`` is :func:`sprint_health` output, or None when sprint health has no
    result (its fetch failed after the retry, or it did not run). A skipped result
    (sprint week unknown) is not complete either. When this returns a line, the
    weekly report posts no report: no top post and no replies (a scheduled run
    delivers only this line), so never a top post without sprint health.
    The line names the failed fetch and its error, from the "Sprint health"
    entries of ``missing`` and of the skipped result.
    """
    if isinstance(sprint, dict) and "risks" in sprint and not sprint.get("skipped"):
        return None
    left_out = (sprint.get("left_out") or []) if isinstance(sprint, dict) else []
    whys = dict.fromkeys(" ".join(str(x["why"]).split()) for x in list(left_out) + list(missing or [])
                         if isinstance(x, dict) and x.get("what") == SPRINT_HEALTH and str(x.get("why") or "").strip())
    return f"{NOT_POSTED}: {SPRINT_HEALTH} incomplete: " + ("; ".join(whys) or "no sprint health result")


def release_checks_not_run(left_out, where="the attached report"):
    """The top post's warnings for release sections left out ("5.2 release checks didn't run
    (reason in the attached report)"), so a missing release section is never silent (2026-12-14). A
    release with no schedule yet, or no release in progress, is not a warning. ``where``: where the
    reason is (the attached report, or the thread's Left out line when nothing is attached)."""
    out = []
    for x in left_out or []:
        what, why = str(x.get("what") or ""), str(x.get("why") or "")
        if what.endswith(" release section") and not why.startswith(NO_SCHEDULE_YET):
            out.append(f"{what[:-len(' release section')]} release checks didn't run (reason in {where})")
        elif what == "Release sections":
            out.append(f"release checks didn't run (reason in {where})")
        elif what.endswith(" Features section"):  # its view failed: its health is not shown
            out.append(f"{what[:-len(' Features section')]} release health isn't available (reason in {where})")
    return list(dict.fromkeys(out))


def build_report(sprint, sections, missing=(), mentions=None, team_owner=None, epic_gaps=None, attached=False,
                 bug_lines=None):
    """Assemble the Slack post: a short top post (title, sprint health, one line per release in
    progress, the people count) and at most 3 thread replies, plus every finding for the HTML report.

    ``sprint`` is :func:`sprint_health` output (or None); ``sections`` are
    :func:`release_health` / :func:`refinement_gaps` outputs; ``missing`` lists
    ``{"what", "why"}`` left out; ``mentions`` maps a display name to a Slack
    mention; ``team_owner`` is the Scrum Master: owner of team items and of
    anything with no owner. ``epic_gaps`` is :func:`epic_field_gaps` output,
    informational: it never changes the top post. ``attached``: the HTML report
    is attached in the thread (the top post says so).

    Top post: status and where we are; the sprint health line (:func:`sprint_line`) and one
    line per release in progress (:func:`release_line`); "N people have items" (no names). ``cc``: the CC line mentioning
    everyone with items, the weekly report's thread reply (:func:`cc_replies`:
    several replies when one would pass Slack's limit). Replies, in order:
    sprint health; release or refinement health (all sections in one reply;
    none when no release is in progress); epic fields. Each reply is a title
    line, its figures in a quote, then "Team action" and the owners: at most 6
    owners (``• owner`` with ``◦ KEY: label`` lines below, every key a Jira
    link), the rest named on one line. What could not be computed goes on ONE
    "Left out" line at the end of the last reply. The weekly report posts the
    top post with the ``cc`` reply and attaches the HTML report, which carries
    every section's detail (:func:`weekly_report_files.weekly_post`); the
    replies are each section's Slack text. Returns ``{"top_post",
    "top_post_text", "replies", "action_count", "people", "cc", "findings",
    "team_actions", "left_out", "status_lines"}``: ``findings`` (``{"section", "owner", "key",
    "labels"}``, everyone) and ``team_actions`` (``{"section", "text", "owner",
    "keys"}``) feed the HTML report. ``status_lines``: the ``bug_lines``
    (``_bug_rules.bug_lines``), the weekly post's first thread reply (OCPEDGE-3114: counts and who
    acts, the page names the issues).
    """
    left_out_sprint = []
    if sprint and sprint.get("skipped"):
        left_out_sprint, sprint = sprint.get("left_out", []), None
    parts = ([sprint] if sprint else []) + list(sections)
    if any("risks" not in p for p in parts):
        raise ValueError("build_report needs sprint_health / release_health / refinement_gaps results, "
                         "not select_sections descriptors")
    risks = [r for p in parts for r in p["risks"]]
    left_out = list(missing) + left_out_sprint + [x for p in parts for x in p.get("left_out", [])]
    status = RED if any(r["severity"] == RED for r in risks) else YELLOW if risks or left_out else GREEN
    replies, people, findings, team_actions = [], {}, [], []

    def count_people(groups):
        for owner, entries in groups.items():
            if owner:
                people[owner] = people.get(owner, 0) + len(entries)

    def collect(section, groups):
        for owner, entries in groups.items():
            for e in entries:
                if e["key"]:
                    findings.append({"section": section, "owner": owner, "key": e["key"], "labels": list(e["labels"])})

    epic_no_owner, epic_no_qa = set(), set()
    epic_lines, epic_left_out, epic_ok = [], [], None
    if epic_gaps is not None:
        try:
            if epic_gaps.get("kind") != EPIC_FIELDS:
                raise TypeError("not an epic_field_gaps result")
            # Validate the whole section before it changes anything else in the report.
            omitted = [{"what": str(x["what"]), "why": str(x["why"])} for x in epic_gaps["left_out"]]
            no_owner, no_qa = set(), set()
            lines, groups, ok = [], {}, None
            if not epic_gaps["flagged"]:
                if epic_gaps.get("complete"):  # "all complete" only after a complete run
                    ok = _epic_lines(epic_gaps)  # shown only to carry the Left out line
            else:
                epic_findings = [{"key": e["key"], "owner": e["owner"], "label": label, "check": "epic"}
                                 for e in epic_gaps["epics"] for label in e["problems"]]
                new_keys = {e["key"] for e in epic_gaps["epics"] if e.get("new")}
                groups = _entries(epic_findings, team_owner, new_keys=new_keys)
                block, owners = _owner_block(groups, mentions)
                # An epic's missing owner is shown here (any owner: everyone is in the HTML report).
                # Every owner's epics, those in "+ N more people in the attached file" included: the
                # reply points to the HTML report, which lists them all, so each shows once.
                listed = [e for o in owners for e in groups[o]]
                no_owner = {e["key"] for e in listed if NO_ASSIGNEE[1] in e["labels"]}
                no_qa = {e["key"] for e in listed if any(str(x).startswith(_EPIC_NO_QA) for x in e["labels"])}
                lines = _epic_lines(epic_gaps) + _group("Owners", block)
        except (AttributeError, KeyError, TypeError, ValueError):
            epic_left_out = [{"what": _EPIC_SECTION, "why": "result not readable"}]
        else:
            epic_lines, epic_ok, epic_left_out, epic_no_owner, epic_no_qa = lines, ok, omitted, no_owner, no_qa
            count_people(groups)  # everyone tagged counts, epic fields included
            collect("Epic fields", groups)

    if sprint:
        groups = _entries(sprint["items"], team_owner, sprint.get("team_items", ()))
        block, _ = _owner_block(groups, mentions)
        team = _team_lines(groups, team_owner, mentions)
        heading = "Fix before the sprint gets going" if sprint["mode"] == "capacity" else "Owners"
        replies.append(_sprint_lines(sprint) + _group("Team action", team) + _group(heading, block))
        count_people(groups)
        collect(SPRINT_HEALTH, groups)
        team_actions += [{"section": SPRINT_HEALTH, "text": _cap(t), "owner": team_owner, "keys": []}
                         for t in sprint.get("team_items", ())]
    if sections:
        # Not repeated across replies: an epic's missing owner or QA Contact is shown once, in epic
        # fields, when that reply lists it (another project's epic, or an incomplete fetch, keeps it here).
        section_findings = [(sec, f) for sec in sections for f in sec["items"]
                            if not (f["check"] == "epic_no_owner" and f.get("epic") in epic_no_owner)
                            and not (f["check"] == "epic_no_qa_contact" and f.get("epic") in epic_no_qa)]
        # Only the active features, as the release line counts them (2026-12-21: "Assign SMEs to 8
        # features" next to "2 features with no SME"; the other 6 were lower priority or not started).
        no_sme = sorted({f["key"] for sec, f in section_findings if f["check"] == "no_sme" and _sme_wanted(sec, f["key"])},
                        key=_key_number)
        team = []
        if no_sme:  # one line for the leads, tagging the Scrum Master
            team.append(_sme_line(no_sme, mention(team_owner, mentions) if team_owner else None))
            if team_owner:
                people[team_owner] = people.get(team_owner, 0) + 1
            team_actions.append({"section": " · ".join(section_name(s) for s in sections),
                                 "text": f"Assign SMEs to {plural(len(no_sme), 'feature')}",
                                 "owner": team_owner, "keys": no_sme})
        for sec in sections:
            if sec.get("spike_needed"):
                team_actions.append({"section": section_name(sec), "owner": None, "keys": [],
                                     "text": f"{plural(sec['spike_needed'], 'feature')} need a refinement spike this sprint"})
        groups = _entries([f for _, f in section_findings if f["check"] != "no_sme"], team_owner)
        block, _ = _owner_block(groups, mentions)
        titles = []
        for n, sec in enumerate(sections):
            titles += ([""] if n else []) + _section_lines(sec)
        replies.append(titles + _group("Team action", team) + _group("Owners", block))
        count_people(groups)
        for sec in sections:  # the HTML report lists the no-SME features too, under their owners
            collect(section_name(sec), _entries([f for s, f in section_findings if s is sec], team_owner))
    all_left_out = left_out + epic_left_out
    if epic_lines:
        replies.append(epic_lines)
    elif epic_ok and all_left_out:
        replies.append(epic_ok)
    if all_left_out:
        if replies:
            replies[-1] = replies[-1] + ["", _left_out_line(all_left_out)]
        else:
            replies.append([_left_out_line(all_left_out)])

    where = []
    if sprint:
        where.append(f"{short_sprint_name(sprint['sprint'])}, {_sprint_when(sprint)}")
    where += [f"{s['release']} {s['phase']}" for s in sections]
    not_run = release_checks_not_run(all_left_out, "the attached report" if attached else "the thread")
    top = [f"{status} *Edge weekly health · " + (" · ".join(where) or "sprint data not available") + "*"
           + "".join(f" · ⚠️ {w}" for w in not_run)]
    # Two parts under the title: sprint health, then each release in progress (OCPEDGE-3114).
    if sprint:
        top.append(sprint_line(sprint))
    for sec in sections:
        if sec.get("view"):
            top.append(release_line(sec["view"]))
        elif sec.get("risks"):  # its Features view failed: its own risks still explain the colour
            colour = "red" if any(r["severity"] == RED for r in sec["risks"]) else "yellow"
            tag = sec["release"]
            top.append(f"{DOTS[colour]} {tag}: " + " · ".join(
                r["text"].removeprefix(f"{tag}: ").removeprefix(f"{tag} release: ")
                for r in sorted(sec["risks"], key=lambda r: r["severity"] != RED)))
    if len(top) == 1:  # an all-clear only when every check ran (a skipped sprint health is not one)
        skipped = any(isinstance(x, dict) and x.get("what") == SPRINT_HEALTH for x in all_left_out)
        top.append("Health checks not available this week" if not_run or skipped else "No risks this week")
    ranked = sorted(people, key=lambda p: (-people[p], p.casefold()))
    third = f"{len(ranked)} {'person has' if len(ranked) == 1 else 'people have'} items"
    if attached and ranked:
        third += " · pick your name in the attached report"
    top.append(third)  # no names here: everyone with items is mentioned on the CC line
    cc = cc_replies([mention(p, mentions) for p in ranked], attached)
    action_count = sum(len(p.get("items", [])) + len(p.get("team_items", [])) for p in parts)
    return {"top_post": top, "top_post_text": "\n".join(top), "replies": [_bounded("\n".join(r)) for r in replies],
            "action_count": action_count, "people": ranked, "cc": cc, "findings": findings,
            "team_actions": team_actions, "left_out": all_left_out,
            "status_lines": list(bug_lines or [])}


# ---------------------------------------------------------------- shared fetches (weekly report)

EXCLUDED_RESOLUTIONS = ("Duplicate", "Obsolete")


def _subset(fetch, issues, name, fields=None, extra_problems=()):
    """``fetch`` (an ``adapt_fetch`` result) narrowed to ``issues``, named ``name``: the
    shared fetch's page-level problems, the problems of these issues only (of a
    shortened value, only in ``fields`` when given), and ``extra_problems``. Never
    complete when the shared fetch is incomplete for a reason not in its problems. Its
    Left out entries stay with the shared fetch, so they are listed once."""
    fetch = fetch if isinstance(fetch, dict) else {}
    status = dict(fetch.get("fetch") or {"complete": False, "problems": ["result not readable"]})
    original = list(status.get("problems") or [])
    if original or extra_problems:  # a problem of one issue concerns only the parts holding it
        status["problems"] = (_scoped_problems(original, keys={i.get("key") for i in issues}, fields=fields)
                              + list(extra_problems))
        status["complete"] = (not status["problems"] and not status.get("linked_spike_problems")
                              and (bool(status.get("complete")) or bool(original)))
    status.update(name=name, fetched=len(issues))
    return {"issues": copy.deepcopy(list(issues)), "fetch": status,
            "skipped_signals": list(fetch.get("skipped_signals") or []),
            "people": fetch.get("people") or {}, "warnings": [], "left_out": []}


def _whole(issues, name):
    """A complete fetch result of ``issues``, named ``name``: records already known whole
    (or none at all)."""
    return _subset({"issues": issues, "fetch": {"complete": True, "problems": []}}, issues, name)


def _shortened_in(problems, field):
    """The keys whose problem is a shortened value of ``field``."""
    keys = set()
    for problem in problems or []:
        m = _KEYED_PROBLEM_RE.match(str(problem))
        cut = _SHORTENED_PROBLEM_RE.match(m.group(2)) if m else None
        if cut and field in {f.strip() for f in cut.group(1).split(",")}:
            keys.add(m.group(1))
    return keys


def _targets(issue, release):
    return f"openshift-{release}".casefold() in {v.casefold() for v in _versions(issue.get("customfield_10855"))}


def _kept_resolution(issue):
    name = _text(issue.get("resolution"))
    return name is None or name.casefold() not in {r.casefold() for r in EXCLUDED_RESOLUTIONS}


def gate_features(gate_fetch, release):
    """A release's non-Closed Features and Initiatives from the release gate fetch: the gate's
    predicate (an Edge-labelled OCPSTRAT Feature or Initiative, not Closed, with a Target Version)
    narrowed to Target Version ``openshift-<release>`` and a resolution that is empty
    or not Duplicate / Obsolete. That is exactly the refinement features query, so the
    refinement section needs no features fetch of its own. The gate requests the
    features' fields for this (``chai_jira_adapter.EXTRA_FIELDS["feature_gate"]``)."""
    issues = [i for i in (gate_fetch or {}).get("issues") or []
              if isinstance(i, dict) and not _status_is(i, "Closed") and _targets(i, release) and _kept_resolution(i)]
    return _subset(gate_fetch, issues, "features")


def _parent_links(issue):
    """The values the release epics query's ``"Parent Link"`` may have matched for an
    issue: its printed Parent Link (``customfield_10018``) and its native parent (Jira
    Cloud keeps an epic's feature there; transform-epics reads it first)."""
    return [k for k in (issue.get("customfield_10018"), (issue.get("parent") or {}).get("key")) if k]


def partition_epics(epics_fetch, features_by_release):
    """The shared release epics fetch split per release: ``{release: that release's
    epics query}``, ``project in (OCPEDGE, USHIFT) AND "Parent Link" in (<its feature
    keys>)``, any status (Closed epics included) and any issue type.

    A release with no feature keys has no epics (complete, empty). With one release
    with keys, every returned issue is its epic, as with its own query. With several,
    an issue goes to each release whose features include its Parent Link:
    the printed Parent Link or the native parent, whichever names a selected feature
    (the query matched one of them). When that is not known (the Parent Link
    shortened, neither naming a selected feature, or the two naming features of
    different releases), every part is incomplete. The decision 0024 epics are their
    own fetch: a different predicate, so neither decides the other's rows.
    """
    issues = [i for i in (epics_fetch or {}).get("issues") or [] if isinstance(i, dict) and i.get("key")]
    problems = ((epics_fetch or {}).get("fetch") or {}).get("problems")
    link_cut = _shortened_in(problems, "customfield_10018")
    # A shortened Parent Link is handled here: the release checks read an epic's feature
    # from its parent, and from the Parent Link only without one.
    read = set()
    for problem in problems or []:
        m = _KEYED_PROBLEM_RE.match(str(problem))
        cut = _SHORTENED_PROBLEM_RE.match(m.group(2)) if m else None
        if cut:
            read |= {f.strip() for f in cut.group(1).split(",")}
    read.discard("customfield_10018")
    # A release with no features has no epics: complete and empty, whatever the fetch.
    out = {release: _whole([], "epics") for release, keys in features_by_release.items() if not keys}
    releases = [release for release, keys in features_by_release.items() if keys]
    if len(releases) == 1:
        no_feature = [f"{i['key']}: Parent Link value shortened and no parent, feature unknown"
                      for i in issues if i["key"] in link_cut and not (i.get("parent") or {}).get("key")]
        out[releases[0]] = _subset(epics_fetch, issues, "epics", fields=read, extra_problems=no_feature)
    if len(releases) <= 1:
        return {release: out[release] for release in features_by_release}
    wanted = {release: set(features_by_release[release]) for release in releases}
    members, unknown = {release: [] for release in releases}, []
    for issue in issues:
        takers = {frozenset(r for r in releases if link in wanted[r]) for link in _parent_links(issue)} - {frozenset()}
        if issue["key"] in link_cut or len(takers) != 1:
            unknown.append(f"{issue['key']}: returned by the epics fetch, release unknown "
                           "(Parent Link not read whole, or naming no single set of selected features)")
            continue
        for release in releases:
            if release in next(iter(takers)):
                members[release].append(issue)
    out.update({release: _subset(epics_fetch, members[release], "epics", fields=read, extra_problems=unknown)
                for release in releases})
    return {release: out[release] for release in features_by_release}


def group_stories(stories_fetch, epics_by_release):
    """The shared stories fetch (``parent in`` every selected release's epics) grouped
    per release: the issues whose parent is one of that release's epics. An issue
    counts in every release whose epics include its parent. A release with no epics has
    no stories (complete, empty), even when the fetch for the others failed."""
    issues = [i for i in (stories_fetch or {}).get("issues") or [] if isinstance(i, dict)]
    every = {key for keys in epics_by_release.values() for key in keys}
    unplaced = [f"{i.get('key')}: returned by the stories fetch with a parent of no selected epic"
                for i in issues if (i.get("parent") or {}).get("key") not in every]
    out = {}
    for release, keys in epics_by_release.items():
        wanted = set(keys)
        out[release] = (_subset(stories_fetch, [i for i in issues if (i.get("parent") or {}).get("key") in wanted],
                                "stories", extra_problems=unplaced)
                        if wanted else _whole([], "stories"))  # no epic: no story needed, whatever the fetch
    return out


def epic_issue_counts(stories_fetch, epic_keys, queried_keys=None):
    """``(counts, why)`` for a refinement section from the shared stories fetch: its issue
    count per epic (``{epic key: count}``, ``why`` None), or ``(None, why)`` when a page
    of the fetch is not whole or a returned issue cannot be attributed (no readable
    parent, or a parent of none of ``queried_keys``, the epic keys the query used;
    default ``epic_keys``): an epic it might belong to is never called empty, and ``why``
    (pass it to :func:`refinement_gaps` as ``epic_issue_counts_why``) names the fetch
    problem. Only which epic an issue is under counts (its ``parent``, a base field), so
    a story's shortened value or sprint problem does not make the count incomplete, as
    with the count-only query. A section with no epic needs no story: ``({}, None)``."""
    if not epic_keys:
        return {}, None
    status = ((stories_fetch or {}).get("fetch") if isinstance(stories_fetch, dict) else None) or {}
    problems = status.get("problems") or []
    page_level = _scoped_problems(problems, keys=set())
    if not status.get("complete") and (page_level or not problems):
        return None, f"epic issues not fetched ({'; '.join(map(str, page_level)) or 'reason not given'})"
    wanted, queried, counts = set(epic_keys), set(queried_keys or epic_keys), {}
    for issue in (stories_fetch or {}).get("issues") or []:
        parent = ((issue or {}).get("parent") or {}).get("key")
        if parent not in queried:
            what = f"a parent of no queried epic ({parent})" if parent else "no readable parent"
            return None, f"epic issues not attributable ({(issue or {}).get('key')}: returned with {what})"
        if parent in wanted:
            counts[parent] = counts.get(parent, 0) + 1
    return counts, None


def epic_delivery_counts(stories_fetch, epic_keys):
    """Stories and tasks per epic (``{epic key: count}``) from the shared stories fetch: the
    evidence that an epic is refined (:func:`development_epic_with_stories`). Bugs,
    Vulnerabilities, Weaknesses and spikes are not; the empty-epic check keeps every child
    (:func:`epic_issue_counts`)."""
    wanted, counts = set(epic_keys or ()), {}
    for issue in (stories_fetch or {}).get("issues") or [] if isinstance(stories_fetch, dict) else []:
        parent = ((issue or {}).get("parent") or {}).get("key")
        kind = (issue or {}).get("issuetype") or (issue or {}).get("issue_type")
        kind = kind.get("name") if isinstance(kind, dict) else kind
        if parent in wanted and kind in ("Story", "Task"):
            counts[parent] = counts.get(parent, 0) + 1
    return counts


def reuse_parents(parent_keys, fetches):
    """The epic-field parent lookups that need no query: ``(batch, missing)``.

    A parent key is reused only when a fetch in ``fetches`` with every page whole
    returned it with no problem of its own (no shortened value), and that fetch
    requested the parents' fields (Target Version and QA Contact; the
    caller passes only such fetches: the release Feature gate and the features
    fetches). Its type and status are base fields. ``batch`` is a parent batch for
    :func:`epic_field_gaps` (``{"keys": [...], "result": ...}``), or None when no key
    is reused; ``missing`` lists the keys still to read with ``key in (...)``, in order.
    The first fetch that returned a key whole wins: list the latest read first.
    """
    parent_keys = list(dict.fromkeys(parent_keys))
    wanted = set(parent_keys)
    found = {}
    for fetch in fetches:
        status = (fetch or {}).get("fetch") if isinstance(fetch, dict) else None
        if not isinstance(status, dict) or (not status.get("complete") and not status.get("problems")):
            continue
        if _scoped_problems(status.get("problems"), keys=set()):  # a page-level problem: nothing is whole
            continue
        for issue in fetch.get("issues") or []:
            if (isinstance(issue, dict) and issue.get("key") in wanted and issue["key"] not in found
                    and not _scoped_problems(status.get("problems"), keys={issue["key"]})):
                found[issue["key"]] = issue
    reused = [k for k in parent_keys if k in found]
    missing = [k for k in parent_keys if k not in found]
    # Each record was taken whole from its own source, so the batch is whole: no other
    # source's problem (of another copy of the same key) carries over.
    batch = {"keys": reused, "result": _whole([found[k] for k in reused], "parents")} if reused else None
    return batch, missing
