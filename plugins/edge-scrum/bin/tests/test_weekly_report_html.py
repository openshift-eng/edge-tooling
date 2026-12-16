"""The weekly report's HTML file (OCPEDGE-3276): everyone's items, filterable by name.

The chain sweep in test_weekly_report_files.py checks that every issue the Slack report
names is in the file, for every chain scenario. These tests cover the file itself: its
rows, cards for each stage, the parts, actions and escaping. All data is synthetic.
"""

import os
import re
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import chai_report as cr  # noqa: E402
import weekly_report_html as wh  # noqa: E402


def report(findings, team_actions=(), left_out=()):
    return {"findings": list(findings), "team_actions": list(team_actions), "left_out": list(left_out)}


def part(page, pid):
    return re.search(rf'<section class="part [^"]*" id="{pid}".*?</section>\n', page, re.S).group(0)


CAPACITY = {"sprint": "Test Sprint 11", "week": 1, "mode": "capacity", "committed_sp": 30, "issues": 4, "ready": 2,
            "capacity": {"capacity_sp": 21.6, "label": "velocity 24 × availability 0.90"}}
MID = {"sprint": "Test Sprint 11", "week": 2, "mode": "mid-sprint", "committed_sp": 8,
       "burndown": {"done_sp": 5, "total_sp": 8, "expected_done_sp": 3.3, "status": "On Track"}}
FINAL = dict(MID, week=3, final_week=True, still_open={"open_issues": 2, "open_sp": 3, "review_issues": 0,
                                                        "review_sp": 0, "work_issues": 2, "work_sp": 3})
REFINEMENT = {"kind": cr.REFINEMENT, "release": "9.2", "phase": "refinement", "checked": 5, "clean": 2}
RELEASE = {"kind": cr.RELEASE_HEALTH, "release": "9.1", "phase": "development", "scope_sp": 8, "capacity_sp": 21,
           "checked": 3, "clean": 0}
EPICS = {"kind": cr.EPIC_FIELDS, "epics_checked": 10, "flagged": 8}


class RowsTest(unittest.TestCase):
    def test_one_row_per_person_section_and_issue_with_its_problems_and_actions(self):
        findings = [{"section": "Sprint health", "owner": "Alex Example", "key": "TEST-2", "labels": ["unpointed"]},
                    {"section": "Sprint health", "owner": "Alex Example", "key": "TEST-2", "labels": ["no epic"]},
                    {"section": "Epic fields", "owner": None, "key": "TEST-102", "labels": ["no QA Contact", "no assignee"]}]
        issues = {"TEST-2": {"summary": "Write the plan", "type": "Story"}}
        rows = wh.rows(report(findings), issues)
        self.assertEqual(rows, [
            {"person": "Alex Example", "key": "TEST-2", "summary": "Write the plan", "type": "Story",
             "section": "Sprint health", "problem": "unpointed; no epic", "action": "Add story points; Set the parent epic"},
            {"person": "No owner", "key": "TEST-102", "summary": "", "type": "", "section": "Epic fields",
             "problem": "no QA Contact; no assignee", "action": "Set the QA Contact; Assign the epic"}])

    def test_actions_by_label(self):
        self.assertEqual(wh.action("test plan spike missing"), "Create the test plan spike")
        self.assertEqual(wh.action(cr.DRIFT_LABEL), "Retarget, split or keep")
        self.assertEqual(wh.action("blocked by OCPBUGS-1"), "Resolve or re-plan the blocker")
        self.assertEqual(wh.action("epic EPIC-12 has no owner"), "Assign the epic")
        self.assertEqual(wh.action("feature in backlog"), "Check the parent feature")
        self.assertEqual(wh.action("no QA Contact, feature has none"), "Set the QA Contact")
        self.assertEqual(wh.action("behind schedule: 0% done vs 25% expected"), "Re-plan or re-scope the feature")
        self.assertEqual(wh.action("3 development sprints left, 20% done (50% expected by now): behind schedule; close"),
                         "Close finished issues, then re-plan or re-scope the feature")
        self.assertEqual(wh.action("empty epic EPIC-12"), "Add the epic's stories")
        self.assertEqual(wh.action("something new"), "Fix it in Jira")


class CardsTest(unittest.TestCase):
    def labels(self, sprint=None, sections=(), epics=None):
        return [(c["label"], c["big"]) for c in wh.cards(sprint, list(sections), epics)]

    def test_each_stage_has_its_cards(self):
        self.assertEqual(self.labels(CAPACITY), [("Test Sprint 11 capacity", "30 SP / 21.6 SP"),
                                                 ("Sprint issues ready", "2 of 4")])
        self.assertEqual(self.labels(MID), [("Test Sprint 11 burndown", "5 of 8 SP done")])
        self.assertEqual(self.labels(FINAL), [("Test Sprint 11 burndown", "5 of 8 SP done"),
                                              ("Still open in the final week", "2 (3 SP)")])
        self.assertEqual(self.labels(sections=[REFINEMENT, RELEASE], epics=EPICS),
                         [("9.2 refinement", "2 of 5"), ("9.1 release health", "8 SP / 21 SP"), ("Epic fields", "8 of 10")])

    def test_over_capacity_and_behind_are_marked(self):
        cards = wh.cards(CAPACITY, [], None)
        self.assertTrue(cards[0]["warn"])
        self.assertIn("8.4 SP over", cards[0]["note"])
        self.assertFalse(wh.cards(MID, [], None)[0]["warn"])  # on track

    def test_a_capacity_not_measured_is_said(self):
        sprint = dict(CAPACITY, capacity={"capacity_sp": None})
        self.assertEqual(wh.cards(sprint, [], None)[0]["big"], "30 SP committed")


class PageTest(unittest.TestCase):
    def page(self, findings, **kw):
        return wh.render(report(findings, **kw), CAPACITY, [REFINEMENT], EPICS, {}, "2030-01-28")

    def test_the_page_says_sprint_health_lists_only_tickets_to_act_on_now(self):
        self.assertIn("is in the sprint-end check-in, posted the weekday before Sprint Planning.", self.page([]))

    def test_a_self_contained_page_with_each_part_holding_its_own_items(self):
        findings = [{"section": "Sprint health", "owner": "Alex Example", "key": "TEST-2", "labels": ["unpointed"]},
                    {"section": "9.2 refinement", "owner": "Quinn Quality", "key": "FEAT-1",
                     "labels": ["test plan spike missing"]}]
        page = self.page(findings, team_actions=[{"section": "9.2 refinement", "text": "Assign SMEs to 1 feature",
                                                  "owner": "Sam Scrum", "keys": ["FEAT-2"]}],
                         left_out=[{"what": "flagged signal", "why": "rejected"}])
        self.assertTrue(page.startswith("<!doctype html>"))
        self.assertNotRegex(page, r"<script[^>]+src=|<link[^>]+href=")  # nothing loaded from outside
        self.assertIn("prefers-color-scheme: dark", page)
        self.assertIn('<option value="Alex Example">Alex Example</option><option value="Quinn Quality">Quinn Quality'
                      '</option><option value="Sam Scrum">Sam Scrum</option>', page)
        self.assertIn('<a href="https://redhat.atlassian.net/browse/FEAT-2">FEAT-2</a>', page)
        self.assertIn("Left out: flagged signal: rejected", page)
        sprint, features = part(page, "sprint"), part(page, "features")
        self.assertIn('data-person="Alex Example" data-key="TEST-2"', sprint)
        self.assertNotIn("FEAT-1", sprint)
        self.assertIn('data-person="Quinn Quality" data-key="FEAT-1"', features)
        self.assertIn('<span class="pill">9.2 refinement</span>', features)
        self.assertIn("9.2 refinement</div><div", features)  # its card is under Features, not Sprint health

    def test_jira_text_cannot_inject_markup(self):
        findings = [{"section": "Sprint health", "owner": "<b>Mallory</b>", "key": "TEST-9", "labels": ["unpointed"]}]
        page = wh.render(report(findings), CAPACITY, [], None,
                         {"TEST-9": {"summary": "<!--<script>x</script><script>alert(1)</script>", "type": "Story"}},
                         "2030-01-28")
        body = page.split("</style>", 1)[1].split("<script>", 1)[0]
        self.assertNotIn("<script", body)
        self.assertNotIn("<!--", body)
        self.assertIn('<option value="&lt;b&gt;Mallory&lt;/b&gt;">&lt;b&gt;Mallory&lt;/b&gt;</option>', page)
        self.assertIn("&lt;!--&lt;script&gt;x&lt;/script&gt;", body)

    def test_sprint_health_shows_its_colour_why_velocity_and_availability(self):
        sprint = dict(MID, velocity=24, availability=0.85, burndown=dict(MID["burndown"], projected_finish="on time"),
                      risks=[{"severity": cr.RED, "text": "2 sprint issue(s) blocked"}])
        text = part(wh.render(report([]), sprint, [], None, {}, "2030-01-28"), "sprint")
        self.assertIn("🔴 Sprint 11: 2 tickets blocked", text)
        for big in ("24 SP", "85%", "on time"):
            self.assertIn(f'">{big}</div>', text)
        self.assertIn("after absences; mid-sprint, the burndown is not adjusted", text)

if __name__ == "__main__":
    unittest.main()
