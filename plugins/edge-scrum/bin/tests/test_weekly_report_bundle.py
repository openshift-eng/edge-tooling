"""The weekly-report skill's sandbox code and the script bundle it loads (OCPEDGE-3276).

The skill's code blocks run here as chai-bot's sandbox runs them: in a fresh Python, in
an empty working directory, with a ``results`` object that serves loaded results and
refuses a label stored twice. All data is synthetic.
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import weekly_report_bundle as wb  # noqa: E402
import weekly_report_files as wr  # noqa: E402

with open(wb.SKILL, encoding="utf-8") as _fh:
    SKILL = _fh.read()
BLOCKS = re.findall(r"```python\n(.*?)```", SKILL, re.S)
START, ROUND = BLOCKS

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

        def store(self, data, label, kind="object"):
            if label in self.stored:
                raise ValueError(f"label {label!r} already stored in this session")
            self.stored[label] = data
            return label

    spec = json.load(open(sys.argv[1]))
    results = Results(spec["loaded"])
    for code in spec["codes"]:
        code = code.replace('"<the bundle\\'s result_id>"', json.dumps(spec["bundle_id"]))
        code = code.replace("INPUTS = {}", "INPUTS = " + repr(spec["inputs"]))
        code = code.replace('"<the compact object ID, or empty if the round had no calls>"', json.dumps(spec["obj"]))
        exec(compile(code, "skill", "exec"), globals())
    json.dump({"out": out, "labels": sorted(results.stored)}, open(sys.argv[2], "w"))
''')


def run_skill(codes, loaded, inputs=None, obj=""):
    """Run the skill's code blocks in a fresh ``python -I``; the last step's output, the
    stored labels and what was printed."""
    with tempfile.TemporaryDirectory() as work, tempfile.TemporaryDirectory() as tools:
        spec, result, harness = (os.path.join(tools, n) for n in ("spec.json", "out.json", "harness.py"))
        with open(spec, "w", encoding="utf-8") as fh:
            json.dump({"codes": codes, "loaded": loaded, "bundle_id": "[object:web_t1#0]", "obj": obj,
                       "inputs": inputs or {"mode": "weekly", "today": "2030-01-08"}}, fh)
        with open(harness, "w", encoding="utf-8") as fh:
            fh.write(HARNESS)
        proc = subprocess.run([sys.executable, "-I", harness, spec, result], cwd=work, capture_output=True,
                              text=True, timeout=120, check=False)
        if proc.returncode:
            raise AssertionError(proc.stderr)
        with open(result, encoding="utf-8") as fh:
            got = json.load(fh)
        return got["out"], got["labels"], [json.loads(ln) for ln in proc.stdout.splitlines() if ln.startswith("{")]


def committed_bundle():
    with open(wb.BUNDLE, encoding="utf-8") as fh:
        return json.load(fh)


class BundleTest(unittest.TestCase):
    def test_the_bundle_and_the_skills_sha256_match_bin(self):
        self.assertEqual(0, wb.main([]), "run bin/weekly_report_bundle.py --write")

    def test_the_skill_names_the_bundles_sha256(self):
        self.assertEqual(wb.digest(committed_bundle()["files"]), wb.skill_digest(SKILL))

    def test_a_reserialized_bundle_has_the_same_sha256(self):
        files = committed_bundle()["files"]
        self.assertEqual(wb.digest(files), wb.digest(json.loads(json.dumps(files, indent=4))))

    def test_the_bundle_holds_every_script_the_report_runs(self):
        files = committed_bundle()["files"]
        for name in ("weekly_report_files.py", "chai_jira_adapter.py", "chai_report.py", "scrum_context.py",
                     "run-checks.py", "compute-velocity.py"):
            self.assertIn(name, files)
        self.assertFalse([n for n in files if "/" in n or not n.endswith(".py")])


class SkillCodeTest(unittest.TestCase):
    def test_the_skill_compacts_the_scripts_tools(self):
        self.assertIn(f'match="{wr.COMPACT_MATCH}"', SKILL)

    def test_the_start_loads_the_bundle_and_returns_round_1(self):
        for bundle in (committed_bundle(), json.dumps(committed_bundle())):  # stored as an object or as text
            out, labels, printed = run_skill([START], {"[object:web_t1#0]": bundle})
            self.assertEqual(("fetch", 1), (out["status"], out["round"]))
            self.assertEqual([], out["loads"])
            self.assertEqual(1, len(labels))
            self.assertEqual({"status", "round", "redo", "requests", "loads", "stored"}, set(printed[-1]))
            self.assertEqual(labels[0], printed[-1]["stored"])

    def test_each_step_is_stored_under_its_own_label(self):
        reqs = run_skill([START], {"[object:web_t1#0]": committed_bundle()})[0]["requests"]
        compact = {f"T{n}": {"tool": r["tool"], "result": "x"} for n, r in enumerate(reqs, 1)}
        out, labels, printed = run_skill([START, ROUND, ROUND],
                                         {"[object:web_t1#0]": committed_bundle(), "[object:compact#0]": compact},
                                         obj="[object:compact#0]")
        self.assertEqual(3, len(set(labels)))
        self.assertEqual([1, 2, 3], [int(p["stored"].rsplit("-", 1)[1]) for p in printed])
        self.assertEqual("fetch", printed[1]["status"])  # round 1 filed, round 2 asked for

    def test_a_changed_script_runs_nothing(self):
        bundle = committed_bundle()
        bundle["files"]["weekly_report_files.py"] += "\n# changed\n"
        out, _, printed = run_skill([START], {"[object:web_t1#0]": bundle})
        self.assertEqual("incomplete", out["status"])
        self.assertTrue(out["text"].startswith("Weekly health report not posted: the edge-scrum scripts do not "
                                               "match this skill (bundle SHA-256 "), out["text"])
        self.assertEqual("incomplete", printed[-1]["status"])

    def test_an_unreadable_bundle_runs_nothing(self):
        out, _, _ = run_skill([START], {"[object:web_t1#0]": "<html>not found</html>"},
                              inputs={"mode": "checkin", "today": "2030-01-08"})
        self.assertEqual("incomplete", out["status"])
        self.assertIn("Sprint-end check-in not posted: the edge-scrum scripts do not match this skill "
                      "(bundle SHA-256 unreadable (JSONDecodeError)", out["text"])


if __name__ == "__main__":
    unittest.main()
