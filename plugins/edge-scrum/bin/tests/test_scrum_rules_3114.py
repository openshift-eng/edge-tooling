"""OCPEDGE-3114 release checks in _scrum_rules (progress, schedule tiers, shared
classification) and their agreement with run-checks.py on the same data.

All keys, names, sprints and releases are synthetic (public repository).
"""

import copy
import os
import sys
import unittest
from importlib import import_module
from typing import ClassVar

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import _scrum_rules as rules  # noqa: E402
import weekly_report_files as wr  # noqa: E402

rc = import_module("run-checks")

FEAT = "OCPSTRAT-100"


def _feature(key=FEAT, status="In Progress", priority="Major", sme="Sam SME", target="openshift-5.1", **kw):
    return {"key": key, "summary": f"Feature {key}", "type": "Feature", "status": status, "priority": priority,
            "sme": sme, "qa_contact": "Quinn QA", "docs_approver": "Dee Docs", "size": "M", "labels": [],
            "target_versions": [target] if target else [], "fix_versions": [], **kw}


def _epic(key, feature=FEAT, status="In Progress", size="M", qa="Quinn QA", assignee="Erin Epic",
          targets=None, has_ac=True):
    return {"key": key, "summary": f"Epic {key}", "description": "", "status": status, "feature_key": feature,
            "assignee": assignee, "qa_contact": qa, "size": size, "has_ac": has_ac,
            "target_versions": targets or [], "fix_versions": [], "updated": None}


def _epics(*records):
    f2e = {}
    for e in records:
        f2e.setdefault(e["feature_key"], []).append(e["key"])
    return {"epic_keys": [e["key"] for e in records], "feature_to_epics": f2e, "epics": list(records)}


def _story(key, epic, status="To Do", sp=3, assignee="alex@example.com", display="Alex Dev", itype="Story",
           priority="Major", labels=None, blocked_by=None, updated=None, sprints=None):
    return {"key": key, "summary": f"Story {key}", "type": itype, "status": status, "assignee": assignee,
            "assignee_display": display if assignee else "Unassigned", "qa_contact": None,
            "qa_contact_display": "None", "sp": sp, "epic_key": epic, "flagged": False,
            "blocked_by": blocked_by or [], "stale": False, "labels": labels or [], "priority": priority,
            "updated": updated, "sprints": sprints or []}


def _stories(*records):
    return {"total_stories": len(records), "stories": list(records)}


class ProgressAndFitTest(unittest.TestCase):
    """2026-12-18 DM: OCPSTRAT-3546 read 12% done from a story closed as a Duplicate; a feature that
    can't fit the sprints left is flagged; one red feature of many leaves the release yellow."""

    def test_a_story_closed_as_not_done_is_no_progress(self):
        dup = dict(_story("OCPEDGE-1", "OCPEDGE-9", status="Closed", sp=3), resolution="Duplicate")
        stories = [dup, _story("OCPEDGE-2", "OCPEDGE-9", sp=21)]
        self.assertEqual(0.0, rules.done_pct(["OCPEDGE-9"], stories))
        self.assertEqual(12.5, rules.done_pct(["OCPEDGE-9"], [dict(dup, resolution="Done"), stories[1]]))

    def test_a_feature_that_cant_fit_the_sprints_left_is_flagged(self):
        epics = _epics(_epic("OCPEDGE-9"))
        stories = _stories(*[_story(f"OCPEDGE-{i}", "OCPEDGE-9", sp=5) for i in range(1, 9)])  # 40 SP, one person
        progress = rules.feature_progress(FEAT, epics, stories, release="5.1")
        flag = rules.may_not_fit(_feature(), progress, stories, {"alex@example.com": 8}, 4, "5.1")
        self.assertEqual(["may miss 5.1: 40 SP open, 1 person assigned, about 32 SP fit in 4 development sprints "
                          "left"], [x["label"] for x in flag])
        self.assertEqual([], rules.may_not_fit(_feature(), progress, stories, {"alex@example.com": 8}, 5, "5.1"))
        self.assertEqual([], rules.may_not_fit(_feature(), progress, stories, {"alex@example.com": None}, 1, "5.1"))

    def test_review_pass_23_cases(self):
        cr = import_module("chai_report")
        self.assertFalse(rules.qa_blank("[@unassigned_jira](mention:123)"))  # no QE needed, in mention form
        self.assertTrue(rules.qa_blank("[@None](mention:123)"))
        self.assertEqual([], cr._feature_risks("5.2", [{"key": "F-1", "check": "no_doc_contact"}]))
        # A spike needed this week (checklist only, no finding) keeps the release from green.
        features = {"features": [{"key": "F-1", "summary": "a", "status": "New", "priority": "Major"}]}
        view = cr.refinement_view({"release": "5.3", "phase": "refinement", "items": []}, features,
                                  spike_needed={"F-1"})
        self.assertEqual("yellow", view["colour"])
        info = {"release": "5.3", "phase": "refinement", "items": [{"key": "F-1", "check": "no_doc_contact",
                                                                    "label": "no Doc Contact"}]}
        self.assertEqual("yellow", cr.refinement_view(info, features, spike_needed={"F-1"})["colour"])  # info only
        res = [{"key": "F-1", "in_focus": True, "findings": []}]
        self.assertEqual("Yellow: no feature has a serious problem.\nNot checked: epics.",
                         cr.release_why("yellow", "refinement", res, [], ["epics"]))

    def test_the_why_sentence(self):
        cr = import_module("chai_report")
        res = [{"key": f"F-{i}", "in_focus": True, "findings": []} for i in range(8)]
        res.append({"key": "F-9", "in_focus": True, "findings": [{"check": "blocked_label"}]})
        self.assertEqual("Yellow: 1 feature with a serious problem, fewer than the 3 that would make it red (a third "
                         "of the 9 active features).\nThe open work fits the development sprints left.",
                         cr.release_why("yellow", "development", res, [rules.scope_vs_capacity(10, 50)], []))
        self.assertIn("Scope vs capacity (velocity not available) was not checked",
                      cr.release_why("yellow", "development", res, [], ["scope vs capacity (velocity not available)"]))
        self.assertTrue(cr.release_why("red", "development", res, [rules.scope_vs_capacity(90, 50)], [])
                        .startswith("Red: the open work is more than the team can finish"))


class LabelCaseTest(unittest.TestCase):
    def test_a_lowercase_parked_or_blocked_label_is_a_block(self):
        # OCPBUGS-105357 carries "parked": the sprint health list missed it.
        issues = [{"key": "OCPBUGS-1", "status": "POST", "labels": ["parked"], "assignee_display": "Egli Hila"},
                  {"key": "OCPBUGS-2", "status": "POST", "labels": ["BLOCKED"], "assignee_display": "Egli Hila"}]
        found = rules.sprint_findings(issues, "mid-sprint")
        self.assertEqual([("OCPBUGS-1", "parked_label"), ("OCPBUGS-2", "blocked_label")],
                         [(f["key"], f["check"]) for f in found])


class JiraMentionNameTest(unittest.TestCase):
    """chai-bot's query_jira prints user fields as Jira mention markup; owners must be plain names,
    or the Slack CC line shows the markup and names the same person twice."""

    def test_user_fields_give_the_plain_name(self):
        transforms = import_module("_jira_transforms")
        markup = "[@Jeff Roche](mention:712020:eca54813)"
        self.assertEqual("Jeff Roche", transforms.extract_display_name(markup))
        self.assertEqual("Jeff Roche", rules.person(markup))
        self.assertEqual("Jeff Roche", rules.feature_owner(_feature(sme=markup)))
        self.assertEqual("Jane Doe", transforms.extract_display_name("Jane Doe"))
        self.assertEqual("Jeff Roche", transforms.extract_display_name({"displayName": markup}))
        self.assertIsNone(rules.person("None"))
        self.assertIsNone(rules.person("[@None](mention:712020:eca54813)"))  # a placeholder, whatever its markup
        self.assertIsNone(rules.feature_owner(_feature(sme="[@Unassigned](mention:1)")))


class TestFeatureProgress(unittest.TestCase):
    def test_sp_weighted_with_per_epic_rows(self):
        epics = _epics(_epic("OCPEDGE-1"), _epic("OCPEDGE-2"))
        stories = _stories(_story("OCPEDGE-11", "OCPEDGE-1", status="Closed", sp=6),
                           _story("OCPEDGE-12", "OCPEDGE-1", sp=2),
                           _story("OCPEDGE-21", "OCPEDGE-2", sp=0, assignee=None),
                           _story("OCPEDGE-22", "OCPEDGE-2", sp=4, labels=["Blocked"]),
                           _story("OCPEDGE-23", "OCPEDGE-2", sp=0, blocked_by=["OCPBUGS-9"]))
        p = rules.feature_progress(FEAT, epics, stories)
        self.assertAlmostEqual(p["done_pct"], 6 / (12 + 2 * 4) * 100)  # 2 open unpointed at the 4 SP average
        self.assertEqual((p["issues"], p["open"], p["unpointed"], p["remaining_sp"]), (5, 4, 2, 6))
        e1, e2 = p["epics"]
        self.assertEqual(e1["key"], "OCPEDGE-1")
        self.assertAlmostEqual(e1["done_pct"], 75.0)
        self.assertEqual((e2["issues"], e2["unpointed"], e2["blocked"], e2["unassigned"]), (3, 2, 2, 1))
        self.assertEqual(e2["done_pct"], 0)
        self.assertFalse(p["all_empty"])
        self.assertEqual(p["empty_epics"], [])
        self.assertEqual(p["in_scope"], ["OCPEDGE-1", "OCPEDGE-2"])

    def test_count_when_nothing_pointed_and_stories_list_accepted(self):
        epics = _epics(_epic("OCPEDGE-1"))
        stories = [_story("OCPEDGE-11", "OCPEDGE-1", status="Closed", sp=0), _story("OCPEDGE-12", "OCPEDGE-1", sp=0)]
        self.assertAlmostEqual(rules.feature_progress(FEAT, epics, stories)["done_pct"], 50.0)

    def test_empty_epic_listed(self):
        epics = _epics(_epic("OCPEDGE-1"), _epic("OCPEDGE-2"))
        p = rules.feature_progress(FEAT, epics, _stories(_story("OCPEDGE-11", "OCPEDGE-1")))
        self.assertEqual(p["empty_epics"], ["OCPEDGE-2"])
        self.assertTrue(p["epics"][1]["empty"])
        self.assertFalse(p["all_empty"])
        self.assertEqual(p["done_pct"], 0)

    def test_all_empty_counts_as_zero_done(self):
        p = rules.feature_progress(FEAT, _epics(_epic("OCPEDGE-1"), _epic("OCPEDGE-2")), _stories())
        self.assertTrue(p["all_empty"] and p["no_stories"])
        self.assertEqual(p["done_pct"], 0.0)
        self.assertEqual(p["empty_epics"], ["OCPEDGE-1", "OCPEDGE-2"])

    def test_no_epics_is_not_all_empty_and_no_pct(self):
        p = rules.feature_progress(FEAT, _epics(), _stories())
        self.assertFalse(p["all_empty"])
        self.assertIsNone(p["done_pct"])
        self.assertTrue(p["known"])
        self.assertFalse(rules.feature_progress(FEAT, None, None)["known"])

    def test_closed_epic_with_open_stories(self):
        epics = _epics(_epic("OCPEDGE-1", status="Closed"), _epic("OCPEDGE-2", status="Dev Complete"),
                       _epic("OCPEDGE-3", status="Closed"))
        stories = _stories(_story("OCPEDGE-11", "OCPEDGE-1"), _story("OCPEDGE-21", "OCPEDGE-2", status="Review"),
                           _story("OCPEDGE-31", "OCPEDGE-3", status="Closed"))
        rows = rules.feature_progress(FEAT, epics, stories)["epics"]
        self.assertEqual([r["closed_with_open"] for r in rows], [True, True, False])

    def test_vulnerability_children_are_not_delivery_work(self):
        vuln = dict(_story("OCPBUGS-7", "OCPEDGE-1", itype="Task"), issue_type_name="Vulnerability")
        task = dict(_story("OCPEDGE-8", "OCPEDGE-2", itype="Task"), issue_type_name="Task")
        rows = rules.feature_progress(FEAT, _epics(_epic("OCPEDGE-1"), _epic("OCPEDGE-2")), _stories(vuln, task))["epics"]
        self.assertEqual([0, 1], [r["delivery_issues"] for r in rows])

    def test_ocpbugs_release_pending_is_done(self):
        epics = _epics(_epic("OCPEDGE-1"))
        stories = _stories(_story("OCPBUGS-1", "OCPEDGE-1", status="Release Pending", itype="Bug"),
                           _story("OCPEDGE-12", "OCPEDGE-1", status="Release Pending"))
        p = rules.feature_progress(FEAT, epics, stories)
        self.assertAlmostEqual(p["done_pct"], 50.0)
        self.assertEqual(p["open"], 1)

    def test_excluded_epics_leave_scope_but_count_toward_done(self):
        epics = _epics(_epic("OCPEDGE-1", status="Testing"), _epic("OCPEDGE-2", targets=["openshift-5.2"]),
                       _epic("OCPEDGE-3"))
        stories = _stories(_story("OCPEDGE-11", "OCPEDGE-1", status="Closed", sp=5),
                           _story("OCPEDGE-21", "OCPEDGE-2", sp=5), _story("OCPEDGE-31", "OCPEDGE-3", sp=5))
        p = rules.feature_progress(FEAT, epics, stories, release="5.1")
        self.assertEqual(p["in_scope"], ["OCPEDGE-3"])
        self.assertEqual(p["excluded"], [{"key": "OCPEDGE-1", "why": "epic is Testing"},
                                         {"key": "OCPEDGE-2", "why": "epic targets openshift-5.2"}])
        self.assertEqual(p["remaining_sp"], 5)
        self.assertAlmostEqual(p["done_pct"], 5 / 15 * 100)


class TestScheduleTier(unittest.TestCase):
    def test_none_inputs_are_grey(self):
        for args in ((None, 50, 3, 6, 3), (10, None, 3, 6, 3), (10, 50, None, 6, 3), (10, 50, 3, None, 3),
                     (10, 50, 3, 6, None)):
            self.assertEqual(rules.schedule_tier(*args), ("grey", "schedule not known"), args)

    def test_zero_done_tiers_apply_in_every_phase(self):
        self.assertEqual(rules.schedule_tier(0, 60, 2, 6, 4), ("red", "2 development sprints left, 0% done: late; " + rules.CLOSE_STALE_HINT))
        self.assertEqual(rules.schedule_tier(0, 90, 1, 6, 5), ("red", "1 development sprint left, 0% done: late; " + rules.CLOSE_STALE_HINT))
        self.assertEqual(rules.schedule_tier(0, 20, 4, 6, 2), ("yellow", "4 development sprints left, 0% done: at risk; " + rules.CLOSE_STALE_HINT))
        # Even inside the early grace (dev_done < dev_total / 3).
        self.assertEqual(rules.schedule_tier(0, 10, 4, 12, 1)[0], "yellow")
        self.assertEqual(rules.schedule_tier(0, 10, 2, 12, 1)[0], "red")
        # 0% with 5 left: no 0% tier; grace or behind.
        self.assertEqual(rules.schedule_tier(0, 0, 5, 6, 1), ("grey", "5 development sprints left, 0% done: too early to judge"))

    def test_almost_zero_is_not_zero(self):
        # Compared unrounded: 0.3% done is not "0% done".
        self.assertEqual(rules.schedule_tier(0.3, 60, 2, 6, 4)[0], "red")
        self.assertTrue(rules.schedule_tier(0.3, 60, 2, 6, 4)[1].endswith("behind schedule; " + rules.CLOSE_STALE_HINT))

    def test_grace_boundary(self):
        # dev_total 6 → grace while dev_done < 2.
        self.assertEqual(rules.schedule_tier(5, 17, 5, 6, 1), ("grey", "5 development sprints left, 5% done: too early to judge"))
        self.assertEqual(rules.schedule_tier(5, 33, 4, 6, 2)[0], "red")
        # dev_total 7 → 7/3 = 2.33: dev_done 2 still early, 3 not.
        self.assertEqual(rules.schedule_tier(5, 29, 5, 7, 2)[0], "grey")
        self.assertEqual(rules.schedule_tier(5, 43, 4, 7, 3)[0], "red")

    def test_on_track_slightly_behind_behind(self):
        self.assertEqual(rules.schedule_tier(60, 50, 3, 6, 3), ("green", "3 development sprints left, 60% done (50% expected by now): on track"))
        self.assertEqual(rules.schedule_tier(40, 50, 3, 6, 3),
                         ("yellow", "3 development sprints left, 40% done (50% expected by now): slightly behind; "
                          + rules.CLOSE_STALE_HINT))
        self.assertEqual(rules.schedule_tier(30, 50, 3, 6, 3),
                         ("red", "3 development sprints left, 30% done (50% expected by now): behind schedule; "
                          + rules.CLOSE_STALE_HINT))

    def test_exact_ties(self):
        self.assertEqual(rules.schedule_tier(50, 50, 3, 6, 3)[0], "green")
        # 37.5 = 75% of 50 exactly: slightly behind, not behind.
        self.assertEqual(rules.schedule_tier(37.5, 50, 3, 6, 3)[0], "yellow")
        # Floating point a hair below the threshold is still a tie.
        exp = rules.expected_pct(10, 16, 13, exact=True)  # 2 of 6 = 33.33...%
        self.assertEqual(rules.schedule_tier(exp * 0.75 - 1e-12, exp, 3, 6, 3)[0], "yellow")
        self.assertEqual(rules.schedule_tier(exp - 1e-12, exp, 3, 6, 3)[0], "green")

    def test_round_only_for_labels(self):
        # 37.4 < 37.5 (75% of 50): red, though both round to 37 / 38.
        colour, label = rules.schedule_tier(37.4, 50, 3, 6, 3)
        self.assertEqual((colour, label), ("red", "3 development sprints left, 37% done (50% expected by now): behind schedule; "
                                             + rules.CLOSE_STALE_HINT))


class TestScheduleFindings(unittest.TestCase):
    def test_check_ids(self):
        f = _feature()
        p = {"done_pct": 0}
        self.assertEqual(rules.schedule_findings(f, p, 70, 2, 6, 4)[0]["check"], "zero_done_late")
        self.assertEqual(rules.schedule_findings(f, p, 30, 4, 6, 2)[0]["check"], "zero_done_at_risk")
        self.assertEqual(rules.schedule_findings(f, {"done_pct": 40}, 50, 3, 6, 3)[0]["check"], "slightly_behind")
        found = rules.schedule_findings(f, {"done_pct": 20}, 50, 3, 6, 3)
        self.assertEqual(found, [{"key": FEAT, "owner": "Sam SME", "label": "3 development sprints left, 20% done (50% expected by now): "
                                  "behind schedule; " + rules.CLOSE_STALE_HINT,
                                  "check": "behind_schedule"}])
        self.assertEqual(rules.schedule_findings(f, {"done_pct": 60}, 50, 3, 6, 3), [])
        self.assertEqual(rules.schedule_findings(f, {"done_pct": 5}, 17, 5, 6, 1), [])  # grace
        self.assertEqual(rules.schedule_findings(f, {"done_pct": None}, 50, 3, 6, 3), [])

    def test_no_stories_named(self):
        p = rules.feature_progress(FEAT, _epics(_epic("OCPEDGE-1")), _stories())
        (finding,) = rules.schedule_findings(_feature(), p, 70, 2, 6, 4)
        self.assertEqual(finding["label"], "2 development sprints left, 0% done: late (its epics have no stories)")

    def test_finished_feature_not_checked(self):
        for status in rules.FEATURE_DONE_STATUSES:
            self.assertEqual(rules.schedule_findings(_feature(status=status), {"done_pct": 0}, 90, 1, 6, 5), [])
            self.assertEqual(rules.schedule_findings(_feature(status=status), {"done_pct": 0}, 100, 0, 6, 6,
                                                     pencils_down=True), [])

    def test_pencils_down(self):
        f = _feature()
        self.assertEqual(rules.pencils_down_tier(f, {"done_pct": 99.9}), ("red", rules.LABEL_PENCILS_DOWN))
        self.assertEqual(rules.pencils_down_tier(f, {"done_pct": None})[0], "red")
        self.assertEqual(rules.pencils_down_tier(f, {"done_pct": 100, "issues": 2, "open": 0})[0], "green")
        # A closed 5-point story and an open unestimated one: 100% of the points, not finished.
        self.assertEqual(rules.pencils_down_tier(f, {"done_pct": 100, "issues": 2, "open": 1})[0], "red")
        self.assertEqual(rules.pencils_down_tier(f, {"done_pct": 100, "issues": 0, "open": 0})[0], "red")
        self.assertEqual(rules.pencils_down_tier(_feature(status="Release Pending"), {"done_pct": 10})[0], "green")
        (finding,) = rules.schedule_findings(f, {"done_pct": 80}, 100, 0, 6, 6, pencils_down=True)
        self.assertEqual((finding["check"], finding["label"]), ("not_finished_at_pencils_down",
                                                                 rules.LABEL_PENCILS_DOWN))
        self.assertIn("move its Target Version to the next release", finding["label"])


class TestFocusAndDormant(unittest.TestCase):
    def test_in_focus(self):
        for prio in ("Blocker", "Critical", "Major"):
            self.assertTrue(rules.in_focus(_feature(priority=prio)))
        self.assertFalse(rules.in_focus(_feature(priority="Normal")))
        self.assertFalse(rules.in_focus(_feature(priority="Undefined")))
        self.assertTrue(rules.in_focus(_feature(priority="Minor", status="Refinement")))

    def test_dormant_rules(self):
        epics = _epics(_epic("OCPEDGE-1"))
        new = _feature(status="New")
        p = rules.feature_progress(FEAT, epics, _stories(_story("OCPEDGE-11", "OCPEDGE-1")))
        self.assertTrue(rules.is_dormant(new, p, _stories(_story("OCPEDGE-11", "OCPEDGE-1")))[0])
        self.assertFalse(rules.is_dormant(_feature(), p, _stories())[0])  # past New: active
        no_epics = rules.feature_progress(FEAT, _epics(), _stories())
        self.assertEqual(rules.is_dormant(new, no_epics, _stories()), (True, "New, no epics"))
        bugs = _stories(_story("OCPBUGS-1", "OCPEDGE-1", status="In Progress", itype="Bug"))
        self.assertEqual(rules.is_dormant(new, rules.feature_progress(FEAT, epics, bugs), bugs),
                         (True, "New, epics have no stories"))
        started = _stories(_story("OCPEDGE-11", "OCPEDGE-1", status="In Progress"))
        self.assertFalse(rules.is_dormant(new, rules.feature_progress(FEAT, epics, started), started)[0])

    def test_dormant_date_signals_need_today_and_window(self):
        epics = _epics(_epic("OCPEDGE-1"))
        s = _stories(_story("OCPEDGE-11", "OCPEDGE-1", updated="2030-03-01",
                            sprints=[{"id": 1, "name": "Test Sprint 14"}]))
        p = rules.feature_progress(FEAT, epics, s)
        new = _feature(status="New")
        self.assertTrue(rules.is_dormant(new, p, s)[0])  # chai subset: no dates
        self.assertFalse(rules.is_dormant(new, p, s, today="2030-03-10")[0])
        self.assertFalse(rules.is_dormant(new, p, s, window=(12, 16))[0])

    def test_all_epics_excluded(self):
        epics = _epics(_epic("OCPEDGE-1", status="Closed"))
        p = rules.feature_progress(FEAT, epics, _stories(), release="5.1")
        self.assertEqual(rules.is_dormant(_feature(status="New"), p, _stories()),
                         (True, "New, all 1 epics excluded (epic is Closed)"))


class TestDataQuality(unittest.TestCase):
    def _reasons(self, epics, stories, release=None):
        p = rules.feature_progress(FEAT, epics, stories, release=release)
        return rules.data_quality_reasons(_feature(), p, stories)

    def test_no_epics_and_no_issues(self):
        self.assertEqual(self._reasons(_epics(), _stories()), ["no epics created"])
        self.assertEqual(self._reasons(_epics(_epic("OCPEDGE-1")), _stories()), ["epics have no issues"])
        self.assertEqual(self._reasons(_epics(_epic("OCPEDGE-1", status="Closed")), _stories()),
                         ["all 1 epics excluded (epic is Closed)"])

    def test_estimates(self):
        e = _epics(_epic("OCPEDGE-1"))
        self.assertEqual(self._reasons(e, _stories(_story("OCPEDGE-11", "OCPEDGE-1", sp=0, priority="Critical"),
                                                   _story("OCPEDGE-12", "OCPEDGE-1", sp=3))),
                         ["1 blocker/critical open issue lacks an estimate"])
        self.assertEqual(self._reasons(e, _stories(*[_story(f"OCPEDGE-1{i}", "OCPEDGE-1", sp=0) for i in range(3)],
                                                   _story("OCPEDGE-19", "OCPEDGE-1", sp=3))),
                         ["3 of 4 open issues unestimated"])
        # Exactly half pointed: the gate passes.
        self.assertEqual(self._reasons(e, _stories(_story("OCPEDGE-11", "OCPEDGE-1", sp=0),
                                                   _story("OCPEDGE-12", "OCPEDGE-1", sp=3))), [])
        # Nearly done: 2 low-priority unpointed leftovers with done work.
        self.assertEqual(self._reasons(e, _stories(_story("OCPEDGE-11", "OCPEDGE-1", sp=0),
                                                   _story("OCPEDGE-12", "OCPEDGE-1", sp=0),
                                                   _story("OCPEDGE-13", "OCPEDGE-1", status="Closed"))), [])

    def test_bug_only_epic_and_mixed_reasons(self):
        e = _epics(_epic("OCPEDGE-1"), _epic("OCPEDGE-2"))
        s = _stories(_story("OCPEDGE-11", "OCPEDGE-1", sp=0, priority="Blocker"),
                     _story("OCPEDGE-12", "OCPEDGE-1", sp=0),
                     _story("OCPBUGS-1", "OCPEDGE-2", itype="Bug", sp=0))
        self.assertEqual(self._reasons(e, s), ["1 blocker/critical open issue lacks an estimate",
                                               "3 of 3 open issues unestimated",
                                               "1 of 2 epics have no non-bug stories"])
        findings = rules.data_quality_findings(_feature(), rules.feature_progress(FEAT, e, s), s)
        self.assertEqual({f["check"] for f in findings}, {"data_quality"})
        self.assertEqual(rules.finding_colour(findings[0]), "yellow")


class TestStaffingAndEpics(unittest.TestCase):
    def test_no_contributors(self):
        e = _epics(_epic("OCPEDGE-1"))
        unassigned = _stories(_story("OCPEDGE-11", "OCPEDGE-1", assignee=None, sp=5))
        p = rules.feature_progress(FEAT, e, unassigned)
        (f,) = rules.no_contributors(_feature(), p, unassigned)
        self.assertEqual((f["check"], f["label"]), ("no_contributors", "nobody assigned to the remaining 5 SP"))
        self.assertEqual(rules.finding_colour(f), "red")
        # An assignee only on an unpointed issue is not a contributor (run-checks velocity).
        mixed = _stories(_story("OCPEDGE-11", "OCPEDGE-1", assignee=None, sp=5),
                         _story("OCPEDGE-12", "OCPEDGE-1", sp=0))
        self.assertEqual(len(rules.no_contributors(_feature(), rules.feature_progress(FEAT, e, mixed), mixed)), 1)
        assigned = _stories(_story("OCPEDGE-11", "OCPEDGE-1", sp=5))
        pa = rules.feature_progress(FEAT, e, assigned)
        self.assertEqual(rules.no_contributors(_feature(), pa, assigned), [])
        self.assertEqual(len(rules.no_contributors(_feature(), pa, assigned, members={"other@example.com"})), 1)
        done = _stories(_story("OCPEDGE-11", "OCPEDGE-1", assignee=None, status="Closed"))
        self.assertEqual(rules.no_contributors(_feature(), rules.feature_progress(FEAT, e, done), done), [])

    def test_excluded_epics_and_disagreeing_tags(self):
        e = _epics(_epic("OCPEDGE-1", status="Release Pending"), _epic("OCPEDGE-2", targets=["openshift-5.2"]),
                   _epic("OCPEDGE-3", targets=["openshift-5.1.z"]), _epic("OCPEDGE-4"))
        out = rules.excluded_epics(_feature(), e, "5.1")
        self.assertEqual(out, [
            {"key": "OCPEDGE-1", "why": "epic is Release Pending", "excluded": True, "disagrees": None},
            {"key": "OCPEDGE-2", "why": "epic targets openshift-5.2", "excluded": True,
             "disagrees": "epic targets openshift-5.2 but its feature targets openshift-5.1"},
        ])
        # Identical tags agree, even a z-stream one (openshift-5.1.1 on both).
        same = _epics(_epic("OCPEDGE-5", targets=["openshift-5.1.1"]))
        self.assertEqual([], rules.excluded_epics(_feature(target="openshift-5.1.1"), same, None))
        # Without a release only the disagreement is reported.
        self.assertEqual(rules.excluded_epics(_feature(), e, None)[1],
                         {"key": "OCPEDGE-2", "why": "epic targets openshift-5.2 but its feature targets openshift-5.1",
                          "excluded": False, "disagrees": "epic targets openshift-5.2 but its feature targets "
                                                          "openshift-5.1"})

    def test_a_tag_with_a_word_joined_to_its_version_names_no_release(self):
        # "openshift-beta5.1" is not 5.1, whichever side carries it.
        beta = _epics(_epic("OCPEDGE-1", targets=["openshift-5.1"]))
        self.assertTrue(rules.excluded_epics(_feature(target="openshift-beta5.1"), beta, None)[0]["disagrees"])
        swapped = _epics(_epic("OCPEDGE-1", targets=["openshift-beta5.1"]))
        self.assertTrue(rules.excluded_epics(_feature(), swapped, None)[0]["disagrees"])
        z = _epics(_epic("OCPEDGE-1", targets=["openshift-5.1"]))
        self.assertEqual([], rules.excluded_epics(_feature(target="openshift-5.1.z"), z, None))

    def test_epic_staffing(self):
        e = _epics(_epic("OCPEDGE-1", qa="None", size="Unsized", has_ac=False),
                   _epic("OCPEDGE-2", status="Closed", qa="None"))
        s = _stories(_story("OCPEDGE-11", "OCPEDGE-1", assignee=None), _story("OCPEDGE-12", "OCPEDGE-1", assignee=None))
        p = rules.feature_progress(FEAT, e, s)
        found = rules.epic_staffing(_feature(), e, p)
        self.assertEqual([(f["epic"], f["check"]) for f in found],
                         [("OCPEDGE-1", "epic_no_qa_contact"), ("OCPEDGE-1", "epic_unsized"),
                          ("OCPEDGE-1", "epic_unassigned_issues")])
        self.assertEqual(found[2]["label"], "epic OCPEDGE-1: 2 open issues with no owner")
        self.assertEqual(found[0]["owner"], "Sam SME")
        # Not refined yet (New, Planning): no size expected (2026-12-21).
        for status in ("New", "Planning"):
            unrefined = _epics(_epic("OCPEDGE-1", size="Unsized", status=status))
            self.assertNotIn("epic_unsized", [f["check"] for f in rules.epic_staffing(_feature(), unrefined, None)])
        with_ac = rules.epic_staffing(_feature(), e, p, acceptance_criteria_known=True)
        self.assertIn(("OCPEDGE-1", "epic_no_acceptance_criteria"), [(f["epic"], f["check"]) for f in with_ac])

    def test_late_large_epics(self):
        e = _epics(_epic("OCPEDGE-1", size="XL"), _epic("OCPEDGE-2", size="L"),
                   _epic("OCPEDGE-3", size="XL", status="Dev Complete"), _epic("OCPEDGE-4", size="M"))
        self.assertEqual(rules.late_large_epics(_feature(), e, 3), [])
        two = rules.late_large_epics(_feature(), e, 2)
        self.assertEqual([(f["epic"], f["label"]) for f in two],
                         [("OCPEDGE-1", "XL epic OCPEDGE-1 with 2 development sprints left")])
        self.assertEqual([f["epic"] for f in rules.late_large_epics(_feature(), e, 1)], ["OCPEDGE-1", "OCPEDGE-2"])
        self.assertEqual(rules.late_large_epics(_feature(), e, None), [])
        self.assertEqual([f["epic"] for f in rules.late_large_epics(_feature(), e, 1, exclude=["OCPEDGE-1"])],
                         ["OCPEDGE-2"])
        self.assertEqual(rules.finding_colour(two[0]), "red")

    def test_no_epics_in_development(self):
        (f,) = rules.no_epics_in_development(_feature(), _epics(), 3)
        self.assertEqual((f["check"], f["label"]), ("no_epics_in_development", "no epics with 3 development sprints left"))
        self.assertEqual(rules.no_epics_in_development(_feature(), _epics(), 0), [])
        self.assertEqual(rules.no_epics_in_development(_feature(), None, 3), [])  # epics not known
        self.assertEqual(rules.no_epics_in_development(_feature(), _epics(_epic("OCPEDGE-1")), 3), [])
        self.assertEqual(rules.no_epics_in_development(_feature(status="Closed"), _epics(), 3), [])


class TestReleaseLevel(unittest.TestCase):
    @staticmethod
    def _spike(missing=False, status="Closed", on_epic=False, appear=False, pre=False):
        return {"spike_missing": missing, "spike_status": "Missing" if missing else status, "spike_on_epic": on_epic,
                "epics_appear_refined": appear, "feature_pre_refined": pre}

    def test_refinement_coverage(self):
        feats = [_feature(key=f"OCPSTRAT-{i}") for i in range(4)]
        closed = {"spike_map": {f["key"]: self._spike() for f in feats}}
        self.assertEqual(rules.refinement_coverage(feats, {}, True, closed)[0], "green")
        self.assertEqual(rules.refinement_coverage(feats, {}, False, closed), ("grey", "refinement sprint not over"))
        self.assertEqual(rules.refinement_coverage(feats, {}, True, None)[0], "grey")
        self.assertEqual(rules.refinement_coverage([], {}, True, closed)[0], "grey")
        # 3 of 4 refined: exactly 75% is not below.
        sm = dict(closed["spike_map"], **{"OCPSTRAT-0": self._spike(status="In Progress")})
        self.assertEqual(rules.refinement_coverage({"features": feats}, {}, True, {"spike_map": sm})[0], "green")
        sm["OCPSTRAT-1"] = self._spike(status="To Do")
        colour, label = rules.refinement_coverage(feats, {}, True, {"spike_map": sm})
        self.assertEqual((colour, label), ("yellow", "refinement coverage below 75%: 2 of 4 features refined"))
        # Missing spikes: 3 of 4 missing (> half) → red, unless refined via epics.
        sm = {f["key"]: self._spike(missing=True) for f in feats[:3]}
        sm["OCPSTRAT-3"] = self._spike()
        self.assertEqual(rules.refinement_coverage(feats, {}, True, {"spike_map": sm})[0], "red")
        sm["OCPSTRAT-0"] = self._spike(missing=True, appear=True)
        self.assertEqual(rules.refinement_coverage(feats, {}, True, {"spike_map": sm})[0], "yellow")
        # Pre-refined (New / Refinement) features are never refined via epics.
        sm["OCPSTRAT-0"] = self._spike(missing=True, appear=True, pre=True)
        self.assertEqual(rules.refinement_coverage(feats, {}, True, {"spike_map": sm})[0], "red")

    def test_refinement_coverage_progress_stand_in(self):
        feats = [_feature(key="OCPSTRAT-0"), _feature(key="OCPSTRAT-1")]
        sm = {"OCPSTRAT-0": self._spike(missing=True), "OCPSTRAT-1": self._spike(missing=True)}
        def epic(*types):
            return rules.feature_progress("F", _epics(_epic("E", feature="F")),
                                          _stories(*[_story(f"E{n}", "E", itype=t) for n, t in enumerate(types)]))["epics"][0]
        progress = {"OCPSTRAT-0": {"epics": [epic("Story")]}, "OCPSTRAT-1": {"epics": [epic("Task")]}}
        self.assertEqual(rules.refinement_coverage(feats, progress, True, {"spike_map": sm})[0], "green")
        progress["OCPSTRAT-1"] = {"epics": [epic("Story"), epic()]}
        self.assertEqual(rules.refinement_coverage(feats, progress, True, {"spike_map": sm})[0], "yellow")
        # Its epics' issues not read (None): unknown, never a confirmed gap.
        self.assertEqual(("grey", rules.NOT_READ_COVERAGE),
                         rules.refinement_coverage(feats, {"OCPSTRAT-0": None, "OCPSTRAT-1": None}, True,
                                                   {"spike_map": sm}))
        # An epic with only a bug, or only a spike, has no planned delivery work: not refined.
        for alone in ("Bug", "Spike"):
            progress["OCPSTRAT-1"] = {"epics": [epic("Story"), epic(alone)]}
            self.assertEqual(rules.refinement_coverage(feats, progress, True, {"spike_map": sm})[0], "yellow", alone)

    def test_scope_vs_capacity(self):
        self.assertEqual(rules.scope_vs_capacity(120, 100), ("red", "scope 120 SP over capacity 100 SP"))
        self.assertEqual(rules.scope_vs_capacity(100, 100)[0], "green")
        self.assertEqual(rules.scope_vs_capacity(None, 100)[0], "grey")

    def test_release_colour(self):
        def res(key, *checks, focus=True):
            return {"key": key, "in_focus": focus,
                    "findings": [{"key": key, "owner": None, "label": c, "check": c} for c in checks]}
        clean = [res(f"OCPSTRAT-{i}") for i in range(9)]
        self.assertEqual(rules.release_colour(clean), ("green", "all 9 features on track"))
        self.assertEqual(rules.release_colour([]), ("green", "no features in focus"))
        red = [*clean[:6], res("OCPSTRAT-a", "behind_schedule"), res("OCPSTRAT-b", "behind_schedule", "no_qa_contact"),
               res("OCPSTRAT-c", "blocked_label", "epic_blocked")]
        self.assertEqual(rules.release_colour(red), ("red", "2 of 9 features behind schedule, 1 feature blocked"))
        # Out-of-focus red findings do not count.
        self.assertEqual(rules.release_colour([*clean, res("OCPSTRAT-x", "behind_schedule", focus=False)])[0], "green")
        yellow = [*clean[:8], res("OCPSTRAT-y", "slightly_behind", "no_qa_contact")]
        self.assertEqual(rules.release_colour(yellow), ("yellow", "1 of 9 features slightly behind, "
                                                                  "1 feature with other gaps"))
        # One blocked feature of 9 is not a third: yellow. A missing Doc Contact is flagged, not a gap.
        self.assertEqual(rules.release_colour([*clean[:8], res("OCPSTRAT-z", "blocked_label")]),
                         ("yellow", "1 of 9 features blocked"))
        self.assertEqual(rules.release_colour([*clean[:8], res("OCPSTRAT-d", "no_doc_contact")])[0], "green")
        self.assertEqual(rules.release_colour(clean, not_run=["schedule"]), ("yellow", "not checked: schedule"))
        self.assertEqual(rules.release_colour(clean, [rules.scope_vs_capacity(120, 100)]),
                         ("red", "scope 120 SP over capacity 100 SP"))
        self.assertEqual(rules.release_colour(clean, [("grey", "refinement sprint not over")])[0], "green")
        self.assertEqual(rules.release_colour(clean, [("yellow", "refinement coverage below 75%")])[0], "yellow")

    def test_every_red_check_has_a_reason_group(self):
        grouped = {c for checks, _ in rules._RED_GROUPS for c in checks}
        self.assertEqual(grouped, set(rules.RED_CHECKS))

    def test_merges_with_development_findings(self):
        epics = _epics(_epic("OCPEDGE-1"))
        stories = _stories(_story("OCPEDGE-11", "OCPEDGE-1", sp=8),
                           _story("OCPEDGE-12", "OCPEDGE-1", sp=2, status="Closed"))  # 20% done
        features = {"features": [_feature()]}
        dev = rules.development_findings(features, epics, None, stories, {}, 60.0)["findings"]
        p = rules.feature_progress(FEAT, epics, stories)
        mine = rules.schedule_findings(_feature(), p, 60.0, 3, 6, 3)
        # Same finding; the chai label also names the sprints left (2026-12-21), the skills' doesn't know them.
        same = lambda fs: [(f["key"], f["owner"], f["check"]) for f in fs]  # noqa: E731
        self.assertEqual(same(f for f in dev if f["check"] == "behind_schedule"), same(mine))
        colour, reason = rules.release_colour([{"key": FEAT, "in_focus": True, "findings": dev + mine}])
        self.assertEqual((colour, reason), ("red", "1 of 1 feature behind schedule"))


# --- Claude Code (run-checks.py) and chai-bot give the same answer on the same data ---

def _scenarios():
    """Transform-shaped (features, epics, stories) cases covering the gate, dormant and
    contributor branches."""
    E = _epic
    S = _story
    out = []

    def add(name, feature, epic_records, story_records):
        out.append((name, feature, _epics(*epic_records), _stories(*story_records)))

    add("no epics", _feature(status="New"), [], [])
    add("all excluded", _feature(status="New"), [E("OCPEDGE-1", status="Closed")], [])
    add("excluded by version", _feature(), [E("OCPEDGE-1", targets=["openshift-5.2"])], [S("OCPEDGE-11", "OCPEDGE-1")])
    add("no issues", _feature(), [E("OCPEDGE-1")], [])
    add("all done", _feature(), [E("OCPEDGE-1")], [S("OCPEDGE-11", "OCPEDGE-1", status="Closed")])
    add("all done, empty epic", _feature(), [E("OCPEDGE-1"), E("OCPEDGE-2")],
        [S("OCPEDGE-11", "OCPEDGE-1", status="Closed")])
    add("pointed", _feature(), [E("OCPEDGE-1")], [S("OCPEDGE-11", "OCPEDGE-1")])
    add("critical unpointed", _feature(), [E("OCPEDGE-1"), E("OCPEDGE-2")],
        [S("OCPEDGE-11", "OCPEDGE-1", sp=0, priority="Critical"), S("OCPBUGS-1", "OCPEDGE-2", itype="Bug")])
    add("half pointed", _feature(), [E("OCPEDGE-1")], [S("OCPEDGE-11", "OCPEDGE-1", sp=0), S("OCPEDGE-12", "OCPEDGE-1")])
    add("mostly unpointed", _feature(), [E("OCPEDGE-1")],
        [S(f"OCPEDGE-1{i}", "OCPEDGE-1", sp=0) for i in range(3)] + [S("OCPEDGE-19", "OCPEDGE-1")])
    add("nearly done", _feature(), [E("OCPEDGE-1")],
        [S("OCPEDGE-11", "OCPEDGE-1", sp=0), S("OCPEDGE-12", "OCPEDGE-1", sp=0),
         S("OCPEDGE-13", "OCPEDGE-1", status="Closed"), S("OCPEDGE-14", "OCPEDGE-1", sp=0, assignee=None)])
    add("nearly done, 2 left", _feature(), [E("OCPEDGE-1")],
        [S("OCPEDGE-11", "OCPEDGE-1", sp=0), S("OCPEDGE-12", "OCPEDGE-1", sp=0),
         S("OCPEDGE-13", "OCPEDGE-1", status="Closed")])
    add("bug-only epic", _feature(), [E("OCPEDGE-1"), E("OCPEDGE-2")],
        [S("OCPEDGE-11", "OCPEDGE-1"), S("OCPBUGS-2", "OCPEDGE-2", itype="Bug")])
    add("new, only bugs", _feature(status="New"), [E("OCPEDGE-1")],
        [S("OCPBUGS-3", "OCPEDGE-1", itype="Bug", status="In Progress")])
    add("new, untouched", _feature(status="New"), [E("OCPEDGE-1")], [S("OCPEDGE-11", "OCPEDGE-1", updated="2029-01-01")])
    add("new, recent", _feature(status="New"), [E("OCPEDGE-1")], [S("OCPEDGE-11", "OCPEDGE-1", updated="2030-02-25")])
    add("new, in window sprint", _feature(status="New"), [E("OCPEDGE-1")],
        [S("OCPEDGE-11", "OCPEDGE-1", sprints=[{"id": 1, "name": "Test Sprint 13"}])])
    add("new, in review", _feature(status="New"), [E("OCPEDGE-1")], [S("OCPEDGE-11", "OCPEDGE-1", status="Review")])
    add("nobody assigned", _feature(), [E("OCPEDGE-1")],
        [S("OCPEDGE-11", "OCPEDGE-1", assignee=None), S("OCPEDGE-12", "OCPEDGE-1", sp=0)])
    add("refinement, minor", _feature(status="Refinement", priority="Minor"), [E("OCPEDGE-1")],
        [S("OCPEDGE-11", "OCPEDGE-1")])
    add("normal priority", _feature(priority="Normal"), [E("OCPEDGE-1")], [S("OCPEDGE-11", "OCPEDGE-1")])
    return out


ROSTER = {"members": [{"username": "alex@example.com", "display_name": "Alex Dev", "sp_target": 8}]}
TODAY, WINDOW = "2030-03-01", (12, 16)


def _run_checks_feature(feature, epics, stories):
    hierarchy, _ = rc.build_hierarchy({"features": [copy.deepcopy(feature)]}, copy.deepcopy(epics),
                                      copy.deepcopy(stories), {"bugs": []}, None, version="5.1")
    return hierarchy[0]


class TestSameAnswerAsRunChecks(unittest.TestCase):
    def test_shared_constants_are_one_definition(self):
        for name in ("FOCUS_PRIORITIES", "LOWER_PRIORITY_INCLUDE_STATUSES", "DONE_STATUSES_EPICS",
                     "IMPORTANT_PRIORITIES", "SMALL_UNPOINTED_REMAINDER", "DEFAULT_ACTIVITY_DAYS"):
            self.assertIs(getattr(rc, name), getattr(rules, name), name)
        self.assertIs(rc._version_matches, rules.version_matches)

    def test_a_version_is_a_whole_token(self):
        for name in ("5.1", "5.1.z", "openshift-5.1", "openshift-5.1.0", "MicroShift 5.1"):
            self.assertTrue(rules.version_matches([name], "5.1"), name)
        for name in ("5.10", "openshift-5.1beta", "openshift-beta5.1", "5.1.1"):
            self.assertFalse(rules.version_matches([name], "5.1"), name)

    def test_dormant(self):
        for name, feature, epics, stories in _scenarios():
            f = _run_checks_feature(feature, epics, stories)
            p = rules.feature_progress(feature["key"], epics, stories, release="5.1")
            for kw in ({}, {"today": TODAY}, {"window": WINDOW}, {"today": TODAY, "window": WINDOW}):
                expected = rc.classify_feature(f, **kw)
                dormant, reason = rules.is_dormant(feature, p, stories, **kw)
                self.assertEqual((dormant, reason), (expected[0] == "dormant", expected[1]), (name, kw))

    def test_focus(self):
        for name, feature, _, _ in _scenarios():
            in_focus, _ = rc.partition_by_priority([feature])
            self.assertEqual(rules.in_focus(feature), bool(in_focus), name)

    def test_data_quality_gate(self):
        for name, feature, epics, stories in _scenarios():
            (gate,) = rc.run_data_quality_gate([_run_checks_feature(feature, epics, stories)])
            p = rules.feature_progress(feature["key"], epics, stories, release="5.1")
            reasons = rules.data_quality_reasons(feature, p, stories)
            self.assertEqual(bool(reasons), gate["status"] != "PASS", (name, gate, reasons))
            if reasons:
                self.assertEqual(reasons[0], gate["reason"], name)

    def test_no_contributors(self):
        for name, feature, epics, stories in _scenarios():
            f = _run_checks_feature(feature, epics, stories)
            gate = rc.run_data_quality_gate([f])
            (tl,) = rc.run_timeline_check([f], gate, ROSTER, 4)
            p = rules.feature_progress(feature["key"], epics, stories, release="5.1")
            mine = rules.no_contributors(feature, p, stories, members={"alex@example.com"})
            self.assertEqual(bool(mine), tl["risk"] == "NO_CONTRIBUTORS", (name, tl))
            # Without a roster, every assignee counts: the same here (all assignees are on the roster).
            self.assertEqual(bool(rules.no_contributors(feature, p, stories)), bool(mine), name)

    def test_excluded_epics_match_hierarchy(self):
        for name, feature, epics, stories in _scenarios():
            f = _run_checks_feature(feature, epics, stories)
            p = rules.feature_progress(feature["key"], epics, stories, release="5.1")
            self.assertEqual(p["excluded"], [{"key": x["key"], "why": x["reason"]} for x in f["excluded_epics"]], name)
            self.assertEqual(p["in_scope"], [e["key"] for e in f["epics"]], name)
            mine = [x for x in rules.excluded_epics(feature, epics, "5.1") if x["excluded"]]
            self.assertEqual([(x["key"], x["why"]) for x in mine],
                             [(x["key"], x["reason"]) for x in f["excluded_epics"]], name)


class PlanningFeaturesTest(unittest.TestCase):
    def test_finished_features_stay_out_of_the_planning_totals(self):
        cr = import_module("chai_report")
        feats = {"features": [{"key": "F-1", "status": "Release Pending"}, {"key": "F-2", "status": "Closed"},
                              {"key": "F-3", "status": "In Progress"}], "meta": {"x": 1}}
        self.assertEqual({"features": [{"key": "F-3", "status": "In Progress"}], "meta": {"x": 1}},
                         cr.planning_features(feats))
        self.assertEqual(3, len(feats["features"]))  # the Features view keeps every feature


class RefinementSpikeColourTest(unittest.TestCase):
    def test_a_missing_refinement_spike_is_red_as_in_the_release_health_skill(self):
        self.assertEqual("red", rules.finding_colour({"check": "no_refinement_spike"}))
        colour, reason = rules.release_colour([{"key": "F-1", "findings": [{"check": "no_refinement_spike"}]}])
        self.assertEqual(("red", "1 of 1 feature with no refinement spike"), (colour, reason))


class ChaiReportViewTest(unittest.TestCase):
    cr = import_module("chai_report")

    def test_development_sprints_count_from_the_anchors_without_a_window_list(self):
        section = {"window": {"refinement_sprint": {"number": 10}, "pencils_down_sprint": {"number": 14},
                              "development_window": "not scheduled yet"}}
        self.assertEqual((4, 1, 3), self.cr.development_sprints(section, 12))

    def test_the_checklist_shows_a_spike_needed_this_week_and_other_gaps(self):
        features = {"features": [{"key": "F-1", "summary": "a", "status": "New", "priority": "Major"},
                                 {"key": "F-2", "summary": "b", "status": "New", "priority": "Major"}]}
        out = {"release": "5.3", "phase": "refinement",
               "items": [{"key": "F-2", "check": "no_doc_contact", "label": "no doc contact"}]}
        view = self.cr.refinement_view(out, features, spike_needed={"F-1"})
        f1, f2 = view["features"]
        spike = next(c for c in f1["checklist"] if c["item"] == "Refinement spike")
        self.assertEqual((False, "needed this sprint"), (spike["ok"], spike["note"]))
        self.assertEqual(("yellow", "refinement: 1 item(s) to do"), (f1["colour"], f1["label"]))
        # No Doc Contact is flagged on the card, never an item to do (2026-12-18).
        self.assertNotIn("Other", [c["item"] for c in f2["checklist"]])
        self.assertEqual(("green", "refinement: ready"), (f2["colour"], f2["label"]))
        self.assertEqual(["info"], [x["colour"] for x in f2["findings"]])

    def test_an_unread_epic_check_is_not_shown_as_done(self):
        features = {"features": [{"key": "F-1", "summary": "a", "status": "New", "priority": "Major"}]}
        out = {"release": "5.3", "phase": "refinement", "items": []}
        view = self.cr.refinement_view(out, features, unchecked={"Epics": "epics not fetched"})
        f1 = view["features"][0]
        epics = next(c for c in f1["checklist"] if c["item"] == "Epics")
        self.assertEqual((None, "not checked: epics not fetched"), (epics["ok"], epics["note"]))
        self.assertEqual(("grey", "refinement: not fully checked"), (f1["colour"], f1["label"]))
        self.assertEqual(("green", "refinement: ready"),
                         (lambda f: (f["colour"], f["label"]))(self.cr.refinement_view(out, features)["features"][0]))

    def test_the_release_line_says_what_it_counts(self):
        features = {"features": [{"key": f"F-{i}", "summary": "a", "status": "New",
                                  "priority": "Major" if i < 3 else "Normal"} for i in range(5)]}
        out = {"release": "5.2", "phase": "refinement",
               "items": [{"key": f"F-{i}", "check": "unsized", "label": "not sized"} for i in range(5)]}
        line = self.cr.release_line(self.cr.refinement_view(out, features))
        # Counted out of the 3 in play; the other 2 named apart (DM test, 2026-12-17).
        # Groups that add up to the features in play (2026-12-20).
        # Compact (2026-12-21): the active features and how many more are inactive, then the groups.
        self.assertEqual("🟡 5.2: 3 active features (2 more inactive)\n    0 of 3 refinement-ready · 3 with items to do",
                         line)

    def test_a_feature_with_no_sme_shows_its_other_items_as_not_checked(self):
        features = {"features": [{"key": "F-1", "summary": "a", "status": "New", "priority": "Major"}]}
        out = {"release": "5.3", "phase": "refinement", "items": [{"key": "F-1", "check": "no_sme", "label": "no SME"}]}
        checklist = self.cr.refinement_view(out, features)["features"][0]["checklist"]
        self.assertEqual(False, checklist[0]["ok"])  # SME
        self.assertTrue(all(c["ok"] is None for c in checklist[1:]), checklist)

    def test_the_top_post_has_a_risk_whenever_a_release_line_is_red_or_yellow(self):
        out = {"release": "5.2", "risks": [], "view": {"colour": "red", "reason": "1 of 3 features with an XL epic"}}
        self.cr._view_risk(out)
        self.assertEqual([{"severity": self.cr.RED, "text": "5.2 release: 1 of 3 features with an XL epic"}],
                         out["risks"])
        self.cr._view_risk(out)  # already there: not added twice
        self.assertEqual(1, len(out["risks"]))
        green = {"release": "5.2", "risks": [], "view": {"colour": "green", "reason": "all on track"}}
        self.cr._view_risk(green)
        self.assertEqual([], green["risks"])

    def test_features_without_their_issues_are_unknown_not_0_percent(self):
        epics = _epics(_epic("OCPEDGE-1"))
        _, open_ = self.feature_view(_feature(), epics, None)
        self.assertEqual(("grey", "epic issues not fetched"), (open_["colour"], open_["label"]))
        _, done = self.feature_view(_feature(status="Release Pending"), epics, None)
        self.assertEqual(("green", "finished"), (done["colour"], done["label"]))

    def test_an_unread_check_keeps_the_release_from_green(self):
        features = {"features": [{"key": "F-1", "summary": "a", "status": "New", "priority": "Major"}]}
        out = {"release": "5.3", "phase": "refinement", "items": []}
        view = self.cr.refinement_view(out, features, unchecked={"Epics": "epics not fetched"})
        self.assertEqual("yellow", view["colour"])
        self.assertIn("not checked: epics", view["reason"])

    def test_the_warning_points_to_where_the_reason_is(self):
        left = [{"what": "5.2 release section", "why": "features fetch incomplete"}]
        self.assertEqual(["5.2 release checks didn't run (reason in the thread)"],
                         self.cr.release_checks_not_run(left, "the thread"))

    SECTION: ClassVar[dict] = {"release": "5.1", "window": {"refinement_sprint": {"number": 10}, "pencils_down_sprint": {"number": 14},
                                            "development_window": "not scheduled yet"}}

    def feature_view(self, feature, epics, stories, items=(), current=13):
        out = {"release": "5.1", "phase": "development", "scope_sp": 3, "capacity_sp": 30, "items": list(items)}
        view = self.cr.development_view(out, self.SECTION, {"features": [feature]}, epics, stories, None, 50.0, current)
        return view, view["features"][0]

    def test_a_finished_feature_is_green_whatever_its_progress(self):
        epics, stories = _epics(_epic("OCPEDGE-1")), _stories(_story("OCPEDGE-11", "OCPEDGE-1"))
        _, done = self.feature_view(_feature(status="Release Pending"), epics, stories)
        self.assertEqual(("green", "finished"), (done["colour"], done["label"]))
        _, open_ = self.feature_view(_feature(), epics, stories)
        self.assertEqual("red", open_["colour"])

    def test_one_schedule_result_for_the_badge_and_the_release(self):
        epics, stories = _epics(_epic("OCPEDGE-1")), _stories(_story("OCPEDGE-11", "OCPEDGE-1"))
        legacy = {"key": FEAT, "check": "behind_schedule", "label": "behind schedule: 0% done vs 50% expected",
                  "owner": "Sam SME"}
        view, f = self.feature_view(_feature(), epics, stories, [legacy], current=12)
        self.assertEqual(("yellow", ["zero_done_at_risk"]), (f["colour"], [x["check"] for x in f["findings"]]))
        self.assertEqual("yellow", view["colour"])

    def test_the_owner_actions_get_the_same_schedule_result_as_the_badge(self):
        epics, stories = _epics(_epic("OCPEDGE-1")), _stories(_story("OCPEDGE-11", "OCPEDGE-1"))
        legacy = {"key": FEAT, "check": "behind_schedule", "label": "behind schedule: 0% done vs 50% expected",
                  "owner": "Sam SME"}
        other = {"key": FEAT, "check": "no_doc_contact", "label": "no doc contact", "owner": "Sam SME"}
        out = {"release": "5.1", "phase": "development", "scope_sp": 3, "capacity_sp": 30, "items": [legacy, other]}
        view = self.cr.development_view(out, self.SECTION, {"features": [_feature()]}, epics, stories, None, 50.0, 12)
        self.assertEqual(["zero_done_at_risk", "no_doc_contact"], [x["check"] for x in view["owner_items"]])
        self.assertEqual([legacy, other], out["items"])  # committed by release_health once the view is built
        # Without the issues the tier is not computed: the shared check stays.
        out = {"release": "5.1", "phase": "development", "scope_sp": 3, "capacity_sp": 30, "items": [legacy]}
        view = self.cr.development_view(out, self.SECTION, {"features": [_feature()]}, epics, None, None, 50.0, 12)
        self.assertEqual(["behind_schedule"], [x["check"] for x in view["owner_items"]])

    def test_a_finished_feature_adds_no_development_findings(self):
        _, f = self.feature_view(_feature(status="Closed"), _epics(), _stories())
        self.assertEqual([], f["findings"])
        _, f = self.feature_view(_feature(), _epics(), _stories())
        self.assertIn("no_epics_in_development", [x["check"] for x in f["findings"]])  # when open

    def test_pencils_down_counts_only_the_releases_work(self):
        # The 5.1 epic is done; the epic moved to 5.2 still has open work: finished for 5.1.
        epics = _epics(_epic("OCPEDGE-1"), _epic("OCPEDGE-2", targets=["openshift-5.2"]))
        stories = _stories(_story("OCPEDGE-11", "OCPEDGE-1", status="Closed"), _story("OCPEDGE-21", "OCPEDGE-2"))
        p = rules.feature_progress(FEAT, epics, stories, release="5.1")
        self.assertEqual(("green", "all issues done"), rules.pencils_down_tier(_feature(), p))
        # A done epic's open issue still counts.
        epics = _epics(_epic("OCPEDGE-1", status="Closed"))
        stories = _stories(_story("OCPEDGE-11", "OCPEDGE-1", status="Closed"), _story("OCPEDGE-12", "OCPEDGE-1"))
        p = rules.feature_progress(FEAT, epics, stories, release="5.1")
        self.assertEqual("red", rules.pencils_down_tier(_feature(), p)[0])

    def test_unread_blocks_keep_the_release_from_green(self):
        epics = _epics(_epic("OCPEDGE-1"))
        stories = _stories(_story("OCPEDGE-11", "OCPEDGE-1", status="Closed"), _story("OCPEDGE-12", "OCPEDGE-1"))
        for unread, words in (("all", "not checked: blocks"), (2, "not checked: blocks of 2 issues")):
            out = {"release": "5.1", "phase": "development", "scope_sp": 3, "capacity_sp": 30, "items": [], "blocks_unchecked": unread}
            view = self.cr.development_view(out, self.SECTION, {"features": [_feature()]}, epics, stories, None, 50.0, 13)
            self.assertEqual("yellow", view["colour"], view["reason"])
            self.assertIn(words, view["reason"])
        out = {"release": "5.1", "phase": "development", "scope_sp": 3, "capacity_sp": 30, "items": []}
        view = self.cr.development_view(out, self.SECTION, {"features": [_feature()]}, epics, stories, None, 50.0, 13)
        self.assertEqual("green", view["colour"], view["reason"])

    def test_a_development_epic_with_stories_means_refined_and_the_test_plan_pr_decides(self):
        epics = {"epics": [{"key": "OSDOCS-1", "summary": "Docs"}, {"key": "E-D", "summary": "Docs for F-1"},
                           {"key": "E-0", "summary": "Build it"}, {"key": "E-QE", "summary": "Quality coverage for F-1"}],
                 "feature_to_epics": {"F-1": ["OSDOCS-1", "E-D", "E-0", "E-QE"]}}
        counts = {"OSDOCS-1": 3, "E-D": 4, "E-0": 0, "E-QE": 5}
        self.assertEqual("E-QE", self.cr.development_epic_with_stories("F-1", epics, counts))  # testing work counts
        self.assertIsNone(self.cr.development_epic_with_stories("F-1", epics, dict(counts, **{"E-QE": 0})))  # docs never
        features = {"features": [{"key": "F-1", "summary": "a", "status": "New"},
                                 {"key": "F-2", "summary": "b", "status": "New"},
                                 {"key": "F-3", "summary": "c", "status": "New", "qa_contact": "unassigned_jira"}]}
        no_qa = {"test_plan_spike_missing": True, "test_plan_check_skipped": True}  # blank or unassigned_jira
        spikes = {"spike_map": {"F-1": {"spike_key": "S-1", "spike_status": "In Progress",
                                        "test_plan_spike_key": "T-1", "test_plan_spike_status": "To Do"},
                                "F-2": no_qa, "F-3": no_qa}}
        items = [{"key": "F-1", "check": "still_in_refinement", "label": "still in refinement (S-1 open)"}]

        def checks(prs):
            out = self.cr.refined_and_test_plan(items, features, spikes, epics, counts, prs)
            return sorted((x["key"], x["check"]) for x in out)
        pr = "https://github.com/o/r/pull/1"
        refined, close = ("F-1", "close_refinement_spike"), ("F-1", "close_test_plan_spike")
        missing = [("F-2", "test_plan_spike_missing"), ("F-3", "test_plan_spike_missing")]  # a comment, never a QA value
        self.assertEqual([refined, close, *missing], checks({"F-1": {"spike": "T-1", "pr": pr, "why": None}}))
        self.assertEqual([refined, close, *missing], checks({"F-1": {"spike": "T-1", "pr": None, "why": None,
                                                                     "not_needed": True}}))
        self.assertEqual([refined, ("F-1", "test_plan_no_pr"), *missing],
                         checks({"F-1": {"spike": "T-1", "pr": None, "why": None}}))
        self.assertEqual([refined, ("F-1", "test_plan_not_judged"), *missing],  # not checked, never ready
                         checks({"F-1": {"spike": "T-1", "pr": None, "why": "not read"}}))

    def test_spikes_to_close_keep_a_feature_green_a_missing_test_plan_pr_is_yellow(self):
        features = {"features": [{"key": "F-1", "summary": "a", "status": "New", "priority": "Major"}]}
        close = [{"key": "F-1", "check": "close_refinement_spike", "label": "refined (stories in E-1): close refinement spike S-1"},
                 {"key": "F-1", "check": "close_test_plan_spike", "label": "test plan PR P: close test plan spike T-1"}]
        view = self.cr.refinement_view({"release": "5.3", "phase": "refinement", "items": close}, features)
        self.assertEqual(("green", "1 of 1 features refinement-ready (1 with a spike to close)"),
                         (view["colour"], view["reason"]))  # one feature, two spikes: counted once
        self.assertEqual("refinement: refined, 2 spike(s) to close", view["features"][0]["label"])
        no_pr = [close[0], {"key": "F-1", "check": "test_plan_no_pr", "label": "test plan spike T-1: no test plan PR yet"}]
        view = self.cr.refinement_view({"release": "5.3", "phase": "refinement", "items": no_pr}, features)
        self.assertEqual(("yellow", "refinement: 1 item(s) to do"), (view["colour"], view["features"][0]["label"]))

    def test_an_unjudged_test_plan_is_not_checked_and_named_in_the_release_line(self):
        features = {"features": [{"key": "F-1", "summary": "a", "status": "New", "priority": "Major"}]}
        out = {"release": "5.3", "phase": "refinement", "items": [
            {"key": "F-1", "check": "test_plan_not_judged", "label": "test plan spike T-1: not checked (not read)"}]}
        view = self.cr.refinement_view(out, features)
        plan = next(c for c in view["features"][0]["checklist"] if c["item"] == "Test plan spike")
        self.assertEqual((None, "test plan spike T-1: not checked (not read)"), (plan["ok"], plan["note"]))
        self.assertEqual("refinement: not fully checked", view["features"][0]["label"])
        self.assertIn("not checked: test plan PR of 1 feature", view["reason"])

    def test_only_stories_and_tasks_of_a_requested_epic_are_delivery_work(self):
        def issue(key, epic, kind):
            return {"key": key, "parent": {"key": epic}, "issue_type": {"name": kind}}
        fetch = {"issues": [issue("S-1", "E-1", "Story"), issue("S-2", "E-1", "Task"), issue("S-3", "E-1", "Bug"),
                            issue("S-4", "E-1", "Vulnerability"), issue("S-5", "E-2", "Story"),
                            issue("S-6", "E-3", "Story")]}
        self.assertEqual({"E-1": 2, "E-2": 1}, self.cr.epic_delivery_counts(fetch, ["E-1", "E-2"]))
        self.assertEqual({}, self.cr.epic_delivery_counts(None, ["E-1"]))

    def test_only_initiatives_that_may_be_checked_are_fetched_further(self):
        def issue(key, kind, status):
            return {"key": key, "issue_type": {"name": kind}, "status": {"name": status}}
        cases = [issue("F-1", "Feature", "New"), issue("I-1", "Initiative", "Refinement"),
                 issue("I-2", "Initiative", "In Progress"), issue("I-3", "Initiative", "In Progress"),
                 issue("I-4", "Initiative", "New"), issue("I-5", "Initiative", "Closed")]
        self.assertEqual(["I-2", "I-3"], [i["key"] for i in cases if self.cr.initiative_needs_spike_check(i)])
        self.assertEqual(["F-1", "I-1", "I-3"],  # I-3: a spike blocks it
                         [i["key"] for i in cases if self.cr.initiative_fetched(i, {"I-3", "I-5"})])

    def test_initiatives_are_checked_once_refined_the_others_only_listed(self):
        init = {"type": "Initiative", "summary": "i", "priority": "Major"}
        features = {"features": [{"key": "F-1", "type": "Feature", "status": "New"},
                                 dict(init, key="I-1", status="Refinement"), dict(init, key="I-2", status="In Progress"),
                                 dict(init, key="I-3", status="In Progress"), dict(init, key="I-4", status="New")]}
        spikes = {"spike_map": {"I-3": {"spike_key": "S-3"}}}  # went through refinement

        def keys(phase):
            checked, listed = self.cr.checked_and_listed(features, spikes, phase)
            return [f["key"] for f in checked["features"]], [f["key"] for f in listed]
        self.assertEqual((["F-1", "I-1"], ["I-2", "I-3", "I-4"]), keys("refinement"))
        self.assertEqual((["F-1", "I-1", "I-3"], ["I-2", "I-4"]), keys("development"))
        ongoing, stale = (self.cr.listed_entry(features["features"][i], "5.2") for i in (2, 4))
        self.assertEqual((True, True, False), (ongoing["listed"], ongoing["dormant"], stale["listed"]))
        self.assertFalse(self.cr._sets_colour(ongoing))  # never sets the colour
        html = import_module("weekly_report_html")._release({"release": "5.2", "phase": "development",
                                                             "features": [ongoing, stale]})
        self.assertIn(">Initiatives not refined (listed, not checked) (1)<", html)
        self.assertIn(">Not started (for PM: scope decision) (1)<", html)  # a New one: with the stale features

    def test_only_in_focus_active_features_raise_release_risks(self):
        blocked = {"key": "F-2", "check": "blocked", "label": "blocked by X-1", "owner": "Sam SME"}
        out = {"items": [blocked], "view": {"features": [
            {"key": "F-1", "in_focus": True, "dormant": False, "findings": []},
            {"key": "F-2", "in_focus": False, "dormant": False, "findings": [blocked]},
            {"key": "F-3", "in_focus": True, "dormant": True, "findings": [blocked]}]}}
        self.assertEqual([], self.cr._risk_findings(out))
        out["view"]["features"][1]["in_focus"] = True
        self.assertEqual([blocked], self.cr._risk_findings(out))
        self.assertEqual([blocked], self.cr._risk_findings({"items": [blocked]}))  # no view: the shared checks

    def test_one_development_end_when_pencils_down_comes_after_branch_cut(self):
        section = {"window": {"refinement_sprint": {"number": 10}, "pencils_down_sprint": {"number": 17},
                              "branch_cut_sprint": {"number": 15}, "development_window": "not scheduled yet"}}
        self.assertEqual(15, self.cr.development_end(section))
        self.assertEqual((5, 2, 3), self.cr.development_sprints(section, 13))  # 11-15, not 11-17
        # Expected progress and capacity end there too: 2 of 5 sprints done, 5 sprints of capacity.
        out = self.cr.release_health({"meta": {}, "cut_line": [], "process_gaps": {"roster_drift": []}},
                                     dict(section, release="5.1", phase="development"), features={"features": []},
                                     epics=_epics(), spikes={"spike_map": {}}, stories=_stories(), links={},
                                     current_sprint_number=13)
        self.assertEqual(40, out["expected_pct"])
        sprints = [{"number": n, "availability": 1.0} for n in range(11, 18)]
        self.assertEqual([11, 12, 13, 14, 15],
                         [x["number"] for x in self.cr.development_capacity_sprints(section, sprints)])
        self.assertEqual(50, self.cr.release_capacity(10, self.cr.development_capacity_sprints(section, sprints))[
            "capacity_sp"])
        section["window"]["pencils_down_sprint"]["number"] = 14
        self.assertEqual(14, self.cr.development_end(section))
        del section["window"]["pencils_down_sprint"]
        self.assertEqual(15, self.cr.development_end(section))

    def test_without_the_issues_an_epic_of_another_release_is_still_not_a_late_epic(self):
        moved = _epics(_epic("OCPEDGE-1", size="XL", targets=["openshift-5.2"]))
        _, f = self.feature_view(_feature(), moved, None)
        self.assertNotIn("late_large_epic", [x["check"] for x in f["findings"]])
        self.assertEqual("grey", f["colour"])  # progress still unknown
        _, f = self.feature_view(_feature(), _epics(_epic("OCPEDGE-1", size="XL")), None)
        self.assertIn("late_large_epic", [x["check"] for x in f["findings"]])

    def test_a_new_feature_with_work_placed_in_a_release_sprint_is_not_dormant(self):
        epics = _epics(_epic("OCPEDGE-1"))
        placed = _stories(_story("OCPEDGE-11", "OCPEDGE-1", sprints=[{"name": "OpenShift Edge Sprint 12"}]))
        _, f = self.feature_view(_feature(status="New"), epics, placed)
        self.assertFalse(f["dormant"], f["dormant_reason"])
        _, f = self.feature_view(_feature(status="New"), epics, _stories(_story("OCPEDGE-11", "OCPEDGE-1")))
        self.assertTrue(f["dormant"])  # no activity evidence: still dormant

    def test_the_schedule_counts_only_the_releases_work(self):
        # All 5.1 work is done; the epic moved to 5.2 is still open: on schedule, not behind.
        epics = _epics(_epic("OCPEDGE-1"), _epic("OCPEDGE-2", targets=["openshift-5.2"]))
        stories = _stories(_story("OCPEDGE-11", "OCPEDGE-1", status="Closed"), _story("OCPEDGE-21", "OCPEDGE-2"))
        _, f = self.feature_view(_feature(), epics, stories)
        self.assertEqual(50.0, f["done_pct"])  # the display keeps every epic
        self.assertEqual("green", f["colour"], f["label"])
        self.assertEqual([], [x for x in f["findings"] if x["colour"] == "red"])
        self.assertEqual(100.0, rules.schedule_pct(rules.feature_progress(FEAT, epics, stories, release="5.1")))

    def test_a_minor_zero_release_keeps_its_zero(self):
        self.assertTrue(rules.version_matches(["openshift-5.0.z"], "5.0"))
        self.assertTrue(rules.version_matches(["openshift-5.0.0"], "5.0"))
        self.assertTrue(rules.version_matches(["openshift-5.0"], "5.0.0"))
        self.assertFalse(rules.version_matches(["openshift-5.1"], "5.0"))
        self.assertFalse(rules.version_matches(["openshift-5"], "5.0"))

    def test_the_views_own_findings_are_owner_actions_too(self):
        # Remaining work with nobody assigned: no_contributors (red) comes from the view, not the
        # shared checks; it is an owner action, so the feature is not counted on track.
        epics = _epics(_epic("OCPEDGE-1"))
        stories = _stories(_story("OCPEDGE-11", "OCPEDGE-1", status="Closed"),
                           _story("OCPEDGE-12", "OCPEDGE-1", assignee=None))
        out = {"release": "5.1", "phase": "development", "scope_sp": 3, "capacity_sp": 30, "items": []}
        view = self.cr.development_view(out, self.SECTION, {"features": [_feature()]}, epics, stories, None, 50.0, 13)
        found = [x["check"] for x in view["features"][0]["findings"]]
        self.assertIn("no_contributors", found)
        self.assertEqual(found, [x["check"] for x in view["owner_items"]])
        self.assertNotIn("colour", view["owner_items"][0])
        # An epic's missing QA Contact is an owner action too (build_report drops the repeat).
        out = {"release": "5.1", "phase": "development", "scope_sp": 3, "capacity_sp": 30, "items": []}
        view = self.cr.development_view(out, self.SECTION, {"features": [_feature()]}, _epics(_epic("OCPEDGE-1", qa="None")),
                                        _stories(_story("OCPEDGE-11", "OCPEDGE-1", status="Closed"),
                                                 _story("OCPEDGE-12", "OCPEDGE-1")), None, 50.0, 13)
        self.assertIn("epic_no_qa_contact", [x["check"] for x in view["owner_items"]])

    def test_an_epics_missing_qa_contact_is_shown_once_in_the_post(self):
        def gaps(*listed):
            out = {"kind": self.cr.EPIC_FIELDS, "left_out": [], "flagged": len(listed), "complete": True,
                   "epics_checked": 2, "checks": {c: [] for c, _ in self.cr.EPIC_CHECKS} | {self.cr.NO_ASSIGNEE[0]: []},
                   "epics": [{"key": k, "owner": "Erin Epic", "problems": ["no QA Contact"], "new": False}
                             for k in listed]}
            out["checks"]["no_qa_contact"] = [{"key": k} for k in listed]
            return out
        sec = {"kind": self.cr.REFINEMENT, "release": "9.2", "phase": "refinement", "refinement_sprint": 12,
               "checked": 2, "clean": 0, "risks": [], "left_out": [], "spike_needed": 0, "items": [
                   {"key": "FEAT-1", "owner": "Alex Example", "label": "epic OCPEDGE-5 has no QA Contact",
                    "check": "epic_no_qa_contact", "epic": "OCPEDGE-5"},
                   {"key": "FEAT-2", "owner": "Alex Example", "label": "epic USHIFT-7 has no QA Contact",
                    "check": "epic_no_qa_contact", "epic": "USHIFT-7"}]}
        # The Epic fields reply lists OCPEDGE-5: its owner action is dropped. USHIFT-7 is not in that
        # reply (another project): its owner action stays.
        release = self.cr.build_report(None, [sec], epic_gaps=gaps("OCPEDGE-5"))["replies"][0]
        self.assertNotIn("epic OCPEDGE-5 has no QA Contact", release)
        self.assertIn("epic USHIFT-7 has no QA Contact", release)
        # The label can carry the parent's state ("no QA Contact, feature has none"): still listed.
        noted = gaps("OCPEDGE-5")
        noted["epics"][0]["problems"] = ["no QA Contact, feature has none"]
        release = self.cr.build_report(None, [sec], epic_gaps=noted)["replies"][0]
        self.assertNotIn("epic OCPEDGE-5 has no QA Contact", release)
        # An epic under an owner past the reply's owner limit is in "+ 1 more person in the attached
        # file" (the HTML report lists it): shown once there, as a missing epic owner is.
        crowded = gaps("OCPEDGE-5")
        crowded["epics"] = [{"key": f"OCPEDGE-{90 + n}", "owner": f"Owner {n}", "new": False,
                             "problems": ["no Target Version", "no assignee"]} for n in range(self.cr.OWNER_LINE_LIMIT)
                            for _ in range(2)] + [{"key": "OCPEDGE-5", "owner": "Zed Last", "new": False,
                                                   "problems": ["no QA Contact"]}]
        crowded["flagged"] = len(crowded["epics"])
        replies = self.cr.build_report(None, [sec], epic_gaps=crowded)["replies"]
        self.assertIn("+ 1 more person in the attached file: Zed Last", replies[1])
        self.assertNotIn("epic OCPEDGE-5 has no QA Contact", replies[0])
        # An incomplete or unreadable Epic fields result lists nothing: both stay.
        for epic_gaps in (None, {"kind": self.cr.EPIC_FIELDS}):
            release = self.cr.build_report(None, [sec], epic_gaps=epic_gaps)["replies"][0]
            self.assertIn("epic OCPEDGE-5 has no QA Contact", release)
            self.assertIn("epic USHIFT-7 has no QA Contact", release)

    def test_no_contributors_counts_only_roster_people(self):
        # The remaining work belongs only to someone not on the roster: red, as in run-checks.
        epics = _epics(_epic("OCPEDGE-1"))
        stories = _stories(_story("OCPEDGE-11", "OCPEDGE-1", status="Closed"),
                           _story("OCPEDGE-12", "OCPEDGE-1", assignee="guest@example.com", display="Guest"))
        out = {"release": "5.1", "phase": "development", "scope_sp": 3, "capacity_sp": 30, "items": []}
        view = self.cr.development_view(out, self.SECTION, {"features": [_feature()]}, epics, stories, None, 50.0, 13,
                                        members=["alex@example.com"])
        self.assertIn("no_contributors", [x["check"] for x in view["features"][0]["findings"]])
        self.assertIn("no_contributors", [x["check"] for x in view["owner_items"]])
        view = self.cr.development_view(out, self.SECTION, {"features": [_feature()]}, epics, stories, None, 50.0, 13,
                                        members=["guest@example.com"])
        self.assertNotIn("no_contributors", [x["check"] for x in view["features"][0]["findings"]])

    def test_a_new_epics_missing_qa_contact_stays_an_owner_action(self):
        # The Epic fields reply covers active epics only: a New epic's missing QA Contact is shown here.
        epics = _epics(_epic("OCPEDGE-1", status="New", qa="None"))
        stories = _stories(_story("OCPEDGE-11", "OCPEDGE-1", status="Closed"), _story("OCPEDGE-12", "OCPEDGE-1"))
        out = {"release": "5.1", "phase": "development", "scope_sp": 3, "capacity_sp": 30, "items": []}
        view = self.cr.development_view(out, self.SECTION, {"features": [_feature()]}, epics, stories, None, 50.0, 13)
        self.assertIn("epic_no_qa_contact", [x["check"] for x in view["owner_items"]])

    def test_an_unknown_scope_or_capacity_keeps_the_release_from_green(self):
        epics = _epics(_epic("OCPEDGE-1"))
        stories = _stories(_story("OCPEDGE-11", "OCPEDGE-1", status="Closed"), _story("OCPEDGE-12", "OCPEDGE-1"))
        for scope, capacity in ((3, None), (None, 30)):
            out = {"release": "5.1", "phase": "development", "scope_sp": scope, "capacity_sp": capacity, "items": []}
            view = self.cr.development_view(out, self.SECTION, {"features": [_feature()]}, epics, stories, None, 50.0, 13)
            self.assertEqual("yellow", view["colour"], view["reason"])
            self.assertIn("not checked: scope vs capacity", view["reason"])
        out = {"release": "5.1", "phase": "development", "scope_sp": 3, "capacity_sp": 30, "items": []}
        view = self.cr.development_view(out, self.SECTION, {"features": [_feature()]}, epics, stories, None, 50.0, 13)
        self.assertEqual("green", view["colour"], view["reason"])

    def test_an_epic_qa_contact_of_unassigned_jira_is_no_qe_needed(self):
        # Law 12: unassigned_jira is set on purpose when an epic needs no QE; only a blank one is flagged.
        for value, blank in (("unassigned_jira", False), ({"display_name": "UNASSIGNED_JIRA"}, False),
                             ("Quinn Quality", False), (None, True), ("", True), ("None", True)):
            self.assertEqual(blank, rules.qa_blank(value), value)

    def test_a_decomposed_accent_is_no_token_boundary(self):
        self.assertFalse(rules.version_matches(["caf\u00e95.1"], "5.1"))
        self.assertFalse(rules.version_matches(["cafe\u03015.1"], "5.1"))  # the same name, decomposed
        self.assertTrue(rules.version_matches(["openshift-5.1.0"], "5.1"))
        self.assertTrue(rules.version_matches(["5.1.z"], "5.1"))
        self.assertEqual([], rules._version_numbers(["cafe\u03015.1"]))

    def test_in_the_pencils_down_sprint_an_unfinished_feature_is_red_whatever_the_expected_share(self):
        section = dict(self.SECTION, phase="pencils-down sprint")
        epics, stories = _epics(_epic("OCPEDGE-1")), _stories(_story("OCPEDGE-11", "OCPEDGE-1"))
        out = self.cr.release_health({"meta": {}, "cut_line": [], "process_gaps": {"roster_drift": []}},
                                     dict(section, phase="pencils-down sprint"), features={"features": [_feature()]},
                                     epics=epics, spikes={"spike_map": {}}, stories=stories, links={},
                                     current_sprint_number=14)
        self.assertEqual(75, out["expected_pct"])  # sprints 11-13 of 11-14 finished before this one
        f = out["view"]["features"][0]
        self.assertEqual(("red", rules.LABEL_PENCILS_DOWN), (f["colour"], f["label"]))

    def test_refinement_coverage_counts_only_the_features_that_set_the_colour(self):
        features = {"features": [_feature("OCPSTRAT-1"), _feature("OCPSTRAT-2", priority="Normal"),
                                 _feature("OCPSTRAT-3", priority="Normal")]}
        epics = _epics(_epic("OCPEDGE-1", feature="OCPSTRAT-1"), _epic("OCPEDGE-2", feature="OCPSTRAT-2"),
                       _epic("OCPEDGE-3", feature="OCPSTRAT-3"))
        # Only the in-focus feature has a closed spike and stories: counted over all three, 2 of 3 would be gaps.
        stories = _stories(_story("OCPEDGE-11", "OCPEDGE-1", status="Closed"))
        spikes = {"spike_map": {"OCPSTRAT-1": {"spike_key": "S-1", "spike_status": "Closed", "spike_missing": False}}}
        out = {"release": "5.1", "phase": "development", "scope_sp": 3, "capacity_sp": 30, "items": []}
        view = self.cr.development_view(out, self.SECTION, features, epics, stories, spikes, 50.0, 13)
        self.assertNotIn("refinement gap", view["reason"])
        self.assertEqual("green", view["colour"], view["reason"])

    def test_refinement_coverage_is_left_to_the_refinement_report(self):
        features = {"features": [_feature("OCPSTRAT-1")]}
        epics = _epics(_epic("OCPEDGE-1", feature="OCPSTRAT-1", status="Planning"))
        out = {"release": "5.1", "phase": "development", "scope_sp": 3, "capacity_sp": 30, "items": []}
        view = self.cr.development_view(out, self.SECTION, features, epics, None, {"spike_map": {}}, 50.0, 13)
        self.assertNotIn("refinement", view["reason"])  # development reports progress (2026-12-18)

    def test_an_update_after_the_report_date_is_no_activity(self):
        self.assertFalse(rules._recently_updated({"updated": "2030-03-10"}, "2030-03-01", 14))
        self.assertTrue(rules._recently_updated({"updated": "2030-02-25"}, "2030-03-01", 14))
        self.assertTrue(rules._recently_updated({"updated": "2030-03-01"}, "2030-03-01", 14))

    def test_an_epic_of_another_release_is_not_a_late_epic(self):
        epics = _epics(_epic("OCPEDGE-1", size="XL", targets=["openshift-5.2"]), _epic("OCPEDGE-2"))
        stories = _stories(_story("OCPEDGE-21", "OCPEDGE-2", status="Closed"), _story("OCPEDGE-11", "OCPEDGE-1"))
        view, f = self.feature_view(_feature(), epics, stories)
        self.assertNotIn("late_large_epic", [x["check"] for x in f["findings"]])
        self.assertEqual("green", view["colour"])

    def test_a_blocker_on_an_epic_of_another_release_does_not_set_the_colour(self):
        epics = _epics(_epic("OCPEDGE-1", targets=["openshift-5.2"]), _epic("OCPEDGE-2"))
        stories = _stories(_story("OCPEDGE-21", "OCPEDGE-2", status="Closed"), _story("OCPEDGE-11", "OCPEDGE-1"))
        blocked = [{"key": FEAT, "owner": "Sam SME", "check": "epic_blocked",
                    "label": rules.epic_blocked_by(k, "BUG-9")} for k in ("OCPEDGE-1", "OCPEDGE-2")]
        view, f = self.feature_view(_feature(), epics, stories, items=blocked)
        labels = [x["label"] for x in f["findings"] if x["check"] == "epic_blocked"]
        self.assertEqual([rules.epic_blocked_by("OCPEDGE-2", "BUG-9")], labels)  # the 5.1 epic's blocker stays
        # A done 5.1 epic keeps its blocker, and it still sets the colour.
        done = _epics(_epic("OCPEDGE-1", targets=["openshift-5.2"]), _epic("OCPEDGE-2", status="Closed"))
        view, f = self.feature_view(_feature(), done, stories, items=blocked)
        self.assertEqual([rules.epic_blocked_by("OCPEDGE-2", "BUG-9")],
                         [x["label"] for x in f["findings"] if x["check"] == "epic_blocked"])
        self.assertEqual("red", view["colour"], view["reason"])
        # A done epic of another release is still that release's: its blocker is dropped too.
        done_other = _epics(_epic("OCPEDGE-1", targets=["openshift-5.2"], status="Closed"), _epic("OCPEDGE-2"))
        view, f = self.feature_view(_feature(), done_other, stories, items=blocked)
        self.assertEqual([rules.epic_blocked_by("OCPEDGE-2", "BUG-9")],
                         [x["label"] for x in f["findings"] if x["check"] == "epic_blocked"])

    def test_a_zero_target_roster_member_is_no_contributor(self):
        roster = {"members": [{"username": "alex@example.com", "sp_target": 0}, {"username": "sam@example.com"}]}
        self.assertEqual({"sam@example.com": None}, wr.contributors(roster))
        self.assertIsNone(wr.contributors(None))

    def test_a_failed_features_view_still_explains_the_release_colour(self):
        sec = self.cr.release_health({"meta": {}}, dict(self.SECTION, phase="development"))  # no features: no view
        self.assertNotIn("view", sec)
        sec["risks"] = [{"severity": self.cr.RED, "text": "5.1: 1 feature blocked"}]
        top = self.cr.build_report(None, [sec])["top_post"]
        self.assertIn(f"{self.cr.RED} 5.1: 1 feature blocked", top)


if __name__ == "__main__":
    unittest.main()
