"""The weekly report page's Features and Bugs sections (OCPEDGE-3114).

With them the page gains a Features part (one block per release in progress: bars, groups,
epics, the refinement checklist), a Bugs part and a CVEs part, each in the nav. Every feature
and bug row carries its owner for the name picker. All data is synthetic.
"""

import os
import re
import sys
import unittest
from urllib.parse import quote, unquote

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import weekly_report_html as wh  # noqa: E402

SPRINT = {"sprint": "Test Sprint 11", "week": 2, "mode": "mid-sprint", "committed_sp": 8,
          "burndown": {"done_sp": 5, "total_sp": 8, "expected_done_sp": 3.3, "status": "On Track"}}
REPORT = {"findings": [{"section": "Sprint health", "owner": "Alex Example", "key": "TEST-2", "labels": ["unpointed"]}],
          "team_actions": [], "left_out": []}
TODAY = "2030-01-28"


def epic(key, **kw):
    base = {"key": key, "summary": f"Epic {key}", "status": "In Progress", "done_pct": 50.0, "issues": 4, "open": 2,
            "unpointed": 1, "blocked": 0, "unassigned": 0, "empty": False, "closed_with_open": False, "excluded": False}
    return dict(base, **kw)


def feature(key, **kw):
    base = {"key": key, "summary": f"Feature {key}", "status": "In Progress", "priority": "Major",
            "owner": "Alex Example", "in_focus": True, "dormant": False, "dormant_reason": "", "colour": "yellow",
            "label": "", "done_pct": 62.5, "issues": 15, "unpointed": 4, "color_status": "", "findings": [],
            "epics": [], "excluded": [], "checklist": []}
    return dict(base, **kw)


def release(features, **kw):
    base = {"release": "5.2", "phase": "development", "colour": "yellow",
            "reason": "2 of 9 features behind schedule, 1 feature blocked", "expected_pct": 33, "dev_left": 4,
            "dev_total": 6, "capacity_line": "", "release_checks": [], "left_out": [], "features": features}
    return dict(base, **kw)


def bug_list(id_, title, items, who="", not_read=None):
    return {"id": id_, "title": title, "who": who, "items": items, "not_read": not_read}


def page(features=None, bugs=None):
    return wh.render(REPORT, SPRINT, [], None, {}, TODAY, features=features, bugs=bugs)


def section(text, sid):
    return re.search(rf'<section class="part [^"]*" id="{sid}".*?</section>\n', text, re.S).group(0)


class PartsTest(unittest.TestCase):
    def test_the_nav_lists_only_the_parts_given(self):
        def nav(text):
            return re.findall(r'href="#(\w+)"', re.search(r'<nav class="secnav".*?</nav>', text).group(0))
        self.assertEqual(nav(page()), ["sprint"])
        self.assertEqual(nav(page(features=[])), ["sprint", "features"])
        self.assertEqual(nav(page([], {"lists": []})), ["sprint", "features", "bugs", "cves"])
        self.assertNotIn('id="bugs"', page(features=[]))

    def test_the_parts_are_tabs_after_the_team_actions(self):
        text = page([], {"lists": []})
        self.assertIn('<nav class="secnav" role="tablist" aria-label="Parts">', text)
        self.assertIn('<a class="s-feature" href="#features" role="tab" aria-controls="features">', text)
        self.assertIn('id="features" role="tabpanel"', text)
        self.assertIn('section.part[data-off] { display:none; }', text)  # one part shown at a time
        self.assertIn("history.replaceState(null, \"\", \"#\" + id)", text)  # the tab is kept in the link


class FeaturesTest(unittest.TestCase):
    def test_development_release_has_header_bar_marker_and_text(self):
        text = section(page([release([feature("OCPSTRAT-1", colour="red", label="behind schedule: 10% done vs 33% expected",
                                              color_status="Yellow",
                                              findings=[{"label": "no QA Contact on OCPEDGE-9", "check": "epic_no_qa_contact",
                                                         "colour": "yellow", "epic": "OCPEDGE-9"},
                                                        {"label": "epic OCPEDGE-9 has no owner", "colour": "yellow"},
                                                        {"label": "no Doc Contact", "colour": "info"},
                                                        {"label": "refined: finish test plan spike TP-1",
                                                         "colour": "todo"}])],
                                     capacity_line="120 story points still open",
                                     release_checks=[["red", "Over half the features not refined"]],
                                     left_out=["Status Summary: not readable"])]), "features")
        self.assertIn("🟡 5.2 release · development</h3>", text)
        self.assertIn("2 of 9 features behind schedule, 1 feature blocked · 4 of 6 development sprints left", text)
        self.assertIn('<span class="fill red" style="width:62.5%"></span><span class="mark" style="left:33%"></span>', text)
        self.assertIn("62% done (4 of 15 unpointed)", text)
        self.assertIn("behind schedule: 10% done vs 33% expected", text)
        # Grouped (2026-12-21): the feature's own, each epic's under its key (said once), the to-dos.
        self.assertIn('<dl class="fgroups"><dt>Feature</dt><dd><span class="fi">\u2139\ufe0f no Doc Contact</span></dd>'
                      '<dt><a href="https://redhat.atlassian.net/browse/OCPEDGE-9">OCPEDGE-9</a></dt>'
                      '<dd><span class="fi">🟡 no QA Contact on OCPEDGE-9</span><span class="fi">🟡 has no owner</span></dd>'
                      '<dt>To do</dt><dd><span class="fi todo">⚠️ refined: finish test plan spike TP-1</span></dd></dl>',
                      text)
        # The row: 2 to fix (the info item is not counted), 1 to do.
        self.assertIn('<span class="c-n c-fix" title="items to fix">2</span><span class="c-n c-todo" title="to-dos '
                      '(spikes to close)">1</span>', text)
        self.assertIn("<li>🔴 Over half the features not refined</li>", text)
        self.assertIn("120 story points still open", text)
        self.assertIn("Left out: Status Summary: not readable", text)
        self.assertIn("Color status: Yellow", text)
        self.assertIn('<a href="https://redhat.atlassian.net/browse/OCPSTRAT-1">OCPSTRAT-1</a>', text)

    def test_all_empty_epics_and_no_issues(self):
        empty = feature("OCPSTRAT-2", colour="grey", done_pct=None, issues=0, unpointed=0,
                        epics=[epic("OCPEDGE-5", done_pct=None, issues=0, open=0, empty=True)])
        none = feature("OCPSTRAT-3", done_pct=None, issues=0, unpointed=0)
        text = section(page([release([empty, none])]), "features")
        self.assertIn('<span class="fill grey" style="width:0%"></span>', text)
        self.assertIn("0% done (no stories)", text)
        self.assertEqual(text.count("<span>no issues</span>"), 1)

    def test_lower_priority_and_dormant_groups_are_folded_after_the_focus(self):
        text = section(page([release([feature("OCPSTRAT-9", in_focus=False), feature("OCPSTRAT-1"),
                                      feature("OCPSTRAT-7", dormant=True, in_focus=False,
                                              dormant_reason="no epics and no work started")])]), "features")
        lower = text.index("<summary>Lower priority (listed, not rated) (1)</summary>")
        dormant = text.index("<summary>Not started (for PM: scope decision) (1)</summary>")
        self.assertLess(text.index('data-key="OCPSTRAT-1"'), lower)
        self.assertLess(lower, text.index('data-key="OCPSTRAT-9"'))
        self.assertLess(lower, dormant)
        self.assertLess(dormant, text.index('data-key="OCPSTRAT-7"'))
        self.assertIn("Not started: no epics and no work started", text)

    def test_refinement_shows_the_checklist_not_bars(self):
        text = section(page([release([feature("OCPSTRAT-1", checklist=[
            {"item": "Refinement spike", "ok": True, "note": "OCPEDGE-12 closed"},
            {"item": "Test plan spike", "ok": False, "note": ""},
            {"item": "Refinement spike", "ok": "progress", "colour": "yellow", "note": "OCPEDGE-13 open"}],
            epics=[epic("OCPEDGE-4")])],
            phase="refinement", dev_left=None, dev_total=None)]), "features")
        self.assertIn("5.2 release · refinement", text)
        self.assertIn('<li class="ok">✓ Refinement spike <span class="note">OCPEDGE-12 closed</span></li>', text)
        self.assertIn('<li class="no">✗ Test plan spike</li>', text)
        self.assertIn('<p class="relsub" data-all>', text)  # a picked name hides the release-wide lines
        self.assertIn('<li>🟡 Refinement spike <span class="note">OCPEDGE-13 open</span></li>', text)  # still open
        self.assertNotIn('class="bar', text)
        self.assertNotIn("development sprint", text)

    def test_epics_are_folded_with_counts_and_tags(self):
        text = section(page([release([feature("OCPSTRAT-1", epics=[
            epic("OCPEDGE-4", done_pct=75.0, issues=8, open=2, unpointed=3, blocked=1, unassigned=2),
            epic("OCPEDGE-5", done_pct=None, issues=0, open=0, empty=True),
            epic("OCPEDGE-6", status="Closed", closed_with_open=True),
            epic("OCPEDGE-3", excluded=True)], excluded=[{"key": "OCPEDGE-3", "why": "already done"}])])]), "features")
        self.assertIn('<details class="epics"><summary>4 epics</summary>', text)
        row = re.search(r"<tr><td class=\"key\"><a [^>]*>OCPEDGE-4</a>.*?</tr>", text).group(0)
        self.assertIn('<span class="fill" style="width:75%"></span></span> 75% (2 of 8 open)', row)
        self.assertNotIn('class="mark"', row)
        self.assertIn("<td>3</td><td>1</td><td>2</td>", row)
        self.assertIn('<span class="tag">empty epic</span>', text)
        self.assertIn('<span class="tag">closed with open stories</span>', text)
        self.assertIn('<span class="tag">excluded</span>', text)
        self.assertIn('Excluded: <a href="https://redhat.atlassian.net/browse/OCPEDGE-3">OCPEDGE-3</a> (already done)', text)

    def test_open_all_links_per_release_and_group(self):
        text = section(page([release([feature("OCPSTRAT-1"), feature("OCPSTRAT-2"),
                                      feature("OCPSTRAT-9", in_focus=False)])]), "features")
        release_link = wh.JIRA_SEARCH + quote("key in (OCPSTRAT-1, OCPSTRAT-2, OCPSTRAT-9) ORDER BY key", safe="")
        group_link = wh.JIRA_SEARCH + quote("key in (OCPSTRAT-9) ORDER BY key", safe="")
        self.assertIn(f'<a href="{release_link}">Open all 3 in Jira</a>', text)
        self.assertIn(f'<a href="{group_link}">Open all 1 in Jira</a>', text)
        self.assertEqual(wh.JIRA_SEARCH, "https://redhat.atlassian.net/issues/?jql=")


class FilterTest(unittest.TestCase):
    def test_feature_and_bug_rows_carry_their_owner_and_the_names_are_in_the_picker(self):
        bugs = {"lists": [bug_list("triaged", "Triaged by chai-bot this week", [
            {"key": "OCPBUGS-1", "summary": "a", "workstream": "TNF", "owner": "Jay Poulin", "note": "", "comment_url": ""},
            {"key": "OCPBUGS-2", "summary": "b", "workstream": "TNA", "owner": None, "note": "", "comment_url": ""}])]}
        text = page([release([feature("OCPSTRAT-1", owner="Sam Sme"), feature("OCPSTRAT-2", owner=None)])], bugs)
        self.assertIn('<details class="frow" data-person="Sam Sme" data-key="OCPSTRAT-1"', text)
        self.assertIn('<details class="frow" data-person="No owner" data-key="OCPSTRAT-2"', text)
        self.assertIn('<span class="c-sme">Sam Sme</span>', text)
        self.assertIn('<tr data-person="Jay Poulin" data-key="OCPBUGS-1">', text)
        self.assertIn('<tr data-person="No owner" data-key="OCPBUGS-2">', text)
        self.assertIn("<td>team lead</td>", text)
        options = re.findall(r'<option value="([^"]*)">', re.search(r'<select id="person".*?</select>', text).group(0))
        self.assertEqual(options, ["", "Alex Example", "Jay Poulin", "Sam Sme", "No owner"])  # no owner last
        self.assertIn('document.querySelectorAll("[data-person]")', text)

    def test_features_with_a_problem_come_first_the_rest_folded(self):
        text = section(page([release([
            feature("OCPSTRAT-1", colour="grey", label="early: 4 development sprints left"),
            feature("OCPSTRAT-2", colour="grey", findings=[{"label": "no epics", "colour": "red"}]),
            feature("OCPSTRAT-3", colour="yellow", label="slightly behind: 20% done vs 25% expected")])]), "features")
        smaller, calm = text.index(f"<summary>{wh.SMALLER} (1)</summary>"), text.index(f"<summary>{wh.CALM} (1)</summary>")
        self.assertLess(text.index('data-key="OCPSTRAT-2"'), smaller)  # red: shown, its dot the worst colour
        self.assertIn('<span class="c-dot"><span class="chev" aria-hidden="true">▸</span>🔴</span>', text)
        self.assertLess(smaller, text.index('data-key="OCPSTRAT-3"'))
        self.assertLess(calm, text.index('data-key="OCPSTRAT-1"'))


class BugsTest(unittest.TestCase):
    def test_lists_counts_links_empty_and_not_read(self):
        bugs = {"lists": [
            bug_list("triaged", "Triaged by chai-bot this week", [
                {"key": "OCPBUGS-1", "summary": "Etcd restarts", "workstream": "TNF", "owner": "Jay Poulin",
                 "note": "Customer case", "comment_url": "https://redhat.atlassian.net/browse/OCPBUGS-1?c=1"},
                {"key": "OCPBUGS-2", "summary": "Fencing", "workstream": "TNF", "owner": None,
                 "note": "", "comment_url": "javascript:alert(1)"}], who="team lead to check"),
            bug_list("on_qa", "ON_QA not verified for over 5 days", []),
            bug_list("sno", "SNO bugs with nobody from the team assigned", []),
            bug_list("urgent", "Blocker or Critical with no assignee", [], not_read="the query failed after its retry: 500")],
            "cve": [], "cve_not_read": None, "left_out": ["SNO list: no component"]}
        text = section(page(bugs=bugs), "bugs")
        link = wh.JIRA_SEARCH + quote("key in (OCPBUGS-1, OCPBUGS-2) ORDER BY key", safe="")
        self.assertIn('<summary>Triaged by chai-bot this week <span class="n">(2)</span></summary><p class="who">→ team '
                      'lead to check</p>', text)  # its own folded section, always
        self.assertIn(f'<a href="{link}">Open all 2 in Jira</a>', text)
        self.assertIn("<td>Customer case</td>", text)
        self.assertIn('<a href="https://redhat.atlassian.net/browse/OCPBUGS-1?c=1">chai-bot comment</a>', text)
        self.assertNotIn("javascript:", text)
        # Empty lists: one line, no table; a list not read: its reason.
        self.assertIn("No bugs this week left in ON_QA for over 5 days without being verified, or on SNO with nobody "
                      "from the team assigned.", text)
        self.assertNotIn("None this week", text)
        self.assertEqual(text.count("<table"), 1)
        self.assertIn("Blocker or Critical with no assignee: not read: the query failed after its retry: 500", text)
        self.assertIn("Left out: SNO list: no component", text)
        self.assertIn('<p class="note">none</p>', section(page(bugs=bugs), "cves"))
        empty = section(page(bugs={"lists": [bug_list("triaged", "Triaged by chai-bot this week", [])]}), "bugs")
        self.assertIn("<summary>Triaged by chai-bot this week", empty)  # shown, folded, even with none
        self.assertIn("No bug was triaged by chai-bot this week.", empty)
        failed = section(page(bugs={"lists": [bug_list("triaged", "Triaged by chai-bot this week", [], not_read="500")]}),
                         "bugs")
        self.assertNotIn("No bug needs anyone this week", failed)  # a failed read is no all-clear
        found = {c["label"]: c for c in wh.cards(dict(SPRINT, availability=0.9, overloaded=3, final_week=True,
                                                       next_sprint={"name": "Test Sprint 12", "availability": 0.55}),
                                                  [], None)}
        self.assertEqual(("90%", "55%", "3 people"), (found["Sprint 11 availability"]["big"],
                                                       found["Sprint 12 availability"]["big"],
                                                       found["Over their sprint load"]["big"]))
        start = {c["label"]: c for c in wh.cards(dict(SPRINT, mode="capacity", capacity={"capacity_sp": 40},
                                                       committed_sp=30, ready=2, issues=3, overloaded=1), [], None)}
        self.assertEqual("1 person", start["Over their sprint load"]["big"])  # planning week too
        pace = {c["label"]: c for c in wh.cards(dict(SPRINT, velocity=86.3), [], None)}["Team velocity"]
        self.assertIn("averaged over the last 3 closed sprints; the team's usual pace, not this sprint's", pace["note"])
        why = wh._sprint_why({"not_started": {"issues": 2, "sp": 5, "keys": ["A-1", "A-2"]}, "blocked": 1,
                              "parked": 0, "overloaded": 2})
        self.assertIn("2 tickets (5 SP) still To Do or New", why)
        self.assertIn("1 blocked ticket: in the table below", why)
        self.assertIn("2 people have more to-do and in-progress work than fits in the days left", why)
        self.assertNotIn("data-person", why)  # no per-person load (decision 0018)
        self.assertEqual("", wh._sprint_why({}))
        unread = {"lists": [bug_list("on_qa", "ON_QA", []), bug_list("urgent", "Urgent", [], not_read="500")],
                  "cve": [], "cve_not_read": None}
        self.assertNotIn("No bug needs anyone", section(page(bugs=unread), "bugs"))  # not an all-clear

    def test_a_long_list_is_folded_until_a_name_is_picked(self):
        items = [{"key": f"OCPBUGS-{n}", "summary": "s", "workstream": "TNF", "owner": "Jay Poulin", "note": ""}
                 for n in range(wh.BIG_LIST + 1)]
        text = section(page(bugs={"lists": [bug_list("old", "Bugs still New after 6 months", items)]}), "bugs")
        self.assertIn('<details class="blk" id="bugs-old" data-block><summary>Bugs still New after 6 months '
                      f'<span class="n">({wh.BIG_LIST + 1})</span></summary>', text)

    def test_a_partly_read_list_shows_its_rows_and_the_note(self):
        row = {"key": "OCPBUGS-5", "summary": "Upgrade fails", "workstream": "TNF", "owner": "Jay Poulin", "note": ""}
        bugs = {"lists": [bug_list("untriaged", "Couldn't triage", [row], not_read="bugs waiting: 500")],
                "cve": [], "cve_not_read": None, "left_out": []}
        whole = page(bugs=bugs)
        text = section(whole, "bugs")
        self.assertIn('<p class="note">not read: bugs waiting: 500</p>', text)
        self.assertIn("OCPBUGS-5", text)
        self.assertIn('<option value="Jay Poulin">', whole)  # its owner is in the picker

    def test_cve_trackers_are_their_own_part_one_folded_line_per_workstream(self):
        bugs = {"lists": [], "cve": [{"workstream": "MicroShift", "overdue": 36, "due_soon": 12,
                                      "jql_open": 'project = OCPBUGS AND labels = "CVE"', "jql_due": "duedate < 14d"}],
                "cve_not_read": None, "left_out": []}
        text = section(page(bugs=bugs), "cves")
        self.assertNotIn("MicroShift", section(page(bugs=bugs), "bugs"))
        self.assertEqual(text.count("<details"), 1)
        self.assertIn('<details class="cve"><summary>MicroShift: 36 overdue, 12 due within 14 days</summary>', text)
        urls = dict((label, url) for url, label in re.findall(r'<a href="([^"]+)">([^<]+)</a>', text))
        self.assertEqual(unquote(urls["Open in Jira"].removeprefix(wh.JIRA_SEARCH)), 'project = OCPBUGS AND labels = "CVE"')
        self.assertEqual(urls["Overdue and due soon"], wh.JIRA_SEARCH + "duedate%20%3C%2014d")
        not_read = section(page(bugs=dict(bugs, cve_not_read="LVMS: search failed")), "cves")
        self.assertIn('<p class="note">not read: LVMS: search failed</p><details class="cve"><summary>MicroShift: 36 overdue',
                      not_read)
        none_read = section(page(bugs=dict(bugs, cve=[], cve_not_read="LVMS: x")), "cves")
        self.assertNotIn("<details", none_read)
        self.assertNotIn(">none<", none_read)


class EscapingTest(unittest.TestCase):
    def test_jira_text_cannot_inject_markup(self):
        evil = "<script>alert(1)</script>"
        bugs = {"lists": [bug_list("old", evil, [{"key": "OCPBUGS-1", "summary": evil, "workstream": evil,
                                                    "owner": evil, "note": evil, "comment_url": ""}], who=evil)],
                "cve": [{"workstream": evil, "overdue": 1, "due_soon": 0, "jql_open": evil, "jql_due": ""}],
                "cve_not_read": None, "left_out": [evil]}
        feats = [release([feature("OCPSTRAT-1", summary=evil, owner=evil, label=evil, status=evil,
                                  findings=[{"label": evil, "colour": "red"}],
                                  epics=[epic("OCPEDGE-1", summary=evil)])], reason=evil, left_out=[evil])]
        text = page(feats, bugs)
        body = text.split("</style>", 1)[1].split("<script>", 1)[0]
        self.assertNotIn("<script", body)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", section(text, "features"))
        self.assertIn('data-person="&lt;script&gt;alert(1)&lt;/script&gt;"', text)


class TwoLeadsTest(unittest.TestCase):
    def test_a_bug_with_two_team_leads_shows_under_each_lead(self):
        bugs = {"lists": [bug_list("untriaged", "Couldn't triage", [
            {"key": "OCPBUGS-3", "summary": "c", "workstream": "TNF, LVMS", "owner": "Jay Poulin, Pablo Acevedo",
             "note": "", "comment_url": ""}])]}
        text = page([release([feature("OCPSTRAT-1")])], bugs)
        self.assertIn('<tr data-person="Jay Poulin" data-people="[&quot;Jay Poulin&quot;, &quot;Pablo Acevedo&quot;]" '
                      'data-key="OCPBUGS-3">', text)
        options = re.search(r'<select id="person".*?</select>', text).group(0)
        for name in ("Jay Poulin", "Pablo Acevedo"):
            self.assertIn(f'<option value="{name}">', options)
        self.assertNotIn("Jay Poulin, Pablo Acevedo", options)
        self.assertIn("JSON.parse(el.dataset.people) : [el.dataset.person]", text)

    def test_an_owner_name_with_a_bar_stays_one_name(self):
        bugs = {"lists": [bug_list("untriaged", "Couldn't triage", [
            {"key": "OCPBUGS-4", "summary": "d", "workstream": "TNF", "owner": "Alex | Platform",
             "note": "", "comment_url": ""}])]}
        text = page([release([feature("OCPSTRAT-1")])], bugs)
        self.assertIn('<tr data-person="Alex | Platform" data-key="OCPBUGS-4">', text)


if __name__ == "__main__":
    unittest.main()
