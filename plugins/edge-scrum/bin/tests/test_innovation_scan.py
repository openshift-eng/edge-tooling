"""Tests for innovation_scan.py — bounded, resumable eligibility scan manager.

The eligibility criteria live in the edge-context policy document; these tests
cover the deterministic machinery only: batch selection (oldest-first, unlabeled,
non-done, ticket-revision and policy-version awareness, retryable rechecks),
write-plan validation (including evidence-quote verification), the per-run
label cap, and the commit-after-writes state machine that keeps failed writes
retryable and dry runs side-effect-free.
"""

import copy
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, __file__.rsplit("/", 2)[0])

import innovation_scan as scan  # noqa: E402


def issue(key, created, status="To Do", labels=None, summary="summary", description="desc",
          updated=None):
    return {
        "key": key,
        "fields": {
            "summary": summary,
            "description": description,
            "status": {"name": status},
            "issuetype": {"name": "Story"},
            "labels": labels or [],
            "created": created,
            "updated": updated or created,
        },
    }


POOL = [
    issue("OCPEDGE-3", "2023-05-01T00:00:00.000+0000"),
    issue("OCPEDGE-1", "2023-01-01T00:00:00.000+0000"),
    issue("OCPEDGE-5", "2023-09-01T00:00:00.000+0000", updated="2024-01-01T00:00:00.000+0000"),
    issue("OCPEDGE-2", "2023-01-01T00:00:00.000+0000", status="Closed"),
    issue("OCPEDGE-4", "2023-07-01T00:00:00.000+0000", labels=["OCPEDGE:Innovation"]),
    issue("OCPEDGE-6", "2023-08-01T00:00:00.000+0000", labels=["team-only"]),
    issue("OCPEDGE-7", "2023-02-01T00:00:00.000+0000"),  # unlabeled, no other labels
]


def eligible_verdict(key, quote="desc"):
    return {"key": key, "verdict": "eligible",
            "criterion": "Product Innovation",
            "evidence_quote": quote, "rationale": "new capability"}


class SelectTests(unittest.TestCase):
    def setUp(self):
        self.state = {"evaluated": [], "carried_forward": [], "recheck_required": [],
                      "revisions": {}}

    def test_oldest_first_excludes_done_and_labeled(self):
        result = scan.select_batch(POOL, self.state, 25)
        keys = [t["key"] for t in result["batch"]]
        self.assertEqual(keys, ["OCPEDGE-1", "OCPEDGE-7", "OCPEDGE-3", "OCPEDGE-6",
                                "OCPEDGE-5"])
        self.assertTrue(result["complete"])

    def test_batch_size_bounds_and_resume(self):
        state = {"evaluated": ["OCPEDGE-1", "OCPEDGE-7"], "carried_forward": [],
                 "recheck_required": [],
                 "revisions": {"OCPEDGE-1": "2023-01-01T00:00:00.000+0000",
                               "OCPEDGE-7": "2023-02-01T00:00:00.000+0000"}}
        result = scan.select_batch(POOL, state, 2)
        self.assertEqual([t["key"] for t in result["batch"]], ["OCPEDGE-3", "OCPEDGE-6"])
        self.assertFalse(result["complete"])
        self.assertEqual(result["remaining_after_batch"], 1)

    def test_evaluated_without_revision_is_rescanned(self):
        # Legacy/migrated state with evaluated keys but no recorded revision:
        # unknown revision means re-evaluate (never silently skip).
        state = {"evaluated": ["OCPEDGE-1"], "carried_forward": [], "recheck_required": [],
                 "revisions": {}}
        result = scan.select_batch(POOL, state, 25)
        self.assertIn("OCPEDGE-1", [t["key"] for t in result["batch"]])

    def test_changed_ticket_revision_reselected(self):
        state = {"evaluated": ["OCPEDGE-1"], "carried_forward": [], "recheck_required": [],
                 "revisions": {"OCPEDGE-1": "2023-01-01T00:00:00.000+0000"}}
        pool = [issue("OCPEDGE-1", "2023-01-01T00:00:00.000+0000",
                      updated="2024-06-01T00:00:00.000+0000")]  # edited in Jira
        result = scan.select_batch(pool, state, 25)
        self.assertEqual([t["key"] for t in result["batch"]], ["OCPEDGE-1"])

        # Same revision evaluated → not re-selected.
        state = {"evaluated": ["OCPEDGE-1"], "carried_forward": [], "recheck_required": [],
                 "revisions": {"OCPEDGE-1": "2024-06-01T00:00:00.000+0000"}}
        result = scan.select_batch(pool, state, 25)
        self.assertEqual(result["batch"], [])

    def test_policy_change_triggers_rescan(self):
        state = {"evaluated": ["OCPEDGE-1", "OCPEDGE-3"], "carried_forward": [],
                 "recheck_required": [], "revisions": {
                     "OCPEDGE-1": "2023-01-01T00:00:00.000+0000",
                     "OCPEDGE-3": "2023-05-01T00:00:00.000+0000"},
                 "policy_version": "old-stamp"}
        result = scan.select_batch(POOL, state, 25, policy_version="new-stamp")
        self.assertTrue(result["policy_changed"])
        keys = {t["key"] for t in result["batch"]}
        self.assertIn("OCPEDGE-1", keys)  # previously evaluated, rescanned
        self.assertIn("OCPEDGE-3", keys)

    def test_recheck_tickets_always_reselected(self):
        state = {"evaluated": ["OCPEDGE-1", "OCPEDGE-7"], "carried_forward": ["OCPEDGE-1"],
                 "recheck_required": ["OCPEDGE-1"],
                 "revisions": {"OCPEDGE-1": "2023-01-01T00:00:00.000+0000",
                               "OCPEDGE-7": "2023-02-01T00:00:00.000+0000"}}
        result = scan.select_batch(POOL, state, 25)
        keys = [t["key"] for t in result["batch"]]
        self.assertIn("OCPEDGE-1", keys)  # retryable, never skipped
        self.assertEqual(result["recheck_due"], ["OCPEDGE-1"])


class PlanTests(unittest.TestCase):
    """apply: validation, cap, carry-forward — pure, never touches state."""

    def setUp(self):
        self.state = {"evaluated": [], "carried_forward": [], "recheck_required": [],
                      "revisions": {}}

    def test_cap_and_carry_forward(self):
        verdicts = [eligible_verdict(k) for k in ["OCPEDGE-1", "OCPEDGE-3",
                                                  "OCPEDGE-6", "OCPEDGE-5"]]
        result = scan.apply_verdicts(POOL, self.state, verdicts, label_cap=2)
        self.assertEqual(len(result["to_label"]), 2)
        self.assertEqual(result["stats"]["labels_this_run"], 2)
        carried = [v["key"] for v in result["carried_forward"]]
        self.assertEqual(carried, ["OCPEDGE-6", "OCPEDGE-5"])  # eldest-first fill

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

    def test_out_of_scope_verdict_rejected(self):
        verdict = eligible_verdict("OCPEDGE-2")  # Closed ticket
        with self.assertRaises(scan.ScanError):
            scan.apply_verdicts(POOL, self.state, [verdict], 5)

    def test_bug_never_qualifies(self):
        bugs = [issue("OCPEDGE-8", "2023-03-01T00:00:00.000+0000", status="In Progress")]
        bugs[0]["fields"]["issuetype"] = {"name": "Bug"}
        verdict = eligible_verdict("OCPEDGE-8")
        with self.assertRaises(scan.ScanError) as ctx:
            scan.apply_verdicts(bugs, self.state, [verdict], 5)
        self.assertIn("Bugs never qualify", str(ctx.exception))
        # Bugs are not even selected for evaluation.
        self.assertEqual(scan.select_batch(bugs, self.state, 25)["batch"], [])

    def test_ushift_label_variant(self):
        shift = [issue("USHIFT-1", "2023-01-01T00:00:00.000+0000",
                       labels=["OCPEDGE:Innovation"])]  # wrong project's label
        result = scan.apply_verdicts(shift, self.state, [eligible_verdict("USHIFT-1")],
                                     5, label="USHIFT:Innovation")
        self.assertEqual(len(result["to_label"]), 1)
        batch = scan.select_batch(shift, self.state, 25, label="USHIFT:Innovation")
        self.assertEqual([t["key"] for t in batch["batch"]], ["USHIFT-1"])

    def test_parent_already_labeled_child_rejected(self):
        pool = [issue("OCPEDGE-E1", "2023-01-01T00:00:00.000+0000",
                      labels=["OCPEDGE:Innovation"], status="In Progress"),
                issue("OCPEDGE-S1", "2023-02-01T00:00:00.000+0000", status="In Progress")]
        pool[1]["fields"]["parent"] = {"key": "OCPEDGE-E1"}
        verdict = eligible_verdict("OCPEDGE-S1")
        with self.assertRaises(scan.ScanError) as ctx:
            scan.apply_verdicts(pool, self.state, [verdict], 5)
        self.assertIn("parent OCPEDGE-E1 already carries it", str(ctx.exception))

    def test_parent_wins_within_batch(self):
        pool = [issue("OCPEDGE-E1", "2023-01-01T00:00:00.000+0000", status="In Progress"),
                issue("OCPEDGE-S1", "2023-02-01T00:00:00.000+0000", summary="child")]
        pool[1]["fields"]["parent"] = {"key": "OCPEDGE-E1"}
        verdicts = [eligible_verdict("OCPEDGE-E1"), eligible_verdict("OCPEDGE-S1")]
        result = scan.apply_verdicts(pool, self.state, verdicts, 5)
        self.assertEqual([v["key"] for v in result["to_label"]], ["OCPEDGE-E1"])
        self.assertEqual(result["stats"]["demoted_parent_wins"], 1)
        demoted = [v for v in result["verdicts"] if v["key"] == "OCPEDGE-S1"][0]
        self.assertEqual(demoted["verdict"], "not-eligible")
        self.assertIn("most senior", demoted["rationale"])


class CommitTests(unittest.TestCase):
    def setUp(self):
        self.state = {"evaluated": [], "carried_forward": [], "recheck_required": [],
                      "revisions": {}, "policy_version": "stamp-1"}

    def test_commit_after_successful_writes(self):
        verdicts = [eligible_verdict("OCPEDGE-1"), eligible_verdict("OCPEDGE-7")]
        result = scan.commit_outcomes(POOL, self.state, verdicts,
                                      {"labeled": ["OCPEDGE-1", "OCPEDGE-7"],
                                       "failed": []}, label_cap=2)
        new_state = result["new_state"]
        self.assertEqual(sorted(new_state["evaluated"]), ["OCPEDGE-1", "OCPEDGE-7"])
        self.assertEqual(new_state["carried_forward"], [])
        self.assertEqual(new_state["recheck_required"], [])
        self.assertEqual(new_state["revisions"]["OCPEDGE-1"],
                         "2023-01-01T00:00:00.000+0000")

    def test_failed_write_stays_retryable(self):
        verdicts = [eligible_verdict("OCPEDGE-1")]
        result = scan.commit_outcomes(POOL, self.state, verdicts,
                                      {"labeled": [], "failed": ["OCPEDGE-1"]},
                                      label_cap=2)
        new_state = result["new_state"]
        self.assertNotIn("OCPEDGE-1", new_state["evaluated"])  # never skipped
        self.assertIn("OCPEDGE-1", new_state["carried_forward"])
        self.assertIn("OCPEDGE-1", new_state["recheck_required"])
        # And the next scan re-selects it.
        batch = scan.select_batch(POOL, new_state, 25)
        self.assertIn("OCPEDGE-1", [t["key"] for t in batch["batch"]])

    def test_unattempted_write_stays_retryable(self):
        # A planned-to_label ticket absent from outcomes (writer aborted) must
        # not be marked evaluated — otherwise the next scan would skip an
        # eligible, unlabeled ticket.
        verdicts = [eligible_verdict("OCPEDGE-1")]
        result = scan.commit_outcomes(POOL, self.state, verdicts, {}, label_cap=2)
        new_state = result["new_state"]
        self.assertNotIn("OCPEDGE-1", new_state["evaluated"])
        self.assertIn("OCPEDGE-1", new_state["recheck_required"])

    def test_pilot_dry_run_records_verdicts_but_not_eligible_writes(self):
        # Even an entirely read-only run must record its non-eligible verdicts
        # (progress), while eligible-but-unwritten tickets stay retryable.
        verdicts = [
            {"key": "OCPEDGE-3", "verdict": "not-eligible", "rationale": "bug fix"},
            {"key": "OCPEDGE-1", "verdict": "eligible",
             "criterion": "Product Innovation", "evidence_quote": "desc"},
        ]
        result = scan.commit_outcomes(POOL, self.state, verdicts, {}, label_cap=2)
        new_state = result["new_state"]
        self.assertIn("OCPEDGE-3", new_state["evaluated"])
        self.assertNotIn("OCPEDGE-1", new_state["evaluated"])
        self.assertIn("OCPEDGE-1", new_state["recheck_required"])

    def test_carried_past_cap_recheck_then_resolved(self):
        verdicts = [eligible_verdict(k) for k in ["OCPEDGE-1", "OCPEDGE-7"]]
        first = scan.commit_outcomes(POOL, self.state, verdicts,
                                     {"labeled": ["OCPEDGE-1"], "failed": []}, label_cap=1)
        state = first["new_state"]
        self.assertIn("OCPEDGE-7", state["recheck_required"])
        # Next run re-verdicts the carried ticket and writes it.
        second = scan.commit_outcomes(POOL, state, [eligible_verdict("OCPEDGE-7")],
                                      {"labeled": ["OCPEDGE-7"], "failed": []}, label_cap=1)
        self.assertEqual(second["new_state"]["carried_forward"], [])
        self.assertEqual(second["new_state"]["recheck_required"], [])
        self.assertIn("OCPEDGE-7", second["new_state"]["evaluated"])

    def test_resolved_verdict_clears_stale_carry(self):
        state = {"evaluated": [], "carried_forward": ["OCPEDGE-1"],
                 "recheck_required": ["OCPEDGE-1"], "revisions": {}}
        verdicts = [{"key": "OCPEDGE-1", "verdict": "not-eligible",
                     "rationale": "plain optimization"}]
        result = scan.commit_outcomes(POOL, state, verdicts, {}, label_cap=5)
        self.assertEqual(result["new_state"]["carried_forward"], [])
        self.assertEqual(result["new_state"]["recheck_required"], [])

    def test_outcome_for_verdictless_ticket_rejected(self):
        result = None
        with self.assertRaises(scan.ScanError):
            scan.commit_outcomes(POOL, self.state, [eligible_verdict("OCPEDGE-1")],
                                 {"labeled": ["OCPEDGE-3"]}, label_cap=5)

    def test_policy_version_recorded_on_commit(self):
        result = scan.commit_outcomes(
            POOL, self.state,
            [{"key": "OCPEDGE-3", "verdict": "not-eligible"}], {}, label_cap=5)
        self.assertEqual(result["new_state"]["policy_version"], "stamp-1")


class CliTests(unittest.TestCase):
    def _main_capture(self, argv):
        import io
        from contextlib import redirect_stdout
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            rc = scan.main(argv)
        self.assertEqual(rc, 0, buffer.getvalue())
        return buffer.getvalue()

    def test_select_apply_dry_run_commit_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            tickets = os.path.join(tmp, "tickets.json")
            state = os.path.join(tmp, "state.json")
            verdicts = os.path.join(tmp, "verdicts.json")
            outcomes = os.path.join(tmp, "outcomes.json")
            with open(tickets, "w") as fh:
                json.dump(POOL, fh)
            with open(verdicts, "w") as fh:
                json.dump([eligible_verdict("OCPEDGE-1"),
                           {"key": "OCPEDGE-7", "verdict": "not-eligible",
                            "rationale": "routine CI fix"}], fh)
            with open(outcomes, "w") as fh:
                json.dump({"labeled": [], "failed": ["OCPEDGE-1"]}, fh)

            select_out = self._main_capture(
                ["select", "--tickets", tickets, "--state", state, "--batch-size", "2"])
            self.assertEqual([t["key"] for t in json.loads(select_out)["batch"]],
                             ["OCPEDGE-1", "OCPEDGE-7"])

            plan_out = self._main_capture(
                ["apply", "--tickets", tickets, "--state", state, "--verdicts", verdicts])
            self.assertEqual(json.loads(plan_out)["stats"]["labels_this_run"], 1)
            self.assertFalse(os.path.exists(state))  # apply NEVER persists

            self._main_capture(
                ["commit", "--tickets", tickets, "--state", state,
                 "--verdicts", verdicts, "--outcomes", outcomes, "--policy-version", "s1"])
            with open(state) as fh:
                saved = json.load(fh)
            self.assertNotIn("OCPEDGE-1", saved["evaluated"])  # failed write → retryable
            self.assertIn("OCPEDGE-1", saved["recheck_required"])

            select_out = self._main_capture(
                ["select", "--tickets", tickets, "--state", state, "--batch-size", "25",
                 "--policy-version", "s1"])
            batch_keys = [t["key"] for t in json.loads(select_out)["batch"]]
            self.assertIn("OCPEDGE-1", batch_keys)  # failed write → retried next run
            self.assertNotIn("OCPEDGE-7", batch_keys)  # not-eligible committed → skipped

    def test_commit_error_leaves_state_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            tickets = os.path.join(tmp, "tickets.json")
            state = os.path.join(tmp, "state.json")
            verdicts = os.path.join(tmp, "verdicts.json")
            outcomes = os.path.join(tmp, "outcomes.json")
            with open(tickets, "w") as fh:
                json.dump(POOL, fh)
            with open(verdicts, "w") as fh:
                json.dump([{"key": "OCPEDGE-1", "verdict": "nonsense"}], fh)
            with open(outcomes, "w") as fh:
                json.dump({"labeled": []}, fh)
            rc = scan.main(["commit", "--tickets", tickets, "--state", state,
                            "--verdicts", verdicts, "--outcomes", outcomes])
            self.assertEqual(rc, 1)
            self.assertFalse(os.path.exists(state))


if __name__ == "__main__":
    unittest.main()
