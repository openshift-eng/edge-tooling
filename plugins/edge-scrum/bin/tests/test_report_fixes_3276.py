"""Regression tests for two weekly report bugs seen on 2026-11-26 (OCPEDGE-3276).

1. A release section was left out with "a release milestone could not be placed on a
   sprint": Product Pages renamed the branch-cut milestone "Master Branch Open for <X.Y>"
   to "Main Branch Open for <X.Y>", and only the old name matched.
2. The final-week split put Code Review and POST issues under "other status".

Also: an OCPBUGS blocker in Release Pending (done for the team) was still a blocker.

All keys, names, sprints and dates are synthetic (public repository).
"""

import datetime as dt
import importlib
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import chai_report as cr  # noqa: E402
import scrum_context as sc  # noqa: E402
import _scrum_rules as rules  # noqa: E402
from _jira_transforms import DONE_STATUSES_SPRINT, extract_blocked_by  # noqa: E402

transform_sprint_issues = importlib.import_module("transform-sprint-issues")

START = dt.date(2030, 1, 7)  # Test Sprint 10 starts; 3-week sprints


def sprint(n, state):
    s = START + dt.timedelta(weeks=3 * (n - 10))
    return {"id": str(500 + n), "name": f"Test Sprint {n}", "state": state, "originBoardId": 1000,
            "start_date": f"{s.isoformat()}T13:00:00.000Z",
            "end_date": f"{(s + dt.timedelta(weeks=3)).isoformat()}T13:00:00.000Z"}


def board(active=14):
    return [sprint(n, "closed" if n < active else "active" if n == active else "future") for n in range(10, 17)]


def day(n, offset=0):
    return (START + dt.timedelta(weeks=3 * (n - 10), days=offset)).isoformat()


# 9.2: development opens with Test Sprint 11, pencils down at the end of 13, branch cut on the
# day Test Sprint 14 ends (a sprint boundary: it belongs to the sprint ending that day).
SCHEDULE_92 = [{"name": "9.2 Development Branch opens", "date_start": day(11), "date_finish": day(11)},
               {"name": "Pencils Down / Stabilization Gate for OCP 9.2", "date_start": day(14, 4),
                "date_finish": day(14, 4)},
               {"name": "Main Branch Open for 9.3", "date_start": day(15), "date_finish": day(15)}]


def window(schedule, today=None, release="9.2", extra=None):
    schedules = {release: schedule, **(extra or {})}
    return sc.build_context({"today": today or day(14, 3), "board_id": 1000, "sprints": board(),
                             "schedules": schedules, "release": release})["release"]


class MainBranchOpenTest(unittest.TestCase):
    def test_the_new_name_places_the_branch_cut(self):
        w = window(SCHEDULE_92)
        self.assertEqual("Test Sprint 14", w["branch_cut_sprint"]["name"])  # the sprint ending that day
        self.assertEqual("9.3", w["milestones"]["next_release"])
        self.assertEqual("pre-branch-cut", w["phase"])

    def test_the_section_is_shown_on_both_sides_of_the_week(self):
        for today in (day(14, 0), day(14, 3)):
            w = window(SCHEDULE_92, today)
            ctx = {"release_in_progress": [{"release": "9.2", "phase": w["phase"]}]}
            sections, missing = cr.select_sections(ctx, [w])
            self.assertEqual(["9.2"], [s["release"] for s in sections], today)
            self.assertEqual([], missing)

    def test_the_old_name_still_matches(self):
        old = [dict(m, name="Master Branch Open for 9.3") if m["name"].startswith("Main") else m for m in SCHEDULE_92]
        self.assertEqual("Test Sprint 14", window(old)["branch_cut_sprint"]["name"])

    def test_the_previous_release_places_the_next_refinement_sprint_by_either_name(self):
        for name in ("Main Branch Open for 9.3", "Master Branch Open for 9.3"):
            prev = [dict(m, name=name) if "Branch Open" in m["name"] else m for m in SCHEDULE_92]
            w = window([], release="9.3", extra={"9.2": prev})
            self.assertEqual("Test Sprint 15", w["refinement_sprint"]["name"], name)

    def test_a_missing_branch_cut_names_the_milestone(self):
        schedule = [m for m in SCHEDULE_92 if "Branch Open" not in m["name"]]
        w = window(schedule)
        ctx = {"release_in_progress": [{"release": "9.2", "phase": w["phase"]}]}
        sections, missing = cr.select_sections(ctx, [w])
        self.assertEqual([], sections)
        self.assertEqual([{"what": "9.2 release section", "why": 'the branch-cut milestone ("Main Branch Open for '
                                                                 '<next release>") is not in the 9.2 Product Pages '
                                                                 'schedule'}], missing)


class StatusStageTest(unittest.TestCase):
    def issue(self, status, sp):
        return {"key": f"TEST-{status}", "status": status, "sp": sp}

    def test_every_workflow_status_has_a_stage(self):
        statuses = {"To Do": 1, "In Progress": 2, "Code Review": 3, "Review": 1, "New": 1, "ASSIGNED": 1,
                    "POST": 2, "MODIFIED": 1, "ON_QA": 0}
        out = cr._still_open([self.issue(s, sp) for s, sp in statuses.items()])
        self.assertEqual((5, 7), (out["review_issues"], out["review_sp"]))  # Code Review, Review, POST, MODIFIED, ON_QA
        self.assertEqual((4, 5), (out["work_issues"], out["work_sp"]))  # To Do, In Progress, New, ASSIGNED
        self.assertEqual((0, 0), (out["other_issues"], out["other_sp"]))

    def test_release_pending_is_done(self):
        self.assertIn("Release Pending", DONE_STATUSES_SPRINT)

    def test_an_ocpbugs_blocker_in_release_pending_is_done(self):
        def link(key, status):
            return {"type": {"inward": "is blocked by"},
                    "inward_issue": {"key": key, "status": {"name": status}}}
        issue = {"issuelinks": [link("OCPBUGS-1", "Release Pending"), link("TEST-2", "Release Pending"),
                                link("OCPBUGS-3", "POST"), link("OCPBUGS-4", "Verified")]}
        self.assertEqual(["TEST-2", "OCPBUGS-3"], extract_blocked_by(issue))
        self.assertEqual(["OCPBUGS-1", "TEST-2", "OCPBUGS-3"], extract_blocked_by(issue, {"Verified"}))


class SprintChangeMondayTest(unittest.TestCase):
    """Sprint-change Monday: the ending sprint until it is closed on the board (whenever the
    Scrum Master closes it), then the new sprint's capacity check the next Monday."""

    def ctx(self, today, closed_on=None, ending_first=True):
        rows = board(active=14)
        if closed_on:  # Test Sprint 14 closed, 15 started
            rows = [dict(r, state="closed", complete_date=f"{closed_on}T15:00:00.000Z") if r["name"] == "Test Sprint 14"
                    else dict(r, state="active") if r["name"] == "Test Sprint 15" else r for r in rows]
        data = {"today": today, "board_id": 1000, "sprints": rows}
        if ending_first:
            data["report_ending_sprint"] = True
        return sc.build_context(data)["current_sprint"]

    def test_the_ending_sprint_is_reported_until_it_is_closed_then_week_2_runs_capacity(self):
        monday = self.ctx(day(15))  # Test Sprint 14 ends today and is still active
        self.assertEqual("Test Sprint 14", monday["name"])
        self.assertTrue(cr.final_week(monday))
        self.assertEqual("mid-sprint", cr.weekly_sprint_mode(monday))  # its final figures
        week2 = self.ctx(day(15, 7), closed_on=day(15))  # closed that Monday afternoon
        self.assertEqual(("Test Sprint 15", 2), (week2["name"], week2["week"]))
        self.assertEqual("capacity", cr.weekly_sprint_mode(week2))  # the new sprint's capacity check

    def test_week_2_is_mid_sprint_when_the_old_sprint_closed_before_the_new_one_began(self):
        week2 = self.ctx(day(15, 7), closed_on=day(14, 18))  # closed the Friday before
        self.assertEqual("mid-sprint", cr.weekly_sprint_mode(week2))

    def test_scrum_context_still_moves_to_the_new_sprint_on_its_first_day(self):
        self.assertEqual("Test Sprint 15", self.ctx(day(15), ending_first=False)["name"])


class NoEpicForBugsTest(unittest.TestCase):
    """Law 02: Stories and Tasks need a parent epic; a bug never has one, in any project, and CVE
    trackers (Vulnerability, Weakness) count as bugs; a spike may or may not (2026-12-02)."""

    def issue(self, key, type_, raw=None):
        return {"key": key, "type": type_, "issue_type_name": raw or type_, "sp": 1, "epic_key": "No Epic",
                "assignee_display": "Alex Example"}

    def test_only_work_items_need_an_epic(self):
        issues = [self.issue("OCPBUGS-1", "Bug"), self.issue("OCPEDGE-2", "Bug"), self.issue("USHIFT-3", "Bug"),
                  self.issue("OCPBUGS-4", "Task", "Vulnerability"), self.issue("OCPBUGS-5", "Task", "Weakness"),
                  self.issue("OCPEDGE-6", "Story"), self.issue("OCPEDGE-7", "Spike"), self.issue("USHIFT-8", "Task")]
        flagged = [f["key"] for f in rules.sprint_findings(issues, "capacity") if f["check"] == "no_epic"]
        self.assertEqual(["OCPEDGE-6", "USHIFT-8"], flagged)  # the spike OCPEDGE-7 is not flagged

    def test_sub_tasks_need_no_epic_and_closed_tickets_are_not_listed(self):
        # 2026-12-24 weekly: "Set the parent epic" on sub-tasks (their parent is a story) and "Add story
        # points" on closed tickets (USHIFT-7714, OCPEDGE-3323): nothing anyone could act on at planning.
        sub = self.issue("USHIFT-7600", "Task", "Sub-task")
        self.assertEqual([], [f["check"] for f in rules.sprint_findings([sub], "capacity")])
        self.assertEqual(["unpointed"], [f["check"] for f in rules.sprint_findings([dict(sub, sp=0)], "capacity")])
        for status in ("Closed", "Done", "Verified"):
            done = dict(self.issue("OCPEDGE-3323", "Story"), sp=0, status=status)
            self.assertEqual([], rules.sprint_findings([done], "capacity"), status)
        still_open = dict(self.issue("OCPEDGE-3324", "Story"), sp=0, status="In Progress")
        self.assertEqual(["unpointed", "no_epic"], [f["check"] for f in rules.sprint_findings([still_open], "capacity")])

    def test_bugs_and_spikes_are_still_checked_for_points(self):
        for item in (self.issue("OCPBUGS-1", "Bug"), self.issue("OCPEDGE-7", "Spike")):
            self.assertEqual(["unpointed"], [f["check"] for f in rules.sprint_findings([dict(item, sp=0)], "capacity")])

    def test_the_transform_keeps_the_jira_type_name(self):
        raw = {"key": "OCPBUGS-4", "summary": "CVE tracker", "issue_type": {"name": "Vulnerability"},
               "status": {"name": "New"}, "created": "2030-01-01", "updated": "2030-01-02"}
        out = transform_sprint_issues.transform_issue(raw, "2030-01-08")
        self.assertEqual(("Task", "Vulnerability"), (out["type"], out["issue_type_name"]))
        self.assertTrue(rules.needs_no_epic(out))


if __name__ == "__main__":
    unittest.main()
