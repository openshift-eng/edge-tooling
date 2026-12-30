"""The weekly report's Bugs section and the check-in's story point suggestions (OCPEDGE-3114
sections 1, 4 and 6)."""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import _bug_rules as br  # noqa: E402
import weekly_report_files as wr  # noqa: E402
from tests.test_bug_triage import LEADS, ROSTER_NAMES, TODAY, WORKSTREAMS, bug  # noqa: E402
from tests import test_weekly_report_files as tf  # noqa: E402

BROWSE = "https://redhat.atlassian.net/browse/"


def comment_text(key, date, body, cid="501", whole=True):
    body = f"{body}\n{br.COMMENT_TAIL}" if whole and body.startswith(br.COMMENT_HEAD) else body
    return (f"[{key}] etcd fails after fencing\nType: Bug | Status: New | Priority: Major\n\nDescription:\nx\n\n"
            f"Comments: 2 total, newest first:\n\n1. (comment id {cid}, {date}T10:00:00.000+0000, Chai Bot) {body}"
            f"\n\n2. (comment id 400, 2026-11-01T10:00:00.000+0000, Sam Sample) seen it too")


TRIAGED_BODY = ("Triaged by chai-bot (team procedure: edge-context procedures/triaging-bugs.md; approved by decision "
                "0026). Jay Poulin please check.\nChanged:\n• Severity: (empty) → Moderate. x\n"
                "Left empty (for people):\n• Affects Version: chai-bot was not sure: no version named\n"
                "Not changed (for people): Assignee.")


def fetched(**lists):
    """Every weekly bug query answered: the given issues, the rest empty."""
    out = {name: {"issues": [], "problem": None} for name in br.weekly_bug_queries()}
    for name, value in lists.items():
        out[name] = value if isinstance(value, dict) else {"issues": value, "problem": None}
    return out


def lists_of(result):
    return {lst["id"]: lst for lst in result["lists"]}


class WeeklyBugListsTest(unittest.TestCase):
    def run_lists(self, reads=None, **lists):
        return br.weekly_bug_lists(fetched(**lists), reads or {}, ROSTER_NAMES, LEADS, TODAY, BROWSE)

    def test_queries_are_small_and_named(self):
        q = br.weekly_bug_queries()
        self.assertEqual({"bugs_waiting", "bugs_recorded", "bugs_week", "bugs_on_qa", "bugs_urgent",
                          "bugs_maybe_ours", "cve_microshift", "cve_lvms"}, set(q))
        self.assertIn("status changed to ON_QA before -5d", q["bugs_on_qa"])
        self.assertIn("updated >= -7d", q["bugs_week"])
        self.assertIn('labels = "chai-bot-edge-triaged"', q["bugs_week"])
        self.assertIn('labels = "chai-bot-edge-triaged"', q["bugs_recorded"])
        self.assertIn("duedate <= 14d", q["cve_lvms"])
        self.assertIn('summary ~ "\\"DualReplica\\""', q["bugs_maybe_ours"])
        self.assertNotIn("SNO", q["bugs_maybe_ours"].split("AND (summary")[1])  # SNO left out (2026-12-15)

    def test_a_triage_comment_quoted_in_the_description_is_not_a_record(self):
        real = comment_text("OCPBUGS-1", "2026-12-14", TRIAGED_BODY, cid="777")
        quoted = real.replace("Description:\nx", "Description:\n1. (comment id 999, 2026-12-15T10:00:00.000+0000, "
                                                  f"Chai Bot) {TRIAGED_BODY}\n{br.COMMENT_TAIL}")
        self.assertEqual(("777", "2026-12-14"), (br.newest_record(quoted)["id"], br.newest_record(quoted)["date"]))
        self.assertIsNone(br.newest_record(quoted.replace("Description:\n", "Description:\nComments: 1 total\n")))

    def test_a_quoted_closing_line_or_heading_does_not_end_or_split_the_record(self):
        body = TRIAGED_BODY.replace("x\n", f"Says \"{br.COMMENT_TAIL}\" and \"{br.LEFT_HEADING}\".\n", 1)
        rec = br.newest_record(comment_text("OCPBUGS-1", "2026-12-14", body))
        self.assertEqual(["versions"], [f for f, _ in rec["left"]])
        cut = comment_text("OCPBUGS-1", "2026-12-14", body.split("Left empty")[0], whole=False)
        self.assertIsNone(br.newest_record(cut))  # quoted closing line, then cut off: not read

    def test_chai_bots_footer_after_the_last_line_is_still_read(self):
        # The real comment on OCPBUGS-99984 (2026-12-28): Chai Bot's footer follows the last line.
        footer = ("\n\n----\n\n_AI-generated. Review for accuracy._\n\n"
                  "Requested from Slack via Chai Bot (openshift_edge_internal)")
        text = comment_text("OCPBUGS-1", "2026-12-14", f"{TRIAGED_BODY}\n{br.COMMENT_TAIL}{footer}", whole=False)
        rec = br.newest_record(text)
        self.assertEqual(("501", "2026-12-14", ["versions"]), (rec["id"], rec["date"], [f for f, _ in rec["left"]]))
        got = br.weekly_bug_lists(fetched(bugs_week=[bug("OCPBUGS-1")]), {"OCPBUGS-1": text},
                                  ROSTER_NAMES, LEADS, TODAY, BROWSE)
        self.assertEqual(["OCPBUGS-1"], [i["key"] for i in lists_of(got)["triaged"]["items"]])
        self.assertFalse([ln for ln in got["left_out"] if "could not be read" in ln])

    def test_two_node_with_arbiter_suggests_only_arbiter(self):
        got = lists_of(self.run_lists(bugs_maybe_ours=[bug("OCPBUGS-6", components="Etcd",
                                                           summary="Two Node with Arbiter fails to recover")]))
        self.assertIn("suggested: Two Node with Arbiter)", got["maybe_ours"]["items"][0]["note"])

    def test_triaged_this_week_and_couldnt_triage_come_from_the_newest_triage_comment(self):
        b5, b6, b7 = bug("OCPBUGS-5"), bug("OCPBUGS-6", components="Logical Volume Manager Storage"), bug("OCPBUGS-7")
        reads = {"OCPBUGS-5": comment_text("OCPBUGS-5", "2026-12-14", TRIAGED_BODY),
                 "OCPBUGS-6": comment_text("OCPBUGS-6", "2026-12-15", "Triaged by chai-bot (team procedure: "
                                           "x). Doug Hensel please check.", cid="777"),
                 "OCPBUGS-7": comment_text("OCPBUGS-7", "2026-11-20", "Triaged by chai-bot (team procedure: x).")}
        got = self.run_lists(reads, bugs_week=[b5, b6, b7])
        lists = lists_of(got)
        self.assertEqual(["OCPBUGS-5", "OCPBUGS-6"], [i["key"] for i in lists["triaged"]["items"]])  # 7: last month
        first = lists["triaged"]["items"][0]
        self.assertEqual(("TNF", "Jay Poulin"), (first["workstream"], first["owner"]))
        self.assertEqual("left for people: Affects Version", first["note"])
        self.assertEqual(f"{BROWSE}OCPBUGS-6?focusedCommentId=777", lists["triaged"]["items"][1]["comment_url"])
        self.assertEqual(["OCPBUGS-5"], [i["key"] for i in lists["untriaged"]["items"]])
        self.assertEqual("Affects Version: chai-bot was not sure: no version named",
                         lists["untriaged"]["items"][0]["note"])
        self.assertIn("• 2 bugs triaged by chai-bot this week: team leads, check them (TNF 1, LVMS 1)", got["lines"])
        self.assertIn("• 1 bug couldn't be triaged by chai-bot: team leads needed", got["lines"])

    def test_no_person_counts_a_team_account_as_no_person(self):
        got = lists_of(self.run_lists(bugs_recorded=[
            bug("USHIFT-3", components="", assignee="MicroShift Team"), bug("OCPBUGS-4", assignee=""),
            bug("OCPBUGS-5", assignee="Alex Example")]))
        items = got["no_person"]["items"]
        self.assertEqual(["OCPBUGS-4", "USHIFT-3"], [i["key"] for i in items])
        self.assertEqual(("MicroShift", "Pablo Acevedo", "assigned to MicroShift Team"),
                         (items[1]["workstream"], items[1]["owner"], items[1]["note"]))

    def test_a_triage_comment_cut_off_before_its_end_is_unread(self):
        cut = comment_text("OCPBUGS-5", "2026-12-14", TRIAGED_BODY.split("Left empty")[0], whole=False)
        got = self.run_lists({"OCPBUGS-5": cut}, bugs_week=[bug("OCPBUGS-5")])
        self.assertEqual([], lists_of(got)["triaged"]["items"])  # what it left is not known
        self.assertTrue(any("could not be read, not counted (OCPBUGS-5)" in x for x in got["left_out"]))

    def test_couldnt_triage_lists_only_fields_still_empty(self):
        reads = {"OCPBUGS-5": comment_text("OCPBUGS-5", "2026-12-14", TRIAGED_BODY)}
        got = lists_of(self.run_lists(reads, bugs_week=[bug("OCPBUGS-5", versions=["4.20"])]))  # a lead set it
        self.assertEqual(["OCPBUGS-5"], [i["key"] for i in got["triaged"]["items"]])  # the history stays
        self.assertEqual([], got["untriaged"]["items"])

    def test_a_rule_discrepancy_is_listed_with_its_note(self):
        done = {br.QA_CONTACT: "Kasturi Narra", "versions": ["4.20"], br.STORY_POINTS: "3", br.SEVERITY: "Low",
                "priority": "Normal", br.RELEASE_BLOCKER: "Proposed"}
        got = lists_of(self.run_lists(bugs_waiting=[bug("OCPBUGS-8", components="Logical Volume Manager Storage",
                                                         **done)]))
        self.assertEqual(["OCPBUGS-8"], [i["key"] for i in got["untriaged"]["items"]])
        self.assertIn("LVMS and MicroShift bugs are Rejected", got["untriaged"]["items"][0]["note"])

    def test_waiting_bugs_give_the_old_and_sno_lists(self):
        old = bug("OCPBUGS-1", created="2026-01-02")
        sno = bug("OCPBUGS-2", components="Installer / Single Node OpenShift", assignee="Someone Else")
        sno_ours = bug("OCPBUGS-3", components="Installer / Single Node OpenShift", assignee="Alex Example")
        got = lists_of(self.run_lists(bugs_waiting=[old, sno, sno_ours]))
        self.assertEqual(["OCPBUGS-1"], [i["key"] for i in got["old"]["items"]])
        self.assertEqual("filed 2026-01-02", got["old"]["items"][0]["note"])
        self.assertEqual(["OCPBUGS-2"], [i["key"] for i in got["sno"]["items"]])  # 3: someone on the team: triaged
        self.assertEqual("Jay Poulin", got["sno"]["items"][0]["owner"])

    def test_a_customer_case_with_only_team_lead_fields_left_is_listed_for_the_team_lead(self):
        done = {br.QA_CONTACT: "Doug Hensel", "versions": ["4.20"], br.STORY_POINTS: "3", br.SEVERITY: "",
                br.CASE_FIELDS[0]: "1"}  # every field chai-bot may set is set
        case = bug("OCPBUGS-4", **done)
        got = lists_of(self.run_lists(bugs_waiting=[case, case]))
        self.assertEqual(["OCPBUGS-4"], [i["key"] for i in got["untriaged"]["items"]])  # once
        note = got["untriaged"]["items"][0]["note"]
        self.assertTrue(note.startswith("Customer case; Severity: customer case: for the team lead"), note)

    def test_urgent_on_qa_and_possibly_ours(self):
        result = self.run_lists(
            bugs_urgent=[bug("OCPBUGS-9", priority="Critical", components="Logical Volume Manager Storage"),
                         bug("OCPBUGS-8", priority="Blocker", assignee="Alex Example")],
            bugs_on_qa=[bug("OCPBUGS-7", customfield_10470="[@Kasturi Narra](mention:712020:dddd)")],
            bugs_maybe_ours=[bug("OCPBUGS-6", components="Etcd", summary="TNF: etcd quorum lost"),
                             bug("OCPBUGS-5", components="Documentation", summary="Document TNF"),
                             bug("OCPBUGS-4", components="Etcd", summary="nothing of ours")])
        got = lists_of(result)
        self.assertEqual(["OCPBUGS-9"], [i["key"] for i in got["urgent"]["items"]])
        self.assertEqual("Kasturi Narra", got["on_qa"]["items"][0]["owner"])
        self.assertEqual(["OCPBUGS-6"], [i["key"] for i in got["maybe_ours"]["items"]])
        self.assertIn("suggested: Two Node Fencing", got["maybe_ours"]["items"][0]["note"])
        self.assertIn("• 1 Blocker or Critical bug has no assignee: OCPBUGS-9 (LVMS)", result["lines"])
        self.assertIn("• 1 bug ON_QA for over 5 days, not verified: QA contacts, verify or move back", result["lines"])
        self.assertIn("• 1 new bug may be ours (filed under another component): team leads, take a look",
                      result["lines"])

    def test_cve_trackers_are_one_count_per_workstream_and_never_a_post_line(self):
        result = self.run_lists(cve_microshift=[bug("OCPBUGS-1", duedate="2026-12-01"),
                                                bug("OCPBUGS-2", duedate="2026-12-20")])
        ms = next(c for c in result["cve"] if c["workstream"] == "MicroShift")
        self.assertEqual((1, 1), (ms["overdue"], ms["due_soon"]))
        self.assertNotIn("duedate", ms["jql_open"])
        self.assertFalse(any("CVE" in line for line in result["lines"]))

    def test_a_query_not_read_leaves_only_its_list_out(self):
        result = self.run_lists(bugs_on_qa={"issues": [], "problem": "page 2 failed"})
        got = lists_of(result)
        self.assertEqual("page 2 failed", got["on_qa"]["not_read"])
        self.assertIsNone(got["urgent"]["not_read"])
        self.assertEqual(["bugs on qa: page 2 failed"], result["left_out"])
        self.assertIn("• ⚠️ 1 bug list not read (Bugs in ON_QA for over 5 days, not verified): reason in the attached page",
                      result["lines"])

    def test_a_quiet_week_has_no_bug_lines(self):
        self.assertEqual([], self.run_lists()["lines"])


class BugSectionEngineTest(unittest.TestCase):
    """The weekly engine's Bugs block: built from this run's fetches, never stopping the report."""

    def engine(self):
        state = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(state))
        e = wr.Engine(state, {"today": TODAY.isoformat()})
        e.roster = {"contacts": [], "members": []}
        return e

    def fetch(self, issues, complete=True):
        return {"issues": issues, "fetch": {"complete": complete, "problems": [] if complete else ["boom"]}}

    def test_a_failed_query_is_left_out_and_the_rest_is_shown(self):
        e = self.engine()
        e.ask = lambda calls: [json.dumps({"content": WORKSTREAMS})]
        page = {"key": "OCPBUGS-9", "summary": "x", "priority": {"name": "Critical"}, "assignee": None,
                "components": [{"name": "Two Node Fencing"}], "status": {"name": "New"}, "created": "2026-12-10"}
        out = e.bug_section({"bugs_urgent": self.fetch([page]), "bugs_on_qa": self.fetch([], complete=False)},
                            [], ("github_file_content", {}, 1))
        lists = lists_of(out)
        self.assertEqual(["OCPBUGS-9"], [i["key"] for i in lists["urgent"]["items"]])
        self.assertEqual("Jay Poulin", lists["urgent"]["items"][0]["owner"])
        self.assertEqual("boom", lists["on_qa"]["not_read"])
        self.assertIn({"what": "Bugs section", "why": "bugs on qa: boom"}, e.missing)

    def test_a_read_cut_off_before_its_triage_comment_is_unread_not_dropped(self):
        e = self.engine()
        e.ask = lambda calls: [json.dumps({"content": WORKSTREAMS})]
        whole = comment_text("OCPBUGS-5", "2026-12-14", TRIAGED_BODY)
        e.read_cache = {"OCPBUGS-5": whole[:whole.index("Comments:")],  # cut before the comments
                        "OCPBUGS-6": comment_text("OCPBUGS-6", "2026-12-14", TRIAGED_BODY)}
        week = self.fetch([{"key": k, "summary": "x", "priority": {"name": "Major"}, "assignee": None,
                            "components": [{"name": "Two Node Fencing"}], "status": {"name": "New"},
                            "created": "2026-12-10"} for k in ("OCPBUGS-5", "OCPBUGS-6")])
        out = e.bug_section({"bugs_week": week}, ["OCPBUGS-5", "OCPBUGS-6"], ("github_file_content", {}, 1))
        self.assertEqual(["OCPBUGS-6"], [i["key"] for i in lists_of(out)["triaged"]["items"]])
        self.assertTrue(any("OCPBUGS-5" in why and "could not be read" in why for why in out["left_out"]),
                        out["left_out"])

    def test_a_read_of_another_issue_is_unread_not_counted_for_this_bug(self):
        e = self.engine()
        e.ask = lambda calls: [json.dumps({"content": WORKSTREAMS})]
        e.read_cache = {"OCPBUGS-5": comment_text("OCPBUGS-6", "2026-12-14", TRIAGED_BODY)}  # 6's text for 5
        week = self.fetch([{"key": "OCPBUGS-5", "summary": "x", "priority": {"name": "Major"}, "assignee": None,
                            "components": [{"name": "Two Node Fencing"}], "status": {"name": "New"},
                            "created": "2026-12-10"}])
        out = e.bug_section({"bugs_week": week}, ["OCPBUGS-5"], ("github_file_content", {}, 1))
        self.assertEqual([], lists_of(out)["triaged"]["items"])
        self.assertTrue(any("OCPBUGS-5" in why for why in out["left_out"]), out["left_out"])
        # A cut-off read of this bug that holds its triage comment still counts.
        whole = comment_text("OCPBUGS-5", "2026-12-14", TRIAGED_BODY)
        e.read_cache = {"OCPBUGS-5": whole[:whole.index("2. (comment id 400")]}
        out = e.bug_section({"bugs_week": week}, ["OCPBUGS-5"], ("github_file_content", {}, 1))
        self.assertEqual(["OCPBUGS-5"], [i["key"] for i in lists_of(out)["triaged"]["items"]])

    def test_anything_unexpected_leaves_the_section_out_with_the_reason(self):
        e = self.engine()
        e.ask = lambda calls: (_ for _ in ()).throw(ValueError("odd answer"))
        self.assertIsNone(e.bug_section({}, [], ("github_file_content", {}, 1)))
        self.assertEqual([{"what": "Bugs section", "why": "ValueError: odd answer"}], e.missing)


class BugRoundsTest(unittest.TestCase):
    """The Bugs section's queries go in the report's first wave and its reads in the second: a normal
    week takes no more rounds with them than without."""

    def test_the_bug_queries_add_no_round(self):
        _, _without, rounds_without = tf.run_script(tf.ch.day(14, 2), 14)
        _, with_bugs, rounds_with = tf.run_script(tf.ch.day(14, 2), 14, bugs=True)
        self.assertEqual("report", with_bugs["status"], with_bugs.get("text"))
        self.assertEqual(len(rounds_without), len(rounds_with))
        self.assertLessEqual(len(rounds_with), 11)
        asked = {r["args"]["jql"] for rnd in rounds_with for r in rnd if r["tool"] == "query_jira"}
        for jql in br.weekly_bug_queries().values():
            self.assertTrue(any(jql in a for a in asked), jql)


class ParallelRoundTest(unittest.TestCase):
    """Which rounds may be made at once, and their answers filed whatever order they come in."""

    def reqs(self, *tools):
        return [{"id": f"r1.{n}", "tool": t, "args": {"issue_key": f"OCPBUGS-{n}", "jql": f"q{n}"}, "key": str(n)}
                for n, t in enumerate(tools, 1)]

    def test_pages_and_keyed_reads_are_parallel_two_of_an_unkeyed_tool_are_not(self):
        self.assertTrue(wr.round_out(1, self.reqs("query_jira", "get_jira_issue", "get_jira_issue"))["parallel"])
        self.assertTrue(wr.round_out(1, self.reqs("list_jira_board_sprints", "github_file_content"))["parallel"])
        self.assertFalse(wr.round_out(1, self.reqs("github_file_content", "github_file_content"))["parallel"])

    def test_reads_answered_in_reverse_are_filed_by_their_issue(self):
        reqs = self.reqs("get_jira_issue", "get_jira_issue", "github_pr_checks")
        reqs[2]["args"] = {"repo": "openshift/a", "pr_number": 7}
        entries = [("T1", {"tool": "github_pr_checks", "result": json.dumps(
                       {"status": "ok", "repo": "openshift/a", "pr_number": 7})}),
                   ("T2", {"tool": "get_jira_issue", "result": "[OCPBUGS-2] two\nType: Bug"}),
                   ("T3", {"tool": "get_jira_issue", "result": "[OCPBUGS-1] one\nType: Bug"})]
        pairs = dict(wr._keyed_pairs(reqs, entries))
        self.assertEqual(("r1.3", "r1.2", "r1.1"), (pairs["T1"]["id"], pairs["T2"]["id"], pairs["T3"]["id"]))


    def test_two_reads_of_one_issue_are_filed_in_call_order(self):
        reqs = self.reqs("get_jira_issue", "get_jira_issue")
        reqs[1]["args"] = dict(reqs[0]["args"])  # the same issue twice: made one at a time
        entries = [("T1", {"tool": "get_jira_issue", "result": "Error: timeout"}),
                   ("T2", {"tool": "get_jira_issue", "result": f"[{reqs[0]['args']['issue_key']}] x\nType: Bug"})]
        self.assertIsNone(wr._keyed_pairs(reqs, entries))  # filed by call order, not by the key

    def test_a_lookup_added_by_the_coordinator_is_dropped_unread(self):
        reqs = self.reqs("get_jira_issue", "get_jira_issue", "query_jira")
        one, two = (f"[{r['args']['issue_key']}] x\nType: Bug" for r in reqs[:2])
        entries = [("T1", {"tool": "get_jira_issue", "result": one}),
                   ("T2", {"tool": "get_jira_issue", "result": one}),  # asked twice
                   ("T3", {"tool": "get_jira_issue", "result": "[OCPSTRAT-9] never asked\nType: Feature"}),
                   ("T4", {"tool": "get_jira_issue", "result": two}), ("T5", {"tool": "query_jira", "result": "p"})]
        self.assertEqual(["T1", "T4", "T5"], [label for label, _ in wr._without_extra_reads(reqs, entries)])
        # Redone instead: a failed answer names nothing, a page has no name, a write round.
        failed = [*entries[:2], ("T3", {"tool": "get_jira_issue", "result": "Error: timeout"}), *entries[3:]]
        self.assertIsNone(wr._without_extra_reads(reqs, failed))
        self.assertIsNone(wr._without_extra_reads(reqs, [*entries[:1], *entries[3:], ("T6", entries[4][1])]))
        write = [dict(reqs[0], tool="comment_on_jira_issue"), *reqs[1:]]
        self.assertIsNone(wr._without_extra_reads(write, entries))

class PointSuggestionTest(unittest.TestCase):
    """Story point suggestions before planning (section 6): the check-in asks chai-bot to size the
    next sprint's unpointed tickets and posts them as suggestions; nothing is written."""

    def test_a_spike_is_sized_by_timebox_up_to_3(self):
        kind = lambda name: {"issue_type": {"name": name}}  # noqa: E731
        self.assertEqual((1, 2, 3), wr.points_scale(kind("Spike")))
        self.assertIn(8, wr.points_scale(kind("Story")))

    def world(self):
        cw = tf.checkin_world()
        cw["unpointed"] = {"OCPEDGE-90": tf.B("OCPEDGE-90", summary="Add a metric"),
                           "OCPBUGS-91": tf.B("OCPBUGS-91", "Bug", status="New", summary="A crash")}
        cw["details"].update({"OCPEDGE-90": ([], None), "OCPBUGS-91": ([], None)})
        return cw

    def run_checkin(self, cw, judgements):
        fake = tf.FakeCheckin(cw)
        with tempfile.TemporaryDirectory() as state:
            out = wr.step(state, inputs={"today": "2026-11-30"}, mode="checkin")
            judged = None
            while out["status"] in ("fetch", "judge"):
                if out["status"] == "judge":
                    judged = out
                    out = wr.step(state, judgements=json.dumps(judgements))
                    continue
                out = wr.step(state, **tf.answer_round(out["requests"], fake.answer))
            return out, judged

    def test_the_next_sprints_unpointed_tickets_get_suggestions(self):
        sure = {"OCPEDGE-90": {br.STORY_POINTS: {"value": 8, "reason": "New metric across two operators.", "sure": True}},
                "OCPBUGS-91": {br.STORY_POINTS: {"value": 8, "reason": "Too big for a bug.", "sure": True}}}
        out, judged = self.run_checkin(self.world(), sure)
        self.assertEqual({"OCPEDGE-90", "OCPBUGS-91"}, {b["key"] for b in judged["bugs"]})
        allowed = {b["key"]: b["fields"][0]["allowed"] for b in judged["bugs"]}
        self.assertEqual([1, 2, 3, 5], allowed["OCPBUGS-91"])  # bugs: the team's bug scale
        self.assertEqual([1, 2, 3, 5, 8, 13], allowed["OCPEDGE-90"])
        # One line in the top message; the suggestions are a column on the page (DM test, 2026-12-17).
        top = out["text"].split(wr.THREAD_DETAILS)[0]
        self.assertIn(":1234: *2 tickets in Sprint 298 have no story points*: the page suggests a value for 1; "
                      "accept or change it in Jira", top)
        self.assertNotIn("New metric across two operators", out["text"])
        page = out["html"]
        self.assertIn("Tickets with no story points in Sprint 298", page)
        self.assertIn("<th scope=\"col\"><span class=\"h\">Suggested points</span></th>", page)
        self.assertRegex(page, r"OCPEDGE-90.*?<td>8</td><td>New metric across two operators\.</td>")
        self.assertRegex(page, r"OCPBUGS-91.*?<td>no suggestion</td><td>not an allowed value \(8\)</td>")

    def test_a_ticket_whose_text_was_not_read_gets_no_suggestion(self):
        cw = self.world()
        del cw["details"]["OCPBUGS-91"]  # its detail read fails, also when sent again
        sure = {"OCPEDGE-90": {br.STORY_POINTS: {"value": 3, "reason": "One metric.", "sure": True}}}
        out, judged = self.run_checkin(cw, sure)
        self.assertEqual(["OCPEDGE-90"], [b["key"] for b in judged["bugs"]])
        self.assertRegex(out["html"], r"OCPBUGS-91.*?<td>no suggestion</td><td>description could not be read</td>")

    def test_an_owner_with_only_a_suggestion_is_tagged_with_their_slack_mention(self):
        cw = self.world()
        cw["unpointed"]["OCPEDGE-90"] = tf.B("OCPEDGE-90", summary="Add a metric", assignee="Morgan Manager")
        sure = {"OCPEDGE-90": {br.STORY_POINTS: {"value": 3, "reason": "One metric.", "sure": True}}}
        out, _ = self.run_checkin(cw, sure)
        cc = out["text"].splitlines()[-1]
        self.assertIn("<@U000TEST3>", cc)
        self.assertNotIn("Morgan Manager", cc)

    def test_an_unassigned_suggestion_tags_nobody(self):
        cw = tf.checkin_world()
        for name in ("not_started", "candidates", "in_progress", "unassigned"):
            cw[name] = {p: {} for p in cw[name]}
        cw.update(no_sprint={}, epics_nc={}, issues_nc={})
        cw["unpointed"] = {"OCPEDGE-90": tf.B("OCPEDGE-90", summary="Add a metric", assignee="Unassigned")}
        cw["details"].update({"OCPEDGE-90": ([], None)})
        sure = {"OCPEDGE-90": {br.STORY_POINTS: {"value": 3, "reason": "One metric.", "sure": True}}}
        out, _ = self.run_checkin(cw, sure)
        self.assertIn("OCPEDGE-90", out["html"])  # still on the page
        self.assertNotIn("CC: No owner", out["text"])
        self.assertNotIn("1 person has tickets to update", out["text"])

    def test_no_unpointed_ticket_asks_nothing(self):
        out, judged = self.run_checkin(tf.checkin_world(), {})
        self.assertIsNone(judged)
        self.assertNotIn("Story point suggestions", out["text"])


class ReviewFixesTest(unittest.TestCase):
    def test_on_qa_counts_from_the_last_time_the_bug_entered_on_qa(self):
        q = br.weekly_bug_queries()["bugs_on_qa"]
        self.assertIn("status changed to ON_QA before -5d", q)
        self.assertIn("NOT status changed to ON_QA after -5d", q)

    def test_a_triage_comment_not_read_is_not_counted_as_triaged_this_week(self):
        got = br.weekly_bug_lists(fetched(bugs_week=[bug("OCPBUGS-5")]), {"OCPBUGS-5": None}, ROSTER_NAMES, LEADS,
                                  TODAY, BROWSE)
        self.assertEqual([], lists_of(got)["triaged"]["items"])
        self.assertTrue(any("could not be read, not counted (OCPBUGS-5)" in x for x in got["left_out"]))

    def test_a_whole_read_without_the_triage_comment_is_listed_as_unread(self):
        # The read shows only the newest comments: the labelled bug's older triage comment is not
        # in it, so the bug is in the unread note, never silently in neither list.
        text = "[OCPBUGS-5] Upgrade fails\nType: Bug | Status: New\n\nComments: 4 total, newest first:\n\n1. (Sam, 2026-12-15) ping"
        got = br.weekly_bug_lists(fetched(bugs_week=[bug("OCPBUGS-5")]), {"OCPBUGS-5": text}, ROSTER_NAMES, LEADS,
                                  TODAY, BROWSE)
        self.assertEqual([], lists_of(got)["triaged"]["items"])
        self.assertTrue(any("could not be read, not counted (OCPBUGS-5)" in x for x in got["left_out"]))

    def test_a_ticket_judgement_that_is_not_an_object_is_no_suggestion(self):
        with tempfile.TemporaryDirectory() as d:
            engine = wr.CheckinEngine(d, {"today": "2026-12-16"})
            with open(os.path.join(d, wr.JUDGEMENTS_FILE), "w") as fh:
                json.dump({"OCPEDGE-1": "3", "OCPEDGE-2": {br.STORY_POINTS: "x"}}, fh)
            issues = [{"key": k, "summary": "s", "issue_type": {"name": "Story"}} for k in ("OCPEDGE-1", "OCPEDGE-2")]
            got = engine.point_suggestions(issues, {}, 2)
        self.assertEqual([None, None], [r["value"] for r in got["rows"]])


if __name__ == "__main__":
    unittest.main()


class FridayHeadsUpTest(unittest.TestCase):
    REPORT = {"top_post_text": "🟡 *Edge weekly health · Sprint 299, day 5 of 15*\nsprint line\n3 people have items",
              "cc": ["CC: x"]}

    def test_friday_adds_the_siren_title_and_the_monday_line(self):
        top = wr.weekly_post(self.REPORT, "2027-01-08").split("\n" + wr.THREAD_DETAILS)[0]
        self.assertEqual(["🚨 🟡 *Friday heads-up · Edge weekly health · Sprint 299, day 5 of 15*", wr.FRIDAY_HEADS_UP,
                          "sprint line", "3 people have items"], top.splitlines())

    def test_monday_is_unchanged(self):
        self.assertEqual(wr.weekly_post(self.REPORT), wr.weekly_post(self.REPORT, "2027-01-11"))

