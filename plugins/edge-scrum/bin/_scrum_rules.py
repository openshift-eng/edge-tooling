"""Edge scrum feature and sprint checks, shared by the Claude Code skills and the chai report.

Pure functions over the edge-scrum transform outputs (``features.json``,
``epics.json``, ``spikes.json``, ``stories.json``, ``sprint_issues.json``) and
issue links; nothing here fetches data or formats text for Slack. Each check
returns findings ``{"key", "owner", "label", "check"}``: ``key`` is the
feature (or sprint issue) the finding belongs to, ``owner`` the display name
responsible for it (None when nobody is set: callers decide who owns it),
``label`` a full-word description, ``check`` a stable id.

Owners: a feature's SME (``customfield_10475``), never its assignee; the QE
Lead (the feature's QA Contact) for test plan spikes; the assignee for sprint
issues. A feature with no SME gets only the "no SME" finding (owner None): its
other problems are not reported until an SME is set.
Blocks are explicit only: an open "is blocked by" link, or a ``Blocked`` /
``Parked`` label. There is no stale (no recent update) check.
"""

import math
import os
import re
import sys
import unicodedata

sys.path.insert(0, os.path.dirname(__file__))
from _jira_transforms import (  # noqa: E402
    DONE_STATUSES_SPRINT,
    extract_sprint_number,
    is_sprint_done,
    parse_date,
)

# Placeholder values the transforms and chai-bot use for "nobody".
_NOBODY = {"", "none", "unassigned", "unassigned_jira", "field not configured", "null"}
# Feature statuses that are finished: no schedule check (law 05).
FEATURE_DONE_STATUSES = ("Closed", "Release Pending")
BEHIND_RATIO = 0.75  # behind schedule: % done below 75% of % expected

# Shared with run-checks.py (release-planning), which imports these: one definition each.
# Priority focus: only these feature priorities are assessed by default; lower
# priorities are assessed only when their status is in the include set (the team
# works priority-first, so not-yet-started lower-priority work is by design, not risk).
FOCUS_PRIORITIES = {"Blocker", "Critical", "Major"}
LOWER_PRIORITY_INCLUDE_STATUSES = {"Refinement"}
NEW_FEATURE_STATUSES = {"New"}
ACTIVE_STORY_STATUSES = {"In Progress", "Review"}
# Law 07: an epic is done at Dev Complete, Testing, Release Pending or Closed.
DONE_STATUSES_EPICS = {"Closed", "Dev Complete", "Testing", "Release Pending"}
IMPORTANT_PRIORITIES = {"Blocker", "Critical"}
SMALL_UNPOINTED_REMAINDER = 2   # low-priority unpointed leftovers tolerated on active work
DEFAULT_ACTIVITY_DAYS = 30

LABEL_NO_SME = "no SME"
LABEL_NO_QA = "no QA Contact"
LABEL_NO_DOC = "no Doc Contact"
LABEL_UNSIZED = "unsized"
LABEL_NO_EPICS = "no epics"
LABEL_NO_SPIKE = "no refinement spike"
LABEL_SPIKE_OUTSIDE = "spike not in the refinement sprint"
LABEL_OVERDUE = "refinement overdue"
LABEL_TEST_PLAN = "test plan spike missing"
LABEL_BLOCKED = "Blocked label"
LABEL_PARKED = "Parked"
LABEL_CUT_LINE = "below the cut line"
LABEL_UNPOINTED = "unpointed"
LABEL_NO_EPIC = "no epic"
LABEL_CARRY_OVER = "carry-over"


def epic_no_owner(key):
    return f"epic {key} has no owner"


def empty_epic(key):
    return f"empty epic {key}"


def blocked_by(key):
    return f"blocked by {key}"


def epic_blocked_by(epic, key):
    return f"epic {epic} blocked by {key}"


def behind_schedule(done_pct, expected_pct):
    return f"behind schedule: {done_pct}% done vs {expected_pct}% expected"


def qa_blank(value):
    """An epic's QA Contact left blank. ``unassigned_jira`` is not blank: law 12 sets it on purpose when
    the epic needs no QE (only a blank QA Contact breaks the rule)."""
    name = value.get("display_name") or value.get("displayName") or value.get("name") if isinstance(value, dict) \
        else value
    name = str(name or "").strip()
    m = _MENTION.match(name)  # Jira mention markup: the name inside it
    name = m.group(1).strip() if m else name
    return person(value) is None and name.casefold() != "unassigned_jira"


def person(value):
    """A display name, or None for an empty or placeholder value."""
    if isinstance(value, dict):
        value = value.get("display_name") or value.get("displayName") or value.get("name")
    if not isinstance(value, str):
        return None
    m = _MENTION.match(value.strip())  # Jira mention markup ([@Name](mention:<id>)): the name
    name = m.group(1).strip() if m else value.strip()
    return None if name.casefold() in _NOBODY else name


_MENTION = re.compile(r"^\[@([^\]]*)\]\(mention:[^)]+\)$")


def feature_owner(feature):
    """The feature's SME, or None when unset (the caller picks a fallback owner)."""
    return person(feature.get("sme"))


def _finding(key, owner, label, check):
    return {"key": key, "owner": owner, "label": label, "check": check}


def _epics_of(feature_key, epics):
    """``(epic records, known)`` for a feature, from ``epics.json``."""
    if not isinstance(epics, dict):
        return [], False
    keys = (epics.get("feature_to_epics") or {}).get(feature_key) or []
    by_key = {e.get("key"): e for e in epics.get("epics") or [] if isinstance(e, dict)}
    return [by_key.get(k, {"key": k}) for k in keys], True


def _skip(f, feature_types):
    """Closed features, and features of another type when ``feature_types`` is given, are not checked."""
    return f.get("status") == "Closed" or bool(feature_types and f.get("type") and f["type"] not in feature_types)


def _no_sme(f):
    """``[the "no SME" finding]`` when the feature has no SME, else ``[]``."""
    return [] if feature_owner(f) else [_finding(f["key"], None, LABEL_NO_SME, "no_sme")]


def _staffing(f, owner, epic_records):
    out = []
    if person(f.get("qa_contact")) is None:
        out.append(_finding(f["key"], owner, LABEL_NO_QA, "no_qa_contact"))
    if person(f.get("docs_approver")) is None:
        out.append(_finding(f["key"], owner, LABEL_NO_DOC, "no_doc_contact"))
    for e in epic_records:
        if person(e.get("assignee")) is None:
            out.append(dict(_finding(f["key"], owner, epic_no_owner(e["key"]), "epic_no_owner"), epic=e["key"]))
    return out


def _spike_findings(f, owner, s, refinement_sprint_closed):
    """Refinement spike rules, first match wins (release-health 7c)."""
    if s is None or s.get("spike_status") == "Closed":
        return []
    if s.get("spike_missing"):
        if s.get("spike_on_epic") or s.get("epics_appear_refined"):
            return []
        return [_finding(f["key"], owner, LABEL_NO_SPIKE, "no_refinement_spike")]
    if refinement_sprint_closed:
        return [_finding(f["key"], owner, LABEL_OVERDUE, "refinement_overdue")]
    if not s.get("spike_in_ref_sprint"):
        return [_finding(f["key"], owner, LABEL_SPIKE_OUTSIDE, "spike_not_in_refinement_sprint")]
    return []


def refinement_findings(features, epics, spikes, epic_issue_counts=None, refinement_sprint_closed=False,
                        feature_types=None):
    """Checks for the release being refined (every non-Closed feature targeting it).

    Per feature (``feature_types``, e.g. ``("Feature",)``, limits the issue
    types checked): no SME (alone: nothing else is reported for that feature),
    no QA Contact, no Doc Contact, epic with no owner, unsized, no epics, empty epic (``epic_issue_counts`` maps epic key → issue count; None
    leaves the check out), refinement spike missing / not in the refinement
    sprint (refinement overdue once that sprint is closed), and test plan spike
    missing (owner: the QE Lead). Returns ``{"findings", "checked", "clean",
    "left_out"}``; a feature whose data cannot be read is left out, never raised.
    """
    out = {"findings": [], "checked": 0, "clean": 0, "left_out": []}
    spike_map = (spikes or {}).get("spike_map") or {} if isinstance(spikes, dict) else {}
    for f in (features or {}).get("features") or [] if isinstance(features, dict) else []:
        try:
            if _skip(f, feature_types):
                continue
            owner = feature_owner(f)
            found = _no_sme(f)
            if not found:
                found = _refinement_checks(f, owner, epics, spike_map, epic_issue_counts,
                                           refinement_sprint_closed)
        except (AttributeError, KeyError, TypeError, ValueError):
            out["left_out"].append({"what": f"feature {f.get('key') if isinstance(f, dict) else '?'}",
                                    "why": "data not readable"})
            continue
        out["checked"] += 1  # only features that could be read
        out["findings"] += found
        out["clean"] += not found
    return out


def _refinement_checks(f, owner, epics, spike_map, epic_issue_counts, refinement_sprint_closed):
    """The refinement checks of a feature that has an SME."""
    epic_records, known = _epics_of(f["key"], epics)
    found = _staffing(f, owner, epic_records)
    if f.get("size") in (None, "", "Unsized"):
        found.append(_finding(f["key"], owner, LABEL_UNSIZED, "unsized"))
    if known and not epic_records:
        found.append(_finding(f["key"], owner, LABEL_NO_EPICS, "no_epics"))
    if epic_issue_counts is not None:
        found += [_finding(f["key"], owner, empty_epic(e["key"]), "empty_epic")
                  for e in epic_records if not epic_issue_counts.get(e["key"])]
    s = spike_map.get(f["key"])
    found += _spike_findings(f, owner, s, refinement_sprint_closed)
    if s and not s.get("test_plan_check_skipped") and s.get("test_plan_spike_missing"):
        found.append(_finding(f["key"], person(f.get("qa_contact")), LABEL_TEST_PLAN, "test_plan_spike_missing"))
    return found


def expected_pct(refinement_number, branch_cut_number, current_number, sprint_numbers=None, exact=False):
    """% of the development window expected done before the current sprint.

    Development sprints = the board's sprints after the refinement sprint up to
    and including ``branch_cut_number``: the pencils-down sprint when known (the
    chai report), else the branch-cut sprint (``sprint_numbers``: the window's
    sprint numbers, in board order; counted by position, so a gap in the
    numbering changes nothing). Without ``sprint_numbers``, consecutive numbers
    are assumed. Expected % = development sprints finished before the current
    sprint ÷ development sprints * 100, rounded (``exact=True``: not rounded,
    for comparisons). None when the window is unknown or empty.
    """
    try:
        ref, bc, cur = int(refinement_number), int(branch_cut_number), int(current_number)
        dev = sorted({int(n) for n in sprint_numbers if ref < int(n) <= bc}) if sprint_numbers else \
            list(range(ref + 1, bc + 1))
    except (TypeError, ValueError):
        return None
    if not dev:
        return None
    pct = sum(1 for n in dev if n < cur) / len(dev) * 100
    return pct if exact else round(pct)


# Closed without the work being done: neither done nor left (OCPEDGE-3295, a Duplicate, read as
# 12% of its feature done, 2026-12-18).
NOT_WORK_RESOLUTIONS = frozenset({"Duplicate", "Won't Do", "Won't Fix", "Obsolete", "Not a Bug",
                                  "Cannot Reproduce", "Rejected", "Invalid"})


def is_work(issue):
    """False for an issue closed as not done (:data:`NOT_WORK_RESOLUTIONS`): it is left out of
    progress, scope and the checks. An issue with no resolution read counts as work."""
    return not (isinstance(issue, dict) and issue.get("resolution") in NOT_WORK_RESOLUTIONS)


def done_pct(epic_keys, stories):
    """% done of the issues in ``epic_keys``: done SP ÷ total SP * 100 (law 07
    done states), each open unpointed issue counted at the pointed issues' average
    size (2026-12-21: 3 pointed issues done and 5 open unpointed read 100% done);
    by issue count when none is pointed; None with no issues.
    Issues closed as not done (:func:`is_work`) are left out. Not rounded:
    compare first, round only for display."""
    issues = [s for s in stories or [] if isinstance(s, dict) and s.get("epic_key") in set(epic_keys)
              and is_work(s)]
    if not issues:
        return None
    total = sum(s.get("sp") or 0 for s in issues)
    if total:
        average = total / sum(1 for s in issues if s.get("sp"))
        open_unpointed = sum(1 for s in issues if not s.get("sp") and not is_sprint_done(s))
        return sum(s.get("sp") or 0 for s in issues if is_sprint_done(s)) / (total + average * open_unpointed) * 100
    return sum(1 for s in issues if is_sprint_done(s)) / len(issues) * 100


def development_findings(features, epics, spikes, stories=None, links=None, expected=None, cut_line=(),
                         feature_types=None):
    """Checks for a release in development, pencils-down or pre-branch-cut.

    Per non-Closed feature (``feature_types`` limits the issue types; a
    feature with no SME gets only "no SME"): refinement overdue (refinement spike still open),
    behind schedule (``done_pct`` of its epics' issues below ``BEHIND_RATIO`` *
    ``expected``; finished features skipped), blocked by an open "is blocked
    by" issue (``links`` maps a feature or epic key → open blocker keys), epic
    blocked, ``Blocked`` / ``Parked`` label, below the cut line (``cut_line``
    keys), and the staffing checks (no QA Contact, no Doc Contact, epic with no
    owner). Returns ``{"findings", "checked", "clean", "left_out"}``.
    """
    out = {"findings": [], "checked": 0, "clean": 0, "left_out": []}
    spike_map = (spikes or {}).get("spike_map") or {} if isinstance(spikes, dict) else {}
    links = links if isinstance(links, dict) else {}
    cut = set(cut_line or ())
    story_list = (stories or {}).get("stories") if isinstance(stories, dict) else stories
    for f in (features or {}).get("features") or [] if isinstance(features, dict) else []:
        try:
            if _skip(f, feature_types):
                continue
            key, owner = f["key"], feature_owner(f)
            found = _no_sme(f) or _development_checks(f, key, owner, epics, spike_map, story_list, links,
                                                       expected, cut)
        except (AttributeError, KeyError, TypeError, ValueError):
            out["left_out"].append({"what": f"feature {f.get('key') if isinstance(f, dict) else '?'}",
                                    "why": "data not readable"})
            continue
        out["checked"] += 1  # only features that could be read
        out["findings"] += found
        out["clean"] += not found
    return out


def _development_checks(f, key, owner, epics, spike_map, story_list, links, expected, cut):
    """The development-phase checks of a feature that has an SME."""
    epic_records, _ = _epics_of(key, epics)
    found = _spike_findings(f, owner, spike_map.get(key), True) if spike_map.get(key, {}).get(
        "spike_overdue") else []
    if expected and f.get("status") not in FEATURE_DONE_STATUSES and story_list is not None:
        pct = done_pct([e["key"] for e in epic_records], story_list)
        # Compare exact % (done and expected); round only for display (a tie is not behind).
        threshold = expected * BEHIND_RATIO
        # An exact tie is not behind, even when floating point lands a hair above it.
        if pct is not None and pct < threshold and not math.isclose(pct, threshold):
            found.append(_finding(key, owner, behind_schedule(round(pct), round(expected)), "behind_schedule"))
    found += [_finding(key, owner, blocked_by(b), "blocked") for b in links.get(key) or []]
    found += [_finding(key, owner, epic_blocked_by(e["key"], b), "epic_blocked")
              for e in epic_records for b in links.get(e["key"]) or []]
    labels = _label_set(f)
    if "blocked" in labels:
        found.append(_finding(key, owner, LABEL_BLOCKED, "blocked_label"))
    if "parked" in labels:
        found.append(_finding(key, owner, LABEL_PARKED, "parked_label"))
    if key in cut:
        found.append(_finding(key, owner, LABEL_CUT_LINE, "below_cut_line"))
    found += _staffing(f, owner, epic_records)
    return found


# Law 02: Stories and Tasks need a parent epic; a bug never has one, in any project, and CVE
# trackers (Vulnerability, Weakness; "Task" once normalized) count as bugs. A spike may or may
# not have one (often standalone on purpose, e.g. blocking the feature it refines). A sub-task's
# parent is its story or task, never an epic ("Task" once normalized; 2026-12-24 weekly asked
# to set the parent epic on USHIFT-7599..7602 and OCPEDGE-3339/3340).
NO_EPIC_NEEDED = ("Bug", "Vulnerability", "Weakness", "Spike", "Sub-task", "Subtask")


def needs_no_epic(issue):
    """Whether a sprint issue is exempt from the "no epic" check (a bug, a CVE tracker, a spike
    or a sub-task)."""
    return issue.get("type") in ("Bug", "Spike") or issue.get("issue_type_name") in NO_EPIC_NEEDED


def _label_set(issue):
    """An issue's labels, case-folded: Jira labels are case-sensitive, and the team writes both
    ``Parked`` and ``parked`` (OCPBUGS-105357, 2026-12-17)."""
    return {str(x).casefold() for x in issue.get("labels") or []}


def sprint_findings(issues, mode, sprint_end=False, links_complete=True):
    """Sprint issue checks. Capacity mode, on open issues: unpointed, no epic (not for bugs, spikes
    or sub-tasks). Mid-sprint:
    explicit blocks on open issues (open "is blocked by" links when
    ``links_complete``, ``Blocked`` / ``Parked`` labels). ``sprint_end`` (the
    sprint's last week) adds "carry-over" for every open issue. Owner: the
    assignee. Returns findings; unreadable issues are skipped."""
    out = []
    for i in issues or []:
        if not isinstance(i, dict) or not isinstance(i.get("key"), str):
            continue
        key, owner = i["key"], person(i.get("assignee_display"))
        if mode == "capacity":
            if i.get("status") in DONE_STATUSES_SPRINT:
                continue  # closed: nothing to act on at planning (2026-12-24: 6 of 31 "need points")
            if not i.get("sp"):
                out.append(_finding(key, owner, LABEL_UNPOINTED, "unpointed"))
            if i.get("epic_key") == "No Epic" and not needs_no_epic(i):
                out.append(_finding(key, owner, LABEL_NO_EPIC, "no_epic"))
            continue
        if i.get("status") in DONE_STATUSES_SPRINT:
            continue
        if links_complete:
            out += [_finding(key, owner, blocked_by(b), "blocked") for b in i.get("blocked_by") or []]
        labels = _label_set(i)
        if "blocked" in labels:
            out.append(_finding(key, owner, LABEL_BLOCKED, "blocked_label"))
        if "parked" in labels:
            out.append(_finding(key, owner, LABEL_PARKED, "parked_label"))
        if sprint_end:
            out.append(_finding(key, owner, LABEL_CARRY_OVER, "carry_over"))
    return out


# --- Release checks (OCPEDGE-3114) ---------------------------------------------
#
# Per-feature progress, schedule tiers, dormant / focus / data quality classification
# (shared with run-checks.py) and release-level colour. Inputs are the transform
# outputs: ``features.json`` feature records (``key``, ``status``, ``priority``,
# ``labels``, ``sme``, ``target_versions``), ``epics.json`` (``feature_to_epics`` and
# ``epics`` records: ``key``, ``summary``, ``status``, ``assignee``, ``qa_contact``,
# ``size`` (T-shirt size from customfield_10795, else the legacy number, else
# "Unsized"), ``has_ac``, ``target_versions``, ``fix_versions``) and ``stories.json``
# (the dict, or its ``stories`` list: ``key``, ``type``, ``status``, ``sp``,
# ``epic_key``, ``assignee``, ``assignee_display``, ``priority``, ``labels``,
# ``blocked_by``, ``updated``, ``sprints``). Per-feature checks return findings in the
# module's shape; ``finding_colour`` (``RED_CHECKS``) gives each check id its colour.

LABEL_SCHEDULE_UNKNOWN = "schedule not known"
LABEL_PENCILS_DOWN = ("not finished at pencils down: finish it this sprint or move its Target Version "
                      "to the next release")
LABEL_NO_STORIES = "its epics have no stories"
LABEL_DQ_NO_EPICS = "no epics created"
LABEL_DQ_NO_ISSUES = "epics have no issues"
# Epic statuses that say the work is finished; open issues under them are a mismatch.
EPIC_CLOSED_STATUSES = ("Closed", "Dev Complete")
_UNSIZED = (None, "", "Unsized")
# An epic is sized once refined: from To Do on, never in New or Planning, where refinement happens
# (2026-12-21, team review of OCPEDGE-3346: no size until refined, size required after).
SIZED_EPIC_STATUSES = frozenset({"To Do", "In Progress", "Dev Complete", "Testing", "Release Pending"})

# Red findings make an in-focus feature (and so the release) red; every other check is yellow.
RED_CHECKS = frozenset({
    "no_sme", "no_refinement_spike", "refinement_overdue", "behind_schedule", "zero_done_late", "not_finished_at_pencils_down",
    "blocked", "epic_blocked", "blocked_label", "parked_label", "no_epics_in_development",
    "below_cut_line", "late_large_epic", "no_contributors", "still_in_refinement_late",
})

# (check ids, what a feature with one of them is) for the release reason, in report order.
_RED_GROUPS = (
    (("behind_schedule",), "behind schedule"),
    (("zero_done_late",), "0% done late in development"),
    (("not_finished_at_pencils_down",), "not finished at pencils down"),
    (("blocked", "epic_blocked", "blocked_label", "parked_label"), "blocked"),
    (("refinement_overdue",), "with refinement overdue"),
    (("still_in_refinement_late",), "still in refinement"),
    (("no_refinement_spike",), "with no refinement spike"),
    (("no_sme",), "with no SME"),
    (("no_epics_in_development",), "with no epics"),
    (("below_cut_line",), "below the cut line"),
    (("late_large_epic",), "with a large epic late"),
    (("no_contributors",), "with nobody assigned to the remaining work"),
)
_YELLOW_GROUPS = (
    (("still_in_refinement",), "still in refinement"),
    (("slightly_behind",), "slightly behind"),
    (("zero_done_at_risk",), "0% done with 4 or fewer development sprints left"),
    (("data_quality",), "with unestimated or unrefined work"),
    (("may_not_fit",), "that may not fit in the development sprints left"),
)


# Flagged to the owner, but not a gap: no colour, not counted against "ready" or "on track"
# (a missing Doc Contact doesn't make a feature not ready, 2026-12-18).
INFO_CHECKS = frozenset({"no_doc_contact"})


def finding_colour(finding):
    """``"red"``, ``"yellow"`` or ``"info"`` (:data:`INFO_CHECKS`) for a finding, by its ``check`` id."""
    check = finding.get("check")
    return "info" if check in INFO_CHECKS else "red" if check in RED_CHECKS else "yellow"


def is_gap(finding):
    """Whether a finding counts against a feature (every finding but an :data:`INFO_CHECKS` one)."""
    return finding.get("check") not in INFO_CHECKS


def version_matches(names, version):
    """True if any version name refers to ``version`` (shared with run-checks).

    Accepts 5.1, 5.1.0, 5.1.z, openshift-5.1, openshift-5.1.0 and any name in
    which the version appears as a whole token ("MicroShift 5.1"). A 5.10
    name does not match 5.1.
    """
    if not version:
        return True
    v = str(version)
    v = re.escape(v.removesuffix(".0") if v.count(".") == 2 else v)  # 5.1.0 → 5.1; 5.0 stays 5.0
    # A whole token: no letter, digit or dot joined on either side ("beta5.1" and "5.1beta" are not 5.1).
    pattern = re.compile(rf"(?<![\w.]){v}(?:\.0|\.z)?(?![\w.])", re.IGNORECASE)
    return any(pattern.search(_nfc(n)) for n in names)


def _nfc(name):
    """A version name in NFC, so a decomposed accent is joined to its letter (never a boundary)."""
    return unicodedata.normalize("NFC", str(name))


def _story_list(stories):
    """The issue records of ``stories.json`` (the dict or its ``stories`` list)."""
    items = stories.get("stories") if isinstance(stories, dict) else stories
    return [s for s in items or [] if isinstance(s, dict) and is_work(s)]


def _is_open(issue):
    return not is_sprint_done(issue)


def _assignee(issue):
    """The issue's assignee (username, else display name), or None."""
    return issue.get("assignee") or person(issue.get("assignee_display"))


def _is_blocked(issue):
    """An explicit block: an open "is blocked by" link or a ``Blocked`` / ``Parked`` label."""
    labels = _label_set(issue)
    return bool(issue.get("blocked_by")) or "blocked" in labels or "parked" in labels


def _plural(n, word):
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _sprints_left(n):
    return f"{_plural(n, 'development sprint')} left"


def _epic_targets(epic):
    """An epic's Target and Fix Versions, in order, without repeats."""
    return list(dict.fromkeys(list(epic.get("target_versions") or []) + list(epic.get("fix_versions") or [])))


def _known_record(epic):
    """False for the placeholder ``_epics_of`` returns when an epic's record is missing."""
    return set(epic) != {"key"}


def targets_other_release(epic, release):
    """Whether an epic's Target / Fix Version names another release than ``release``, whatever its
    status (a done epic of another release is still that release's)."""
    targets = _epic_targets(epic)
    return bool(release and targets and not version_matches(targets, release))


def scope_exclusion(epic, release=None):
    """Why an epic is out of a release's scope, or None (run-checks ``build_hierarchy``):
    already done (law 07 epic done states), or its Target / Fix Version names another release."""
    status = epic.get("status")
    if status in DONE_STATUSES_EPICS:
        return f"epic is {status}"
    if targets_other_release(epic, release):
        return f"epic targets {', '.join(str(t) for t in _epic_targets(epic))}"
    return None


def feature_progress(feature_key, epics, stories, release=None):
    """Progress of a feature from its epics (``epics.json``) and their issues (``stories.json``).

    Returns ``{"done_pct", "issues", "open", "unpointed", "remaining_sp", "epics",
    "empty_epics", "all_empty", "no_stories", "known", "in_scope", "excluded"}``:

    - ``done_pct``: ``done_pct`` over every epic's issues (SP-weighted, by count when
      nothing is pointed; None with no issues), not rounded. 0.0 when the feature has
      epics and all are empty (``all_empty``, ``no_stories``): it counts as 0% done.
    - ``issues`` / ``open``: issue counts; ``unpointed``: open issues with no SP.
    - ``epics``: per epic ``{"key", "summary", "status", "done_pct", "issues", "open",
      "non_bug_issues", "delivery_issues" (stories and tasks), "unpointed", "blocked", "unassigned", "empty",
      "closed_with_open", "excluded"}``: ``blocked`` counts open issues with an open
      "is blocked by" link or a Blocked / Parked label (explicit blocks only, as in the
      rest of this module; Flagged is not read); ``unassigned`` open issues with no
      assignee; ``empty`` no issues; ``closed_with_open`` status Closed or Dev Complete
      with open issues; ``excluded`` the ``scope_exclusion`` reason or None.
    - ``in_scope``: keys of the epics left in scope (run-checks' hierarchy: not done,
      not targeting another release when ``release`` is given, record known);
      ``excluded``: ``[{"key", "why"}]`` for the others; ``remaining_sp``: SP of open
      issues of in-scope epics (run-checks' remaining SP).
    - ``known``: whether ``epics`` was readable (False: no epic data, not "no epics").
    - ``release_issues`` / ``release_open`` / ``release_done_pct``: issue counts and % done
      without the epics that target another release (the schedule and the pencils-down
      gate); a done epic's issues still count.
    """
    records, known = _epics_of(feature_key, epics)
    by_epic = {}
    for s in _story_list(stories):
        by_epic.setdefault(s.get("epic_key"), []).append(s)
    rows, in_scope, excluded, all_issues, remaining, release_issues, release_epics = [], [], [], [], 0, [], []
    for e in records:
        issues = by_epic.get(e["key"], [])
        open_issues = [s for s in issues if _is_open(s)]
        status = e.get("status") or ""
        why = scope_exclusion(e, release) if _known_record(e) else None
        rows.append({
            "key": e["key"], "summary": e.get("summary", ""), "status": status,
            "done_pct": done_pct([e["key"]], issues), "issues": len(issues), "open": len(open_issues),
            "non_bug_issues": sum(1 for s in issues if s.get("type") != "Bug"),
            "delivery_issues": sum(1 for s in issues if s.get("type") in ("Story", "Task")
                                   and s.get("issue_type_name") not in ("Vulnerability", "Weakness")),
            "unpointed": sum(1 for s in open_issues if not s.get("sp")),
            "blocked": sum(1 for s in open_issues if _is_blocked(s)),
            "unassigned": sum(1 for s in open_issues if not _assignee(s)),
            "empty": not issues,
            "closed_with_open": status in EPIC_CLOSED_STATUSES and bool(open_issues),
            "excluded": why,
        })
        all_issues += issues
        targets = _epic_targets(e)
        if not (release and targets and not version_matches(targets, release)):
            release_issues += issues  # the release's work, a done epic's open issues included
            release_epics.append(e["key"])
        if why:
            excluded.append({"key": e["key"], "why": why})
        elif _known_record(e):
            in_scope.append(e["key"])
            remaining += sum(s.get("sp") or 0 for s in open_issues)
    all_empty = bool(rows) and all(r["empty"] for r in rows)
    open_all = [s for s in all_issues if _is_open(s)]
    return {
        "done_pct": 0.0 if all_empty else done_pct([e["key"] for e in records], all_issues),
        "issues": len(all_issues), "open": len(open_all),
        "unpointed": sum(1 for s in open_all if not s.get("sp")),
        "remaining_sp": remaining, "epics": rows,
        "empty_epics": [r["key"] for r in rows if r["empty"]],
        "all_empty": all_empty, "no_stories": all_empty, "known": known,
        "in_scope": in_scope, "excluded": excluded,
        "release_issues": len(release_issues), "release_open": sum(1 for s in release_issues if _is_open(s)),
        # The schedule's % done: the release's epics only (0.0 when they are all empty).
        "release_done_pct": (0.0 if release_epics and not release_issues
                             else done_pct(release_epics, release_issues)),
    }


def _in_scope_issues(progress, stories):
    keys = set((progress or {}).get("in_scope") or ())
    return [s for s in _story_list(stories) if s.get("epic_key") in keys]


# Behind schedule may be stale Jira, not slow work: issues finished or no longer needed but left open
# keep the % low (2026-12-21, the user: recommend closing them so the % shows the real progress).
CLOSE_STALE_HINT = "close finished or no longer needed issues if the % is below the real progress"


def _schedule(done, expected, dev_left, dev_total, dev_done):
    """``(colour, label, check)``; ``check`` None for grey and green. The label reads "X development
    sprints left, Y% done (Z% expected by now): state" (2026-12-21, the user's order); behind adds
    :data:`CLOSE_STALE_HINT`."""
    if any(v is None for v in (done, expected, dev_left, dev_total, dev_done)):
        return "grey", LABEL_SCHEDULE_UNKNOWN, None
    if done <= 0 or math.isclose(done, 0, abs_tol=1e-9):
        if dev_left <= 2:
            return "red", f"{_sprints_left(dev_left)}, 0% done: late; {CLOSE_STALE_HINT}", "zero_done_late"
        if dev_left <= 4:
            return "yellow", f"{_sprints_left(dev_left)}, 0% done: at risk; {CLOSE_STALE_HINT}", "zero_done_at_risk"
    # Compare exact % (done and expected); round only for display. An exact tie is not
    # behind, even when floating point lands a hair below it.
    shown = f"{_sprints_left(dev_left)}, {round(done)}% done ({round(expected)}% expected by now)"
    grace = dev_total / 3
    if dev_done < grace and not math.isclose(dev_done, grace):
        # Early: never yellow or red, but work already ahead of the schedule is on track (12% done
        # in the first development sprint, 0% expected, is green).
        if done > 0 and (done >= expected or math.isclose(done, expected)):
            return "green", f"{shown}: on track", None
        return "grey", f"{_sprints_left(dev_left)}, {round(done)}% done: too early to judge", None
    if done >= expected or math.isclose(done, expected):
        return "green", f"{shown}: on track", None
    threshold = expected * BEHIND_RATIO
    if done >= threshold or math.isclose(done, threshold):
        return "yellow", f"{shown}: slightly behind; {CLOSE_STALE_HINT}", "slightly_behind"
    return "red", f"{shown}: behind schedule; {CLOSE_STALE_HINT}", "behind_schedule"


def schedule_tier(done_pct, expected, dev_left, dev_total, dev_done):
    """``(colour, label)`` for a feature's schedule during development.

    ``done_pct`` and ``expected`` (``expected_pct(..., exact=True)``) are unrounded %;
    ``dev_left`` / ``dev_total`` / ``dev_done``: development sprints left, in all, and
    finished. First match wins:

    - 0% done (every phase): red with ``dev_left`` ≤ 2, yellow with ≤ 4.
    - early grace while ``dev_done`` < ``dev_total`` ÷ 3: green when some work is done and done ≥
      expected, else grey (never yellow or red this early).
    - green when done ≥ expected; yellow "slightly behind" when done ≥ ``BEHIND_RATIO`` *
      expected; else red "behind schedule". An exact tie is not behind.
    - any input None: grey "schedule not known".
    """
    colour, label, _ = _schedule(done_pct, expected, dev_left, dev_total, dev_done)
    return colour, label


def schedule_pct(progress):
    """The % done the schedule compares: the release's epics only (``release_done_pct``), the
    all-epic ``done_pct`` for progress computed without it."""
    progress = progress or {}
    return progress["release_done_pct"] if "release_done_pct" in progress else progress.get("done_pct")


def pencils_down_tier(feature, progress):
    """``(colour, label)`` after pencils down: every unfinished feature is red.

    Finished: feature status in ``FEATURE_DONE_STATUSES``, or all its issues of the
    release done (at least one, none open; counted by issue, so an open unestimated issue
    keeps it unfinished). Epics that target another release are left out, as in the
    release's remaining story points; a done epic's open issues still count."""
    if feature.get("status") in FEATURE_DONE_STATUSES:
        return "green", "finished"
    progress = progress or {}
    issues = progress.get("release_issues", progress.get("issues"))
    open_ = progress.get("release_open", progress.get("open"))
    if (issues or 0) > 0 and open_ == 0:
        return "green", "all issues done"
    return "red", LABEL_PENCILS_DOWN


def schedule_findings(feature, progress, expected, dev_left, dev_total, dev_done, pencils_down=False):
    """The schedule finding of a feature (``[]`` or one finding); owner its SME.

    After pencils down (``pencils_down``): ``not_finished_at_pencils_down`` (red).
    Before: ``schedule_tier`` as ``zero_done_late`` (red), ``zero_done_at_risk``
    (yellow), ``slightly_behind`` (yellow) or ``behind_schedule`` (red); grey and green
    give no finding. Finished features (``FEATURE_DONE_STATUSES``) are not checked.
    Callers merging with ``development_findings`` drop its ``behind_schedule`` finding
    (same check id, same rule) and apply its no-SME rule themselves.
    """
    if feature.get("status") in FEATURE_DONE_STATUSES:
        return []
    key, owner = feature["key"], feature_owner(feature)
    if pencils_down:
        colour, label = pencils_down_tier(feature, progress)
        return [_finding(key, owner, label, "not_finished_at_pencils_down")] if colour == "red" else []
    progress = progress or {}
    _, label, check = _schedule(schedule_pct(progress), expected, dev_left, dev_total, dev_done)
    if check is None:
        return []
    if progress.get("no_stories"):  # nothing to close: the stories are missing
        label = f"{label.replace(f'; {CLOSE_STALE_HINT}', '')} ({LABEL_NO_STORIES})"
    return [_finding(key, owner, label, check)]


def issue_activity(issues, today=None, activity_days=DEFAULT_ACTIVITY_DAYS, window=None):
    """``(has_activity, evidence)`` over a feature's issues (run-checks ``feature_activity``).

    Activity: a non-bug issue in progress / review, already done, in a sprint inside
    ``window`` (``(first, last)`` sprint numbers), or updated within ``activity_days``
    of ``today``. Assignment alone is not evidence. Bugs are never evidence: bug work
    does not prove feature delivery is underway.
    """
    non_bug = [s for s in issues if s.get("type") != "Bug"]
    for s in non_bug:
        if s.get("status") in ACTIVE_STORY_STATUSES:
            return True, f"{s['key']} is {s['status']}"
        if is_sprint_done(s):
            return True, f"{s['key']} is done"
    for s in non_bug:
        if _in_window_sprint(s, window):
            return True, f"{s['key']} is in a release sprint"
        if _recently_updated(s, today, activity_days):
            return True, f"{s['key']} updated within {activity_days} days"
    return False, "no story in progress, done, in a release sprint, or updated recently"


def _recently_updated(story, today, activity_days):
    upd = story.get("updated")
    if not upd or not today:
        return False
    try:
        age = (parse_date(today) - parse_date(upd)).days
        return 0 <= age <= activity_days  # an update after the report date is no evidence
    except (ValueError, TypeError):
        return False


def _in_window_sprint(story, window):
    if not window:
        return False
    lo, hi = window
    for sp in story.get("sprints") or []:
        num = extract_sprint_number(sp.get("name", ""))
        if num is not None and lo <= num <= hi:
            return True
    return False


def classify_activity(status, epic_count, excluded_reasons, issues, today=None,
                      activity_days=DEFAULT_ACTIVITY_DAYS, window=None):
    """``("active" | "dormant", reason)``: run-checks ``classify_feature``, which calls this.

    Dormant: status New (law 05: not a commitment) AND no evidence of work: no
    in-scope epics (``epic_count`` 0; ``excluded_reasons`` the excluded epics'
    reasons), no non-bug issues, or no ``issue_activity``. Anything past New is
    active (the workflow state is authoritative, law 12).
    """
    if status not in NEW_FEATURE_STATUSES:
        return "active", f"status {status or 'unknown'}"
    if not epic_count:
        if excluded_reasons:
            return "dormant", f"New, all {len(excluded_reasons)} epics excluded ({excluded_reasons[0]})"
        return "dormant", "New, no epics"
    if not any(s.get("type") != "Bug" for s in issues):
        return "dormant", "New, epics have no stories"
    has_activity, evidence = issue_activity(issues, today, activity_days, window)
    if has_activity:
        return "active", f"New, but {evidence}"
    return "dormant", f"New, {evidence}"


def is_dormant(feature, progress, stories, today=None, activity_days=DEFAULT_ACTIVITY_DAYS, window=None):
    """``(dormant, reason)``: a feature still New with no started work ("not started":
    listed for the PM, not a risk). The same rule as run-checks ``classify_feature``
    (``classify_activity``) over the in-scope epics of ``progress`` (pass the release to
    ``feature_progress`` to exclude other releases' epics, as run-checks does).

    The date signals need ``today`` (story updated within ``activity_days``) and
    ``window`` (``(first, last)`` development sprint numbers; run-checks uses the first
    sprint through pencils down). Without them (the chai-report subset) only status,
    epics and in progress / done issues count, so a New feature whose only evidence is
    a recent update or a sprint placement is called dormant here and active by
    run-checks.
    """
    progress = progress or {}
    cls, reason = classify_activity(feature.get("status") or "", len(progress.get("in_scope") or ()),
                                    [x["why"] for x in progress.get("excluded") or ()],
                                    _in_scope_issues(progress, stories), today, activity_days, window)
    return cls == "dormant", reason


def in_focus(feature):
    """Whether a feature is in focus (run-checks ``partition_by_priority``): priority in
    ``FOCUS_PRIORITIES`` (Blocker, Critical, Major) or status in
    ``LOWER_PRIORITY_INCLUDE_STATUSES`` (Refinement). Undefined priority is not in focus."""
    return (feature.get("priority", "Undefined") in FOCUS_PRIORITIES
            or feature.get("status", "") in LOWER_PRIORITY_INCLUDE_STATUSES)


def data_quality_reasons(feature, progress, stories):
    """Why a feature's remaining work is not well estimated (run-checks ``run_data_quality_gate``).

    Over the in-scope epics of ``progress`` and their issues, in the gate's order:
    no epics (or all excluded), epics with no issues, open Blocker / Critical issues
    with no estimate, more than half of the open issues unestimated (rounded pointed
    share below 50%, unless at most ``SMALL_UNPOINTED_REMAINDER`` are left and some
    work is done), epics with no non-bug issues (not refined). Empty when the gate
    says PASS; otherwise the first reason is the gate's own reason.
    """
    progress = progress or {}
    in_scope, excluded = progress.get("in_scope") or [], progress.get("excluded") or []
    if not in_scope:
        if excluded:
            return [f"all {len(excluded)} epics excluded ({excluded[0]['why']})"]
        return [LABEL_DQ_NO_EPICS]
    issues = _in_scope_issues(progress, stories)
    if not issues:
        return [LABEL_DQ_NO_ISSUES]
    open_issues = [s for s in issues if _is_open(s)]
    unpointed = [s for s in open_issues if (s.get("sp") or 0) <= 0]
    done_count = len(issues) - len(open_issues)
    out = []
    critical = [s for s in unpointed if s.get("priority") in IMPORTANT_PRIORITIES]
    if critical:
        verb = "issue lacks" if len(critical) == 1 else "issues lack"
        out.append(f"{len(critical)} blocker/critical open {verb} an estimate")
    pointed_pct = round((len(open_issues) - len(unpointed)) / len(open_issues) * 100) if open_issues else 100
    if unpointed and pointed_pct < 50 and not (len(unpointed) <= SMALL_UNPOINTED_REMAINDER and done_count >= 1):
        out.append(f"{len(unpointed)} of {len(open_issues)} open issues unestimated")
    with_work = {s.get("epic_key") for s in issues if s.get("type") != "Bug"}
    bug_only = [k for k in in_scope if k not in with_work]
    if bug_only:
        out.append(f"{len(bug_only)} of {len(in_scope)} epics have no non-bug stories")
    return out


def data_quality_findings(feature, progress, stories):
    """``data_quality_reasons`` as findings (check ``data_quality``, yellow); owner the SME."""
    return [_finding(feature["key"], feature_owner(feature), r, "data_quality")
            for r in data_quality_reasons(feature, progress, stories)]


def no_contributors(feature, progress, stories, members=None):
    """``[finding]`` when remaining SP > 0 and nobody is assigned to it (run-checks
    ``NO_CONTRIBUTORS``, red), else ``[]``.

    As in run-checks, only open pointed issues of in-scope epics count: a feature whose
    only assignees hold unpointed issues has no contributors. ``members`` (roster
    usernames; optional) limits contributors to roster people, as run-checks' velocity
    does (the caller leaves out members whose ``sp_target`` is 0, who give no velocity there);
    without it any assignee counts.
    """
    open_issues = [s for s in _in_scope_issues(progress, stories) if _is_open(s)]
    remaining = sum(s.get("sp") or 0 for s in open_issues)
    if remaining <= 0:
        return []
    people = {_assignee(s) for s in open_issues if (s.get("sp") or 0) > 0 and _assignee(s)}
    if members is not None:
        people &= set(members)
    if people:
        return []
    return [_finding(feature["key"], feature_owner(feature),
                     f"nobody assigned to the remaining {remaining} SP", "no_contributors")]


def may_not_fit(feature, progress, stories, targets, left, release):
    """``[finding]`` (yellow) when a feature's open story points can't be finished by the people
    assigned to them in the development sprints left, even if they worked on nothing else:
    remaining SP > sum of their ``sp_target`` * ``left``. Conservative on purpose (real people have
    other work, so this flags only what can't fit at all). ``targets`` maps roster usernames to
    sprint SP targets; nothing when unknown, no one is assigned (``no_contributors`` says that) or
    no sprint is left."""
    if not targets or not left or left <= 0:
        return []
    open_issues = [s for s in _in_scope_issues(progress, stories) if _is_open(s)]
    remaining = sum(s.get("sp") or 0 for s in open_issues)
    people = {_assignee(s) for s in open_issues if (s.get("sp") or 0) > 0 and _assignee(s) in targets}
    if remaining <= 0 or not people or any(not isinstance(targets[p], (int, float)) for p in people):
        return []
    fits = sum(targets[p] for p in people) * left
    if remaining <= fits:
        return []
    return [_finding(feature["key"], feature_owner(feature),
                     f"may miss {release}: {remaining:g} SP open, {len(people)} {'person' if len(people) == 1 else 'people'} assigned, "
                     f"about {fits:g} SP fit in {_plural(left, 'development sprint')} left", "may_not_fit")]


def _version_numbers(names):
    """``"X.Y"`` releases named in version names ("openshift-5.1" → "5.1"), as whole tokens by the
    rule of :func:`version_matches` ("beta5.1" and "5.1.3" name none)."""
    return [m for n in names for m in re.findall(r"(?<![\w.])(\d+\.\d+)(?:\.0|\.z)?(?![\w.])", _nfc(n), re.I)]


def excluded_epics(feature, epics, release):
    """Epics of a feature left out of the release scope, and version tags that disagree.

    Returns ``[{"key", "why", "excluded", "disagrees"}]``: ``why`` the run-checks reason
    (``scope_exclusion``: done, or targeting another release than ``release``) or the
    disagreement; ``excluded`` whether it is out of scope; ``disagrees`` None, or the
    text when the epic's Target / Fix Version names none of the feature's Target
    Versions (the tag disagrees with the feature, whether or not it is excluded).
    """
    records, _ = _epics_of(feature["key"], epics)
    feature_targets = list(feature.get("target_versions") or [])
    wanted = _version_numbers(feature_targets)
    out = []
    for e in records:
        if not _known_record(e):
            continue
        why = scope_exclusion(e, release)
        targets = _epic_targets(e)
        disagrees = None
        if targets and feature_targets:
            same = {_nfc(t).strip().casefold() for t in targets} & {_nfc(t).strip().casefold() for t in feature_targets}
            agree = same or (wanted and any(version_matches(targets, v) for v in wanted))
            if not agree:
                disagrees = (f"epic targets {', '.join(map(str, targets))} but its feature targets "
                             f"{', '.join(map(str, feature_targets))}")
        if why or disagrees:
            out.append({"key": e["key"], "why": why or disagrees, "excluded": why is not None,
                        "disagrees": disagrees})
    return out


def epic_staffing(feature, epics, progress=None, acceptance_criteria_known=False):
    """Epic staffing and refinement findings of a feature (release-health 7b / 7c), yellow,
    each with ``epic`` set; owner the feature's SME:

    - ``epic_no_qa_contact``: a blank QA Contact on an epic that is not Closed (``unassigned_jira``,
      law 12's "no QE needed", is not flagged).
    - ``epic_unsized``: size empty or "Unsized" (as release-health reads ``size``: a
      legacy numeric size counts as sized), on a refined epic (:data:`SIZED_EPIC_STATUSES`,
      To Do on): a New or Planning epic is still being refined and has no size yet.
    - ``epic_unassigned_issues``: open issues with no owner (count, from ``progress``).
    - ``epic_no_acceptance_criteria``: only with ``acceptance_criteria_known``. epics.json
      carries ``has_ac`` (acceptance criteria markers in the description), but chai-bot's
      Jira output has no description (``chai_jira_adapter.SKIPPED_DESCRIPTION``), where
      ``has_ac`` is always False; pass True only when descriptions were fetched.
    """
    records, _ = _epics_of(feature["key"], epics)
    rows = {r["key"]: r for r in (progress or {}).get("epics") or []}
    key, owner = feature["key"], feature_owner(feature)
    out = []

    def add(ek, label, check):
        out.append(dict(_finding(key, owner, label, check), epic=ek))

    for e in records:
        if not _known_record(e):
            continue
        ek = e["key"]
        if qa_blank(e.get("qa_contact")) and e.get("status") != "Closed":
            add(ek, f"epic {ek} has no QA Contact", "epic_no_qa_contact")
        if e.get("size") in _UNSIZED and e.get("status") in SIZED_EPIC_STATUSES:
            add(ek, f"epic {ek} not sized", "epic_unsized")
        if acceptance_criteria_known and e.get("has_ac") is False:
            add(ek, f"epic {ek} has no acceptance criteria", "epic_no_acceptance_criteria")
        n = (rows.get(ek) or {}).get("unassigned") or 0
        if n:
            add(ek, f"epic {ek}: {_plural(n, 'open issue')} with no owner", "epic_unassigned_issues")
    return out


def late_large_epics(feature, epics, dev_left, exclude=()):
    """Red ``late_large_epic`` findings (release-health 7e): an XL epic with ``dev_left``
    ≤ 2 development sprints left, or an L epic with ≤ 1. Size is the epic's T-shirt size
    (``size``, customfield_10795). Epics already done (law 07) are not at risk, nor the
    ``exclude`` keys (epics out of this release's scope, such as ones targeting another release)."""
    if dev_left is None:
        return []
    records, _ = _epics_of(feature["key"], epics)
    out, exclude = [], set(exclude or ())
    for e in records:
        if not _known_record(e) or e.get("status") in DONE_STATUSES_EPICS or e.get("key") in exclude:
            continue
        size = str(e.get("size") or "").strip().upper()
        if (size == "XL" and dev_left <= 2) or (size == "L" and dev_left <= 1):
            out.append(dict(_finding(feature["key"], feature_owner(feature),
                                     f"{size} epic {e['key']} with {_sprints_left(dev_left)}", "late_large_epic"),
                            epic=e["key"]))
    return out


def no_epics_in_development(feature, epics, dev_left):
    """Red ``no_epics_in_development`` finding (release-health 7a "Unplanned"): a feature
    with no epics while at least one development sprint remains. Not checked when the
    epics are not known or the feature is finished."""
    if dev_left is None or dev_left < 1 or feature.get("status") in FEATURE_DONE_STATUSES:
        return []
    records, known = _epics_of(feature["key"], epics)
    if not known or records:
        return []
    return [_finding(feature["key"], feature_owner(feature), f"no epics with {_sprints_left(dev_left)}",
                     "no_epics_in_development")]


def _stories_cover_epics(progress):
    """Deterministic stand-in for release-health's epic reassessment (analysis step 4):
    the feature has epics and every one has a story or task (a bug or a spike alone is not
    planned delivery work). (The skill also judges that the stories cover each epic's description,
    which needs reading the text.)"""
    rows = (progress or {}).get("epics") or []
    return bool(rows) and all(r.get("delivery_issues") for r in rows)


NOT_READ_COVERAGE = "refinement coverage (epic issues not read)"


def refinement_coverage(features, progress_by_key, after_refinement_sprint, spikes=None):
    """Release-level ``(colour, label)`` for refinement coverage (release-health 7e).

    Refined, as release-health defines it: the feature's refinement spike is Closed, or
    it has none and is refined via its epics (``spikes.json``: not New / Refinement,
    and a refinement spike on an epic or every epic past Planning; failing that, every
    epic has a story or task in ``progress_by_key``, the deterministic part of the skill's
    reassessment). Over the given ``features`` (``features.json`` or its list):

    - red "systematic refinement gap" when (no refinement spike - refined via epics) /
      features > 0.5;
    - yellow when (Closed spike + refined via epics) / features < 75%;
    - grey before the refinement sprint is over, with no features, or ``spikes`` None; grey
      :data:`NOT_READ_COVERAGE` when a feature needs the story/task evidence and its epics'
      issues were not read (its ``progress_by_key`` value is None: unknown, never a confirmed gap).
    """
    feats = features.get("features") if isinstance(features, dict) else features
    feats = [f for f in feats or [] if isinstance(f, dict)]
    if not after_refinement_sprint:
        return "grey", "refinement sprint not over"
    if not feats:
        return "grey", "no features"
    if not isinstance(spikes, dict):
        return "grey", "refinement spikes not fetched"
    spike_map = spikes.get("spike_map") or {}
    progress_by_key = progress_by_key or {}
    missing = closed = via_epics = unread = 0
    for f in feats:
        s = spike_map.get(f.get("key")) or {"spike_missing": True, "spike_status": "Missing"}
        pre_refined = s.get("feature_pre_refined", f.get("status") in ("New", "Refinement"))
        closed += s.get("spike_status") == "Closed"
        if s.get("spike_missing"):
            missing += 1
            if not pre_refined and not (s.get("spike_on_epic") or s.get("epics_appear_refined")) \
                    and f.get("key") in progress_by_key and progress_by_key[f.get("key")] is None:
                unread += 1  # needs the story/task evidence, and its epics' issues were not read
                continue
            via_epics += (not pre_refined and bool(s.get("spike_on_epic") or s.get("epics_appear_refined")
                                                   or _stories_cover_epics(progress_by_key.get(f.get("key")))))
    if unread:  # unknown, never a confirmed gap
        return "grey", NOT_READ_COVERAGE
    total = len(feats)
    refined = closed + via_epics
    if (missing - via_epics) / total > 0.5:
        return "red", (f"systematic refinement gap: {missing - via_epics} of {total} features have no "
                       "refinement spike and no refined epics")
    coverage = refined / total
    if coverage < 0.75 and not math.isclose(coverage, 0.75):
        return "yellow", f"refinement coverage below 75%: {refined} of {total} features refined"
    return "green", f"{refined} of {total} features refined"


def scope_vs_capacity(scope_sp, capacity_sp):
    """Release-level ``(colour, label)``: red when remaining scope SP exceeds capacity SP."""
    if scope_sp is None or capacity_sp is None:
        return "grey", "capacity not known"
    if scope_sp > capacity_sp:
        return "red", f"scope {scope_sp} SP over capacity {capacity_sp} SP"
    return "green", f"scope {scope_sp} SP within capacity {capacity_sp} SP"


def _group_counts(results, groups, keep, other="with other gaps"):
    """``[(n, text)]``: features with a finding in each group, and features with other
    findings passing ``keep`` (``other``)."""
    out, grouped = [], set()
    for checks, text in groups:
        grouped |= set(checks)
        n = sum(1 for r in results if any(f.get("check") in checks for f in r.get("findings") or ()))
        if n:
            out.append((n, text))
    rest = sum(1 for r in results
               if any(keep(f) and f.get("check") not in grouped for f in r.get("findings") or ()))
    if rest:
        out.append((rest, other))
    return out


def _count_text(counts, total):
    parts = []
    for i, (n, text) in enumerate(counts):
        parts.append(f"{n} of {_plural(total, 'feature')} {text}" if i == 0 else f"{_plural(n, 'feature')} {text}")
    return parts


def red_feature_count(feature_results):
    """How many of ``feature_results`` have a red finding."""
    return sum(any(finding_colour(f) == "red" for f in r.get("findings") or ()) for r in feature_results)


def red_feature_threshold(total):
    """Red features that make the release red: a third of the features in play (5 of 14; 1 of 3 or fewer)."""
    return max(1, math.ceil(total / 3))


def release_colour(feature_results, release_checks=(), not_run=(), other="with other gaps"):
    """The release's colour: ``("red" | "yellow" | "green", reason)``.

    ``feature_results``: ``[{"key", "in_focus", "findings"}]`` (``in_focus`` defaults to
    True; features out of focus do not count). ``release_checks``: release-level
    ``(colour, label)`` pairs (``scope_vs_capacity``, ``refinement_coverage``); grey and
    green ones change nothing. ``not_run``: names of checks that could not run.

    Red when a release check is red (scope over capacity: the open work against what the team
    can do in the time left) or when at least :func:`red_feature_threshold` of the in-focus
    features have a red finding (``RED_CHECKS``: behind schedule, 0% done late, not finished at
    pencils down, blocked, no refinement spike, refinement overdue, no SME, no epics during
    development, below the cut line, late large epic, no contributors); its reason also names
    checks that did not run. One or two red features alone make it yellow, as do yellow findings
    or a check that did not run (one blocked feature doesn't put the whole release at risk,
    2026-12-18); else green. The reason says what is wrong without feature keys, e.g. "2 of 9
    features behind schedule, 1 feature blocked", counted out of the in-focus features. ``other``
    names the yellow findings no group covers.
    """
    focus = [r for r in feature_results or () if isinstance(r, dict) and r.get("in_focus", True)]
    total = len(focus)
    checks = [(c, label) for c, label in release_checks or ()]
    red = _count_text(_group_counts(focus, _RED_GROUPS, lambda f: False), total)
    many = red_feature_count(focus) >= red_feature_threshold(total)
    red_checks = [label for c, label in checks if c == "red"]
    if red_checks or (red and many):  # red stays red, and still says what was not checked
        red += red_checks
        return "red", ", ".join(red + ([f"not checked: {', '.join(not_run)}"] if not_run else []))
    yellow = red + _count_text(_group_counts(focus, _YELLOW_GROUPS, lambda f: finding_colour(f) == "yellow", other),
                               total)
    yellow += [label for c, label in checks if c == "yellow"]
    if not_run:
        yellow.append(f"not checked: {', '.join(not_run)}")
    if yellow:
        return "yellow", ", ".join(yellow)
    return "green", f"all {_plural(total, 'feature')} on track" if total else "no features in focus"
