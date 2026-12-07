"""weekly_report_files: the round-by-round script posts the same report as the chain test.

Each scenario runs twice on the chain test's synthetic team (``test_weekly_report_chain``):
once as ``WeeklyRun`` (the weekly SKILL's steps with the tools simulated), once through
``weekly_report_files.step`` with a fake coordinator that answers each round's requests from
the same simulated tools, in order, and hands them back as a compact object
(``{"T1": {"tool", "result"}, ...}``). The posted text must be identical, or both runs
must end with the same "not posted" line.
"""

import json
import os
import re
import sys
import tempfile
import unittest

BIN = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, BIN)
import chai_jira_adapter as ad  # noqa: E402
import weekly_report_files as wr  # noqa: E402
from tests import test_weekly_report_chain as ch  # noqa: E402
from tests.test_chai_epic_fields import EPICS_JQL  # noqa: E402
from tests.test_chai_jira_adapter import ROSTER_MD  # noqa: E402


class Recording(ch.WeeklyRun):
    """WeeklyRun that remembers every fetch it sent: query predicate → (name, items)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.specs = {}

    def wave(self, label, specs, reads=(), read_step="links"):
        for spec in specs:
            self.specs[spec["jql"]] = (spec["name"], spec["items"])
        return super().wave(label, specs, reads, read_step)


class FakeCoordinator:
    """Answers the script's requests from the chain test's simulated tools."""

    def __init__(self, w, today, specs, sandbox):
        self.w, self.specs = w, specs
        self.run = ch.WeeklyRun(w, today, sandbox)  # its simulated tools, with their own call counts
        self.run.active = None
        self.answerers, self.reads = {}, {}
        self.drop_fields = {}  # fetch name: how many of its pages come back without custom fields

    def query_jira(self, args):
        predicate = ad._page_query(args["jql"])[0]
        name, items = self.specs[predicate]
        answer = self.answerers.setdefault(name, self.run.answerer(name, items))
        text = answer(args["jql"])
        if self.drop_fields.get(name):  # the call made without its extra_fields
            self.drop_fields[name] -= 1
            text = re.sub(r"(?m)^    (?:customfield_\d+|project): .*\n?", "", text)
        return text

    def get_jira_issue(self, args):
        key = args["issue_key"]
        attempt = self.reads[key] = self.reads.get(key, 0) + 1
        name = f"get_jira_issue {key}"
        text = None if name in self.w["fail"] else self.w["issue_links"].get(key)
        flaky = self.w["flaky"].get(name) if attempt == 1 else None
        if text is not None and flaky:
            text = None if flaky == "error" else text.split("Description:")[0]
        return {"error": "tool call failed"} if text is None else text

    def list_jira_board_sprints(self, args):
        if self.w["board_error"]:
            return self.w["board_error"]  # the tool's error text
        sprints = self.run.listing()
        lines = [f"Board {args['board_id']}: {len(sprints)} sprints."]
        for s in sprints:
            lines.append(f"- {s['name']} (id {s['id']}, {s['state']}, start {s['start_date']}, end {s['end_date']})")
        return "\n".join(lines)

    def list_product_pages_entities(self, args):
        try:
            page = self.run.list_entities(**args)
        except RuntimeError as exc:
            return {"error": str(exc)}
        data = [dict(id=e["id"], shortname=f"openshift-{e['release']}") if "release" in e else e
                for e in page["data"]]
        return {"data": data, "cursor": page["cursor"]}

    def browse_product_pages_schedule(self, args):
        release = {900 + n: r for n, r in enumerate(sorted(self.w["schedules"], key=ch.sc.parse_version))}
        return self.w["schedules"].get(release.get(args["entity_id"]), [])

    def github_file_content(self, args):
        return ROSTER_MD

    def resolve_identity(self, args):
        user = ch.SLACK.get(args["identifier"])
        asked = {"kind": "email", "identifier": args["identifier"]}
        return ({"status": "ok", "input": asked, "slack_mention": f"<@{user}>"} if user
                else {"status": "not_found", "input": asked})

    def answer(self, request):
        result = getattr(self, request["tool"])(request["args"])
        return result if isinstance(result, str) else json.dumps(result)


def queries(w):
    P = w["projects"]
    return wr.Queries(
        board_id=ch.BOARD, sprint_projects=P["sprint"], epic_projects=", ".join(P["release_epics"]),
        gate_jql=ch.GATE_JQL.replace("project = OCPSTRAT", f"project = {P['features']}"),
        features_jql=ch.features_jql(w, "{release}"),
        bugs_jql=f'project = {P["bugs"]} AND fixVersion in ("{{release}}", "{{release}}.0") AND "Epic Link" is EMPTY',
        field_epics_jql=EPICS_JQL, story_projects=P["stories"], spike_projects="OCPEDGE, USHIFT",
        roster=("example/roster", "team-roster.md"))


_SEQ = [0]


_ALL_HANDLES = []


def made_out_of_order(compact, misorder):
    """The compact entries as when the coordinator makes a round's first call of a tool after
    its other calls of that tool (live, 2026-12-02: r3.26 after r3.27–r3.34), for each tool
    in ``misorder`` (tool: rounds left to do it in) with two or more calls in the round."""
    entries = list(compact.values())
    for tool, left in misorder.items():
        spots = [n for n, e in enumerate(entries) if e["tool"] == tool]
        if left and len(spots) > 1:
            first = entries[spots[0]]
            for a, b in zip(spots, spots[1:]):
                entries[a] = entries[b]
            entries[spots[-1]] = first
            misorder[tool] = left - 1
    return {f"T{n}": e for n, e in enumerate(entries, 1)}


def answer_round(requests, answer, legacy=False, misorder=None):
    """A round answered as chai-bot answers it: each query_jira page by the result_id its call
    returned, mapped to its request id (CHAI-1450), the other calls packed by compact. The
    result numbers run backwards, as when calls are made in parallel and finish out of order:
    the mapping, not the order, files each page. ``legacy`` answers as a skill copy from before
    the mapping: numbers rise in call order and every stored handle so far goes as a list."""
    compact, pages, loaded, found = {}, {}, {}, []
    for r in requests:
        text = answer(r)
        if r["tool"] == "query_jira" and not str(text).startswith("No issues found"):
            found.append((r, text))
        else:  # no result_id: compact packs it
            compact[f"T{len(compact) + 1}"] = {"tool": r["tool"], "result": text}
    if misorder:
        compact = made_out_of_order(compact, misorder)
    _SEQ[0] += len(found) + 1
    for n, (r, text) in enumerate(found):
        handle = f"[buffer:jira_query#f{_SEQ[0] - len(found) + 1 + n if legacy else _SEQ[0] - n}]"
        pages[r["id"]] = handle
        loaded[handle] = text
    if legacy:
        _ALL_HANDLES.extend(pages.values())
        return {"compact_obj": compact or None, "pages": list(_ALL_HANDLES), "loaded": loaded}
    return {"compact_obj": compact or None, "pages": pages, "loaded": loaded}


LAST_REPORT = []


def run_script(today, active, change=None, max_rounds=40, legacy=False, drop_fields=None, misorder=None):
    """The script's outcome and its rounds, answered by the fake coordinator."""
    w = ch.world(active)
    if change:
        change(w)
    with tempfile.TemporaryDirectory() as ref_dir, tempfile.TemporaryDirectory() as fake_dir, \
            tempfile.TemporaryDirectory() as state:
        ref = Recording(w, today, ch.Sandbox(ref_dir))
        report = ref(active)
        expected = ({"status": "incomplete", "text": ref.status} if report is None
                    else {"status": "report", "text": wr.weekly_post(report)})
        w2 = ch.world(active)
        if change:
            change(w2)
        fake = FakeCoordinator(w2, today, {ad._page_query(ad.page_jql(j))[0]: v for j, v in ref.specs.items()},
                               ch.Sandbox(fake_dir))
        fake.run.active = active
        fake.drop_fields = dict(drop_fields or {})
        inputs = {"today": today, "engineer_count": 3, "absences": [], "scrum_master": ch.SCRUM_MASTER}
        out, rounds = wr.step(state, inputs=inputs, queries=queries(w2)), []
        while out["status"] == "fetch":
            if len(rounds) >= max_rounds:
                raise AssertionError(f"more than {max_rounds} rounds")
            rounds.append(out["requests"])
            assert not out["loads"], "the synthetic pages shorten no value"
            out = wr.step(state, queries=queries(w2), **answer_round(out["requests"], fake.answer, legacy, misorder))
        LAST_REPORT[:] = [report]  # the reference report, for the sweep's HTML check
        return expected, out, rounds


class SprintPageCheckTest(unittest.TestCase):
    """A live run once posted 90 SP for 109: one sprint page came back without its story points
    (the call made without its extra_fields) and nothing noticed. The sprint fetch also asks for
    ``project``, set on every issue, so a page without it is not used; velocity pages carry the
    Sprint field, which must name their sprint."""

    JQL = "(project = USHIFT AND sprint = 4242) ORDER BY key DESC"
    ARGS = {"jql": JQL, "extra_fields": "customfield_10028, customfield_10014, customfield_10470, project"}
    VELOCITY = {"jql": JQL, "extra_fields": "resolutiondate, customfield_10028, customfield_10470, customfield_10020"}
    SPRINT = "customfield_10020: Edge Sprint 7 (id 4242, active, board 1, start 2030-01-01, end 2030-01-21)"

    def page(self, *fields):
        return "Found 1 issues (showing 1):\n  [USHIFT-1] x\n    Type: Task | Status: To Do\n" + "".join(
            f"    {f}\n" for f in fields)

    def test_the_sprint_fetch_asks_for_the_marker(self):
        self.assertIn(wr.MARKER_FIELD, ad.EXTRA_FIELDS["sprint_issues"])
        self.assertIn(wr.MARKER_FIELD, ad.IGNORED_FIELDS)  # never read as data, never a warning

    def test_a_page_without_the_marker_or_of_another_sprint_is_named(self):
        gap = wr.sprint_page_gap
        self.assertEqual("", gap(self.ARGS, self.page("customfield_10028: 3.0", "project: MicroShift")))
        self.assertEqual("USHIFT-1 has no project field: the call was made without its extra_fields",
                         gap(self.ARGS, self.page()))
        self.assertEqual("", gap(self.VELOCITY, self.page(self.SPRINT)))
        self.assertEqual("USHIFT-1 has no customfield_10020 field: the call was made without its extra_fields",
                         gap(self.VELOCITY, self.page()))
        self.assertEqual("USHIFT-1's Sprint field does not name sprint 4242: it is another call's page",
                         gap(self.VELOCITY, self.page(self.SPRINT.replace("4242", "4241"))))
        cut = (self.SPRINT[:40] + "; +3 more (continues: 40 of 900 characters; the full value is "
               "[buffer:jira_extra#3]; read the rest with result_page or result_tail)")
        self.assertEqual("", gap(self.VELOCITY, self.page(cut)))  # a value not shown whole is not judged
        rejected = "Invalid extra_fields entries: project. Use Jira field IDs.\n" + self.page()
        self.assertEqual("", gap(self.ARGS, rejected))  # the adapter makes the fetch incomplete
        self.assertEqual("", gap({"jql": self.JQL}, self.page()))  # no marker asked for
        self.assertEqual("", gap(dict(self.ARGS, jql="project = USHIFT AND sprint is EMPTY"), self.page()))

    def test_a_page_dropped_once_is_asked_again_and_the_report_is_the_same(self):
        expected, got, _ = run_script(ch.day(14, 2), 14, drop_fields={"sprint_issues": 1})
        got.pop("html", None)
        self.assertEqual("report", expected["status"])
        self.assertEqual(expected, got)

    def test_a_page_dropped_every_time_is_not_posted_with_the_reason(self):
        expected, got, _ = run_script(ch.day(14, 2), 14, drop_fields={"sprint_issues": 9})
        self.assertEqual("incomplete", got["status"])
        self.assertRegex(got["text"], r"^Weekly health report not posted: round \d+: the page given for request "
                                      r"r\d+\.\d+ is not its answer \(TEST-\d+ has no project field")

    def test_a_velocity_page_without_its_fields_is_caught_too(self):
        expected, got, _ = run_script(ch.day(14, 2), 14, drop_fields={"velocity_13": 1})
        got.pop("html", None)
        self.assertEqual(expected, got)


class OutOfOrderCallTest(unittest.TestCase):
    """Answers are matched to calls by order. A call made out of order (live, 2026-12-02)
    hands each answer of that tool to another request: an answer that does not name its
    request is asked for again once, and one that still does not is never used."""

    def test_identities_made_out_of_order_once_give_the_same_report(self):
        expected, got, rounds = run_script(ch.day(14, 2), 14, misorder={"resolve_identity": 1})
        got.pop("html", None)
        self.assertEqual("report", expected["status"])
        self.assertIn("<@U000TEST1>", expected["text"])
        self.assertEqual(expected, got)
        asked = [r["args"]["identifier"] for rnd in rounds for r in rnd if r["tool"] == "resolve_identity"]
        self.assertEqual(2 * len(set(asked)), len(asked))  # each asked for again once

    def test_identities_always_out_of_order_never_mention_the_wrong_person(self):
        expected, got, _ = run_script(ch.day(14, 2), 14, misorder={"resolve_identity": 99})
        self.assertEqual("report", got["status"])
        self.assertNotIn("<@", got["text"])  # plain names, never another person's mention
        self.assertIn("CC: Alex Example, Morgan Manager", got["text"])

    def test_checkin_calls_made_out_of_order_once_give_the_same_check_in(self):
        want, _ = run_checkin(checkin_world())
        for tool in ("github_pr_checks", "get_jira_issue", "resolve_identity"):
            with self.subTest(tool=tool):
                got, _ = run_checkin(checkin_world(), misorder={tool: 1})
                self.assertEqual(want, got)

    def test_pr_states_always_out_of_order_never_make_an_issue_look_done(self):
        # In order: OCPEDGE-10's pull request is merged, OCPEDGE-12's unreadable. Shifted, PR 3's
        # call got PR 4's merged state: before the check, OCPEDGE-12 looked done.
        out, _ = run_checkin(checkin_world(), misorder={"github_pr_checks": 99})
        self.assertEqual("checkin", out["status"])
        sections = checkin_sections(out)
        self.assertNotIn("finished", sections)
        for key in ("OCPEDGE-10", "OCPEDGE-12"):
            self.assertIn(key, sections["not-checked"])

    def test_answers_must_name_their_request(self):
        ok = {"status": "ok", "repo": "openshift/a", "pr_number": 3, "pr_state": "merged"}
        self.assertTrue(wr.pr_answer_for(ok, "OpenShift/A", 3))
        self.assertFalse(wr.pr_answer_for(ok, "openshift/a", 4))
        self.assertFalse(wr.pr_answer_for({**ok, "repo": "openshift/b"}, "openshift/a", 3))
        self.assertFalse(wr.pr_answer_for({k: v for k, v in ok.items() if k != "pr_number"}, "openshift/a", 3))
        found = json.dumps({"status": "ok", "input": {"kind": "email", "identifier": "a@x.com"},
                            "slack_mention": "<@U1>"})
        self.assertEqual("<@U1>", wr.identity_mention(found, "a@x.com"))
        self.assertIsNone(wr.identity_mention(found, "b@x.com"))
        self.assertIsNone(wr.identity_mention(json.dumps({"status": "ok", "slack_mention": "<@U1>"}), "a@x.com"))


class LegacyPageListTest(unittest.TestCase):
    """For up to 30 minutes after a merge chai-bot may still run the cached skill from before the
    request-ID mapping against the new scripts: its page list is filed as before."""

    def test_a_pre_mapping_skill_copy_still_posts_the_same_report(self):
        for today, active in ((ch.day(14, 2), 14), (ch.day(15, 2), 15)):
            with self.subTest(today=today):
                expected, got, _ = run_script(today, active, legacy=True)
                got.pop("html", None)
                self.assertEqual("report", expected["status"])
                self.assertEqual(expected, got)

    def test_a_list_with_a_page_left_out_asks_for_the_round_again(self):
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d))
        wr.new_round(d, [("query_jira", {"jql": "a"}, 1), ("query_jira", {"jql": "b"}, 1)])
        with self.assertRaises(wr.StateError) as err:
            wr.load_round(d, None, {"[buffer:jira_query#f3]": "x"}, ["[buffer:jira_query#f3]", "[object:compact#0]"])
        self.assertIn("1 new query_jira page(s) were loaded, 2 were requested", str(err.exception))
        wr.load_round(d, None, {"[buffer:jira_query#f5]": "A", "[buffer:jira_query#f6]": "B"},
                      ["[buffer:jira_query#f3]", "[buffer:jira_query#f6]", "[buffer:jira_query#f5]"])
        answers = wr.Answers(d)
        self.assertEqual(["A", "B"], [answers.get(wr.request_key("query_jira", {"jql": j}, 1)) for j in "ab"])


class SameReportTest(unittest.TestCase):
    def check(self, today, active, change=None):
        expected, got, rounds = run_script(today, active, change)
        self.assertEqual(expected["status"], got["status"], got["text"][:500])
        self.assertEqual(expected["text"], got["text"])
        return rounds

    def test_week_1_capacity(self):
        self.check(ch.day(14, 1), 14)

    def test_mid_sprint(self):
        self.check(ch.day(14, 2), 14)

    def test_final_week(self):
        self.check(ch.day(14, 3), 14)


SKIPPED = []  # scenarios the script does not model: (reason, today, active)


def compare_every_chain_scenario():
    """Run the whole chain suite; every WeeklyRun it makes is also run through the script.
    Returns (mismatches, compared count)."""
    mismatches, compared = [], [0]
    original = ch.weekly_run

    def patched(today, active, change=None, legacy=False):
        run, report = original(today, active, change, legacy)
        if legacy:
            return run, report
        w = ch.world(active)
        if change:
            change(w)
        if w["after_gate"] is not None:
            SKIPPED.append(("world changes during the run (after_gate)", today, active))
        elif w["velocity_store"] is not None:
            SKIPPED.append(("velocity store (not used by the script)", today, active))
        else:
            compared[0] += 1
            try:
                expected, got, _ = run_script(today, active, change)
                page = got.pop("html", None)
                if expected != got:
                    mismatches.append((today, active, getattr(change, "__name__", repr(change)), expected, got))
                elif got["status"] == "report":
                    # The HTML report goes with every report and lists every finding, everyone's; the
                    # Slack post's CC line names everyone with items.
                    report = LAST_REPORT[0]
                    absent = sorted({f["key"] for f in report["findings"] if not page or f'"{f["key"]}"' not in page})
                    if absent:
                        mismatches.append((today, active, getattr(change, "__name__", repr(change)),
                                           "HTML report misses", absent))
                    if report["people"] and "\nCC: " not in got["text"]:
                        mismatches.append((today, active, getattr(change, "__name__", repr(change)),
                                           "no CC line", got["text"][:200]))
            except Exception as exc:  # noqa: BLE001 - reported as a mismatch
                mismatches.append((today, active, getattr(change, "__name__", repr(change)), "error", repr(exc)))
        return run, report

    ch.weekly_run = patched
    ch._unchanged.cache_clear()  # cached runs would skip the patched weekly_run
    ch.cached_run.cache_clear()
    try:
        suite = unittest.defaultTestLoader.loadTestsFromModule(ch)
        with open(os.devnull, "w") as devnull:
            result = unittest.TextTestRunner(stream=devnull, verbosity=0).run(suite)
        for test, trace in result.failures + result.errors:  # a chain test that fails here fails the sweep
            mismatches.append(("chain test failed", str(test), trace.strip().splitlines()[-1], None, None))
    finally:
        ch.weekly_run = original
        ch._unchanged.cache_clear()
        ch.cached_run.cache_clear()
    return mismatches, compared[0]


class EveryChainScenarioTest(unittest.TestCase):
    def test_every_weekly_run_of_the_chain_suite_posts_the_same(self):
        """Every scenario of the chain suite (sprint weeks, release phases, partial and failed
        input, retries, paging, two releases) posts the same text through the script. Not
        modelled: the optional velocity store (the scheduled report runs without it) and a
        world that changes mid-run."""
        mismatches, compared = compare_every_chain_scenario()
        self.assertGreater(compared, 80)
        self.assertEqual([], [(m[0], m[1], m[2]) for m in mismatches])


class RoundMechanicsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir))
        with open(os.path.join(self.dir, "inputs.json"), "w", encoding="utf-8") as fh:
            json.dump({"today": "2030-01-08"}, fh)

    def first_round(self):
        out = wr.step(self.dir, queries=wr.Queries(roster=("x/y", "r.md")))
        self.assertEqual("fetch", out["status"])
        self.assertEqual(1, out["round"])
        return out["requests"]

    def test_first_round_needs_nothing_else(self):
        tools = [r["tool"] for r in self.first_round()]
        self.assertEqual(["list_jira_board_sprints", "github_file_content", "list_product_pages_entities",
                          "query_jira"], tools)

    def test_a_compact_object_with_another_count_asks_for_the_round_again_twice(self):
        reqs = self.first_round()
        short = dict(answer_round(reqs, lambda r: "x"), compact_obj={"T1": {"tool": "list_jira_board_sprints",
                                                                             "result": "x"}})
        out = wr.step(self.dir, **short)
        self.assertEqual(("fetch", 1, reqs), (out["status"], out["round"], out["requests"]))
        self.assertIn("holds 1 result(s), 3 were requested", out["redo"])
        out = wr.step(self.dir, **dict(short, pages=[]))
        self.assertEqual(("fetch", 1, reqs), (out["status"], out["round"], out["requests"]))
        self.assertEqual("round 1: no query_jira result_id was given for request r1.4", out["redo"])
        out = wr.step(self.dir, **dict(short, pages=[]))
        self.assertEqual("incomplete", out["status"])
        self.assertEqual("Weekly health report not posted: round 1: no query_jira result_id was given for request "
                         "r1.4", out["text"])

    def test_the_round_asked_again_is_filed_when_it_matches(self):
        reqs = self.first_round()
        wr.step(self.dir, {"T1": {"tool": "list_jira_board_sprints", "result": "x"}})
        out = wr.step(self.dir, **answer_round(reqs, lambda r: "x"))
        self.assertNotIn("redo", out)
        self.assertTrue(wr.load_state(self.dir)["rounds"][0]["loaded"])

    def test_a_result_of_another_tool_is_not_matched(self):
        reqs = self.first_round()
        got = answer_round(reqs, lambda r: "x")
        got["compact_obj"]["T2"]["tool"] = "resolve_identity"
        out = wr.step(self.dir, **got)
        self.assertEqual("fetch", out["status"])
        self.assertIn("T2 is a resolve_identity result, request r1.2 is github_file_content", out["redo"])

    def test_a_redo_after_a_compact_mismatch_takes_only_the_newer_pages(self):
        wr.new_round(self.dir, [("query_jira", {"jql": "a"}, 1), ("github_file_content", {"path": "x"}, 1)])
        with self.assertRaises(wr.StateError):  # the compact object misses its result
            wr.load_round(self.dir, {}, {"[buffer:jira_query#f5]": "old"}, {"r1.1": "[buffer:jira_query#f5]"})
        wr.load_round(self.dir, {"T1": {"tool": "github_file_content", "result": "file"}},
                      {"[buffer:jira_query#f5]": "old", "[buffer:jira_query#f8]": "new"},
                      {"r1.1": "[buffer:jira_query#f8]"})
        self.assertEqual("new", wr.Answers(self.dir).get(wr.request_key("query_jira", {"jql": "a"}, 1)))

    def test_a_redo_after_an_unreadable_compact_object_takes_only_the_newer_pages(self):
        wr.new_round(self.dir, [("query_jira", {"jql": "a"}, 1), ("github_file_content", {"path": "x"}, 1)])
        with self.assertRaises(wr.StateError):
            wr.load_round(self.dir, '{"T1": ', {"[buffer:jira_query#f5]": "old"}, {"r1.1": "[buffer:jira_query#f5]"})
        wr.load_round(self.dir, {"T1": {"tool": "github_file_content", "result": "file"}},
                      {"[buffer:jira_query#f5]": "old", "[buffer:jira_query#f8]": "new"},
                      {"r1.1": "[buffer:jira_query#f8]"})
        self.assertEqual("new", wr.Answers(self.dir).get(wr.request_key("query_jira", {"jql": "a"}, 1)))

    def test_a_search_with_no_match_is_matched_by_its_jql(self):
        wr.new_round(self.dir, [("query_jira", {"jql": "a"}, 1), ("query_jira", {"jql": "b"}, 1),
                                ("github_file_content", {"path": "x"}, 1)])
        compact = {"T1": {"tool": "query_jira", "result": {"result": "No issues found for JQL: a"}},
                   "T2": {"tool": "github_file_content", "result": "file"}}
        wr.load_round(self.dir, compact, {"[buffer:jira_query#4]": "B"}, {"r1.2": "[buffer:jira_query#4]"})
        answers = wr.Answers(self.dir)
        self.assertEqual(["No issues found for JQL: a", "B", "file"],
                         [answers.get(wr.request_key(*c, 1)) for c in (("query_jira", {"jql": "a"}),
                                                                         ("query_jira", {"jql": "b"}),
                                                                         ("github_file_content", {"path": "x"}))])

    def test_a_failed_search_without_a_result_id_asks_for_the_round_again(self):
        wr.new_round(self.dir, [("query_jira", {"jql": "a"}, 1)])
        with self.assertRaises(wr.StateError) as err:
            wr.load_round(self.dir, {"T1": {"tool": "query_jira", "result": {"error": "timeout"}}}, {}, {})
        self.assertIn("cannot be matched to its request", str(err.exception))

    def test_pages_are_filed_by_request_id_whatever_their_order(self):
        # Sol's run (2026-12-02): calls made in parallel finished out of order, so the result numbers
        # did not follow the requests. The coordinator's mapping files each page under its request.
        wr.new_round(self.dir, [("query_jira", {"jql": "project = OCPEDGE ORDER BY key DESC"}, 1),
                                ("query_jira", {"jql": "project = USHIFT ORDER BY key DESC"}, 1)])
        wr.load_round(self.dir, None, {"[buffer:jira_query#f9]": "[OCPEDGE-1] a", "[buffer:jira_query#f7]": "[USHIFT-2] b"},
                      {"r1.1": "[buffer:jira_query#f9]", "r1.2": "[buffer:jira_query#f7]"})
        answers = wr.Answers(self.dir)
        self.assertEqual(["[OCPEDGE-1] a", "[USHIFT-2] b"],
                         [answers.get(wr.request_key("query_jira", {"jql": f"project = {p} ORDER BY key DESC"}, 1))
                          for p in ("OCPEDGE", "USHIFT")])

    def test_a_missing_or_repeated_result_id_asks_for_the_round_again(self):
        wr.new_round(self.dir, [("query_jira", {"jql": "a"}, 1), ("query_jira", {"jql": "b"}, 1)])
        with self.assertRaises(wr.StateError) as err:
            wr.load_round(self.dir, None, {"[buffer:jira_query#f5]": "x"}, {"r1.1": "[buffer:jira_query#f5]"})
        self.assertIn("no query_jira result_id was given for request r1.2", str(err.exception))
        with self.assertRaises(wr.StateError) as err:
            wr.load_round(self.dir, None, {"[buffer:jira_query#f6]": "x"},
                          {"r1.1": "[buffer:jira_query#f6]", "r1.2": "[buffer:jira_query#f6]"})
        self.assertIn("not all different", str(err.exception))

    def test_a_redo_takes_only_pages_newer_than_the_failed_attempt(self):
        wr.new_round(self.dir, [("query_jira", {"jql": "a"}, 1), ("query_jira", {"jql": "b"}, 1)])
        with self.assertRaises(wr.StateError):  # one call failed without a result_id
            wr.load_round(self.dir, None, {"[buffer:jira_query#5]": "old"}, {"r1.1": "[buffer:jira_query#5]"})
        with self.assertRaises(wr.StateError) as err:  # the redo may not reuse the failed attempt's page
            wr.load_round(self.dir, None, {"[buffer:jira_query#5]": "old", "[buffer:jira_query#12]": "B"},
                          {"r1.1": "[buffer:jira_query#5]", "r1.2": "[buffer:jira_query#12]"})
        self.assertIn("from an earlier round", str(err.exception))
        wr.load_round(self.dir, None, {"[buffer:jira_query#13]": "A", "[buffer:jira_query#14]": "B"},
                      {"r1.1": "[buffer:jira_query#13]", "r1.2": "[buffer:jira_query#14]"})
        answers = wr.Answers(self.dir)
        self.assertEqual(["A", "B"], [answers.get(wr.request_key("query_jira", {"jql": j}, 1)) for j in "ab"])

    def test_labels_sort_numerically(self):
        self.assertEqual(["T1", "T2", "T10"], wr._labels({"T10": 0, "T2": 0, "T1": 0, "kept": 0}))

    def test_a_round_is_loaded_once(self):
        reqs = self.first_round()
        got = answer_round(reqs, lambda r: "x")
        wr.load_round(self.dir, got["compact_obj"], got["loaded"], got["pages"])
        with self.assertRaises(wr.StateError):
            wr.load_round(self.dir, got["compact_obj"], got["loaded"], got["pages"])


class AnswerParsingTest(unittest.TestCase):
    def test_board_listing(self):
        text = ("Board 11479: 2 sprints.\n"
                "- OpenShift Edge Sprint 297 (id 86357, active, start 2026-11-09T14:43:12.700Z, "
                "end 2026-11-30T13:00:00.000Z)\n"
                "- Other Sprint 5 (id 12, closed, start 2026-01-01T00:00:00.000Z, end 2026-01-22T00:00:00.000Z, "
                "completed 2026-01-22T01:00:00.000Z, origin board 99)")
        sprints, problem = wr.parse_board_sprints(text)
        self.assertIsNone(problem)
        self.assertEqual(["86357", "12"], [s["id"] for s in sprints])
        self.assertEqual("99", sprints[1]["origin_board"])
        self.assertEqual(["86357"], [s["id"] for s in ch.sc.board_sprints(sprints, 11479)])

    def test_board_listing_error(self):
        sprints, problem = wr.parse_board_sprints("Jira refused the sprint list for board 11479: 401")
        self.assertIsNone(sprints)
        self.assertEqual("board sprint fetch failed: Jira refused the sprint list for board 11479: 401", problem)

    def test_failed_call_is_an_error_page(self):
        self.assertEqual({"error": "tool call failed"}, wr.as_page('{"error": "tool call failed"}'))
        self.assertEqual({"error": "no answer"}, wr.as_page(None))
        page = '{"result": "Found 1 issues (showing 1):"}'
        self.assertEqual(page, wr.as_page(page))


# ---------------------------------------------------------------- the sprint-end check-in

B = ch.block
CLOSED_SPRINT = "customfield_10020: Old Sprint (id 1, closed, board 11479, start 2026-01-01T00:00:00.000Z, end 2026-01-22T00:00:00.000Z)"
FUTURE_SPRINT = "customfield_10020: Next Sprint (id 3, future, board 11479, start 2026-12-01T00:00:00.000Z, end 2026-12-22T00:00:00.000Z)"


def checkin_world():
    return {
        "not_started": {"OCPEDGE": {"OCPEDGE-1": B("OCPEDGE-1", status="To Do", summary="Write the plan")},
                        "USHIFT": {}, "OCPBUGS": {}},
        "candidates": {"OCPEDGE": {k: B(k, summary=f"Item {k}") for k in
                                   ("OCPEDGE-14", "OCPEDGE-13", "OCPEDGE-12", "OCPEDGE-11", "OCPEDGE-10")},
                       "USHIFT": {"USHIFT-20": B("USHIFT-20", assignee="Quinn Quality", summary="No PR yet")},
                       "OCPBUGS": {}},
        "in_progress": {"OCPEDGE": {k: B(k, summary=f"Item {k}") for k in
                                    ("OCPEDGE-14", "OCPEDGE-13", "OCPEDGE-12", "OCPEDGE-11", "OCPEDGE-10")},
                        "USHIFT": {"USHIFT-20": B("USHIFT-20", assignee="Quinn Quality", summary="No PR yet")},
                        "OCPBUGS": {"OCPBUGS-25": B("OCPBUGS-25", "Bug", status="POST", summary="A bug")}},
        "unassigned": {"OCPEDGE": {}, "USHIFT": {}, "OCPBUGS": {
            "OCPBUGS-30": B("OCPBUGS-30", "Bug", status="New", assignee="Unassigned", summary="Nobody's bug")}},
        "no_sprint": {"OCPEDGE-41": B("OCPEDGE-41", summary="Next sprint already", fields=[FUTURE_SPRINT]),
                      "OCPEDGE-40": B("OCPEDGE-40", summary="Fell out", fields=[CLOSED_SPRINT])},
        "epics_nc": {"OCPEDGE-50": B("OCPEDGE-50", "Epic", summary="Epic without component",
                                     fields=["Labels: microshift"])},
        "issues_nc": {"OCPEDGE-61": B("OCPEDGE-61", summary="Epic has one", fields=["Parent: OCPEDGE-71"]),
                      "OCPEDGE-60": B("OCPEDGE-60", summary="Epic has two", fields=["Parent: OCPEDGE-70"])},
        "epics": {"OCPEDGE-71": B("OCPEDGE-71", "Epic", fields=["Components: MicroShift"]),
                  "OCPEDGE-70": B("OCPEDGE-70", "Epic", fields=["Components: MicroShift, SNO"])},
        "children": {"OCPEDGE-81": B("OCPEDGE-81", status="Closed", fields=["Parent: OCPEDGE-11"]),
                     "OCPEDGE-80": B("OCPEDGE-80", status="Closed", fields=["Parent: OCPEDGE-10"])},
        # key -> (remote PR URLs, links)
        "details": {"OCPEDGE-10": (["https://github.com/openshift/a/pull/1"], None),
                    "OCPEDGE-11": (["https://github.com/openshift/a/pull/2"], None),
                    "OCPEDGE-12": (["https://github.com/openshift/a/pull/3"], None),
                    "OCPEDGE-13": (["https://github.com/openshift-eng/edge-context/pull/9"], None),
                    "OCPEDGE-14": (["https://github.com/openshift/a/pull/4"], [("is blocked by", "OCPEDGE-99", "To Do")]),
                    "USHIFT-20": ([], None)},
        "prs": {1: "merged", 2: "open", 3: None, 4: "merged"},  # None: unreadable, the retry too
    }


def detail_text(key, urls, links):
    text = ch.issue_text(key, links)
    if urls:
        remote = "Remote Links:\n" + "".join(f"- GitHub PR: {u}\n" for u in urls)
        text = text.replace("Attachments: none", remote + "Attachments: none")
    return text


class FakeCheckin:
    def __init__(self, cw):
        self.cw = cw

    def query_jira(self, args):
        jql = args["jql"]
        pred = ad._page_query(jql)[0]
        m = __import__("re").search(r"\bproject = (\w+) AND sprint", pred)
        project = m.group(1) if m else None
        if pred.startswith("parent in ("):
            items = self.cw["children"]
        elif pred.startswith("key in ("):
            items = self.cw["epics"]
        elif "sprint not in openSprints()" in pred:
            items = self.cw["no_sprint"]
        elif "issuetype = Epic AND statusCategory" in pred:
            items = self.cw["epics_nc"]
        elif "component is EMPTY AND status != Closed" in pred:
            items = self.cw["issues_nc"]
        elif "assignee is EMPTY" in pred:
            items = self.cw["unassigned"][project]
        elif 'statusCategory = "To Do"' in pred:
            items = self.cw["not_started"][project]
        elif "issuetype in (Story, Task, Spike)" in pred:
            items = self.cw["candidates"][project]
        else:
            items = self.cw["in_progress"][project]
        if items is not None and "project" in str(args.get("extra_fields")):
            items = ch.with_project(items)  # query_jira prints a requested project on every issue
        return {"error": "tool call failed"} if items is None else ch.query_jira(jql, items)

    def get_jira_issue(self, args):
        urls, links = self.cw["details"][args["issue_key"]]
        return detail_text(args["issue_key"], urls, links)

    def github_pr_checks(self, args):
        state = self.cw["prs"][args["pr_number"]]
        return ({"status": "ok", "repo": args["repo"], "pr_number": args["pr_number"], "pr_state": state}
                if state else {"error": "GitHub API timed out"})

    def list_jira_board_sprints(self, args):
        return ("Board 11479: 2 sprints.\n"
                "- OpenShift Edge Sprint 297 (id 86357, active, start 2026-11-09T14:43:12.700Z, end 2026-11-30T13:00:00.000Z)\n"
                "- OpenShift Edge Sprint 298 (id 90264, future, start 2026-11-30T13:00:00.000Z, end 2026-12-21T13:00:00.000Z)")

    def github_file_content(self, args):
        return ROSTER_MD

    def get_jira_create_meta(self, args):
        return ("Create metadata for OCPEDGE (OpenShift Edge)\nIssue types available (1): Epic\n\n[Epic]\n"
                "- Component/s [components] (required: no)\n  - MicroShift (id: 1)\n  - SNO (id: 2)\n")

    def resolve_identity(self, args):
        user = ch.SLACK.get(f"{args['identifier']}@redhat.com")
        asked = {"kind": "kerberos", "identifier": args["identifier"]}
        return ({"status": "ok", "input": asked, "slack_mention": f"<@{user}>"} if user
                else {"status": "not_found", "input": asked})

    def answer(self, request):
        result = getattr(self, request["tool"])(request["args"])
        return result if isinstance(result, str) else json.dumps(result)


def run_checkin(cw, max_rounds=20, misorder=None, **inputs):
    fake = FakeCheckin(cw)
    with tempfile.TemporaryDirectory() as state:
        out = wr.step(state, inputs={"today": "2026-11-30", **inputs}, mode="checkin")
        rounds = 0
        while out["status"] == "fetch":
            rounds += 1
            assert rounds <= max_rounds
            assert not out["loads"], "the synthetic pages shorten no value"
            out = wr.step(state, **answer_round(out["requests"], fake.answer, misorder=misorder))
        return out, rounds


def checkin_sections(out):
    """The check-in page's sections: id → the ticket keys of its rows, in order."""
    found = {}
    for part in re.split(r'(?=<section class="sec")', out["html"])[1:]:
        found[re.search(r'id="([^"]+)"', part).group(1)] = re.findall(r'<tr data-person="[^"]*" data-key="([^"]+)"', part)
    return found


class CheckinTest(unittest.TestCase):
    def setUp(self):
        self.out, self.rounds = run_checkin(checkin_world())
        self.sections = checkin_sections(self.out)

    def test_status_and_sprint(self):
        self.assertEqual("checkin", self.out["status"], self.out.get("text"))
        self.assertEqual({"id": "86357", "name": "OpenShift Edge Sprint 297"}, self.out["sprint"])
        self.assertEqual("OpenShift Edge Sprint 298", self.out["next_sprint"])
        self.assertFalse(self.out["empty"])

    def test_each_ticket_is_in_its_section(self):
        self.assertEqual({
            "finished": ["OCPEDGE-10"],  # all four checks pass
            "never-started": ["OCPEDGE-1"],
            "in-progress": ["OCPBUGS-25", "OCPEDGE-11", "OCPEDGE-13", "OCPEDGE-14", "USHIFT-20"],
            "no-sprint": ["OCPEDGE-40"],  # OCPEDGE-41 is in the next sprint already
            "no-component": ["OCPEDGE-50", "OCPEDGE-60"],  # OCPEDGE-61's epic has one: a Jira rule copies it
            "not-checked": ["OCPEDGE-12"],  # its pull request's state could not be read
            "no-owner": ["OCPBUGS-30"]}, self.sections)

    def test_the_top_post_names_the_tickets_and_what_to_do(self):
        top, cc = self.out["text"].split("\n" + wr.THREAD_DETAILS + "\n")
        self.assertEqual(
            ":spiral_calendar_pad: *Sprint 297 ends today: please update your Jira tickets before Sprint 298 planning*\n\n"
            "chai-bot changed nothing in Jira; each owner makes the changes.\n\n"
            ":white_check_mark: *1 ticket looks finished* (pull requests merged, sub-tasks done): close it if it's done\n"
            ":double_vertical_bar: *1 ticket was never started*: it moves to Sprint 298; if it won't be done there, "
            "move it to the backlog\n"
            ":repeat: *5 tickets are still in progress*: they move to Sprint 298 unless finished today; set story points "
            "to the work left and add a comment on what was finished\n"
            ":warning: *1 ticket is in progress but in no sprint*, so the board doesn't count it: add it to Sprint 298, "
            "or close it if finished\n"
            ":label: *1 epic and 1 ticket have no component*: set the Component field (their workstream); the page "
            "suggests one\n"
            ":grey_question: *1 ticket wasn't checked*: chai-bot couldn't confirm whether it's finished; check it and "
            "close it if it's done\n"
            ":busts_in_silhouette: *1 ticket in Sprint 297 has no owner*: the Scrum Master assigns one or moves it out "
            "of the sprint\n\n"
            "2 people have tickets to update. They're tagged in the thread. Pick your name in the attached page to see "
            "your list.", top)
        self.assertEqual("CC: <@U000TEST1>, <@U000TEST2> · your tickets are in the attached page: pick your name", cc)

    def test_components_are_suggested_from_the_epic_or_a_label(self):
        html = self.out["html"]
        self.assertIn("<td>MicroShift (from its label)</td>", html)  # OCPEDGE-50: label "microshift"
        self.assertIn("<td>one of its epic&#x27;s components: MicroShift, SNO</td>", html)  # OCPEDGE-60
        self.assertEqual("none found: set one by hand", wr.suggest_component(["other"], [], ["MicroShift"]))
        self.assertEqual("none found: set one by hand", wr.suggest_component(["microshift"], [], None))

    def test_only_sections_with_tickets_and_their_lines(self):
        cw = checkin_world()
        for name in ("candidates", "in_progress", "unassigned"):
            cw[name] = {p: {} for p in cw[name]}
        cw.update(no_sprint={}, epics_nc={}, issues_nc={})
        out, _ = run_checkin(cw)
        self.assertEqual({"never-started": ["OCPEDGE-1"]}, checkin_sections(out))
        lines = out["text"].split("\n" + wr.THREAD_DETAILS)[0].splitlines()
        self.assertEqual(1, sum(1 for ln in lines if ln.startswith(":") and "Sprint 297 ends" not in ln))
        self.assertIn("1 person has tickets to update.", lines[-1])

    def test_tickets_with_no_owner_go_to_the_scrum_master(self):
        out, _ = run_checkin(checkin_world(), scrum_master="Morgan Manager")
        self.assertTrue(out["text"].endswith("CC: <@U000TEST1>, <@U000TEST2>, <@U000TEST3> · your tickets are in the "
                                             "attached page: pick your name"))
        self.assertIn('<tr data-person="Morgan Manager" data-key="OCPBUGS-30">', out["html"])
        self.assertIn("3 people have tickets to update.", out["text"])  # the Scrum Master counts once
        # Spelled otherwise in the input, the Scrum Master's tickets with no owner go under their Jira name.
        out, _ = run_checkin(checkin_world(), scrum_master="alex  EXAMPLE")
        self.assertIn('<tr data-person="Alex Example" data-key="OCPBUGS-30">', out["html"])
        self.assertIn("2 people have tickets to update.", out["text"])
        self.assertEqual(1, out["text"].count("<@U000TEST1>"))
        # Their own ticket's assignee without an email: still tagged, with the roster mention.
        import datetime as dt
        engine = wr.CheckinEngine.__new__(wr.CheckinEngine)
        engine.today = "2026-12-21"
        mine = {"key": "OCPEDGE-1", "summary": "x", "status": {"name": "To Do"},
                "assignee": {"display_name": "Morgan Manager"}}
        nobody = {"key": "OCPEDGE-2", "summary": "y", "status": {"name": "New"}, "assignee": None}
        out = engine.render({"id": "1", "name": "Sprint 298", "end": dt.date(2026, 12, 21)}, None, [mine], [], {},
                            [], [], [nobody], [], [], [], [], {}, ("Morgan Manager", "<@U3>"))
        self.assertTrue(out["text"].endswith("CC: <@U3> · your tickets are in the attached page: pick your name"))

    def test_the_sprint_end_is_said_from_today(self):
        import datetime as dt
        end = dt.date(2026, 12, 21)
        self.assertEqual(("ends today", "today"), wr.sprint_ends(end, "2026-12-21"))
        self.assertEqual(("ends tomorrow", "by tomorrow"), wr.sprint_ends(end, "2026-12-20"))
        # The check-in runs the weekday before planning: a Friday for a Monday planning.
        self.assertEqual(("ends on Monday, Dec 21", "before the sprint closes"), wr.sprint_ends(end, "2026-12-18"))
        self.assertEqual("ended on Monday, Dec 21", wr.sprint_ends(end, "2026-12-22")[0])

    def test_the_friday_before_planning_says_the_day_once(self):
        import datetime as dt
        engine = wr.CheckinEngine.__new__(wr.CheckinEngine)
        engine.today = "2026-12-18"
        mine = {"key": "OCPEDGE-1", "summary": "x", "status": {"name": "To Do"},
                "assignee": {"display_name": "Morgan Manager"}}
        out = engine.render({"id": "1", "name": "Sprint 298", "end": dt.date(2026, 12, 21)}, "Sprint 299", [mine],
                            [], {}, [], [], [], [], [], [], [], {}, ("", ""))
        self.assertTrue(out["text"].startswith(":spiral_calendar_pad: *Sprint 298 ends on Monday, Dec 21: please "
                                               "update your Jira tickets before Sprint 299 planning*"))
        self.assertIn("Sprint 298 ends on Monday, Dec 21. Before Sprint 299 planning", out["html"])
        self.assertNotIn("2026-12-21)", out["html"])
        self.assertIn("on the weekday before planning", out["html"])

    def test_sprint_names_are_shortened_only_when_they_end_with_a_sprint_number(self):
        self.assertEqual("Sprint 298", wr.sprint_short("OpenShift Edge Sprint 298"))
        self.assertEqual("Release Planning", wr.sprint_short("Release Planning"))
        self.assertEqual("Sprint 298 extra", wr.sprint_short("Sprint 298 extra"))

    def test_a_failed_fetch_stops_the_checkin(self):
        cw = checkin_world()
        cw["in_progress"]["USHIFT"] = None  # makes the fake's answer fail
        out, _ = run_checkin(cw)
        self.assertEqual("incomplete", out["status"])
        self.assertIn("in_progress_USHIFT fetch incomplete", out["text"])


# ---------------------------------------------------------------- shortened values, schedules

SPRINTS_WHOLE = ("Test Sprint 10 (id 500, closed, board 1000, start 2030-01-07T12:00:00.000Z, end 2030-01-28T12:00:00.000Z); "
                 "Test Sprint 11 (id 501, active, board 1000, start 2030-01-28T12:00:00.000Z, end 2030-02-18T12:00:00.000Z)")
STORED = "    customfield_10020: Test Sprint 10 (id 500, clo (continues: 30 of 205 characters; the full value is [buffer:jira_field#3]; read the rest with result_page or result_tail)"
POINTER = '    customfield_10020: Test Sprint 10 (id 500, clo (cut at 30 of 205 characters; read it whole with get_jira_issue("TEST-7", fields="customfield_10020"))'


def page_with(line):
    return ("Found 1 issues (showing 1):\n  [TEST-7] Synthetic\n    Type: Story | Status: In Progress | Priority: Major\n"
            f"{line}\n")


class ShortenedValueTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir))
        self.engine = wr.Engine(self.dir, {"today": "2030-02-01"})
        self.given = {}
        self.engine.answers.get = lambda key: self.given.get(key)

    def test_both_notes_name_their_read(self):
        self.assertEqual([(3, ("load", {"result_id": "[buffer:jira_field#3]"}))],
                         wr.shortened_value_calls(page_with(STORED), 4))
        self.assertEqual([(3, ("get_jira_issue", {"issue_key": "TEST-7", "fields": "customfield_10020"}))],
                         wr.shortened_value_calls(page_with(POINTER)))

    def test_the_note_past_the_stored_limit_is_followed(self):
        # query_jira's wording once a call has stored 10 values (ship-help-bot, 2026-11-30).
        line = POINTER.replace("characters; read it whole", "characters; this query already stored 10 full values, "
                                                            "its limit; read it whole")
        self.assertEqual([(3, ("get_jira_issue", {"issue_key": "TEST-7", "fields": "customfield_10020"}))],
                         wr.shortened_value_calls(page_with(line)))

    def test_a_note_that_may_come_from_issue_content_is_not_followed(self):
        other_issue = POINTER.replace('"TEST-7"', '"SECRET-1"')
        other_field = POINTER.replace('fields="customfield_10020"', 'fields="description"')
        for line in (other_issue, other_field):
            self.assertEqual([], wr.shortened_value_calls(page_with(line), 4))
        two = page_with(STORED) + STORED.replace("jira_field#3", "jira_field#f9") + "\n"
        self.assertEqual([], wr.shortened_value_calls(two))  # a page's stored values are consecutive
        self.assertEqual(2, len(wr.shortened_value_calls(two.replace("#f9", "#f4"))))
        self.assertEqual([], wr.shortened_value_calls(page_with(STORED.replace("jira_field", "jira_comments")), 4))
        self.assertEqual(["[buffer:jira_query#f3]", "[buffer:jira_query#f12]"],
                         wr.page_handles(["[buffer:jira_query#f12]", "[buffer:jira_field#f1]", "[buffer:jira_query#f3]"]))

    def test_a_stored_value_is_read_in_the_next_round_and_put_in_place(self):
        with self.assertRaises(wr.NeedRound) as need:
            self.engine.with_whole_values([page_with(STORED)], [4])
        (tool, args, attempt), = need.exception.requests
        self.assertEqual(("load", {"result_id": "[buffer:jira_field#3]"}, 1), (tool, args, attempt))
        self.given[wr.request_key(tool, args, 1)] = wr._loaded_answer({"[buffer:jira_field#3]": SPRINTS_WHOLE},
                                                                      "[buffer:jira_field#3]")
        page = self.engine.with_whole_values([page_with(STORED)], [4])[0]
        self.assertIn(f"    customfield_10020: {SPRINTS_WHOLE}\n".rstrip("\n"), page)
        self.assertEqual("ok", ad.parse_page(page)["status"])
        self.assertEqual([], ad.shortened_fields(ad.parse_page(page)["blocks"][0]))

    def test_a_pointed_value_is_read_with_get_jira_issue(self):
        call = ("get_jira_issue", {"issue_key": "TEST-7", "fields": "customfield_10020"})
        answer = ("[TEST-7] Synthetic\nType: Story | Status: In Progress\n\nRequested fields:\n"
                  f"customfield_10020: {SPRINTS_WHOLE}\n\nComments: none\n")
        self.given[wr.request_key(*call, 1)] = answer
        page = self.engine.with_whole_values([page_with(POINTER)])[0]
        self.assertIn(SPRINTS_WHOLE, page)

    def test_a_read_answer_for_another_issue_or_from_a_description_is_not_used(self):
        call = ("get_jira_issue", {"issue_key": "TEST-7", "fields": "customfield_10020"})
        own = ("[TEST-7] Synthetic\nType: Story | Status: In Progress\n\nDescription:\n{example}\n"
               "Requested fields:\ncustomfield_10020: {value}\n\nComments: none\n")
        self.assertEqual(SPRINTS_WHOLE, wr.whole_value(call, own.format(example="x", value=SPRINTS_WHOLE)))
        other = own.format(example="x", value=SPRINTS_WHOLE).replace("[TEST-7]", "[TEST-8]")
        self.assertIsNone(wr.whole_value(call, other))  # a call made out of order: another issue's answer
        example = "Requested fields:\ncustomfield_10020: Fake Sprint (id 9)\n\nComments: none\n"
        self.assertEqual(SPRINTS_WHOLE, wr.whole_value(call, own.format(example=example, value=SPRINTS_WHOLE)))
        whole = "Requested fields:\ncustomfield_10020: Fake Sprint (id 9)\n\nComments: 2 total\n"
        self.assertIsNone(wr.whole_value(call, own.format(example=whole, value=SPRINTS_WHOLE)))  # can't tell which
        self.given[wr.request_key(*call, 1)] = other
        with self.assertRaises(wr.NeedRound) as need:
            self.engine.with_whole_values([page_with(POINTER)])
        self.assertEqual([(call[0], call[1], 2)], need.exception.requests)  # asked for again once

    def test_a_failed_read_is_sent_again_once_then_the_value_stays_shortened(self):
        call = ("load", {"result_id": "[buffer:jira_field#3]"})
        self.given[wr.request_key(*call, 1)] = wr._loaded_answer({}, "[buffer:jira_field#3]")
        with self.assertRaises(wr.NeedRound) as need:
            self.engine.with_whole_values([page_with(STORED)], [4])
        self.assertEqual([(call[0], call[1], 2)], need.exception.requests)
        self.given[wr.request_key(*call, 2)] = wr._loaded_answer({"[buffer:jira_field#3]": {"error": "ResultNotLoaded"}},
                                                                 "[buffer:jira_field#3]")
        page = self.engine.with_whole_values([page_with(STORED)], [4])[0]
        self.assertIn("(continues:", page)  # the adapter then makes the fetch incomplete


class LoadRoundTest(unittest.TestCase):
    """Stored values are loaded by the sandbox by handle, with no tool call."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir))
        self.handle = "[buffer:jira_field#3]"

    def test_a_load_is_not_a_tool_call_of_the_round(self):
        out = wr.new_round(self.dir, [("query_jira", {"jql": "x"}, 1), ("load", {"result_id": self.handle}, 1)])
        self.assertEqual([{"id": "r1.1", "tool": "query_jira", "args": {"jql": "x"}}], out["requests"])
        self.assertEqual([self.handle], out["loads"])
        self.assertNotIn("load", out["compact_match"])
        self.assertNotIn("result_head", out["compact_match"])

    def test_a_loads_only_round_needs_no_compact_object(self):
        wr.new_round(self.dir, [("load", {"result_id": self.handle}, 1)])
        wr.load_round(self.dir, None, {self.handle: SPRINTS_WHOLE})
        answers = wr.Answers(self.dir)
        got = answers.get(wr.request_key("load", {"result_id": self.handle}, 1))
        self.assertEqual(SPRINTS_WHOLE, wr.whole_value(("load", {"result_id": self.handle}), got))

    def test_a_value_the_sandbox_could_not_load_is_filed_as_its_error(self):
        wr.new_round(self.dir, [("load", {"result_id": self.handle}, 1)])
        wr.load_round(self.dir, None, {})
        got = wr.Answers(self.dir).get(wr.request_key("load", {"result_id": self.handle}, 1))
        self.assertEqual({"error": "not loaded"}, json.loads(got))
        self.assertIsNone(wr.whole_value(("load", {"result_id": self.handle}), got))

    def test_calls_still_need_their_compact_object(self):
        wr.new_round(self.dir, [("query_jira", {"jql": "x"}, 1), ("load", {"result_id": self.handle}, 1)])
        with self.assertRaises(wr.StateError) as err:
            wr.load_round(self.dir, None, {self.handle: "v"})
        self.assertIn("no query_jira result_id was given for request r1.1", str(err.exception))
        wr.load_round(self.dir, None, {self.handle: "v", "[buffer:jira_query#1]": "page"}, {"r1.1": "[buffer:jira_query#1]"})
        self.assertTrue(wr.load_state(self.dir)["rounds"][0]["loaded"])

    def test_a_redo_sends_the_loads_again(self):
        wr.new_round(self.dir, [("query_jira", {"jql": "x"}, 1), ("load", {"result_id": self.handle}, 1)])
        out = wr.redo_round(self.dir, "a call was left out")
        self.assertEqual(([self.handle], 1, "a call was left out"), (out["loads"], len(out["requests"]), out["redo"]))

    def test_a_round_is_asked_for_again_at_most_twice(self):
        wr.new_round(self.dir, [("query_jira", {"jql": "x"}, 1)])
        self.assertIsNotNone(wr.redo_round(self.dir, "first"))
        self.assertIsNotNone(wr.redo_round(self.dir, "second"))
        self.assertIsNone(wr.redo_round(self.dir, "third"))
        self.assertEqual(["first", "second"], wr.load_state(self.dir)["rounds"][0]["redone"])

    def test_starting_a_run_removes_the_last_runs_rounds(self):
        first = wr.step(self.dir, inputs={"today": "2030-01-08"}, queries=wr.Queries(roster=("x/y", "r.md")))
        again = wr.step(self.dir, inputs={"today": "2030-01-08"}, queries=wr.Queries(roster=("x/y", "r.md")))
        self.assertEqual((1, 1), (first["round"], again["round"]))
        self.assertEqual(1, len(wr.load_state(self.dir)["rounds"]))


class ScheduleAnswerTest(unittest.TestCase):
    def test_an_empty_schedule_is_no_dates_not_a_failure(self):
        self.assertEqual([], wr.schedule_tasks(json.dumps({"data": []})))
        self.assertEqual([], wr.schedule_tasks("[]"))
        # The tool's own answer for a release with no schedule (openshift-5.3, 2026-11-29).
        self.assertEqual([], wr.schedule_tasks("No schedule found for entity. Verify entity_id refers to a release "
                                               "with a schedule; use search_entities and list_entity_schedules first."))

    def test_the_tools_list_of_tasks(self):
        # The shape browse_product_pages_schedule answers (openshift-5.1, 2026-11-29): a list of tasks.
        tasks = [{"date_finish": "2027-03-01", "date_start": "2026-05-01", "days_length": 300, "draft": False,
                  "flags": [], "hierarchy": "1", "hierarchy_index": 0, "id": 1, "index": 0, "invalid": False,
                  "level": 1, "link": None, "name": "OpenShift Container Platform GA Release Schedule", "note": "",
                  "parent_task_id": None, "priority": 0, "schedule_revision_id": 9, "slug": "ga"},
                 {"date_finish": "2026-08-17", "date_start": "2026-08-17", "level": 2, "id": 2,
                  "name": "5.1 Development Branch opens", "parent_task_id": 1}]
        self.assertEqual([{"name": "OpenShift Container Platform GA Release Schedule", "date_start": "2026-05-01",
                           "date_finish": "2027-03-01"},
                          {"name": "5.1 Development Branch opens", "date_start": "2026-08-17",
                           "date_finish": "2026-08-17"}], wr.schedule_tasks(json.dumps(tasks)))

    def test_milestones_are_kept(self):
        tasks = [{"name": "Main Branch Open for 9.3", "date_start": "2030-03-01", "date_finish": "2030-03-01", "id": 7}]
        self.assertEqual([{"name": "Main Branch Open for 9.3", "date_start": "2030-03-01", "date_finish": "2030-03-01"}],
                         wr.schedule_tasks(json.dumps({"results": tasks})))

    def test_errors_and_unknown_shapes(self):
        self.assertEqual({"error": "timed out"}, wr.schedule_tasks(json.dumps({"error": "timed out"})))
        self.assertEqual({"error": "schedule answer not readable (keys: count)"},
                         wr.schedule_tasks(json.dumps({"count": 0})))



# ---------------------------------------------------------------- review hardening (#351)

class ReviewHardeningTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.dir))
        self.engine = wr.Engine(self.dir, {"today": "2030-02-01"})
        self.given = {}
        self.engine.answers.get = lambda key: self.given.get(key)

    def give(self, tool, args, attempt, answer):
        self.given[wr.request_key(tool, args, attempt)] = answer if isinstance(answer, str) else json.dumps(answer)

    def test_unreadable_compact_json_asks_for_the_round_again(self):
        with open(os.path.join(self.dir, "inputs.json"), "w", encoding="utf-8") as fh:
            json.dump({"today": "2030-01-08"}, fh)
        wr.step(self.dir, queries=wr.Queries(roster=("x/y", "r.md")))
        out = wr.step(self.dir, '{"T1": {"tool": ', pages={"r1.4": "[buffer:jira_query#1]"}, loaded={"[buffer:jira_query#1]": "x"})
        self.assertEqual("fetch", out["status"])
        self.assertIn("not readable JSON", out["redo"])

    def test_an_active_sprint_without_dates_is_not_a_listing(self):
        sprints, problem = wr.parse_board_sprints("Board 1: 1 sprints.\n- Edge Sprint 42 (id 123, active)")
        self.assertIsNone(sprints)
        self.assertIn("active sprint without dates", problem)

    def test_a_board_row_without_an_id_is_not_a_listing(self):
        sprints, problem = wr.parse_board_sprints("Board 1: 1 sprints.\n- Edge Sprint 42 (active)")
        self.assertIsNone(sprints)
        self.assertIn("without a sprint id", problem)
        sprints, problem = wr.parse_board_sprints("Board 1: 1 sprints.\n- Edge Sprint 300 (id 90266, future)")
        self.assertEqual(([{"name": "Edge Sprint 300", "id": "90266", "state": "future"}], None), (sprints, problem))

    def test_a_failed_roster_read_is_sent_again_once(self):
        args = {"repo": "openshift-eng/edge-context", "path": "people/team-roster.md"}
        self.give("github_file_content", args, 1, {"error": "timed out"})
        with self.assertRaises(wr.NeedRound) as need:
            self.engine.read_roster()
        self.assertEqual([("github_file_content", args, 2)], need.exception.requests)
        self.give("github_file_content", args, 2, ROSTER_MD)
        self.assertTrue(self.engine.read_roster()["members"])

    def test_a_failed_schedule_and_identity_lookup_are_sent_again_once(self):
        calls = [("browse_product_pages_schedule", {"entity_id": 1}), ("browse_product_pages_schedule", {"entity_id": 2})]
        self.give(*calls[0], 1, {"data": []})
        self.give(*calls[1], 1, {"error": "timed out"})
        with self.assertRaises(wr.NeedRound) as need:
            self.engine.ask_retrying(calls, lambda t: not isinstance(wr.schedule_tasks(t), dict))
        self.assertEqual([(calls[1][0], calls[1][1], 2)], need.exception.requests)  # only the failed one
        asked = {"input": {"kind": "kerberos", "identifier": "jdoe"}}
        self.assertFalse(wr.identity_answered(json.dumps({"error": "LDAP timed out"}), "jdoe"))
        self.assertTrue(wr.identity_answered(json.dumps({"status": "not_found", **asked}), "jdoe"))
        self.assertTrue(wr.identity_answered(json.dumps({"status": "ok", **asked}), "JDoe "))

    def test_a_product_pages_cursor_must_be_null_or_a_value(self):
        args = {"kind": "product", "shortname": "openshift"}
        self.give("list_product_pages_entities", args, 1, {"data": [], "cursor": []})
        self.give("list_product_pages_entities", args, 2, {"data": [], "cursor": []})
        self.assertIsNone(self.engine._pp(args))

    def test_branch_open_needs_the_name_to_start_with_it_and_the_exact_version(self):
        self.assertEqual(["9.2"], ch.sc.candidate_releases({"9.2": [{"name": "Reminder: Main Branch Open for 9.3",
                                                                    "date": "2030-03-01"}]}))
        prev = [{"name": "Main Branch Open for 9.30", "date": "2030-03-01"}]
        self.assertIsNone(ch.sc.release_milestones("9.3", {"9.2": prev, "9.3": []})["dev_branch_opens"])
        prev.append({"name": "Main Branch Open for 9.3 (planned)", "date": "2030-02-01"})
        self.assertEqual("2030-02-01", ch.sc.release_milestones("9.3", {"9.2": prev, "9.3": []})["dev_branch_opens"].isoformat())


class CheckinHardeningTest(unittest.TestCase):
    def test_release_pending_counts_as_done(self):
        self.assertTrue(wr.is_done({"key": "OCPBUGS-1", "status": {"name": "Release Pending"}}))
        self.assertFalse(wr.is_done({"key": "OCPEDGE-1", "status": {"name": "Release Pending"}}))

    def test_cut_remote_links_are_undecided_not_a_missing_pr(self):
        detail = detail_text("OCPEDGE-10", [], None).replace(
            "Attachments: none", "Remote Links:\n- ... and 3 more remote links\nAttachments: none")
        self.assertEqual("undecided", wr.CheckinEngine.looks_done({"key": "OCPEDGE-10"}, detail, [], {}, []))

    def test_summaries_cannot_make_markup_on_the_page(self):
        cw = checkin_world()
        cw["not_started"]["OCPEDGE"]["OCPEDGE-1"] = B("OCPEDGE-1", status="To Do", summary="</script><b>x</b> & y")
        html = run_checkin(cw)[0]["html"]
        self.assertIn("&lt;/script&gt;&lt;b&gt;x&lt;/b&gt; &amp; y", html)
        self.assertNotIn("<b>x</b>", html)

    def test_an_issue_in_two_states_is_listed_once_as_not_checked(self):
        cw = checkin_world()
        cw["not_started"]["OCPEDGE"]["OCPEDGE-10"] = B("OCPEDGE-10", status="To Do", summary="Moved")
        sections = checkin_sections(run_checkin(cw)[0])
        self.assertEqual(["OCPEDGE-10", "OCPEDGE-12"], sections["not-checked"])
        self.assertEqual(["OCPEDGE-1"], sections["never-started"])
        self.assertNotIn("finished", sections)
        self.assertNotIn("OCPEDGE-10", sections["in-progress"])


# Task names and dates of the real schedules (browse_product_pages_schedule, 2026-11-29). Only
# the fields the script keeps; the tool also sends id, level, parent_task_id, flags and more.
REAL_SCHEDULE_51 = [(n, a, b) for n, a, b in (
    ("OpenShift Container Platform GA Release Schedule", "2026-04-27", "2027-02-26"),
    ("Program Team Release Readiness for 5.1", "2026-04-27", "2027-01-26"),
    ("RHEL 10.2 AND RHEL 9.8", "2026-05-19", "2026-05-19"), ("Kubernetes 1.37 GA", "2026-08-26", "2026-08-26"),
    ("OCP 5.0 GA", "2026-10-27", "2026-10-27"), ("5.1 GA Go/No-Go (1 week prior to GA)", "2027-01-26", "2027-01-26"),
    ("Program Preparation and Communication", "2026-08-17", "2026-08-31"),
    ("Development for 5.1", "2026-08-17", "2026-11-06"), ("5.1 Development Branch opens", "2026-08-17", "2026-08-17"),
    ("Sprint 293", "2026-08-17", "2026-09-04"), ("Sprint 297", "2026-11-09", "2026-11-27"),
    ("Stabilization for 5.1", "2026-11-09", "2026-11-27"),
    ("Pencils Down / Stabilization Gate for OCP 5.1", "2026-11-13", "2026-11-13"),
    ("Main Branch Open for 5.2", "2026-11-30", "2026-11-30"),
    ("Post-Branching / Feature Freeze", "2026-11-30", "2027-01-29"),
    ("5.1 Sprint Goal - GA ready RC by Dec 18", "2026-11-30", "2026-12-18"),
    ("Target Delivery Window for OCP 5.1", "2027-02-01", "2027-02-26"))]
REAL_SCHEDULE_50 = [(n, a, b) for n, a, b in (
    ("OpenShift Container Platform GA Release Schedule", "2025-12-22", "2026-11-23"),
    ("Program Team Release Readiness for 5.0", "2025-12-22", "2026-10-28"), ("OCP 4.22 GA", "2026-06-09", "2026-06-09"),
    ("5.0 GA Go/No-Go (1 week prior to GA)", "2026-10-28", "2026-10-28"),
    ("Feature Development for 5.0", "2026-04-13", "2026-08-14"),
    ("5.0 Development Branch opens", "2026-04-13", "2026-04-13"),
    ("Pencils Down / Stabilization for OCP 5.0", "2026-07-31", "2026-07-31"),
    ("Master Branch Open for 5.1", "2026-08-14", "2026-08-14"), ("Stabilization for 5.0", "2026-08-17", "2026-10-30"),
    ("Target GA for OCP 5.0", "2026-11-03", "2026-11-03"))]


def schedule_answer(rows):
    return json.dumps([{"name": n, "date_start": a, "date_finish": b, "level": 1, "id": i, "parent_task_id": None}
                       for i, (n, a, b) in enumerate(rows)])


class ReleaseScheduleTest(unittest.TestCase):
    def test_the_real_schedules_are_their_own(self):
        self.assertIsInstance(wr.release_schedule(schedule_answer(REAL_SCHEDULE_51), "5.1"), list)
        self.assertIsInstance(wr.release_schedule(schedule_answer(REAL_SCHEDULE_50), "5.0"), list)

    def test_a_swapped_answer_is_never_used(self):
        # 5.1's schedule names 5.0 ("OCP 5.0 GA") and 5.2 ("Main Branch Open for 5.2") once each.
        for release in ("5.0", "5.2"):
            self.assertEqual({"error": f"the schedule answer is not the {release} schedule"},
                             wr.release_schedule(schedule_answer(REAL_SCHEDULE_51), release))
        self.assertIn("error", wr.release_schedule(schedule_answer(REAL_SCHEDULE_50), "5.1"))

    def test_the_real_51_schedule_places_the_release(self):
        sprints = [{"id": str(86353 + n - 293), "name": f"OpenShift Edge Sprint {n}", "originBoardId": 11479,
                    "state": "closed" if n < 297 else "active" if n == 297 else "future",
                    "start_date": f"{s}T13:00:00.000Z", "end_date": f"{e}T13:00:00.000Z"}
                   for n, s, e in ((293, "2026-08-17", "2026-09-07"), (294, "2026-09-07", "2026-09-28"),
                                   (295, "2026-09-28", "2026-10-19"), (296, "2026-10-19", "2026-11-09"),
                                   (297, "2026-11-09", "2026-11-30"), (298, "2026-11-30", "2026-12-21"))]
        schedules = {"5.1": wr.release_schedule(schedule_answer(REAL_SCHEDULE_51), "5.1"),
                     "5.0": wr.release_schedule(schedule_answer(REAL_SCHEDULE_50), "5.0")}
        w = ch.sc.build_context({"today": "2026-11-26", "board_id": 11479, "sprints": sprints,
                                 "schedules": schedules, "release": "5.1"})["release"]
        self.assertEqual(("pre-branch-cut", "OpenShift Edge Sprint 293", "OpenShift Edge Sprint 297"),
                         (w["phase"], w["refinement_sprint"]["name"], w["branch_cut_sprint"]["name"]))

    def test_a_swapped_answer_is_asked_for_again_once(self):
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d))
        engine = wr.Engine(d, {"today": "2026-11-26"})
        given = {}
        engine.answers.get = lambda key: given.get(key)
        calls = [("browse_product_pages_schedule", {"entity_id": 50}), ("browse_product_pages_schedule", {"entity_id": 51})]
        given[wr.request_key(*calls[0], 1)] = schedule_answer(REAL_SCHEDULE_51)  # swapped
        given[wr.request_key(*calls[1], 1)] = schedule_answer(REAL_SCHEDULE_50)
        asked = ["5.0", "5.1"]
        with self.assertRaises(wr.NeedRound) as need:
            engine.ask_retrying(calls, lambda t, i: not isinstance(wr.release_schedule(t, asked[i]), dict))
        self.assertEqual([(c[0], c[1], 2) for c in calls], need.exception.requests)



class CheckinConflictTest(unittest.TestCase):
    def test_a_conflict_seen_only_by_not_started_and_candidates_is_still_not_checked(self):
        cw = checkin_world()
        cw["not_started"]["OCPEDGE"]["OCPEDGE-10"] = B("OCPEDGE-10", status="To Do", summary="Moved")
        del cw["in_progress"]["OCPEDGE"]["OCPEDGE-10"]  # In Progress in one query, To Do in another
        sections = checkin_sections(run_checkin(cw)[0])
        self.assertEqual(["OCPEDGE-10", "OCPEDGE-12"], sections["not-checked"])
        self.assertNotIn("finished", sections)


if __name__ == "__main__":
    unittest.main()
