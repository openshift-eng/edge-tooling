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

    bug_predicates = frozenset()

    def query_jira(self, args):
        predicate = ad._page_query(args["jql"])[0]
        if predicate in self.bug_predicates:  # the Bugs section's queries: a quiet week
            return ch.query_jira(args["jql"], {})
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
        if args.get("path") == "about/workstreams.md":
            from tests.test_bug_triage import WORKSTREAMS
            return json.dumps({"content": WORKSTREAMS})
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
        field_epics_jql=ch.field_epics_jql(w), story_projects=P["stories"], spike_projects=P["spikes"],
        roster=("example/roster", "team-roster.md"), bug_queries={})  # the Bugs section: BugSectionTest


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


def named_page(jql, text):
    """``text`` as ship-help-bot answers since pages name their query: a listing with a
    ``JQL: <query>`` line under its header (no-match answers already name it)."""
    if str(text).startswith("No issues found") or not isinstance(text, str):
        return text
    head, _, rest = text.partition("\n")
    query = re.sub(r"\s*\n\s*", " ", jql.strip())  # no backslash inside the f-string: Python < 3.12
    return f"{head}\nJQL: {query}\n{rest}"


def answer_round(requests, answer, legacy=False, misorder=None, slip=None, named=None):
    """A round answered as chai-bot answers it: each query_jira page by the result_id its call
    returned, mapped to its request id (CHAI-1450), the other calls packed by compact. The
    result numbers run backwards, as when calls are made in parallel and finish out of order:
    the mapping, not the order, files each page. ``legacy`` answers as a skill copy from before
    the mapping: numbers rise in call order and every stored handle so far goes as a list.
    ``slip`` (``{"left": n}``): in n rounds with two or more pages, the last page's mapping is left
    out, as a coordinator did in a long round (2026-12-17 DM runs); with ``"unloaded": True`` its
    page is not loaded either (two such slips in one round can't be told apart). ``named``
    answers as ship-help-bot since pages name their query: every listing names it and a no-match
    answer is stored too; the mapping is then left out (``"none"``) or each page is given to
    the next request (``"shuffled"``): the pages are filed by the query they name."""
    compact, pages, loaded, found = {}, {}, {}, []
    for r in requests:
        text = answer(r)
        if named and r["tool"] == "query_jira" and not str(text).startswith("JQL query failed"):
            found.append((r, named_page(r["args"]["jql"], text)))
        elif r["tool"] == "query_jira" and not str(text).startswith("No issues found"):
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
    if slip and slip["left"] > 0 and len(found) > 1:
        slip["left"] -= 1
        dropped = pages.pop(found[-1][0]["id"])
        if slip.get("unloaded"):
            del loaded[dropped]
    if named == "none":
        pages = {}
    elif named == "shuffled" and len(pages) > 1:
        ids, handles = list(pages), list(pages.values())
        pages = dict(zip(ids, handles[1:] + handles[:1], strict=True))
    if legacy:
        _ALL_HANDLES.extend(pages.values())
        return {"compact_obj": compact or None, "pages": list(_ALL_HANDLES), "loaded": loaded}
    return {"compact_obj": compact or None, "pages": pages, "loaded": loaded}


LAST_REPORT = []


def run_script(today, active, change=None, max_rounds=40, legacy=False, drop_fields=None, misorder=None,
               bugs=False, slip=None, named=None):
    """The script's outcome and its rounds, answered by the fake coordinator. ``bugs``: with the
    Bugs section's queries (answered with no issues) and about/workstreams.md."""
    w = ch.world(active)
    if change:
        change(w)
    with tempfile.TemporaryDirectory() as ref_dir, tempfile.TemporaryDirectory() as fake_dir, \
            tempfile.TemporaryDirectory() as state:
        ref = Recording(w, today, ch.Sandbox(ref_dir))
        report = ref(active)
        expected = ({"status": "incomplete", "text": ref.status} if report is None
                    else {"status": "report", "text": wr.weekly_post(report, today)})
        w2 = ch.world(active)
        if change:
            change(w2)
        fake = FakeCoordinator(w2, today, {ad._page_query(ad.page_jql(j))[0]: v for j, v in ref.specs.items()},
                               ch.Sandbox(fake_dir))
        fake.run.active = active
        fake.drop_fields = dict(drop_fields or {})
        inputs = {"today": today, "engineer_count": 3, "absences": [], "scrum_master": ch.SCRUM_MASTER}
        qs = queries(w2)
        if bugs:
            qs.bug_queries = wr.br.weekly_bug_queries()
            fake.bug_predicates = {ad._page_query(ad.page_jql(j))[0] for j in qs.bug_queries.values()}
        out, rounds = wr.step(state, inputs=inputs, queries=qs), []
        while out["status"] == "fetch":
            if len(rounds) >= max_rounds:
                raise AssertionError(f"more than {max_rounds} rounds")
            rounds.append(out["requests"])
            assert not out["loads"], "the synthetic pages shorten no value"
            out = wr.step(state, queries=qs, **answer_round(out["requests"], fake.answer, legacy, misorder, slip,
                                                            named))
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
        expected, got, rounds = run_script(ch.day(14, 2), 14, drop_fields={"sprint_issues": 1})
        _, _, plain = run_script(ch.day(14, 2), 14)
        got.pop("html", None)
        self.assertEqual("report", expected["status"])
        self.assertEqual(expected, got)
        self.assertEqual(1, sum(map(len, rounds)) - sum(map(len, plain)))  # that one call again, no round redone

    def test_a_page_dropped_every_time_is_not_posted_with_the_reason(self):
        _, got, _ = run_script(ch.day(14, 2), 14, drop_fields={"sprint_issues": 9})
        self.assertEqual("incomplete", got["status"])
        self.assertRegex(got["text"], r"^Weekly health report not posted: Sprint health incomplete: .*query_jira call "
                                      r"failed: round \d+: the page given for request r\d+\.\d+ is not its answer "
                                      r"\(TEST-\d+ has no project field")

    def test_a_velocity_page_without_its_fields_is_caught_too(self):
        expected, got, _ = run_script(ch.day(14, 2), 14, drop_fields={"velocity_13": 1})
        got.pop("html", None)
        self.assertEqual(expected, got)


class OutOfOrderCallTest(unittest.TestCase):
    """A call made out of order, or calls made at once (live, 2026-12-02), answer in another
    order than requested. An answer that names its request (an issue key, a person asked about)
    is filed under that request; an answer that still does not name its request is asked for
    again once, and one that still does not is never used."""

    def test_identities_made_out_of_order_once_give_the_same_report(self):
        expected, got, rounds = run_script(ch.day(14, 2), 14, misorder={"resolve_identity": 1})
        got.pop("html", None)
        self.assertEqual("report", expected["status"])
        self.assertIn("<@U000TEST1>", expected["text"])
        self.assertEqual(expected, got)
        asked = [r["args"]["identifier"] for rnd in rounds for r in rnd if r["tool"] == "resolve_identity"]
        self.assertEqual(len(set(asked)), len(asked))  # filed by the person named: none asked again

    def test_identities_always_out_of_order_are_filed_by_the_person_they_name(self):
        expected, got, _ = run_script(ch.day(14, 2), 14, misorder={"resolve_identity": 99})
        got.pop("html", None)
        self.assertEqual(expected, got)

    def test_an_answer_naming_nobody_asked_is_never_used(self):
        def answer(tool, args):
            return json.dumps({"status": "ok", "input": {"identifier": "someone-else"}, "slack_mention": "<@U0BAD>"})
        reqs = [{"id": "r1.1", "tool": "resolve_identity", "args": {"identifier": "aexample"}}]
        entries = [("T1", {"tool": "resolve_identity", "result": answer(None, None)})]
        pairs = wr._keyed_pairs(reqs, entries)
        self.assertEqual([("T1", reqs[0])], pairs)  # filed in order; identity_answered then refuses it
        self.assertIsNone(wr.identity_mention(entries[0][1]["result"], "aexample"))

    def test_checkin_calls_made_out_of_order_once_give_the_same_check_in(self):
        want, _ = run_checkin(checkin_world())
        for tool in ("github_pr_checks", "get_jira_issue", "resolve_identity"):
            with self.subTest(tool=tool):
                got, _ = run_checkin(checkin_world(), misorder={tool: 1})
                self.assertEqual(want, got)

    def test_pr_states_always_out_of_order_are_filed_by_the_pull_request_they_name(self):
        # In order: OCPEDGE-10's pull request is merged, OCPEDGE-12's unreadable. Shifted, PR 3's
        # call got PR 4's merged state: filed by order, OCPEDGE-12 looked done. Each answer names
        # its pull request, so it is filed under it: the same check-in as in order.
        want, _ = run_checkin(checkin_world())
        out, _ = run_checkin(checkin_world(), misorder={"github_pr_checks": 99})
        self.assertEqual("checkin", out["status"])
        sections = checkin_sections(out)
        self.assertEqual(["OCPEDGE-10"], sections["finished"])
        self.assertIn("OCPEDGE-12", sections["not-checked"])
        self.assertEqual(checkin_sections(want), sections)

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


class MissedResultIdTest(unittest.TestCase):
    """A coordinator that leaves one search's result_id out of a long round (2026-12-17 DM runs:
    the weekly at r4.14, the check-in at r2.7) costs one search sent again, not the round redone."""

    def test_a_weekly_run_missing_result_ids_posts_the_same_report(self):
        expected, base, plain = run_script(ch.day(14, 2), 14, bugs=True)
        for unloaded, again in ((True, 3), (False, 0)):
            with self.subTest(unloaded=unloaded):
                slip = {"left": 3, "unloaded": unloaded}
                _, got, rounds = run_script(ch.day(14, 2), 14, bugs=True, slip=slip)
                self.assertEqual(0, slip["left"])
                self.assertEqual("report", expected["status"])
                self.assertEqual(base["text"], got["text"])
                calls = sum(len(r) for r in rounds) - sum(len(r) for r in plain)
                # Only the missed searches again, no round redone; a page loaded but not mapped is
                # the only one left for its search (2026-12-24 check-in): taken, nothing sent again.
                self.assertEqual(again, calls)
                ids = [r["id"] for rnd in rounds for r in rnd]
                self.assertEqual(len(set(ids)), len(ids))

    def test_a_check_in_missing_result_ids_posts_the_same_check_in(self):
        want, _ = run_checkin(checkin_world())
        for unloaded in (True, False):
            with self.subTest(unloaded=unloaded):
                slip = {"left": 2, "unloaded": unloaded}
                got, _ = run_checkin(checkin_world(), slip=slip)
                self.assertEqual(0, slip["left"])
                self.assertEqual(want, got)


class NamedPagesTest(unittest.TestCase):
    """Since ship-help-bot names each page's query (a ``JQL:`` line; a no-match answer stored
    too), a page is filed by the query it names: a mapping left out or copied next to the wrong
    request changes nothing, and no call is sent again (2026-12-24 DM runs: CVEs under the ON_QA
    search, the OCPBUGS page under the USHIFT one, a no-match answer mapped to an old compact
    entry that dropped the weekly's release section)."""

    def test_a_weekly_run_posts_the_same_report_whatever_the_mapping(self):
        _, base, plain = run_script(ch.day(14, 2), 14, bugs=True)
        self.assertEqual("report", base["status"])
        for named in ("none", "shuffled"):
            with self.subTest(named=named):
                _, got, rounds = run_script(ch.day(14, 2), 14, bugs=True, named=named)
                self.assertEqual(base["text"], got["text"])
                self.assertEqual([len(r) for r in plain], [len(r) for r in rounds])  # nothing sent again

    def test_a_check_in_posts_the_same_check_in_whatever_the_mapping(self):
        want, want_rounds = run_checkin(checkin_world())
        for named in ("none", "shuffled"):
            with self.subTest(named=named):
                got, rounds = run_checkin(checkin_world(), named=named)
                self.assertEqual(want, got)
                self.assertEqual(want_rounds, rounds)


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
                          "query_jira", "github_file_content"], tools)  # roster, then about/workstreams.md

    def test_a_compact_object_with_another_count_asks_for_the_round_again_twice(self):
        reqs = self.first_round()
        short = dict(answer_round(reqs, lambda r: "x"), compact_obj={"T1": {"tool": "list_jira_board_sprints",
                                                                             "result": "x"}})
        out = wr.step(self.dir, **short)
        self.assertEqual(("fetch", 1, reqs), (out["status"], out["round"], out["requests"]))
        self.assertIn("holds 1 result(s), 4 were requested", out["redo"])  # with about/workstreams.md
        out = wr.step(self.dir, **short)
        self.assertEqual(("fetch", 1, reqs), (out["status"], out["round"], out["requests"]))
        out = wr.step(self.dir, **short)
        self.assertEqual("incomplete", out["status"])
        self.assertEqual("Weekly health report not posted: round 1: the compact object holds 1 result(s), 4 were "
                         "requested", out["text"])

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

    def test_failed_searches_that_cannot_be_told_apart_are_each_filed_as_failed(self):
        wr.new_round(self.dir, [("query_jira", {"jql": "a"}, 1), ("query_jira", {"jql": "b"}, 1)])
        wr.load_round(self.dir, {"T1": {"tool": "query_jira", "result": {"error": "timeout"}},
                                 "T2": {"tool": "query_jira", "result": {"error": "timeout"}}}, {}, {})
        answers = wr.Answers(self.dir)
        # The tool's error is named, so the report says Jira failed rather than a result_id slipped.
        self.assertEqual([{"error": "round 1: no query_jira result_id was given for it "
                                    "(failed calls this round: timeout)"}] * 2,
                         [wr.as_page(answers.get(wr.request_key("query_jira", {"jql": j}, 1))) for j in "ab"])

    def test_a_failed_search_is_filed_under_its_request_as_a_failure(self):
        # Mapped by the coordinator, or the only request it can be: that query is then incomplete
        # (an optional one leaves only its list out), not the round asked again.
        for mapped in (True, False):
            with self.subTest(mapped=mapped):
                ids = [r["id"] for r in wr.new_round(self.dir, [("query_jira", {"jql": "a"}, 1)])["requests"]]
                pages = {ids[0]: "failed: timeout"} if mapped else {}
                wr.load_round(self.dir, {"T1": {"tool": "query_jira", "result": {"error": "timeout"}}}, {}, pages)
                got = wr.Answers(self.dir).get(wr.request_key("query_jira", {"jql": "a"}, 1))
                self.assertEqual({"error": "timeout"}, wr.as_page(got))
        ids = [r["id"] for r in wr.new_round(self.dir, [("query_jira", {"jql": "a"}, 1),
                                                        ("query_jira", {"jql": "b"}, 1)])["requests"]]
        wr.load_round(self.dir, {"T1": {"tool": "query_jira", "result": {"error": "timeout"}}},
                      {"[buffer:jira_query#90]": "B"}, {ids[0]: "failed: timeout", ids[1]: "[buffer:jira_query#90]"})
        answers = wr.Answers(self.dir)
        self.assertEqual({"error": "timeout"}, wr.as_page(answers.get(wr.request_key("query_jira", {"jql": "a"}, 1))))
        self.assertEqual("B", answers.get(wr.request_key("query_jira", {"jql": "b"}, 1)))

    def test_the_one_unclaimed_page_is_the_one_unmapped_search_s_answer(self):
        # The 2026-12-24 check-in: one result_id left out of PAGES, its page loaded. With one search
        # and one page left over, that page is taken; with two of each, neither is guessed.
        ids = [r["id"] for r in wr.new_round(self.dir, [("query_jira", {"jql": j}, 1) for j in "ab"])["requests"]]
        wr.load_round(self.dir, None, {"[buffer:jira_query#f4]": "A", "[buffer:jira_query#f5]": "B"},
                      {ids[0]: "[buffer:jira_query#f4]"})
        answers = wr.Answers(self.dir)
        self.assertEqual(["A", "B"], [answers.get(wr.request_key("query_jira", {"jql": j}, 1)) for j in "ab"])
        ids = [r["id"] for r in wr.new_round(self.dir, [("query_jira", {"jql": j}, 1) for j in "cde"])["requests"]]
        wr.load_round(self.dir, None, {"[buffer:jira_query#f7]": "C", "[buffer:jira_query#f8]": "D",
                                       "[buffer:jira_query#f9]": "E"}, {ids[0]: "[buffer:jira_query#f7]"})
        answers = wr.Answers(self.dir)
        self.assertEqual(["C", {"error": "round 2: no query_jira result_id was given for it"},
                          {"error": "round 2: no query_jira result_id was given for it"}],
                         [wr.as_page(answers.get(wr.request_key("query_jira", {"jql": j}, 1))) for j in "cde"])

    def test_the_unclaimed_page_is_never_taken_while_another_search_may_own_it(self):
        # CodeRabbit: B's result_id unusable (cut short, not loaded, or mapped as failed) leaves B's
        # real page unclaimed; A, with no result_id, must not get it. Both are sent again.
        for b_given in ("[buffer:jira_query", "[buffer:jira_query#f30]", "failed: timeout"):
            with self.subTest(b_given=b_given):
                d = tempfile.mkdtemp()  # a fresh run: every case starts at round 1
                self.addCleanup(__import__("shutil").rmtree, d)
                ids = [r["id"] for r in wr.new_round(d, [("query_jira", {"jql": j}, 1) for j in "ab"])["requests"]]
                wr.load_round(d, None, {"[buffer:jira_query#f20]": "B's page"}, {ids[1]: b_given})
                got = wr.as_page(wr.Answers(d).get(wr.request_key("query_jira", {"jql": "a"}, 1)))
                self.assertEqual({"error": "round 1: no query_jira result_id was given for it"}, got)

    def test_a_page_nobody_claimed_is_never_taken_in_a_later_round(self):
        # CodeRabbit on #374: round 1 left f20 unclaimed (two searches without a result_id); round 2
        # loads it again with one search still unmapped. It is round 1's page: that search is sent again.
        ids = [r["id"] for r in wr.new_round(self.dir, [("query_jira", {"jql": j}, 1) for j in "ab"])["requests"]]
        wr.load_round(self.dir, None, {"[buffer:jira_query#f20]": "stale"}, {})
        ids = [r["id"] for r in wr.new_round(self.dir, [("query_jira", {"jql": j}, 2) for j in "ab"])["requests"]]
        wr.load_round(self.dir, None, {"[buffer:jira_query#f20]": "stale", "[buffer:jira_query#f25]": "B"},
                      {ids[1]: "[buffer:jira_query#f25]"})
        answers = wr.Answers(self.dir)
        self.assertEqual({"error": "round 2: no query_jira result_id was given for it"},
                         wr.as_page(answers.get(wr.request_key("query_jira", {"jql": "a"}, 2))))
        self.assertEqual("B", answers.get(wr.request_key("query_jira", {"jql": "b"}, 2)))

    def test_a_redo_never_offers_an_earlier_attempt_s_page_again(self):
        # CodeRabbit on #374: A unmapped took f20 by the single-page rule, then the compact check
        # failed and the round was redone; f20 loaded again with B unmapped must not become B's.
        calls = [("query_jira", {"jql": "a"}, 1), ("query_jira", {"jql": "b"}, 1), ("github_file_content", {"path": "x"}, 1)]
        ids = [r["id"] for r in wr.new_round(self.dir, calls)["requests"]]
        with self.assertRaises(wr.StateError):  # the compact object holds the wrong tool
            wr.load_round(self.dir, {"T1": {"tool": "resolve_identity", "result": "{}"}},
                          {"[buffer:jira_query#f10]": "B", "[buffer:jira_query#f20]": "A"}, {ids[1]: "[buffer:jira_query#f10]"})
        wr.load_round(self.dir, {"T1": {"tool": "github_file_content", "result": "file"}},
                      {"[buffer:jira_query#f20]": "A", "[buffer:jira_query#f30]": "A2"}, {ids[0]: "[buffer:jira_query#f30]"})
        answers = wr.Answers(self.dir)
        self.assertEqual("A2", answers.get(wr.request_key("query_jira", {"jql": "a"}, 1)))
        self.assertEqual({"error": "round 1: no query_jira result_id was given for it"},
                         wr.as_page(answers.get(wr.request_key("query_jira", {"jql": "b"}, 1))))

    def test_a_page_of_another_type_or_status_is_another_search_s(self):
        # The 2026-12-24 weekly: the MicroShift CVE page (Vulnerability, New) filed under the ON_QA
        # bugs search listed 50 CVEs as ON_QA. A page whose issues break the query's issuetype or
        # status is sent again, like a slipped one.
        on_qa = "issuetype = Bug AND status = ON_QA AND ((project = OCPBUGS AND component in (A)) OR project = USHIFT)"
        cve = ("Showing the first 50 matching issues; more match:\n  [OCPBUGS-144618] CVE-1 microshift\n"
               "    Type: Vulnerability | Status: New | Priority: Major | Assignee: X | Reporter: Y\n")
        bug = "Found 1 issues (showing 1):\n  [OCPBUGS-73754] a bug\n    Type: Bug | Status: ON_QA | Priority: Major\n"
        self.assertEqual("OCPBUGS-144618 has type Vulnerability, the query asks for Bug",
                         wr.query_page_gap({"jql": on_qa}, cve))
        self.assertEqual("", wr.query_page_gap({"jql": on_qa}, bug))
        self.assertEqual("", wr.query_page_gap({"jql": f'status = New OR {on_qa}'}, cve))  # OR: no requirement
        self.assertEqual("", wr.query_page_gap({"jql": 'statusCategory = "In Progress" AND status != Verified'}, cve))
        # Single quotes count like double quotes, and quoted text is never an operator (CodeRabbit).
        self.assertEqual("OCPBUGS-144618 has status New, the query asks for ON_QA",
                         wr.query_page_gap({"jql": "issuetype = Vulnerability AND status = 'ON_QA'"}, cve))
        self.assertEqual("", wr.query_page_gap(
            {"jql": 'issuetype = Bug AND summary ~ "order by" OR issuetype = Vulnerability'}, cve))
        self.assertEqual(["issuetype = Bug", "summary ~ 'a (b) or c'"],
                         wr._and_clauses("issuetype = Bug AND summary ~ 'a (b) or c' ORDER BY key DESC"))
        # "OR(" and ")AND" split like the spaced forms; a word that only starts with the keyword
        # does not; an ID ("status = \"1\"") is never compared with a status name (CodeRabbit).
        self.assertEqual([], wr._and_clauses("status = New OR(issuetype = Bug) AND status = ON_QA"))
        self.assertEqual([], wr._and_clauses('status = "New"OR(issuetype = Bug) AND status = ON_QA'))
        self.assertEqual([], wr._and_clauses('status = New OR"status" = ON_QA AND issuetype = Bug'))  # CodeRabbit
        self.assertEqual(["status = New", "'issuetype' = Bug"], wr._and_clauses("status = New AND'issuetype' = Bug"))
        self.assertEqual(["summary ~ color", "status = New"], wr._and_clauses("summary ~ color AND status = New"))
        self.assertEqual(["summary ~ 'a or b'", "status = ON_QA"], wr._and_clauses("summary ~ 'a or b'AND status = ON_QA"))
        self.assertEqual(["issuetype = Bug", "status = ON_QA"], wr._and_clauses("(issuetype = Bug)AND(status = ON_QA)"))
        self.assertEqual(["labels = ORANGE", "status = ON_QA"], wr._and_clauses("labels = ORANGE AND status = ON_QA"))
        self.assertEqual(["summary ~ x", "ANDROID = 1"], wr._and_clauses("summary ~ x AND ANDROID = 1"))
        self.assertEqual("", wr.query_page_gap({"jql": 'issuetype = Vulnerability AND status = "1"'}, cve))
        ids = [r["id"] for r in wr.new_round(self.dir, [("query_jira", {"jql": on_qa}, 1)])["requests"]]
        wr.load_round(self.dir, None, {"[buffer:jira_query#f3]": cve}, {ids[0]: "[buffer:jira_query#f3]"})
        got = wr.as_page(wr.Answers(self.dir).get(wr.request_key("query_jira", {"jql": on_qa}, 1)))
        self.assertIn("is not its answer (OCPBUGS-144618 has type Vulnerability", got["error"])
        # Status alone (CodeRabbit): a Bug page whose bug is New is not the ON_QA search's either.
        new_bug = bug.replace("Status: ON_QA", "Status: New")
        self.assertEqual("OCPBUGS-73754 has status New, the query asks for ON_QA", wr.query_page_gap({"jql": on_qa}, new_bug))
        ids = [r["id"] for r in wr.new_round(self.dir, [("query_jira", {"jql": on_qa}, 2)])["requests"]]
        wr.load_round(self.dir, None, {"[buffer:jira_query#f8]": new_bug}, {ids[0]: "[buffer:jira_query#f8]"})
        got = wr.as_page(wr.Answers(self.dir).get(wr.request_key("query_jira", {"jql": on_qa}, 2)))
        self.assertIn("is not its answer (OCPBUGS-73754 has status New", got["error"])

    def test_a_page_outside_the_query_s_project_type_or_status_category_is_another_search_s(self):
        # 2026-12-24 DM runs of this branch. Weekly: the 41 features' rank page was given a 50-issue
        # page that said more match (the cut line was left out). Check-in: the USHIFT search got the
        # OCPBUGS page (9 MicroShift tickets missing, 5 bugs listed twice), the no-sprint search the
        # next sprint's unpointed page (a To Do spike). Each such page is sent again.
        features = ('(project = OCPSTRAT AND issuetype in (Feature, Initiative) AND labels in ("ocpedge-plan") '
                    'AND (resolution is EMPTY OR resolution not in (Duplicate))) ORDER BY Rank ASC')
        bugs = ("Showing the first 50 matching issues; more match:\n  [OCPBUGS-1] a bug\n"
                "    Type: Bug | Status: New | Priority: Major\n")
        feature = "Found 1 issues (showing 1):\n  [OCPSTRAT-7] a feature\n    Type: Initiative | Status: New\n"
        self.assertEqual("OCPBUGS-1 has project OCPBUGS, the query asks for OCPSTRAT",
                         wr.query_page_gap({"jql": features}, bugs))
        self.assertEqual("OCPSTRAT-7 has type Initiative, the query asks for Feature",
                         wr.query_page_gap({"jql": features.replace("Feature, Initiative", "Feature")}, feature))
        self.assertEqual("", wr.query_page_gap({"jql": features}, feature))
        ushift = 'filter = 1 AND project = USHIFT AND sprint = 9 AND assignee in ("a@x") AND statusCategory = "In Progress"'
        self.assertEqual("OCPBUGS-1 has project OCPBUGS, the query asks for USHIFT", wr.query_page_gap({"jql": ushift}, bugs))
        self.assertEqual("", wr.query_page_gap({"jql": "project in (OCPEDGE, OCPBUGS) AND status in ('New', Verified)"}, bugs))
        self.assertEqual("OCPBUGS-1 has status New, the query asks for ON_QA or Verified",
                         wr.query_page_gap({"jql": "status in (ON_QA, Verified)"}, bugs))
        no_sprint = ('project = OCPEDGE AND statusCategory = "In Progress" AND (sprint is EMPTY OR sprint not in '
                     'openSprints()) AND issuetype != Epic')
        spike = "Found 1 issues (showing 1):\n  [OCPEDGE-3331] a spike\n    Type: Spike | Status: To Do\n"
        self.assertEqual("OCPEDGE-3331 has status To Do (status category To Do), the query asks for status category "
                         "In Progress", wr.query_page_gap({"jql": no_sprint}, spike))
        self.assertEqual("", wr.query_page_gap({"jql": "statusCategory != Done AND statusCategory not in (Done)"}, spike))
        self.assertEqual("OCPEDGE-3331 has status To Do (status category To Do), the query asks for status category "
                         "Done or In Progress", wr.query_page_gap({"jql": "statusCategory != 'To Do'"}, spike))
        # Only Jira's built-in "To Do", "In Progress" and "Done" name their category: "New" may be in any.
        self.assertEqual("", wr.query_page_gap({"jql": 'statusCategory = "In Progress"'}, bugs))
        # Never compared: "not in", "!=", a function, an ID, a project named by its name, not its key.
        for jql in ("issuetype not in (Bug2)", "status != New", "issuetype in standardIssueTypes()",
                    "status in (ON_QA, 10016)", 'project = "OpenShift Bugs"', "project = Ocpstrat",
                    "project in (OCPSTRAT, 12345)", "statusCategory = 4", "statusCategory = Waiting"):
            self.assertEqual("", wr.query_page_gap({"jql": jql}, bugs), jql)
        ids = [r["id"] for r in wr.new_round(self.dir, [("query_jira", {"jql": features}, 1)])["requests"]]
        wr.load_round(self.dir, None, {"[buffer:jira_query#f3]": bugs}, {ids[0]: "[buffer:jira_query#f3]"})
        got = wr.as_page(wr.Answers(self.dir).get(wr.request_key("query_jira", {"jql": features}, 1)))
        self.assertIn("is not its answer (OCPBUGS-1 has project OCPBUGS", got["error"])

    def test_a_page_naming_its_query_is_filed_by_it_whatever_the_mapping_says(self):
        # ship-help-bot names each page's query ("JQL:" under the header; a no-match answer is
        # stored too and names it). 2026-12-24: the USHIFT search got the OCPBUGS page, and a
        # no-match answer mapped to an old compact entry dropped the weekly's release section.
        def page(jql, key):
            return f"Found 1 issues (showing 1):\nJQL: {jql}\n  [{key}] x\n    Type: Task | Status: To Do\n"
        a, b, c = "project = USHIFT AND sprint = 9", "project = OCPBUGS AND sprint = 9", "project = OCPEDGE"

        def got(jql, attempt=1):
            return wr.as_page(wr.Answers(self.dir).get(wr.request_key("query_jira", {"jql": jql}, attempt)))
        ids = [r["id"] for r in wr.new_round(self.dir, [("query_jira", {"jql": j}, 1) for j in (a, b, c, a)])["requests"]]
        wr.load_round(self.dir, None,
                      {"[buffer:jira_query#f4]": page(b, "OCPBUGS-1"), "[buffer:jira_query#f5]": page(a, "USHIFT-1"),
                       "[buffer:jira_query#f6]": f"No issues found for JQL: {c}",
                       "[buffer:jira_query#f7]": page(" ".join(a.split(" ")), "USHIFT-2")},
                      # Swapped, a stale compact entry, and the same query sent twice (one answer, the newer page).
                      {ids[0]: "[buffer:jira_query#f4]", ids[1]: "[buffer:jira_query#f5]",
                       ids[2]: "[object:compact#f8(.T1.result)]"})
        self.assertIn("[USHIFT-2]", got(a))
        self.assertIn("[OCPBUGS-1]", got(b))
        self.assertEqual(f"No issues found for JQL: {c}", got(c))
        # Next round: a page naming another query is never a request's answer (even as the only page
        # left, the single-page rule), and an earlier round's page of the same query is not this one.
        ids = [r["id"] for r in wr.new_round(self.dir, [("query_jira", {"jql": j}, 2) for j in (a, b)])["requests"]]
        wr.load_round(self.dir, None, {"[buffer:jira_query#f5]": page(a, "USHIFT-1"),
                                       "[buffer:jira_query#f9]": page(c, "OCPEDGE-1")},
                      {ids[0]: "[buffer:jira_query#f5]"})
        self.assertEqual({"error": "round 2: [buffer:jira_query#f5] is from an earlier round"}, got(a, 2))
        self.assertEqual({"error": "round 2: no page names its query"}, got(b, 2))
        # Whitespace aside, the query must be the one sent: a no-match answer for another query is none.
        self.assertTrue(ad.same_query("a  =\n b", "a = b"))
        self.assertFalse(ad.same_query("project = A", "project = B"))
        # A quoted value is kept exactly (CodeRabbit): two spaces inside quotes are another query.
        self.assertFalse(ad.same_query('component = "Team  A"', 'component = "Team A"'))
        self.assertFalse(ad.same_query("summary ~ 'a  b'", "summary ~ 'a b'"))
        self.assertTrue(ad.same_query('component = "Team \\" A"\n AND x', 'component = "Team \\" A" AND  x'))
        self.assertIsNone(ad.page_query("Found 1 issues (showing 1):\n  [X-1] JQL: not the header\n"))
        # A listing passed on as {"result": "..."} text names its query like a bare one (CodeRabbit).
        listing = "Found 1 issues (showing 1):\nJQL: project = A\n  [A-1] x\n"
        self.assertEqual("project = A", ad.page_query(json.dumps({"result": listing})))
        self.assertEqual("project = A", ad.page_query({"result": listing}))

    def test_a_request_mapped_to_its_compact_entry_gets_that_entry_s_answer(self):
        # The 2026-12-24 DM: both CVE searches answered without a result_id and the coordinator mapped
        # each to its compact entry ("[object:compact#f4(.T1.result)]"). That entry is the answer: its
        # error is named (not "is not a query_jira result_id"), and a no-match for another JQL is no
        # empty list.
        ids = [r["id"] for r in wr.new_round(self.dir, [("query_jira", {"jql": j}, 1) for j in "abc"])["requests"]]
        wr.load_round(self.dir, {"T1": {"tool": "query_jira", "result": "JQL query failed: 503 Service Unavailable"},
                                 "T2": {"tool": "query_jira", "result": {"error": "timeout"}},
                                 "T3": {"tool": "query_jira", "result": "No issues found for JQL: z"}}, {},
                      {ids[0]: "[object:compact#f4(.T1.result)]", ids[1]: "[object:compact#f4(.T2.result)]",
                       ids[2]: "[object:compact#f4(.T3.result)]"})
        answers = wr.Answers(self.dir)
        self.assertEqual([{"error": "JQL query failed: 503 Service Unavailable"}, {"error": "timeout"},
                          {"error": "its compact entry T3 answers another query"}],
                         [wr.as_page(answers.get(wr.request_key("query_jira", {"jql": j}, 1))) for j in "abc"])

    def test_a_file_read_the_coordinator_added_is_dropped(self):
        # The 2026-12-24 DM: read_task_instructions gave the "%reference" files as text, chai-bot read
        # one itself during round 1, and the round (5 results, 4 asked) was redone until not posted.
        def gh(path, text):
            return {"tool": "github_file_content",
                    "result": json.dumps({"repo": "openshift-eng/edge-context", "path": path, "content": text})}
        calls = [("list_jira_board_sprints", {"board_id": "1"}, 1),
                 ("github_file_content", {"repo": "openshift-eng/edge-context", "path": "people/team-roster.md"}, 1),
                 ("github_file_content", {"repo": "openshift-eng/edge-context", "path": "about/workstreams.md"}, 1)]
        wr.new_round(self.dir, calls)
        wr.load_round(self.dir, {"T1": {"tool": "list_jira_board_sprints", "result": "sprints"},
                                 "T2": gh("roles/scrum-master.md", "SM"), "T3": gh("about/workstreams.md", "WS"),
                                 "T4": gh("people/team-roster.md", "ROSTER")}, {}, {})
        answers = wr.Answers(self.dir)
        got = [answers.get(wr.request_key(*c)) for c in calls]
        self.assertEqual("sprints", got[0])
        self.assertEqual(["ROSTER", "WS"], [json.loads(g)["content"] for g in got[1:]])
        # A path keeps its case: a read of people/team.md added first never answers people/Team.md.
        calls = [("github_file_content", {"repo": "openshift-eng/edge-context", "path": "people/Team.md"}, 1)]
        wr.new_round(self.dir, calls)
        wr.load_round(self.dir, {"T1": gh("people/team.md", "lower"), "T2": gh("people/Team.md", "upper")}, {}, {})
        self.assertEqual("upper", json.loads(wr.Answers(self.dir).get(wr.request_key(*calls[0])))["content"])

    def test_a_packed_error_goes_only_to_the_request_with_the_same_error(self):
        # B's error packed first; PAGES names only A's failure. B never gets A's error.
        ids = [r["id"] for r in wr.new_round(self.dir, [("query_jira", {"jql": "a"}, 1),
                                                        ("query_jira", {"jql": "b"}, 1)])["requests"]]
        wr.load_round(self.dir, {"T1": {"tool": "query_jira", "result": {"error": "B: 502"}},
                                 "T2": {"tool": "query_jira", "result": {"error": "A: timeout"}}},
                      {}, {ids[0]: "failed: A: timeout"})
        answers = wr.Answers(self.dir)
        self.assertEqual([{"error": "A: timeout"}, {"error": "B: 502"}],
                         [wr.as_page(answers.get(wr.request_key("query_jira", {"jql": j}, 1))) for j in "ab"])
        # A mapped error no packed one matches: the leftover packed error is not given to B.
        ids = [r["id"] for r in wr.new_round(self.dir, [("query_jira", {"jql": "c"}, 1),
                                                        ("query_jira", {"jql": "d"}, 1)])["requests"]]
        wr.load_round(self.dir, {"T1": {"tool": "query_jira", "result": {"error": "502"}}}, {},
                      {ids[0]: "failed: worded otherwise"})
        self.assertEqual({"error": "round 2: no query_jira result_id was given for it (failed calls this round: 502)"},
                         wr.as_page(wr.Answers(self.dir).get(wr.request_key("query_jira", {"jql": "d"}, 1))))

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

    def test_a_missing_repeated_or_old_result_id_files_only_that_search_as_failed(self):
        # The 2026-12-17 DM runs: one mapping left out of a long round made the whole round be
        # asked again, and the redo slipped too, so the report was not posted. Only that search fails now.
        def page(answers, jql, attempt=1):
            got = answers.get(wr.request_key("query_jira", {"jql": jql}, attempt))
            return wr.as_page(got) if str(got).startswith("{") else got
        wr.new_round(self.dir, [("query_jira", {"jql": j}, 1) for j in "abcd"])
        wr.load_round(self.dir, None, {"[buffer:jira_query#f5]": "A", "[buffer:jira_query#f6]": "B",
                                       "[buffer:jira_query#f9]": "D"},
                      {"r1.1": "[buffer:jira_query#f5]", "r1.2": "[buffer:jira_query#f6]",
                       "r1.3": "[buffer:jira_query#f6]", "r1.4": "[buffer:jira_query#f9]"})
        answers = wr.Answers(self.dir)
        self.assertEqual(["A", {"error": "round 1: [buffer:jira_query#f6] was given for more than one request"},
                          {"error": "round 1: [buffer:jira_query#f6] was given for more than one request"}, "D"],
                         [page(answers, j) for j in "abcd"])
        wr.new_round(self.dir, [("query_jira", {"jql": "b"}, 2), ("query_jira", {"jql": "c"}, 2)])
        wr.load_round(self.dir, None, {"[buffer:jira_query#f6]": "B", "[buffer:jira_query#f12]": "C"},
                      {"r2.1": "[buffer:jira_query#f6]", "r2.2": "[buffer:jira_query#f12]"})
        answers = wr.Answers(self.dir)
        self.assertEqual([{"error": "round 2: [buffer:jira_query#f6] is from an earlier round"}, "C"],
                         [page(answers, j, 2) for j in "bc"])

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
        if '"Story Points" is EMPTY' in pred:  # the next sprint's unpointed tickets (suggestions)
            items = self.cw.get("unpointed", {})
        elif pred.startswith("parent in ("):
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
        if args["issue_key"] not in self.cw["details"]:
            return {"error": "tool call failed"}  # a read that fails, also when sent again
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


def run_checkin(cw, max_rounds=20, misorder=None, slip=None, named=None, **inputs):
    fake = FakeCheckin(cw)
    with tempfile.TemporaryDirectory() as state:
        out = wr.step(state, inputs={"today": "2026-11-30", **inputs}, mode="checkin")
        rounds = 0
        while out["status"] == "fetch":
            rounds += 1
            assert rounds <= max_rounds
            assert not out["loads"], "the synthetic pages shorten no value"
            out = wr.step(state, **answer_round(out["requests"], fake.answer, misorder=misorder, slip=slip,
                                                named=named))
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

    def test_planning_day_is_a_heads_up_and_the_last_day_is_plain(self):
        # Planning day (Friday 2026-11-27): a siren, sent again the Monday the sprint ends.
        friday, _ = run_checkin(checkin_world(), today="2026-11-27")
        self.assertEqual(["🚨 *Sprint 297 ends on Monday, Nov 30: update your Jira tickets before Sprint 298 planning*",
                          "This check-in is sent again Monday morning, before the sprint ends.", "",
                          "chai-bot changed nothing in Jira; each owner makes the changes."],
                         friday["text"].splitlines()[:4])
        self.assertIn("Before Sprint 298 planning, each owner", friday["html"])
        self.assertTrue(self.out["text"].startswith(":spiral_calendar_pad: *Sprint 297 ends today: "))
        self.assertIn("Before it closes, each owner", self.out["html"])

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
            ":spiral_calendar_pad: *Sprint 297 ends today: please update your Jira tickets before it closes*\n\n"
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
            ":1234: *9 open tickets in Sprint 297 have no story points*: set them (the page's SP column shows which)\n"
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
        self.assertEqual(1, sum(1 for ln in lines if ln.startswith(":") and "Sprint 297 ends" not in ln
                                and not ln.startswith(":1234:")))
        self.assertIn(":1234: *1 open ticket in Sprint 297 has no story points*: set it (the page's SP column shows "
                      "which)", lines)
        self.assertIn("1 person has tickets to update.", lines[-1])

    def test_a_pointed_ticket_is_not_counted_as_having_no_story_points(self):
        cw = checkin_world()
        for name in ("candidates", "in_progress"):
            cw[name] = {p: {} for p in cw[name]}
        cw.update(no_sprint={}, epics_nc={}, issues_nc={})
        cw["not_started"]["OCPEDGE"]["OCPEDGE-1"] = B("OCPEDGE-1", status="To Do", summary="Write the plan",
                                                     fields=["customfield_10028: 3.0"])
        cw["unassigned"]["OCPBUGS"]["OCPBUGS-30"] = B("OCPBUGS-30", "Bug", status="New", assignee="Unassigned",
                                                      summary="Nobody's bug", fields=["customfield_10028: 0.0"])
        out, _ = run_checkin(cw)
        self.assertNotIn("no story points", out["text"])
        self.assertEqual(0, out["counts"]["no story points"])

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
        self.assertTrue(out["text"].startswith("🚨 *Sprint 298 ends on Monday, Dec 21: update your Jira tickets "
                                               "before Sprint 299 planning*"))
        self.assertIn("Sprint 298 ends on Monday, Dec 21. Before Sprint 299 planning", out["html"])
        self.assertNotIn("2026-12-21)", out["html"])
        self.assertIn("on planning day and on the day the sprint ends", out["html"])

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

    def test_a_velocity_page_reads_sprint_values_unless_the_resolution_date_proves_the_sprint(self):
        window = ["2030-01-07", "2030-01-28"]
        resolved = page_with(STORED).replace("Priority: Major\n", "Priority: Major\n    Created: 2030-01-02 | "
                                                                   "Resolved: 2030-01-20\n")
        page = self.engine.with_whole_values([resolved], [4], [window])[0]
        self.assertIn("(continues:", page)  # no round: the adapter credits it by resolution date
        for text in (page_with(STORED),  # a Verified bug has no resolution date
                     page_with(STORED).replace("Synthetic", "Synthetic Resolved: 2030-01-20"),  # a date in the title
                     resolved.replace("2030-01-20", "2030-01-28")):  # the last day: maybe the next sprint's
            with self.assertRaises(wr.NeedRound):
                self.engine.with_whole_values([text], [4], [window])
        with self.assertRaises(wr.NeedRound):  # on two sprints' pages: read whole, so it counts in one sprint only
            self.engine.with_whole_values([resolved, page_with(f"    customfield_10020: {SPRINTS_WHOLE}")], [4, 5],
                                          [window, ["2030-01-28", "2030-02-18"]])

    def test_repeated_fetch_problems_are_one_short_entry(self):
        problems = [f"OCPBUGS-{n}: sprint value was shortened" for n in range(27)] + ["page 2: call failed"]
        self.assertEqual("27 issues (OCPBUGS-0, OCPBUGS-1 and 25 more): sprint value was shortened; page 2: call failed",
                         wr.problems_text(problems))
        self.assertEqual("A-1: x; A-2: x", wr.problems_text(["A-1: x", "A-2: x"]))

    def test_a_velocity_page_never_reads_a_value_cut_with_its_newest_sprints_kept(self):
        newest = STORED.replace("Test Sprint 10 (id 500, clo ", "Test Sprint 10 (id 500, closed, board 1000, "
                                "start 2030-01-07T12:00:00.000Z, end 2030-01-28T12:00:00.000Z); +4 more ")
        page = self.engine.with_whole_values([page_with(newest)], [4], [["2030-01-07", "2030-01-28"]])[0]
        self.assertIn("+4 more", page)  # no round: the finishing sprint is kept
        with self.assertRaises(wr.NeedRound):  # outside a velocity page the whole value is still read
            self.engine.with_whole_values([page_with(newest)], [4])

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

    def test_a_search_without_its_result_id_beside_loads_is_filed_as_failed(self):
        wr.new_round(self.dir, [("query_jira", {"jql": "x"}, 1), ("load", {"result_id": self.handle}, 1)])
        wr.load_round(self.dir, None, {self.handle: "v"})
        got = wr.Answers(self.dir).get(wr.request_key("query_jira", {"jql": "x"}, 1))
        self.assertEqual({"error": "round 1: no query_jira result_id was given for it"}, wr.as_page(got))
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


# ---------------------------------------------------------------- OCPEDGE-3114 section 7: schedules mid-edit

import datetime as dt  # noqa: E402

import chai_report as cr  # noqa: E402

# The real 5.2 schedule's task names (browse_product_pages_schedule, 2026-12-15, revision 35029,
# every task draft). Only the dates the script reads are real; the others are placeholders.
REAL_SCHEDULE_52_NAMES = (
    "OpenShift Container Platform GA Release Schedule", "Program Preparation and Communication",
    "Kubernetes 1.38 GA", "OCP 5.1 GA", "5.2 GA Go/No-Go (1 week prior to GA)", "Development for 5.2",
    "5.2 Development Branch opens", "Sprint 298", "Shift Week", "OCP 5.2 Eng Priority Readouts",
    "Sprint 299 (Includes End of Year Shutdown Dec 21 - Jan 03)", "Sprint 300", "Sprint 301", "Sprint 302",
    "Sprint 303", "Sprint 304", "Stabilization window (formerly called Pencils Down) starts for 5.2",
    "Main Branch Open for 5.3 / Target Branch Cut for OCP 5.2", "Post-Branching / Feature Freeze",
    "Sprint 305", "Sprint 306", "Sprint 307", "Target Delivery Window for OCP 5.2")
REAL_DATES_52 = {"5.2 Development Branch opens": "2026-11-30",
                 "Stabilization window (formerly called Pencils Down) starts for 5.2": "2027-04-09",
                 "Main Branch Open for 5.3 / Target Branch Cut for OCP 5.2": "2027-04-23"}


def schedule_52(names=REAL_SCHEDULE_52_NAMES, wrap=None):
    tasks = [{"name": n, "date_start": REAL_DATES_52.get(n, "2026-12-01"),
              "date_finish": REAL_DATES_52.get(n, "2026-12-01"), "draft": True, "schedule_revision_id": 35029,
              "id": 346556500 + i, "parent_task_id": None} for i, n in enumerate(names)]
    return json.dumps(dict(wrap, data=tasks) if wrap is not None else tasks)


def edge_sprints(active=298, first=298, last=307):
    start = dt.date(2026, 11, 30)
    return [{"id": str(90000 + n), "name": f"OpenShift Edge Sprint {n}", "originBoardId": 11479,
             "state": "active" if n == active else "closed" if n < active else "future",
             "start_date": f"{start + dt.timedelta(weeks=3 * (n - first))}T13:00:00.000Z",
             "end_date": f"{start + dt.timedelta(weeks=3 * (n - first + 1))}T13:00:00.000Z"}
            for n in range(first, last + 1)]


class ScheduleMidEditTest(unittest.TestCase):
    def test_pencils_down_is_found_under_its_new_name(self):
        schedules = {"5.2": wr.release_schedule(schedule_52(), "5.2")}
        ms = ch.sc.release_milestones("5.2", schedules)
        self.assertEqual("2027-04-09", ms["pencils_down"].isoformat())
        w = ch.sc.build_context({"today": "2027-04-06", "board_id": 11479, "sprints": edge_sprints(304),
                                 "schedules": schedules, "release": "5.2"})["release"]
        # Sprint 303 ends 2027-04-05, the last one before the stabilization window starts.
        self.assertEqual(("OpenShift Edge Sprint 303", "OpenShift Edge Sprint 304", "pre-branch-cut"),
                         (w["pencils_down_sprint"]["name"], w["branch_cut_sprint"]["name"], w["phase"]))

    def test_the_separate_stabilization_range_is_not_pencils_down(self):
        sched = [{"name": "Stabilization for 5.1", "date_start": "2026-11-09", "date_finish": "2026-11-27"}]
        self.assertIsNone(ch.sc.release_milestones("5.1", {"5.1": sched})["pencils_down"])

    def test_a_full_schedule_is_used(self):
        self.assertEqual(23, len(wr.schedule_tasks(schedule_52())))
        self.assertEqual(23, len(wr.schedule_tasks(schedule_52(wrap={"cursor": None, "count": 23}))))

    def test_a_paged_or_partial_answer_is_never_the_whole_schedule(self):
        for wrap, why in (({"cursor": "abc"}, "cursor set"), ({"next": "https://pp/next"}, "next set"),
                          ({"count": 40}, "count 40 above the 23 tasks received")):
            with self.subTest(wrap=wrap):
                self.assertEqual({"error": f"schedule answer is partial ({why})"},
                                 wr.schedule_tasks(schedule_52(wrap=wrap)))

    def test_the_evidence_names_the_count_the_first_and_last_tasks_revision_and_draft(self):
        self.assertEqual('23 tasks, first "OpenShift Container Platform GA Release Schedule", '
                         'last "Target Delivery Window for OCP 5.2", schedule_revision_id 35029, draft',
                         wr.schedule_evidence(schedule_52()))
        self.assertIsNone(wr.schedule_evidence(json.dumps({"error": "timed out"})))

    def _engine(self, answers, with_53=False):
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(d))
        engine = wr.Engine(d, {"today": "2026-12-14"})
        given = {wr.request_key("browse_product_pages_schedule", {"entity_id": e}, n): v
                 for (e, n), v in answers.items()}
        engine.answers.get = lambda key: given.get(key)
        engine._pp_every_page = lambda **f: ([{"shortname": "openshift", "id": 1}] if f.get("kind") == "product" else
                                             [{"shortname": "openshift-5.1", "id": 51},
                                              {"shortname": "openshift-5.2", "id": 52},
                                              *([{"shortname": "openshift-5.3", "id": 53}] if with_53 else [])])
        return engine

    def _retries(self, first, retries, candidates, with_53=False):
        """The entity IDs asked for again, in order, each alone in its round (one call per round:
        an answer that names no release cannot be another call's)."""
        asked, given = [], dict(first)
        while True:
            try:
                self._engine(given, with_53).schedules(candidates)
                return asked
            except wr.NeedRound as need:
                self.assertEqual(1, len(need.requests), need.requests)
                (_, args, attempt), = need.requests
                asked.append(args["entity_id"])
                given[(args["entity_id"], attempt)] = retries[(args["entity_id"], attempt)]

    def test_a_schedule_caught_mid_edit_is_asked_for_again(self):
        partial = [n for n in REAL_SCHEDULE_52_NAMES if "Development Branch" not in n]
        s51 = schedule_answer(REAL_SCHEDULE_51[:5])  # no "Main Branch Open for 5.2" either
        first = {(51, 1): s51, (52, 1): schedule_52(partial)}
        engine = self._engine(first)
        # 5.2's own schedule and 5.1's (whose "Main Branch Open for 5.2" can be the missing milestone),
        # each alone in its round.
        self.assertEqual([51, 52], self._retries(first, {(51, 2): s51, (52, 2): schedule_52()}, ["5.2"]))
        engine = self._engine({**first, (51, 2): s51, (52, 2): schedule_52()})
        out = engine.schedules(["5.2"])
        self.assertEqual("2026-11-30", ch.sc.release_milestones("5.2", out)["dev_branch_opens"].isoformat())
        self.assertEqual({}, engine.schedule_evidence)

    def test_a_schedule_without_its_branch_cut_is_asked_for_again(self):
        # 2026-12-24 DM: 5.2's "Development Branch opens" was read, its "Main Branch Open for 5.3" (near
        # the list's end, in Product Pages) not, and the 5.2 section was left out on one short answer.
        short = [n for n in REAL_SCHEDULE_52_NAMES if not n.startswith("Main Branch Open")]
        s51 = schedule_answer(REAL_SCHEDULE_51)
        first = {(51, 1): s51, (52, 1): schedule_52(short)}
        self.assertEqual([52], self._retries(first, {(52, 2): schedule_52()}, ["5.2"]))
        engine = self._engine({**first, (52, 2): schedule_52()})
        out = engine.schedules(["5.2"])
        self.assertIsNotNone(ch.sc.release_milestones("5.2", out)["master_branch_open"])
        self.assertEqual({}, engine.schedule_evidence)
        # Still short on the retry: the Left out reason says what the schedule held.
        engine = self._engine({**first, (52, 2): schedule_52(short)})
        engine.schedules(["5.2"])
        self.assertEqual(f'{len(short)} tasks, first "OpenShift Container Platform GA Release Schedule", '
                         'last "Target Delivery Window for OCP 5.2", schedule_revision_id 35029, draft',
                         engine.schedule_evidence["5.2"])

    def test_a_no_schedule_answer_is_asked_for_again_alone(self):
        # 2026-12-24 DM: with 5.3 in the round, 5.2 was read as "No schedule found for entity" (an
        # answer that names no release, so maybe another call's), its opening taken from 5.1's "Main
        # Branch Open for 5.2" and its branch cut missing: the 5.2 section was left out.
        none = f"{wr.NO_SCHEDULE}. Verify entity_id refers to a release with a schedule."
        first = {(51, 1): schedule_answer(REAL_SCHEDULE_51), (52, 1): none, (53, 1): none}
        retries = {(52, 2): schedule_52(), (53, 2): none}
        self.assertEqual([52, 53], self._retries(first, retries, ["5.2", "5.3"], with_53=True))
        out = self._engine({**first, **retries}, with_53=True).schedules(["5.2", "5.3"])
        self.assertEqual("2027-04-23", ch.sc.release_milestones("5.2", out)["master_branch_open"].isoformat())
        self.assertEqual([], out["5.3"])  # no schedule twice, alone: none yet

    def test_still_unreadable_after_the_retry_keeps_the_evidence(self):
        partial = [n for n in REAL_SCHEDULE_52_NAMES if "Development Branch" not in n]
        s51 = schedule_answer(REAL_SCHEDULE_51[:5])
        engine = self._engine({(51, 1): s51, (52, 1): schedule_52(partial), (51, 2): s51,
                               (52, 2): schedule_52(partial)})
        engine.schedules(["5.2"])
        self.assertTrue(engine.schedule_evidence["5.2"].startswith("22 tasks, first "))

    def test_a_previous_release_that_gives_the_milestone_on_its_retry_is_used(self):
        partial = [n for n in REAL_SCHEDULE_52_NAMES if "Development Branch" not in n]
        s51 = schedule_answer(REAL_SCHEDULE_51[:5])
        engine = self._engine({(51, 1): s51, (52, 1): schedule_52(partial), (51, 2): schedule_answer(REAL_SCHEDULE_51),
                               (52, 2): schedule_52(partial)})
        out = engine.schedules(["5.2"])
        self.assertIsNotNone(ch.sc.release_milestones("5.2", out)["dev_branch_opens"])
        self.assertEqual({}, engine.schedule_evidence)

    def test_tasks_then_no_schedule_stays_unreadable_with_evidence(self):
        partial = [n for n in REAL_SCHEDULE_52_NAMES if "Development Branch" not in n]
        s51 = schedule_answer(REAL_SCHEDULE_51[:5])
        engine = self._engine({(51, 1): s51, (52, 1): schedule_52(partial), (51, 2): s51,
                               (52, 2): f"{wr.NO_SCHEDULE} 52"})
        out = engine.schedules(["5.2"])
        self.assertTrue(out["5.2"])  # the task-bearing answer, not "no schedule yet"
        self.assertTrue(engine.schedule_evidence["5.2"].startswith("22 tasks, first "))

    def test_a_refused_answer_that_held_tasks_keeps_its_evidence(self):
        s51 = schedule_answer(REAL_SCHEDULE_51)
        paged = schedule_52(wrap={"cursor": "abc"})
        engine = self._engine({(51, 1): s51, (51, 2): s51, (52, 1): paged, (52, 2): paged})  # 5.1 asked again too
        out = engine.schedules(["5.2"])
        self.assertIsInstance(out["5.2"], dict)
        self.assertTrue(engine.schedule_evidence["5.2"].startswith("23 tasks, first "))

    def _retried(self, candidates, retry_51):
        """5.1 readable on its own but without "Main Branch Open for 5.2", 5.2 caught mid-edit: both
        are asked for again, and 5.1's retry answers ``retry_51``."""
        partial = [n for n in REAL_SCHEDULE_52_NAMES if "Development Branch" not in n]
        first = {(51, 1): schedule_answer([r for r in REAL_SCHEDULE_51 if r[0] != "Main Branch Open for 5.2"]),
                 (52, 1): schedule_52(partial)}
        self.assertEqual([51, 52], self._retries(first, {(51, 2): retry_51, (52, 2): schedule_52(partial)},
                                                 candidates))
        engine = self._engine({**first, (51, 2): retry_51, (52, 2): schedule_52(partial)})
        return engine, engine.schedules(candidates)

    def test_a_failed_retry_of_the_previous_release_keeps_its_schedule(self):
        _, out = self._retried(["5.2"], '{"error": "timeout"}')
        self.assertIsInstance(out["5.1"], list)
        self.assertTrue(out["5.1"])

    def test_a_readable_previous_release_is_not_replaced_by_an_unreadable_retry(self):
        for candidates in (["5.2"], ["5.1", "5.2"]):  # 5.1 a candidate too, re-read for 5.2's milestone
            engine, out = self._retried(candidates, schedule_answer(REAL_SCHEDULE_51[:5]))
            self.assertFalse(engine._milestones_unreadable("5.1", out), candidates)
            self.assertIsNotNone(wr.sc.release_milestones("5.1", wr.Engine._usable(out))["dev_branch_opens"],
                                 candidates)

    def test_a_retry_never_makes_a_readable_neighbour_unreadable(self):
        # 5.1 caught mid-edit (no opening of its own), 5.2 readable through 5.1's "Main Branch Open for 5.2".
        partial = [n for n in REAL_SCHEDULE_52_NAMES if "Development Branch" not in n]
        first = {(51, 1): schedule_answer([r for r in REAL_SCHEDULE_51 if r[0] != "5.1 Development Branch opens"]),
                 (52, 1): schedule_52(partial)}
        with self.assertRaises(wr.NeedRound) as need:
            self._engine(first).schedules(["5.1", "5.2"])
        self.assertEqual([("browse_product_pages_schedule", {"entity_id": 51}, 2)], need.exception.requests)
        # The retry drops 5.2's milestone: 5.1's first answer stays, and 5.2 stays readable.
        engine = self._engine({**first, (51, 2): schedule_answer(REAL_SCHEDULE_51[:5])})
        out = engine.schedules(["5.1", "5.2"])
        self.assertFalse(engine._milestones_unreadable("5.2", out))
        self.assertIsNotNone(wr.sc.release_milestones("5.2", wr.Engine._usable(out))["dev_branch_opens"])

    def test_a_held_back_retry_is_taken_once_a_later_retry_removes_the_dependency(self):
        def ans(*names):
            return schedule_answer([(n, "2026-11-30", "2026-11-30") for n in (*names, "Development for X")])
        # 5.1 has no opening of its own; 5.2 reads its opening from 5.1; 5.3 has none: all three retried.
        first = {(51, 1): ans("Main Branch Open for 5.2"), (52, 1): ans("Stabilization"), (53, 1): ans("GA")}
        retry = {(51, 2): ans("5.1 Development Branch opens"),  # readable, but drops 5.2's milestone
                 (52, 2): ans("5.2 Development Branch opens", "Main Branch Open for 5.3"), (53, 2): ans("GA")}
        engine = self._engine({**first, **retry})
        engine._pp_every_page = lambda **f: ([{"shortname": "openshift", "id": 1}] if f.get("kind") == "product" else
                                             [{"shortname": f"openshift-5.{n}", "id": 50 + n} for n in (1, 2, 3)])
        out = engine.schedules(["5.1", "5.2", "5.3"])
        # 5.2's retry gives it its own opening, so 5.1's held-back retry is taken after all.
        self.assertEqual([], [r for r in ("5.1", "5.2", "5.3") if engine._milestones_unreadable(r, out)])
        usable = wr.Engine._usable(out)  # every release kept, each with its own or inherited opening
        self.assertEqual({r: "2026-11-30" for r in ("5.1", "5.2", "5.3")},
                         {r: str(wr.sc.release_milestones(r, usable)["dev_branch_opens"]) for r in ("5.1", "5.2", "5.3")})

    def test_a_retry_never_drops_a_milestone_a_readable_schedule_had(self):
        def ans(*names):
            return schedule_answer([(n, "2026-11-30", "2026-11-30") for n in (*names, "Development for X")])
        # 5.2 has no opening (nor 5.1's "Main Branch Open for 5.2"), so 5.1 is asked again for it;
        # 5.1's retry, caught mid-edit, keeps its opening but drops its pencils down.
        first = {(51, 1): ans("5.1 Development Branch opens", "Stabilization window (formerly called Pencils Down)"),
                 (52, 1): ans("GA")}
        engine = self._engine({**first, (51, 2): ans("5.1 Development Branch opens"), (52, 2): ans("GA")})
        out = engine.schedules(["5.1", "5.2"])
        self.assertIsNotNone(wr.sc.release_milestones("5.1", out)["pencils_down"])

    def test_a_refused_read_asks_the_previous_release_again_for_its_opening(self):
        # 5.2 refused, then tasks with no opening; only 5.1's retry has "Main Branch Open for 5.2".
        def ans(*names):
            return schedule_answer([(n, "2026-11-30", "2026-11-30") for n in (*names, "Development for X")])
        engine = self._engine({(51, 1): ans("GA"), (51, 2): ans("GA", "Main Branch Open for 5.2"),
                               (52, 1): schedule_52(wrap={"cursor": "abc"}), (52, 2): ans("GA 5.2")})
        out = engine.schedules(["5.2"])
        self.assertIsNotNone(wr.sc.release_milestones("5.2", wr.Engine._usable(out))["dev_branch_opens"])

    def test_a_retry_never_drops_an_opening_a_release_has_only_from_the_previous_one(self):
        def ans(*names):
            return schedule_answer([(n, "2026-11-30", "2026-11-30") for n in (*names, "Development for X")])
        # 5.2 has no tasks yet: its opening is 5.1's "Main Branch Open for 5.2". 5.1 has no opening of
        # its own, so it is asked again; its retry, caught mid-edit, drops the line 5.2 needs.
        first = {(51, 1): ans("Main Branch Open for 5.2"), (52, 1): f"{wr.NO_SCHEDULE} 52"}
        engine = self._engine({**first, (51, 2): ans("GA"), (52, 2): f"{wr.NO_SCHEDULE} 52"})
        out = engine.schedules(["5.1", "5.2"])
        self.assertIsNotNone(wr.sc.release_milestones("5.2", wr.Engine._usable(out))["dev_branch_opens"])

    def test_a_malformed_milestone_date_is_unreadable_never_a_crash(self):
        def ans(opening, pencils="2027-01-10"):
            return schedule_answer([("5.2 Development Branch opens", opening, opening),
                                    ("Stabilization window (formerly called Pencils Down)", pencils, pencils),
                                    ("Development for X", "2026-11-30", "2026-11-30"),
                                    ("Main Branch Open for 5.3", "2027-05-10", "2027-05-10")])
        good, s51 = ans("2026-11-30"), schedule_answer([("GA", "2026-10-01", "2026-10-01")])
        # A malformed opening is unreadable: asked again, and the retry's opening is used.
        engine = self._engine({(51, 1): s51, (51, 2): s51, (52, 1): ans("2026-13-45"), (52, 2): good})
        got = wr.sc.release_milestones("5.2", wr.Engine._usable(engine.schedules(["5.2"])))
        self.assertEqual("2026-11-30", got["dev_branch_opens"].isoformat())
        # A malformed pencils down with a readable opening: not asked again; that milestone is dropped.
        engine = self._engine({(51, 1): s51, (52, 1): ans("2026-11-30", pencils="soon")})
        got = wr.sc.release_milestones("5.2", wr.Engine._usable(engine.schedules(["5.2"])))
        self.assertIsNone(got["pencils_down"])
        self.assertEqual("2026-11-30", got["dev_branch_opens"].isoformat())
        engine = self._engine({(51, 1): s51, (51, 2): s51, (52, 1): ans("2026-13-45"), (52, 2): ans("2026-13-45")})
        self.assertTrue(wr.Engine._milestones_unreadable("5.2", engine.schedules(["5.2"])))

    def test_a_refused_answer_then_no_schedule_or_an_error_keeps_its_evidence(self):
        s51 = schedule_answer(REAL_SCHEDULE_51)
        paged = schedule_52(wrap={"cursor": "abc"})
        for retry in (f"{wr.NO_SCHEDULE} 52", '{"error": "timeout"}'):
            engine = self._engine({(51, 1): s51, (51, 2): s51, (52, 1): paged, (52, 2): retry})
            out = engine.schedules(["5.2"])
            self.assertIsInstance(out["5.2"], dict, retry)  # never "not scheduled yet"
            self.assertTrue(engine.schedule_evidence["5.2"].startswith("23 tasks, first "), retry)

    def test_the_top_post_says_when_release_checks_did_not_run(self):
        self.assertEqual(["5.2 release checks didn't run (reason in the attached report)"], cr.release_checks_not_run([
            {"what": "5.2 release section", "why": 'Product Pages schedule has no readable "Development Branch opens"'},
            {"what": "5.3 release section", "why": "no Product Pages schedule yet"},
            {"what": "Release section", "why": "no release in progress"}]))
        self.assertEqual(["release checks didn't run (reason in the attached report)"], cr.release_checks_not_run(
            [{"what": "Release sections", "why": "feature gate incomplete"}]))
        self.assertEqual(["5.1 release health isn't available (reason in the thread)"], cr.release_checks_not_run(
            [{"what": "5.1 Features section", "why": "KeyError: 'x'"}], "the thread"))

    def test_tasks_with_no_usable_date_are_an_unreadable_schedule_not_a_missing_one(self):
        why = wr.with_evidence(f"{cr.NO_SCHEDULE_YET} for 5.2", '1 task, first "Development opens"')
        self.assertEqual(f'{wr.UNREADABLE_SCHEDULE} for 5.2; read twice, the schedule had 1 task, first '
                         '"Development opens"', why)
        self.assertEqual(["5.2 release checks didn't run (reason in the attached report)"],
                         cr.release_checks_not_run([{"what": "5.2 release section", "why": why}]))


class TestPlanPrTest(unittest.TestCase):
    def test_a_test_plan_pr_on_the_spike_needs_no_judgement_only_comments_do(self):
        plan, other = "https://github.com/openshift-eng/edge-context/pull/{}", "https://github.com/openshift-eng/edge-tooling/pull/370"
        texts = {"T-1": f"Remote Links:\n- GitHub PR: {plan.format(1)}\nComments: 1 total, newest first:\n1. see {plan.format(9)}",
                 "T-2": f"Comments: 1 total, newest first:\n1. plan: {plan.format(2)}",  # named in a comment
                 "T-3": f"Remote Links:\n- GitHub PR: {other}\nComments: 1 total, newest first:\n1. not a net new feature",
                 "T-4": "Comments: 1 total, newest first:\n1. writing it this week", "T-5": None}

        class Stub:
            test_plan_prs = wr.Engine.test_plan_prs

            def issue_details(self, keys):
                return {k: texts[k] for k in keys}
        stub, n = Stub(), range(1, 6)
        features = {"features": [{"key": f"F-{i}", "summary": "s", "status": "New"} for i in n]}
        spikes = {"spike_map": {f"F-{i}": {"test_plan_spike_key": f"T-{i}", "test_plan_spike_status": "To Do"} for i in n}}
        with tempfile.TemporaryDirectory() as stub.dir:
            self.assertEqual({}, stub.test_plan_prs(features, spikes, week=1))  # week 1: no PR expected, nothing read
            with self.assertRaises(wr.NeedJudge) as asked:
                stub.test_plan_prs(features, spikes)
            # Only the spike with comments and no test plan PR goes to chai-bot (an edge-tooling PR is not one).
            self.assertEqual([("T-3", [other, "none", "not needed"])],
                             [(b["key"], b["fields"][0]["allowed"]) for b in asked.exception.request["bugs"]])

            def answer(value, sure=True):
                with open(os.path.join(stub.dir, wr.JUDGEMENTS_FILE), "w", encoding="utf-8") as fh:
                    json.dump({"T-3": {wr.TEST_PLAN_PR: {"value": value, "sure": sure}}}, fh)
                return stub.test_plan_prs(features, spikes)
            got = answer("not needed")
            self.assertEqual([plan.format(1), plan.format(2)], [got["F-1"]["pr"], got["F-2"]["pr"]])  # linked first
            self.assertTrue(got["F-3"]["not_needed"])
            self.assertEqual({"spike": "T-4", "pr": None, "why": None}, got["F-4"])  # no "not needed" note: not judged
            self.assertEqual("test plan spike not read", got["F-5"]["why"])
            self.assertEqual({"spike": "T-3", "pr": None, "why": None}, answer("none")["F-3"])
            self.assertEqual("test plan PR not judged", answer("not needed", sure=None)["F-3"]["why"])  # only true
            os.remove(os.path.join(stub.dir, wr.JUDGEMENTS_FILE))
            texts["T-6"] = "Comments: 2 total, newest first:\n1. Test plan not required: a later section's spike"
            features["features"].append({"key": "F-6", "summary": "s", "status": "New"})
            spikes["spike_map"]["F-6"] = {"test_plan_spike_key": "T-6", "test_plan_spike_status": "To Do"}
            with self.assertRaises(wr.NeedJudge) as asked:  # T-3 was asked already: only T-6, once
                stub.test_plan_prs(features, spikes)
            self.assertEqual(["T-6"], [b["key"] for b in asked.exception.request["bugs"]])
            self.assertEqual("test plan PR not judged", stub.test_plan_prs(features, spikes)["F-6"]["why"])

    def test_which_comments_may_say_no_plan_is_needed(self):
        for text in ("Test plan not required", "no QE needed", "No new test plan is required; the existing plan covers "
                     "this change", "unnecessary here", "Won't do", "not a net new feature", "no need for one",
                     "already covered by e2e"):
            self.assertTrue(wr._NO_PLAN_HINT.search(text), text)
        for text in ("writing it this week", "knowledge transfer", "noqa", "net"):  # \b: no match inside a word
            self.assertFalse(wr._NO_PLAN_HINT.search(text), text)
