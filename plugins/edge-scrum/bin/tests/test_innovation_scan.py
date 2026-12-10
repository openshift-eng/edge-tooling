"""Tests for innovation_scan.py — bounded, resumable eligibility scan manager.

The eligibility criteria live in the edge-context policy document; these tests
cover the deterministic machinery only: batch selection (oldest-first, unlabeled,
non-done, skipping already-evaluated), verdict validation (including
evidence-quote verification), the per-run label cap, and carry-forward state.
"""

import copy
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, __file__.rsplit("/", 2)[0])

import innovation_scan as scan  # noqa: E402


def issue(key, created, status="To Do", labels=None, summary="summary", description="desc"):
    return {
        "key": key,
        "fields": {
            "summary": summary,
            "description": description,
            "status": {"name": status},
            "issuetype": {"name": "Story"},
            "labels": labels or [],
            "created": created,
        },
    }


POOL = [
    issue("OCPEDGE-3", "2023-05-01T00:00:00.000+0000"),
    issue("OCPEDGE-1", "2023-01-01T00:00:00.000+0000"),
    issue("OCPEDGE-5", "2023-09-01T00:00:00.000+0000"),
    issue("OCPEDGE-2", "2023-01-01T00:00:00.000+0000", status="Closed"),
    issue("OCPEDGE-4", "2023-07-01T00:00:00.000+0000", labels=["OCPEDGE:Innovation"]),
    issue("OCPEDGE-6", "2023-08-01T00:00:00.000+0000", labels=["team-only"]),
]


def eligible_verdict(key, quote="desc"):
    return {"key": key, "verdict": "eligible",
            "criterion": "Product Innovation",
            "evidence_quote": quote, "rationale": "new capability"}


class SelectTests(unittest.TestCase):
    def test_oldest_first_excludes_done_and_labeled(self):
        result = scan.select_batch(POOL, scan.load_state("/nonexistent"), 25)
        keys = [t["key"] for t in result["batch"]]
        self.assertEqual(keys, ["OCPEDGE-1", "OCPEDGE-3", "OCPEDGE-6", "OCPEDGE-5"])
        self.assertTrue(result["complete"])

    def test_batch_size_bounds_and_resume(self):
        state = {"evaluated": ["OCPEDGE-1"], "carried_forward": [], "recheck_required": []}
        result = scan.select_batch(POOL, state, 2)
        self.assertEqual([t["key"] for t in result["batch"]], ["OCPEDGE-3", "OCPEDGE-6"])
        self.assertFalse(result["complete"])
        self.assertEqual(result["remaining_after_batch"], 1)

    def test_newest_first_trap_avoided(self):
        # The cursor skips evaluated tickets; the batch continues from where the
        # previous run stopped, so old tickets are never starved by newer ones.
        state = {"evaluated": ["OCPEDGE-1", "OCPEDGE-3"], "carried_forward": [],
                 "recheck_required": []}
        result = scan.select_batch(POOL, state, 25)
        self.assertEqual([t["key"] for t in result["batch"]], ["OCPEDGE-6", "OCPEDGE-5"])


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.state = {"evaluated": [], "carried_forward": [], "recheck_required": []}

    def test_cap_and_carry_forward(self):
        verdicts = [eligible_verdict(k) for k in ["OCPEDGE-1", "OCPEDGE-3",
                                                  "OCPEDGE-6", "OCPEDGE-5"]]
        result = scan.apply_verdicts(POOL, self.state, verdicts, label_cap=2)
        self.assertEqual(len(result["to_label"]), 2)
        self.assertEqual(result["stats"]["labels_this_run"], 2)
        carried = [v["key"] for v in result["carried_forward"]]
        self.assertEqual(carried, ["OCPEDGE-6", "OCPEDGE-5"])  # eldest-first fill
        new_state = result["new_state"]
        self.assertEqual(sorted(new_state["carried_forward"]), sorted(carried))
        self.assertEqual(sorted(new_state["recheck_required"]), sorted(carried))
        self.assertEqual(sorted(new_state["evaluated"]),
                         ["OCPEDGE-1", "OCPEDGE-3", "OCPEDGE-5", "OCPEDGE-6"])

    def test_carry_recheck_then_label_next_run(self):
        verdicts = [eligible_verdict(k) for k in ["OCPEDGE-1", "OCPEDGE-3"]]
        first = scan.apply_verdicts(POOL, self.state, verdicts, label_cap=1)
        self.assertEqual([v["key"] for v in first["to_label"]], ["OCPEDGE-1"])
        state = first["new_state"]
        pool = copy.deepcopy(POOL)
        # OCPEDGE-1 now carries the label; recheck re-verdicts the carried one.
        for raw in pool:
            if raw["key"] == "OCPEDGE-1":
                raw["fields"]["labels"] = ["OCPEDGE:Innovation"]
        second = scan.apply_verdicts(pool, state, [eligible_verdict("OCPEDGE-3")], label_cap=1)
        self.assertEqual(len(second["to_label"]), 1)
        self.assertEqual(second["new_state"]["carried_forward"], [])
        self.assertEqual(second["new_state"]["recheck_required"], ["OCPEDGE-3"])

    def test_verdict_enums_enforced(self):
        with self.assertRaises(scan.ScanError):
            scan.apply_verdicts(POOL, self.state,
                                [{"key": "OCPEDGE-1", "verdict": "maybe"}], 5)
        with self.assertRaises(scan.ScanError):
            scan.apply_verdicts(POOL, self.state,
                                [{"key": "OCPEDGE-99", "verdict": "eligible"}], 5)

    def test_eligible_requires_criterion_and_quote(self):
        with self.assertRaises(scan.ScanError):
            scan.apply_verdicts(POOL, self.state, [eligible_verdict("OCPEDGE-1",
                                                                    quote="")], 5)
        verdict = eligible_verdict("OCPEDGE-1")
        verdict["criterion"] = ""
        with self.assertRaises(scan.ScanError):
            scan.apply_verdicts(POOL, self.state, [verdict], 5)

    def test_evidence_quote_must_appear_in_ticket(self):
        with self.assertRaises(scan.ScanError) as ctx:
            scan.apply_verdicts(
                POOL, self.state,
                [eligible_verdict("OCPEDGE-1", quote="invents teleportation")], 5)
        self.assertIn("does not appear in the ticket", str(ctx.exception))

    def test_quote_whitespace_insensitive(self):
        result = scan.apply_verdicts(
            POOL, self.state,
            [eligible_verdict("OCPEDGE-1", quote="  summary \n  desc ")], 5)
        self.assertEqual(len(result["to_label"]), 1)

    def test_insufficient_evidence_and_not_eligible(self):
        verdicts = [
            {"key": "OCPEDGE-1", "verdict": "insufficient-evidence",
             "rationale": "no roadmap signal"},
            {"key": "OCPEDGE-3", "verdict": "not-eligible", "rationale": "bug fix"},
        ]
        result = scan.apply_verdicts(POOL, self.state, verdicts, 5)
        self.assertEqual(result["stats"]["labels_this_run"], 0)
        self.assertEqual(result["stats"]["insufficient_evidence"], 1)
        self.assertEqual(result["stats"]["not_eligible"], 1)
        self.assertEqual(result["new_state"]["carried_forward"], [])

    def test_out_of_scope_verdict_rejected(self):
        verdict = eligible_verdict("OCPEDGE-2")  # Closed ticket
        with self.assertRaises(scan.ScanError):
            scan.apply_verdicts(POOL, self.state, [verdict], 5)


class CliTests(unittest.TestCase):
    def _main_capture(self, argv):
        import io
        from contextlib import redirect_stdout
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            rc = scan.main(argv)
        self.assertEqual(rc, 0, buffer.getvalue())
        return buffer.getvalue()

    def test_select_and_apply_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            tickets = os.path.join(tmp, "tickets.json")
            state = os.path.join(tmp, "state.json")
            verdicts = os.path.join(tmp, "verdicts.json")
            with open(tickets, "w") as fh:
                json.dump(POOL, fh)
            with open(verdicts, "w") as fh:
                json.dump([eligible_verdict("OCPEDGE-1")], fh)
            select_out = self._main_capture(
                ["select", "--tickets", tickets, "--state", state, "--batch-size", "2"])
            batch = json.loads(select_out)["batch"]
            self.assertEqual([t["key"] for t in batch], ["OCPEDGE-1", "OCPEDGE-3"])
            self._main_capture(["apply", "--tickets", tickets, "--state", state,
                                "--verdicts", verdicts, "--write-state"])
            with open(state) as fh:
                saved = json.load(fh)
            self.assertEqual(saved["evaluated"], ["OCPEDGE-1"])
            # The same ticket is not re-selected after evaluation.
            select_out = self._main_capture(
                ["select", "--tickets", tickets, "--state", state, "--batch-size", "25"])
            batch = json.loads(select_out)["batch"]
            self.assertNotIn("OCPEDGE-1", [t["key"] for t in batch])

    def test_apply_without_write_state_is_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            tickets = os.path.join(tmp, "tickets.json")
            verdicts = os.path.join(tmp, "verdicts.json")
            state = os.path.join(tmp, "state.json")
            with open(tickets, "w") as fh:
                json.dump(POOL, fh)
            with open(verdicts, "w") as fh:
                json.dump([eligible_verdict("OCPEDGE-1")], fh)
            out = self._main_capture(
                ["apply", "--tickets", tickets, "--state", state, "--verdicts", verdicts])
            self.assertEqual(json.loads(out)["stats"]["labels_this_run"], 1)
            self.assertFalse(os.path.exists(state))


if __name__ == "__main__":
    unittest.main()
