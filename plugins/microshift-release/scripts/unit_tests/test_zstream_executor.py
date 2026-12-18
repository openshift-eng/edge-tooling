"""Unit tests for the z-stream executor's pure logic.

Covers the discovery window math, ticket parsing, deadline computation,
validation classification, CI wait and state transitions. No network
access (pytest runs with --disable-socket); external calls are mocked.
"""

import sys
import os
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import call, patch
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from zstream_executor import (  # noqa: E402
    AWAITING_BUILDS, ARTIFACTS_FAILED, DONE, FAILED, NEEDS_HUMAN,
    PUBLISHING, TESTING,
    _preflight_cache_miss, active_versions, classify_validation,
    deadline_for, default_since, diagnose, extract_art_key,
    extract_qe_version, has_deadline_handover, job_statuses_all_terminal,
    new_entry, post_marker, release_weekday,
    scenario_failure_details, supported_stream, unretried_failed_jobs,
    wait_for_ci, worker_count,
    _DEADLINE_MARKER, _QUERY_FAILED,
)

_IST = ZoneInfo("Asia/Kolkata")


def _validation(build_found=True, shipment_found=True, vpn_ok=True,
                rpm=None, bootc=None):
    """Build a validate_artifacts.py --json fixture."""
    return {
        "build_found": build_found,
        "build_nvr": "microshift-4.21.8-1.el9" if build_found else None,
        "vpn_ok": vpn_ok,
        "shipment_found": shipment_found,
        "shipment_skipped": shipment_found is None,
        "rpm_checks": rpm if rpm is not None else [{"check": "rpm_ok", "status": "PASS"}],
        "bootc_checks": bootc if bootc is not None else [{"check": "bootc_ok", "status": "PASS"}],
    }


class TestDefaultSince(unittest.TestCase):
    def test_saturday_run_sees_friday(self):
        # 2026-12-05 Sat → window opens on Fri 2026-12-04
        self.assertEqual(default_since(date(2026, 12, 5)), date(2026, 12, 4))

    def test_sunday_run(self):
        self.assertEqual(default_since(date(2026, 12, 6)), date(2026, 12, 4))

    def test_monday_run(self):
        self.assertEqual(default_since(date(2026, 12, 7)), date(2026, 12, 4))

    def test_friday_is_inclusive(self):
        self.assertEqual(default_since(date(2026, 12, 4)), date(2026, 12, 4))

    def test_midweek_uses_previous_friday(self):
        # 2026-12-03 Thu → previous Friday is 6 days back
        self.assertEqual(default_since(date(2026, 12, 3)), date(2026, 11, 27))


class TestExtractQeVersion(unittest.TestCase):
    def test_zstream(self):
        self.assertEqual(
            extract_qe_version("[QE] 4.21.8 MicroShift Release Testing (2026-Dec-04)"),
            "4.21.8")

    def test_major_version(self):
        self.assertEqual(
            extract_qe_version("[QE] 5.0.2 MicroShift Release Testing (2026-Nov-17)"),
            "5.0.2")

    def test_schedule_story_is_rejected(self):
        self.assertIsNone(extract_qe_version("Release 4.21.18 [2026-Jun-03]"))

    def test_ec_version_is_rejected(self):
        # part 2 is z-stream only; EC/RC tickets must not be picked up
        self.assertIsNone(
            extract_qe_version("[QE] 4.22.0-ec.5 MicroShift Release Testing"))

    def test_art_request_is_rejected(self):
        self.assertIsNone(extract_qe_version("Create MicroShift zstream for 4.21.8"))

    def test_patch_zero_ga_release_is_rejected(self):
        # X.Y.0 is a GA (X/Y) release, not a z-stream: part 2 must not
        # pick it up.
        self.assertIsNone(
            extract_qe_version("[QE] 4.22.0 MicroShift Release Testing"))

    def test_patch_one_is_kept(self):
        self.assertEqual(
            extract_qe_version("[QE] 4.22.1 MicroShift Release Testing"),
            "4.22.1")

    def test_empty(self):
        self.assertIsNone(extract_qe_version(""))
        self.assertIsNone(extract_qe_version(None))


class TestExtractArtKey(unittest.TestCase):
    def test_finds_art_link(self):
        links = [
            {"type": {"name": "Relates"},
             "inwardIssue": {"key": "USHIFT-6945"},
             "outwardIssue": {"key": "ART-12345"}},
            {"type": {"name": "Cloners"},
             "inwardIssue": {"key": "USHIFT-6945"}},
        ]
        self.assertEqual(extract_art_key(links), "ART-12345")

    def test_no_art_link(self):
        self.assertIsNone(extract_art_key([]))
        self.assertIsNone(extract_art_key(None))

    def test_art_on_inward_side(self):
        links = [{"inwardIssue": {"key": "ART-999"}}]
        self.assertEqual(extract_art_key(links), "ART-999")


class TestReleaseWeekday(unittest.TestCase):
    def test_tuesday_streams(self):
        for version in ("5.0.3", "4.22.24", "4.21.44"):
            self.assertEqual(release_weekday(version), 1, version)

    def test_wednesday_streams(self):
        for version in ("4.20.1", "4.19.12"):
            self.assertEqual(release_weekday(version), 2, version)

    def test_thursday_streams(self):
        for version in ("4.18.30", "4.16.5"):
            self.assertEqual(release_weekday(version), 3, version)

    def test_unknown_stream_defaults_to_tuesday(self):
        self.assertEqual(release_weekday("6.1.0"), 1)

    def test_garbage_defaults(self):
        self.assertEqual(release_weekday(""), 1)
        self.assertEqual(release_weekday(None), 1)


class TestDeadline(unittest.TestCase):
    def test_friday_created_tuesday_stream_due_tuesday(self):
        # 2026-11-27 is a Friday; 4.21 ships Tuesdays → 2026-12-01
        deadline = deadline_for("2026-11-27", "4.21.9")
        self.assertEqual(deadline, datetime(2026, 12, 1, 9, tzinfo=_IST))

    def test_friday_created_wednesday_stream_due_wednesday(self):
        deadline = deadline_for("2026-11-27", "4.19.12")
        self.assertEqual(deadline, datetime(2026, 12, 2, 9, tzinfo=_IST))

    def test_friday_created_thursday_stream_due_thursday(self):
        deadline = deadline_for("2026-11-27", "4.18.30")
        self.assertEqual(deadline, datetime(2026, 12, 3, 9, tzinfo=_IST))

    def test_late_ticket_gets_the_following_week(self):
        # Ticket created Monday 2026-11-30 for a Tuesday stream → the
        # Tuesday after (2026-12-01 is the very next day)
        deadline = deadline_for("2026-11-30", "4.21.9")
        self.assertEqual(deadline, datetime(2026, 12, 1, 9, tzinfo=_IST))

    def test_ticket_due_date_is_authoritative(self):
        # The tracking ticket's due date (stamped by part 1 with the
        # operator-supplied release date) overrides the weekday table,
        # so a shifted schedule needs no code change: a 4.21 ticket
        # whose release moved to Wednesday is due Wednesday.
        deadline = deadline_for("2026-11-27", "4.21.9", "2026-12-02")
        self.assertEqual(deadline, datetime(2026, 12, 2, 9, tzinfo=_IST))

    def test_ticket_due_date_used_for_unknown_stream(self):
        # A stream absent from the fallback table still gets its real
        # deadline from the ticket.
        deadline = deadline_for("2026-11-27", "4.23.1", "2026-12-03")
        self.assertEqual(deadline, datetime(2026, 12, 3, 9, tzinfo=_IST))

    def test_unparseable_due_date_falls_back(self):
        deadline = deadline_for("2026-11-27", "4.21.9", "not-a-date")
        self.assertEqual(deadline, datetime(2026, 12, 1, 9, tzinfo=_IST))

    def test_empty_due_date_falls_back(self):
        deadline = deadline_for("2026-11-27", "4.21.9", None)
        self.assertEqual(deadline, datetime(2026, 12, 1, 9, tzinfo=_IST))
        deadline = deadline_for("2026-11-27", "4.21.9", "")
        self.assertEqual(deadline, datetime(2026, 12, 1, 9, tzinfo=_IST))


class TestPreflightCacheMiss(unittest.TestCase):
    def test_cache_miss_detected(self):
        pre = {"checks": [
            {"check": "gh_auth", "status": "PASS"},
            {"check": "s3_rpms", "status": "FAIL",
             "reason": "brew-rpms.tar does not contain RPMs"},
        ]}
        self.assertTrue(_preflight_cache_miss(pre))

    def test_other_failures_are_not_cache_misses(self):
        pre = {"checks": [{"check": "gh_auth", "status": "FAIL"}]}
        self.assertFalse(_preflight_cache_miss(pre))

    def test_garbage(self):
        self.assertFalse(_preflight_cache_miss(None))
        self.assertFalse(_preflight_cache_miss({}))


class TestClassifyValidation(unittest.TestCase):
    def test_ready(self):
        self.assertEqual(classify_validation(_validation()), "ready")

    def test_no_build_is_not_ready_not_failed(self):
        # A missing build produces FAIL checks, but the flag says wait.
        out = _validation(build_found=False, shipment_found=False,
                          rpm=[{"check": "rpm_packages_list", "status": "FAIL"}])
        self.assertEqual(classify_validation(out), "not_ready")

    def test_rpm_built_but_shipment_mr_missing_is_not_ready(self):
        out = _validation(shipment_found=False,
                          bootc=[{"check": "bootc_shipment_mr", "status": "FAIL"}])
        self.assertEqual(classify_validation(out), "not_ready")

    def test_built_but_failing_checks_is_failed(self):
        out = _validation(rpm=[{"check": "rpm_commit_id", "status": "FAIL"},
                               {"check": "rpm_ok", "status": "PASS"}])
        self.assertEqual(classify_validation(out), "failed")

    def test_confirmed_missing_build_beats_unavailable_shipment(self):
        # A confirmed "no Brew build" is knowable on its own: a flaky
        # shipment lookup must not downgrade it to inconclusive, or the
        # version retries past its deadline instead of handing over.
        out = _validation(build_found=False, shipment_found=None,
                          rpm=[{"check": "rpm_packages_list", "status": "FAIL"}])
        self.assertEqual(classify_validation(out), "not_ready")

    def test_unavailable_shipment_alone_is_inconclusive(self):
        out = _validation(shipment_found=None)
        self.assertEqual(classify_validation(out), "inconclusive")

    def test_vpn_down_is_inconclusive(self):
        # The producer's combined VPN-down flags: it cannot query Brew,
        # so it reports build_found=False alongside vpn_ok=False. That
        # combination must be inconclusive, not "not built yet".
        out = _validation(vpn_ok=False, build_found=False,
                          shipment_found=False,
                          rpm=[{"check": "rpm_packages_list", "status": "WARN"}])
        self.assertEqual(classify_validation(out), "inconclusive")

    def test_warns_are_inconclusive(self):
        out = _validation(bootc=[{"check": "bootc_shipment_mr", "status": "WARN"}])
        self.assertEqual(classify_validation(out), "inconclusive")

    def test_shipment_uncheckable_is_inconclusive(self):
        out = _validation(shipment_found=None)
        self.assertEqual(classify_validation(out), "inconclusive")

    def test_garbage_is_inconclusive(self):
        self.assertEqual(classify_validation(None), "inconclusive")
        self.assertEqual(classify_validation({"unexpected": 1}), "inconclusive")

    def test_skips_do_not_block_ready(self):
        out = _validation(bootc=[{"check": "bootc_mirror_ec", "status": "SKIP"},
                                 {"check": "bootc_ok", "status": "PASS"}])
        self.assertEqual(classify_validation(out), "ready")


class TestDiagnose(unittest.TestCase):
    def test_vpn_down_reports_connectivity_not_missing_build(self):
        entry = {"last_validation": {"vpn_ok": False, "build_found": False}}
        self.assertIn("unreachable", diagnose(entry))
        self.assertNotIn("ART", diagnose(entry))

    def test_no_build(self):
        entry = {"last_validation": {"build_found": False}}
        self.assertIn("no Brew build", diagnose(entry))

    def test_unknown_build_result_reports_unknown(self):
        # A lookup that did not complete is neither a missing build nor
        # a present one: the handover must not claim artifacts exist.
        entry = {"last_validation": {"vpn_ok": True, "build_found": None}}
        self.assertIn("unknown", diagnose(entry))
        self.assertNotIn("ART", diagnose(entry))

    def test_shipment_missing(self):
        entry = {"last_validation": {"build_found": True,
                                     "build_nvr": "microshift-4.21.8-1.el9",
                                     "shipment_found": False}}
        self.assertIn("shipment MR is missing", diagnose(entry))

    def test_failing_checks(self):
        entry = {"last_validation": {"build_found": True, "shipment_found": True,
                                     "failing": ["rpm_commit_id"]}}
        self.assertIn("rpm_commit_id", diagnose(entry))

    def test_no_data(self):
        self.assertIn("not validated", diagnose({}))


class TestUnretriedFailedJobs(unittest.TestCase):
    def test_first_attempt_failure_is_unretried(self):
        jobs = [{"short_name": "a", "status": "FAILURE", "attempts": 1},
                {"short_name": "b", "status": "SUCCESS", "attempts": 1}]
        self.assertEqual(
            [j["short_name"] for j in unretried_failed_jobs(jobs)], ["a"])

    def test_failure_after_retry_is_terminal(self):
        jobs = [{"short_name": "a", "status": "FAILURE", "attempts": 2}]
        self.assertEqual(unretried_failed_jobs(jobs), [])

    def test_missing_attempts_reads_as_unretried(self):
        # Incomplete data must wait for retry evidence, not declare
        # terminal failure.
        jobs = [{"short_name": "a", "status": "FAILURE"}]
        self.assertEqual(len(unretried_failed_jobs(jobs)), 1)

    def test_mixed_attempts_waits_for_every_retry(self):
        jobs = [{"short_name": "a", "status": "FAILURE", "attempts": 2},
                {"short_name": "b", "status": "FAILURE", "attempts": 1}]
        self.assertEqual(
            [j["short_name"] for j in unretried_failed_jobs(jobs)], ["b"])

    def test_aborted_counts_like_failure(self):
        jobs = [{"short_name": "a", "status": "ABORTED", "attempts": 2}]
        self.assertEqual(unretried_failed_jobs(jobs), [])

    def test_garbage(self):
        self.assertEqual(unretried_failed_jobs(None), [])
        self.assertEqual(unretried_failed_jobs(["not-a-dict"]), [])


class TestJobStatuses(unittest.TestCase):
    def test_all_terminal(self):
        data = {"jobs": [{"status": "SUCCESS"}, {"status": "FAILURE"}]}
        self.assertTrue(job_statuses_all_terminal(data))

    def test_pending(self):
        data = {"jobs": [{"status": "SUCCESS"}, {"status": "PENDING"}]}
        self.assertFalse(job_statuses_all_terminal(data))

    def test_not_started(self):
        data = {"jobs": [{"status": "--"}]}
        self.assertFalse(job_statuses_all_terminal(data))

    def test_empty_is_not_terminal(self):
        self.assertFalse(job_statuses_all_terminal({"jobs": []}))
        self.assertFalse(job_statuses_all_terminal(None))


class TestActiveVersions(unittest.TestCase):
    def test_only_non_terminal_in_version_order(self):
        state = {"versions": {
            "5.0.3": {"version": "5.0.3", "status": DONE},
            "4.21.44": {"version": "4.21.44", "status": TESTING},
            "4.22.24": {"version": "4.22.24", "status": NEEDS_HUMAN},
            "4.19.2": {"version": "4.19.2", "status": AWAITING_BUILDS},
            "4.21.40": {"version": "4.21.40", "status": FAILED},
        }}
        self.assertEqual([v for v, _ in active_versions(state)],
                         ["4.19.2", "4.21.44"])

    def test_empty(self):
        self.assertEqual(active_versions({"versions": {}}), [])


class TestWorkerCount(unittest.TestCase):
    def test_auto_is_one_per_active_version(self):
        self.assertEqual(worker_count(0, 3), 3)
        self.assertEqual(worker_count(0, 1), 1)

    def test_auto_is_capped(self):
        self.assertEqual(worker_count(0, 12), 8)

    def test_auto_with_no_active_versions(self):
        self.assertEqual(worker_count(0, 0), 1)

    def test_explicit_request_is_honored(self):
        self.assertEqual(worker_count(1, 5), 1)   # serial
        self.assertEqual(worker_count(4, 2), 4)   # idle workers cost nothing


class TestScenarioFailureDetails(unittest.TestCase):
    @staticmethod
    def _scen(jobs):
        return {"jobs": jobs}

    def test_failed_jobs_with_scenario_names(self):
        scen = self._scen([
            {"job": "e2e-aws-tests-release", "failed": 2,
             "failed_scenarios": ["sigstore", "greenboot"]},
            {"job": "e2e-aws-tests-release-arm", "failed": 0},
            {"job": "e2e-aws-tests-bootc-release-el9", "failed": 1,
             "failed_scenarios": ["iscsi"]},
        ])
        self.assertEqual(
            scenario_failure_details(scen),
            "e2e-aws-tests-release: sigstore, greenboot; "
            "e2e-aws-tests-bootc-release-el9: iscsi")

    def test_scenario_names_capped_at_three(self):
        scen = self._scen([
            {"job": "e2e-aws-tests-release", "failed": 5,
             "failed_scenarios": ["a", "b", "c", "d", "e"]},
        ])
        self.assertEqual(
            scenario_failure_details(scen),
            "e2e-aws-tests-release: a, b, c (+2 more)")

    def test_job_without_scenario_names(self):
        scen = self._scen([{"job": "e2e-aws-tests-release", "failed": 1}])
        self.assertEqual(scenario_failure_details(scen),
                         "e2e-aws-tests-release")

    def test_no_failures_or_garbage(self):
        self.assertEqual(scenario_failure_details(
            self._scen([{"job": "x", "failed": 0}])), "")
        self.assertEqual(scenario_failure_details({}), "")
        self.assertEqual(scenario_failure_details(None), "")


class TestSupportedStream(unittest.TestCase):
    def test_supported_streams(self):
        for version in ("4.21.44", "4.22.24", "5.0.3", "5.1.0"):
            self.assertTrue(supported_stream(version), version)

    def test_pre_4_21_streams_are_excluded(self):
        # Older streams release-test on Jenkins, not Prow.
        for version in ("4.20.1", "4.19.12", "4.18.30", "4.16.5"):
            self.assertFalse(supported_stream(version), version)

    def test_garbage(self):
        self.assertFalse(supported_stream(""))
        self.assertFalse(supported_stream(None))
        self.assertFalse(supported_stream("not-a-version"))


class TestWaitForCi(unittest.TestCase):
    def test_returns_once_all_terminal(self):
        pending = (0, {"jobs": [{"status": "PENDING"}]})
        success = (0, {"jobs": [{"status": "SUCCESS"}]})
        with patch("zstream_executor.run_ci",
                   side_effect=[pending, success]), \
             patch("zstream_executor.time.sleep"):
            out = wait_for_ci("4.21.8", 300, 600)
        self.assertEqual(out, {"jobs": [{"status": "SUCCESS"}]})

    def test_first_check_terminal_never_sleeps(self):
        success = (0, {"jobs": [{"status": "SUCCESS"}]})
        with patch("zstream_executor.run_ci",
                   return_value=success) as mock_ci, \
             patch("zstream_executor.time.sleep") as mock_sleep:
            out = wait_for_ci("4.21.8", 300, 600)
        self.assertEqual(out, {"jobs": [{"status": "SUCCESS"}]})
        mock_ci.assert_called_once()
        mock_sleep.assert_not_called()

    def test_times_out_when_never_terminal(self):
        pending = (0, {"jobs": [{"status": "PENDING"}]})
        with patch("zstream_executor.run_ci",
                   return_value=pending), \
             patch("zstream_executor.time.sleep"):
            self.assertIsNone(wait_for_ci("4.21.8", 300, 0))

    def test_sleep_capped_by_remaining_budget(self):
        # 60s of budget, 1200s poll interval: the sleep must be capped
        # at the remaining budget and no second status call may follow.
        # monotonic reads: deadline base, pre-check, post-check (sleep
        # happens here), then the expired next-iteration check.
        pending = (0, {"jobs": [{"status": "PENDING"}]})
        with patch("zstream_executor.run_ci",
                   return_value=pending) as mock_ci, \
             patch("zstream_executor.time.sleep") as mock_sleep, \
             patch("zstream_executor.time.monotonic",
                   side_effect=[0.0, 0.0, 0.0, 60.5]):
            self.assertIsNone(wait_for_ci("4.21.8", 1200, 60))
        mock_sleep.assert_called_once_with(60)
        mock_ci.assert_called_once()

    def test_gives_up_after_consecutive_query_failures(self):
        # A failing status query (e.g. expired token) is not a pending
        # job: after the third consecutive failure the wait stops for
        # this run instead of sleeping away the whole budget. Failed
        # queries back off on the short retry interval, not the poll
        # interval, and the outcome is distinguishable from a genuine
        # budget timeout.
        failing = (1, {"action": "error",
                       "message": "gh pr list failed: bad credentials"})
        with patch("zstream_executor.run_ci",
                   return_value=failing) as mock_ci, \
             patch("zstream_executor.time.sleep") as mock_sleep:
            self.assertIs(wait_for_ci("4.21.8", 300, 600), _QUERY_FAILED)
        self.assertEqual(mock_ci.call_count, 3)
        mock_sleep.assert_has_calls([call(60), call(60)])

    def test_timeout_is_distinct_from_query_failure(self):
        pending = (0, {"jobs": [{"status": "PENDING"}]})
        with patch("zstream_executor.run_ci", return_value=pending), \
             patch("zstream_executor.time.sleep"):
            self.assertIsNone(wait_for_ci("4.21.8", 300, 0))

    def test_transient_query_failure_does_not_abort(self):
        # Fewer than the limit of consecutive failures: the wait
        # continues and still returns once the jobs are terminal.
        failing = (1, {"action": "error", "message": "transient"})
        success = (0, {"jobs": [{"status": "SUCCESS"}]})
        with patch("zstream_executor.run_ci",
                   side_effect=[failing, failing, success]), \
             patch("zstream_executor.time.sleep"):
            out = wait_for_ci("4.21.8", 300, 600)
        self.assertEqual(out, {"jobs": [{"status": "SUCCESS"}]})

    def test_failure_streak_resets_on_success(self):
        # Four failures in total, but never three in a row: the
        # successful poll in the middle must reset the counter. Without
        # the reset the fourth failure would trip the limit and the
        # wait would abort instead of returning the terminal status.
        failing = (1, {"action": "error", "message": "transient"})
        pending = (0, {"jobs": [{"status": "PENDING"}]})
        success = (0, {"jobs": [{"status": "SUCCESS"}]})
        with patch("zstream_executor.run_ci",
                   side_effect=[failing, failing, pending,
                                failing, failing, success]), \
             patch("zstream_executor.time.sleep"):
            out = wait_for_ci("4.21.8", 300, 600)
        self.assertEqual(out, {"jobs": [{"status": "SUCCESS"}]})


class TestHasDeadlineHandover(unittest.TestCase):
    def test_no_markers(self):
        self.assertFalse(
            has_deadline_handover(["some human comment", "another"]))

    def test_deadline_marker(self):
        self.assertTrue(
            has_deadline_handover([_DEADLINE_MARKER + " — no build"]))

    def test_found_among_other_comments(self):
        self.assertTrue(has_deadline_handover(
            ["unrelated", _DEADLINE_MARKER + " — no build", "later note"]))

    def test_garbage(self):
        self.assertFalse(has_deadline_handover(None))
        self.assertFalse(has_deadline_handover([42, None]))

    def test_marker_must_open_the_comment(self):
        # A comment merely mentioning the handover mid-sentence is not
        # a record of one.
        self.assertFalse(has_deadline_handover(
            ["we saw a DEADLINE HANDED OVER note last week"]))


class TestPostMarker(unittest.TestCase):
    def _entry(self):
        return {"ushift_key": "USHIFT-7661"}

    @patch("zstream_executor.jira_client.add_comment")
    @patch("zstream_executor.jira_client.get_issue_comments")
    def test_posts_when_absent(self, mock_get, mock_add):
        mock_get.return_value = [{"body": "unrelated comment"}]
        mock_add.return_value = True
        self.assertTrue(
            post_marker(self._entry(), _DEADLINE_MARKER, "the message"))
        # The body carries the marker prefix: that is what makes it a
        # record has_deadline_handover can read back.
        mock_add.assert_called_once_with(
            "USHIFT-7661", f"{_DEADLINE_MARKER}\nthe message")

    @patch("zstream_executor.jira_client.add_comment")
    @patch("zstream_executor.jira_client.get_issue_comments")
    def test_idempotent_when_already_present(self, mock_get, mock_add):
        mock_get.return_value = [
            {"body": _DEADLINE_MARKER + " — earlier run"}]
        self.assertTrue(
            post_marker(self._entry(), _DEADLINE_MARKER, "the message"))
        mock_add.assert_not_called()

    @patch("zstream_executor.jira_client.add_comment")
    @patch("zstream_executor.jira_client.get_issue_comments")
    def test_unreadable_comments_block(self, mock_get, mock_add):
        mock_get.return_value = None
        self.assertFalse(
            post_marker(self._entry(), _DEADLINE_MARKER, "the message"))
        mock_add.assert_not_called()

    @patch("zstream_executor.jira_client.add_comment")
    @patch("zstream_executor.jira_client.get_issue_comments")
    def test_post_failure_blocks(self, mock_get, mock_add):
        mock_get.return_value = []
        mock_add.return_value = False
        self.assertFalse(
            post_marker(self._entry(), _DEADLINE_MARKER, "the message"))

    def test_missing_ticket_key_blocks(self):
        self.assertFalse(
            post_marker({"ushift_key": None}, _DEADLINE_MARKER, "m"))

    @patch("zstream_executor.jira_client.add_comment")
    @patch("zstream_executor.jira_client.get_issue_comments")
    def test_written_comment_is_recognized_as_a_record(self, mock_get,
                                                       mock_add):
        # The round trip that makes the record durable: what
        # post_marker writes must be what has_deadline_handover reads
        # back. A body that does not start with the marker is not a
        # record, and every later run would repeat the action.
        mock_get.return_value = []
        mock_add.return_value = True
        handover = "MicroShift 4.21.8: builds are still not available."
        self.assertTrue(
            post_marker(self._entry(), _DEADLINE_MARKER, handover))
        posted_body = mock_add.call_args[0][1]
        self.assertTrue(posted_body.startswith(_DEADLINE_MARKER))
        self.assertIn(handover, posted_body)
        self.assertTrue(
            has_deadline_handover([posted_body]))

    @patch("zstream_executor.jira_client.add_comment")
    @patch("zstream_executor.jira_client.get_issue_comments")
    def test_already_prefixed_text_is_not_double_prefixed(self, mock_get,
                                                          mock_add):
        mock_get.return_value = []
        mock_add.return_value = True
        text = f"{_DEADLINE_MARKER} — already prefixed"
        post_marker(self._entry(), _DEADLINE_MARKER, text)
        self.assertEqual(mock_add.call_args[0][1], text)


class TestNewEntry(unittest.TestCase):
    def test_fields(self):
        ticket = {
            "ushift_key": "USHIFT-12345", "version": "4.21.8",
            "created": "2026-12-03", "due_date": "2026-12-07",
            "art_key": "ART-999",
        }
        entry = new_entry(ticket)
        self.assertEqual(entry["status"], AWAITING_BUILDS)
        self.assertEqual(entry["ushift_key"], "USHIFT-12345")
        self.assertEqual(entry["art_key"], "ART-999")
        self.assertEqual(entry["notifications"], {})


if __name__ == "__main__":
    unittest.main()
