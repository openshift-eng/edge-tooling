"""The weekly-report skill's sandbox code (OCPEDGE-3276).

The skill's code blocks run here as chai-bot's sandbox runs them: in a fresh Python, in
an empty working directory, with a ``results`` object that serves loaded results, lists
them, and refuses a label stored twice. The scripts are this checkout's ``bin/*.py``,
listed as GitHub's contents API lists them (git blob SHAs). All data is synthetic.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest

BIN = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, BIN)
import weekly_report_files as wr  # noqa: E402

SKILL_PATH = os.path.join(BIN, "..", "chai", "weekly-report", "SKILL.md")
with open(SKILL_PATH, encoding="utf-8") as _fh:
    SKILL = _fh.read()
LIST, LOAD, ROUND, JUDGE = re.findall(r"```python\n(.*?)```", SKILL, re.S)
RAW = "https://raw.githubusercontent.com/openshift-eng/edge-tooling/main/plugins/edge-scrum/bin/"


def scripts():
    out = {}
    for name in sorted(os.listdir(BIN)):
        if name.endswith(".py") and os.path.isfile(os.path.join(BIN, name)):
            with open(os.path.join(BIN, name), encoding="utf-8") as fh:
                out[name] = fh.read()
    return out


# The command-line tools the skill does not fetch (its NOT_RUN_HERE).
SKIPPED = {"assemble-report.py", "check-page.py", "md-to-docx.py", "transform-sprints.py"}


def git_blob_sha(text):
    """Git's blob object ID (SHA-1 by git's definition), as GitHub's listing gives it: an
    identifier of the content, not a security control."""
    data = text.encode("utf-8")
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def listing(files):
    """The contents API's directory listing (abridged), with a subdirectory and a non-script."""
    rows = [{"name": n, "type": "file", "sha": git_blob_sha(t), "size": len(t.encode()),
             "download_url": RAW + n} for n, t in files.items()]
    rows.append({"name": "tests", "type": "dir", "sha": "0" * 40, "download_url": None})
    rows.append({"name": "README.txt", "type": "file", "sha": "1" * 40, "download_url": RAW + "README.txt"})
    return rows


# The sandbox's results SDK, as far as the skill uses it.
HARNESS = textwrap.dedent('''
    import json, sys

    class Results:
        def __init__(self, loaded):
            self.loaded, self.stored = dict(loaded), {}

        def get(self, rid):
            if rid in self.stored:
                return self.stored[rid]
            if rid not in self.loaded:
                raise KeyError(f"result not loaded: {rid}")
            return self.loaded[rid]

        def list(self):
            return [{"id": rid, "kind": "buffer"} for rid in self.loaded] + [
                {"label": label, "stored": True} for label in self.stored]

        def store(self, data, label, kind="object"):
            if label in self.stored:
                raise ValueError(f"label {label!r} already stored in this session")
            self.stored[label] = data
            return label

    spec = json.load(open(sys.argv[1]))
    results = Results(spec["loaded"])
    for code in spec["codes"]:
        code = code.replace('"<the listing\\'s result_id>"', json.dumps("[object:web_list#0]"))
        code = code.replace("INPUTS = {}", "INPUTS = " + repr(spec["inputs"]))
        code = code.replace('"<the compact object ID, or empty if the round had no compact>"', json.dumps(spec["obj"]))
        code = code.replace("PAGES = {}", "PAGES = " + repr(spec["pages"]))
        code = code.replace("IDS = []", "IDS = " + repr(spec["ids"]))
        exec(compile(code, "skill", "exec"), globals())
    json.dump({"out": globals().get("out"), "labels": sorted(results.stored),
               "loaded": sorted(globals().get("loaded") or {})}, open(sys.argv[2], "w"))
''')


LAST_LOADED = []


def run_skill(codes, loaded, inputs=None, obj="", pages=None, ids=None):
    """Run the skill's code blocks in a fresh ``python -I``: the last step's output, the
    stored labels and the JSON lines printed (the last round's ``loaded`` keys: ``LAST_LOADED``)."""
    with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as tools:
        spec, result, harness = (os.path.join(tools, n) for n in ("spec.json", "out.json", "harness.py"))
        with open(spec, "w", encoding="utf-8") as fh:
            json.dump({"codes": codes, "loaded": loaded, "obj": obj, "pages": pages or {}, "ids": ids or [],
                       "inputs": inputs or {"mode": "weekly", "today": "2030-01-08"}}, fh)
        with open(harness, "w", encoding="utf-8") as fh:
            fh.write(HARNESS)
        proc = subprocess.run([sys.executable, "-I", harness, spec, result], cwd=work, capture_output=True,
                              text=True, timeout=120, check=False)
        if proc.returncode:
            raise AssertionError(proc.stderr)
        with open(result, encoding="utf-8") as fh:
            got = json.load(fh)
        LAST_LOADED[:] = got["loaded"]
        return got["out"], got["labels"], [json.loads(ln) for ln in proc.stdout.splitlines() if ln.startswith("{")]


def fetched(files, as_listing=None):
    """The results loaded by step 5: the listing, and each script fetched as text."""
    loaded = {"[object:web_list#0]": as_listing if as_listing is not None else listing(scripts())}
    loaded.update({f"[buffer:web_{i}#0]": text for i, text in enumerate(files.values())})
    return loaded


class SkillCodeTest(unittest.TestCase):
    def test_the_skill_compacts_the_scripts_tools(self):
        self.assertIn(f'match="{wr.COMPACT_MATCH}"', SKILL)

    def test_the_listing_gives_the_fetch_list(self):
        for rows in (listing(scripts()), json.dumps(listing(scripts()))):  # stored as rows or as text
            _, _, printed = run_skill([LIST], {"[object:web_list#0]": rows})
            self.assertEqual([RAW + n for n in scripts() if n not in SKIPPED], printed[-1]["fetch"])

    def test_the_scripts_not_fetched_are_never_used_by_the_ones_fetched(self):
        used = re.compile(r"^\s*(?:import|from)\s+(?:%s)\b|[\"'](?:%s)[\"']" % (
            "|".join(re.escape(n.removesuffix(".py")) for n in SKIPPED), "|".join(map(re.escape, SKIPPED))), re.M)
        for name, text in scripts().items():
            if name not in SKIPPED:
                self.assertIsNone(used.search(text), name)  # never imported, never run (script("x.py"))
        self.assertTrue(used.search('self.script("transform-sprints.py")'))

    def test_the_checked_scripts_return_round_1(self):
        out, labels, printed = run_skill([LIST, LOAD], fetched(scripts()))
        self.assertEqual(("fetch", 1, []), (out["status"], out["round"], out["loads"]))
        self.assertEqual({"status", "round", "redo", "requests", "loads", "stored", "next"}, set(printed[-1]))
        pages = sum(r["tool"] == "query_jira" for r in out["requests"])
        self.assertEqual(f"make the {len(out['requests'])} call(s) in order, one at a time, then compact, then "
                         f"sandbox_exec; PAGES maps each of the {pages} query_jira request(s) to its result_id "
                         "(leave out a request whose call returned no result_id, except a call that "
                         "returned an error: map it to \"failed: <its error>\")", printed[-1]["next"])
        self.assertEqual(labels, [printed[-1]["stored"]])

    def test_each_step_is_stored_under_its_own_label(self):
        reqs = run_skill([LIST, LOAD], fetched(scripts()))[0]["requests"]
        calls = [r for r in reqs if r["tool"] != "query_jira"]
        compact = {f"T{n}": {"tool": r["tool"], "result": "x"} for n, r in enumerate(calls, 1)}
        pages = {r["id"]: f"[buffer:jira_query#f{90 - n}]" for n, r in enumerate(reqs) if r["tool"] == "query_jira"}
        loaded = dict(fetched(scripts()), **{"[object:compact#0]": compact}, **{p: "x" for p in pages.values()})
        _, labels, printed = run_skill([LIST, LOAD, ROUND, ROUND], loaded, obj="[object:compact#0]", pages=pages)
        self.assertEqual(3, len(set(labels)))
        self.assertEqual([1, 2, 3], [int(p["stored"].rsplit("-", 1)[1]) for p in printed[1:]])
        self.assertFalse(printed[2]["redo"])  # round 1 matched: its pages by result_id, the rest compacted

    def test_a_page_left_out_of_pages_still_reaches_the_script(self):
        # CodeRabbit on #374: loaded was built from PAGES only, so a page whose mapping chai-bot left
        # out never reached the script and the one-unclaimed-page recovery could not happen live.
        reqs = run_skill([LIST, LOAD], fetched(scripts()))[0]["requests"]
        calls = [r for r in reqs if r["tool"] != "query_jira"]
        compact = {f"T{n}": {"tool": r["tool"], "result": "x"} for n, r in enumerate(calls, 1)}
        pages = {r["id"]: f"[buffer:jira_query#f{90 - n}]" for n, r in enumerate(reqs) if r["tool"] == "query_jira"}
        self.assertTrue(pages)
        loaded = dict(fetched(scripts()), **{"[object:compact#0]": compact}, **{p: "x" for p in pages.values()})
        dropped_id, dropped = next(iter(pages.items()))
        mapped = {k: v for k, v in pages.items() if k != dropped_id}
        run_skill([LIST, LOAD, ROUND], loaded, obj="[object:compact#0]", pages=mapped,
                  ids=["[object:compact#0]", *pages.values()])
        self.assertIn(dropped, LAST_LOADED)
        self.assertNotIn("[object:compact#0]", LAST_LOADED)  # the compact object is passed on its own

    def test_a_redo_prints_why_and_a_round_is_asked_for_again_at_most_twice(self):
        # Round 1 answered with nothing (no PAGES, no compact): asked again with the reason, twice, then not posted.
        out, _, printed = run_skill([LIST, LOAD, ROUND, ROUND, ROUND], fetched(scripts()))
        first, second = printed[2], printed[3]
        self.assertEqual((True, 1, True), (first["redo"], first["round"], second["redo"]))
        self.assertEqual("round 1: no compact object was passed for its 4 call(s)", first["why"])
        self.assertTrue(first["next"].startswith(f"make the {first['requests']} call(s) in order"))
        self.assertEqual("incomplete", out["status"])
        self.assertIn("round 1: no compact object was passed", out["text"])

    def test_a_changed_or_cut_script_runs_nothing(self):
        for change in (lambda t: t + "\n# changed\n", lambda t: t[:1000]):
            files = scripts()
            files["chai_report.py"] = change(files["chai_report.py"])
            out, _, _ = run_skill([LIST, LOAD], fetched(files))
            self.assertEqual({"status": "incomplete", "text": "Weekly health report not posted: the edge-scrum "
                                                              "scripts do not match the repository listing: "
                                                              "chai_report.py"}, out)

    def test_a_retyped_list_that_keeps_the_tools_not_fetched_still_starts(self):
        # 2026-12-21 DM: step 3's file list rebuilt without NOT_RUN_HERE; step 5 filters it again.
        retyped = LIST.replace('\n           and e["name"] not in NOT_RUN_HERE}', "}")
        self.assertNotEqual(LIST, retyped)
        files = {n: t for n, t in scripts().items() if n not in SKIPPED}
        out, _, _ = run_skill([retyped, LOAD], fetched(files))
        self.assertEqual(("fetch", 1), (out["status"], out["round"]))

    def test_a_missing_script_runs_nothing(self):
        files = scripts()
        del files["scrum_context.py"]
        out, _, _ = run_skill([LIST, LOAD], fetched(files), inputs={"mode": "checkin", "today": "2030-01-08"})
        self.assertEqual("Sprint-end check-in not posted: the edge-scrum scripts do not match the repository "
                         "listing: scrum_context.py", out["text"])

    def test_an_error_listing_runs_nothing(self):
        error = {"message": "Not Found", "status": "404"}
        _, _, printed = run_skill([LIST], {"[object:web_list#0]": error})
        self.assertEqual({"fetch": []}, printed[-1])
        out, _, _ = run_skill([LIST, LOAD], fetched(scripts(), as_listing=error))
        self.assertEqual("incomplete", out["status"])
        self.assertIn("weekly_report_files.py is not listed", out["text"])


class TriageSkillTest(unittest.TestCase):
    def test_the_judge_step_passes_the_judgements_to_the_script(self):
        self.assertIn("wr.step(STATE, judgements=JUDGEMENTS)", JUDGE)

    def test_a_write_round_stores_each_comment_text_and_says_to_call_at_once(self):
        out = {"status": "write", "round": 4, "parallel": True, "loads": [], "pages": 0,
               "requests": [{"id": "r4.1", "tool": "comment_on_jira_issue",
                             "args": {"issue_key": "OCPBUGS-5", "comment_text": "{embed:comment}",
                                      "embeds": {"comment": "stored:comment-OCPBUGS-5"}}}],
               "texts": {"comment-OCPBUGS-5": "Triaged by chai-bot ..."}}
        _, labels, printed = run_skill([LIST, f"save({out!r})"], fetched(scripts()))
        summary = printed[-1]
        self.assertTrue(summary["next"].startswith("make the 1 call(s) all at once (in parallel)"))
        label = summary["texts"]["comment-OCPBUGS-5"]
        self.assertIn(label, labels)
        self.assertTrue(label.endswith("-comment-OCPBUGS-5"))
        self.assertIn("an `embeds` value written\n  `stored:<name>`", SKILL)

    def test_the_scripts_are_fetched_at_once(self):
        self.assertIn("For every URL of the printed `fetch` list, all at once (in parallel)", SKILL)

    def test_writes_are_only_the_triage_write_rounds(self):
        self.assertIn("Never write to Jira except the `write` rounds of the triage task", SKILL)
        self.assertEqual(set(wr.JIRA_WRITES), {"priv_jira_update_issue", "comment_on_jira_issue",
                                                  "add_free_jira_labels"})


if __name__ == "__main__":
    unittest.main()
