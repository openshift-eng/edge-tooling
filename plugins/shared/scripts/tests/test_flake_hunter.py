"""Offline tests for the merged-PR Prow history scanner and CLI."""

import argparse
import io
import json
import os
import random
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from flake_hunter import PROW_VIEW, collector, overrides, report
from flake_hunter.analyze import analyze

SCRIPTS = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "flake_hunter" / "history.json"
REPO = "openshift/lvm-operator"
CUTOFF = "2026-12-31T00:00:00Z"
START = "2026-12-24T00:00:00Z"
COMMIT = "a" * 40


def proc(payload):
    return subprocess.CompletedProcess([], 0, stdout=json.dumps(payload), stderr="")


def pr(number=1, merged_at=START):
    return {
        "number": number, "updated_at": "2026-12-30T10:00:00Z",
        "closed_at": "2026-12-30T10:00:00Z", "merged_at": merged_at,
    }


class DiscoveryTests(unittest.TestCase):
    def test_cutoff_preserves_offsets_and_rejects_an_interior_z(self):
        parse_cutoff = runpy.run_path(str(SCRIPTS / "flake-hunter.py"))["parse_cutoff"]
        for value in ("2026-12-24", "2026-12-24T00:00:00", "2026-12-24T00:00:00Z",
                      "2026-12-24T00:00:00+00:00", "2026-12-24T02:30:00+02:30",
                      "2026-12-23T19:00:00-05:00"):
            with self.subTest(value=value):
                self.assertEqual(parse_cutoff(value), START)
        for value in ("2026-12-2Z4", "2026-12-24T00:00:00Z+00:00"):
            with self.subTest(value=value), self.assertRaisesRegex(argparse.ArgumentTypeError, "ISO 8601"):
                parse_cutoff(value)

    def test_utc_merge_window_and_pagination(self):
        first = [pr(number, CUTOFF) for number in range(100, 200)]
        second = [pr(1, None), pr(2, "2026-12-23T23:59:59Z"), pr(3), pr(4, CUTOFF)]
        runner = Mock(side_effect=[proc(first), proc(second)])
        self.assertEqual(collector.discover_prs(REPO, START, CUTOFF, runner),
                         [{"number": 3, "merged_at": START}])
        last_command = runner.call_args.args[0]
        self.assertIn("page=2", last_command)
        self.assertNotIn("base=", " ".join(last_command))

    def test_gcs_glob_and_pagination(self):
        pages = [
            {"kind": "storage#objects", "items": [{"name": "first"}], "nextPageToken": "next+"},
            {"kind": "storage#objects", "items": [{"name": "second"}]},
        ]
        with patch("urllib.request.urlopen", side_effect=[
                io.BytesIO(json.dumps(page).encode()) for page in pages]) as request:
            self.assertEqual(list(collector.GcsClient().metadata_paths("pr-prefix/")),
                             ["first", "second"])
        first, second = [parse_qs(urlsplit(call.args[0]).query) for call in request.call_args_list]
        self.assertEqual(first["matchGlob"], ["pr-prefix/*/*/{finished.json,prowjob.json}"])
        self.assertEqual(second["pageToken"], ["next+"])


class FakeProw:
    def __init__(self):
        self.objects = {}
        self.fetched = []

    def add(self, pr_number, job, build, result, *, commit=COMMIT, kind="presubmit"):
        base = f"pr-logs/pull/openshift_lvm-operator/{pr_number}/{job}/{build}"
        if result is not None:
            # The merge window selects PRs, not build timestamps.
            self.objects[f"{base}/finished.json"] = {"result": result, "timestamp": 1}
        self.objects[f"{base}/prowjob.json"] = {"spec": {
            "type": kind, "job": job, "refs": {"org": "openshift", "repo": "lvm-operator",
                                                "pulls": [{"number": pr_number, "sha": commit}]}},
            "status": {"state": result.lower() if result else "pending"}}

    def metadata_paths(self, prefix):
        return [path for path in reversed(self.objects) if path.startswith(prefix)]

    def fetch(self, path):
        self.fetched.append(path)
        if path not in self.objects:
            raise collector.CollectionError("fetch_metadata", path, "HTTP 404")
        return self.objects[path]


class CollectorTests(unittest.TestCase):
    def collect(self, workdir, client, prs, progress=None):
        return collector.collect("lvm-operator", workdir, CUTOFF, client=client,
                                 gh_runner=lambda *a, **kw: proc(prs), progress=progress)

    def test_applied_override_matches_latest_failure_on_the_status_revision(self):
        prow = FakeProw()
        other_commit = "b" * 40
        for build, commit in ((10, COMMIT), (11, COMMIT), (12, other_commit), (13, COMMIT)):
            result = "SUCCESS" if build == 13 else "FAILURE"
            prow.add(1, "unit", build, result, commit=commit)
            job = prow.objects[f"pr-logs/pull/openshift_lvm-operator/1/unit/{build}/prowjob.json"]
            job["spec"]["context"] = "ci/prow/unit"
            job["status"]["completionTime"] = f"2026-12-24T10:{build}:00Z"
            if build == 13:
                job["status"]["description"] = "Overridden by maintainer"
        comment = f"https://github.com/{REPO}/pull/1#issuecomment-123"
        status = {"id": 1, "creator": {"login": overrides.BOT}, "context": "ci/prow/unit", "state": "success",
                  "created_at": "2026-12-24T10:13:00Z", "description": "Overridden by maintainer",
                  "target_url": comment}
        duplicate = {**status, "id": 2, "target_url":
                     f"{PROW_VIEW}/pr-logs/pull/openshift_lvm-operator/1/unit/11"}
        runner = Mock(side_effect=lambda args, **_: (
            proc([[duplicate, status]] if COMMIT in args[-1] else [[]])
            if "--slurp" in args else proc([pr(merged_at="2026-12-24T11:00:00Z")])))
        with tempfile.TemporaryDirectory() as tmp:
            result = analyze(collector.load_snapshot(collector.collect(
                "lvm-operator", tmp, CUTOFF, client=prow, gh_runner=runner)))
        [event] = result["overrides"]
        self.assertEqual((event["build_id"], event["url"]), ("11", comment))
        self.assertEqual(len(result["failed_runs"]), 3)
        self.assertEqual(result["comparison_runs"], [])

    def test_override_requires_applied_uncancelled_bot_status_bound_to_pr_and_context(self):
        runs = [{"pr": 1, "job": "unit", "build_id": "10", "context": "ci/prow/unit",
                 "completed_at": "2026-12-24T10:00:00Z"}]
        merge = overrides.timestamp("2026-12-24T12:00:00Z")
        status = {"id": 1, "creator": {"login": overrides.BOT}, "context": "ci/prow/unit", "state": "success",
                  "description": "Overridden by maintainer", "created_at": "2026-12-24T11:00:00Z",
                  "target_url": f"https://github.com/{REPO}/pull/1#issuecomment-123"}
        for changed in (
            {"creator": {"login": "a-human"}},
            {"context": "ci/prow/different-job"},
            {"description": "/override ci/prow/unit"},
            {"target_url": f"https://github.com/{REPO}/pull/2#issuecomment-123"},
            {"created_at": "2026-12-24T09:01:00Z"},
            {"created_at": "2026-12-24T13:01:00Z"},
        ):
            with self.subTest(changed=changed):
                self.assertEqual(overrides.match(REPO, [{**status, **changed}], runs, merge), [])
        cancelled = {**status, "id": 2, "state": "failure", "description": "Override cancelled by maintainer"}
        target = f"{PROW_VIEW}/pr-logs/pull/openshift_lvm-operator/1/unit/"
        failure = {**status, "id": 0, "state": "failure", "description": "Job failed.",
                   "created_at": "2026-12-24T10:00:00Z", "target_url": target + "10"}
        self.assertEqual(overrides.match(REPO, [cancelled, status, failure], runs, merge), [])
        self.assertEqual(len(overrides.match(REPO, [status, failure], runs, merge)), 1)
        self.assertEqual(overrides.match(REPO, [status], runs, merge), [])
        pending = {**failure, "state": "pending", "created_at": "2026-12-24T10:30:00Z",
                   "target_url": target + "11"}
        self.assertEqual(overrides.match(REPO, [status, failure, pending], runs, merge), [])
        other_build = {**status, "id": 2, "target_url": target + "11"}
        self.assertEqual(overrides.match(REPO, [other_build, failure], runs, merge), [])
        self.assertEqual(overrides.match(REPO, [status, other_build, failure], runs, merge), [])
        self.assertEqual(overrides.match(REPO, [{**status, "id": 3}, other_build, failure], runs, merge), [])

    def test_all_jobs_merges_only_and_metadata_only(self):
        prow = FakeProw()
        # A job outside the former LVMS SNO/MNO allowlist.
        for build, result in ((10, "FAILURE"), (11, "SUCCESS"), (12, "FAILURE"),
                              (13, "ABORTED"), (14, None)):
            prow.add(1, "pull-ci-lvms-main-unit", build, result)
        second_refs = prow.objects[
            "pr-logs/pull/openshift_lvm-operator/1/pull-ci-lvms-main-unit/12/prowjob.json"]["spec"]["refs"]
        second_refs["base_sha"] = "c" * 40
        second_refs["pulls"].insert(0, {"number": 99, "sha": "d" * 40})
        prow.add(2, "pull-ci-lvms-unit", 15, "FAILURE")
        prow.objects["pr-logs/pull/openshift_lvm-operator/1/unit/55/artifacts/step/finished.json"] = {
            "result": "FAILURE"}
        progress = []
        with tempfile.TemporaryDirectory() as tmp:
            path = self.collect(tmp, prow, [pr(), pr(2, None)], progress.append)
            result = analyze(collector.load_snapshot(path))
            self.assertEqual(list(path.iterdir()), [path / collector.HISTORY_FILE])
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["statistics"]["presubmit_attempts"], 5)
        # PR 2 was never merged, so its failure is out of scope.
        self.assertEqual(result["statistics"]["failed_runs"], 2)
        self.assertEqual(result["statistics"]["repeated_jobs"], 1)
        # Isolated failures are investigation targets too.
        self.assertEqual({run["build_id"] for run in result["failed_runs"]}, {"10", "12"})
        repeated, = result["repeated_jobs"]
        self.assertEqual(repeated["failure_count"], 2)
        self.assertEqual([run["build_id"] for run in repeated["failed_runs"]], ["10", "12"])
        self.assertEqual(len(prow.fetched), 8)  # Results and comparison-job commit metadata.
        self.assertTrue(all("/artifacts/" not in path and "/2/" not in path for path in prow.fetched))
        self.assertIn("Found 5 Prow attempts", progress[2])

    def test_isolated_failures_and_missing_commit_are_retained(self):
        prow = FakeProw()
        prow.add(1, "unit", 10, "FAILURE")
        prow.add(1, "unit", 11, "FAILURE", commit=None)
        prow.add(1, "unit", 12, "SUCCESS")
        with tempfile.TemporaryDirectory() as tmp:
            result = analyze(collector.load_snapshot(self.collect(tmp, prow, [pr()])))
        self.assertEqual(result["status"], "complete")
        self.assertEqual({run["build_id"] for run in result["failed_runs"]}, {"10", "11"})
        self.assertEqual(result["statistics"]["unattributed_failures"], 1)
        self.assertIsNone(next(run for run in result["failed_runs"]
                               if run["build_id"] == "11")["commit"])
        # Without a second failure there is no recurrence, but both run.
        self.assertEqual(result["repeated_jobs"], [])

    def test_conflicting_records_do_not_count(self):
        prow = FakeProw()
        prow.add(1, "unit", 10, "FAILURE")
        prow.add(1, "unit", 11, "FAILURE", kind="batch")
        prow.add(1, "unit", 12, "FAILURE")
        prow.objects["pr-logs/pull/openshift_lvm-operator/1/unit/12/prowjob.json"][
            "spec"]["refs"]["pulls"][0]["number"] = 2
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = collector.load_snapshot(self.collect(tmp, prow, [pr()]))
        result = analyze(snapshot)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["statistics"]["presubmit_attempts"], 1)
        self.assertEqual({run["build_id"] for run in result["failed_runs"]}, {"10"})
        self.assertEqual(result["statistics"]["collection_errors"], 2)
        self.assertEqual(result["repeated_jobs"], [])

    def test_missing_prowjob_keeps_confirmed_finished_failure(self):
        prow = FakeProw()
        prow.add(1, "unit", 10, "FAILURE")
        del prow.objects["pr-logs/pull/openshift_lvm-operator/1/unit/10/prowjob.json"]
        with tempfile.TemporaryDirectory() as tmp:
            result = analyze(collector.load_snapshot(self.collect(tmp, prow, [pr()])))
        self.assertEqual(result["status"], "partial")
        [run] = result["failed_runs"]
        self.assertEqual(run["build_id"], "10")
        self.assertIsNone(run["commit"])
        self.assertEqual(result["statistics"]["unattributed_failures"], 1)
        self.assertEqual(result["repeated_jobs"], [])

    def test_crier_error_result_is_not_a_failed_test_run_or_metadata_gap(self):
        prow = FakeProw()
        prow.add(1, "unit", 10, "error")
        prow.add(1, "unit", 11, "FAILURE")
        with tempfile.TemporaryDirectory() as tmp:
            result = analyze(collector.load_snapshot(self.collect(tmp, prow, [pr()])))
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["statistics"]["failed_attempts"], 1)
        self.assertEqual(len(result["failed_runs"]), 1)
        self.assertEqual(result["repeated_jobs"], [])

    def test_missing_result_uses_prow_state_without_counting_unconfirmed_failures(self):
        prow = FakeProw()
        for build, state in ((10, "aborted"), (11, "success"), (12, "failure"),
                             (13, "triggered"), (14, "error")):
            prow.add(1, "unit", build, None)
            prow.objects[f"pr-logs/pull/openshift_lvm-operator/1/unit/{build}/prowjob.json"][
                "status"]["state"] = state
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = collector.load_snapshot(self.collect(tmp, prow, [pr()]))
        self.assertEqual([run["result"] for run in snapshot["attempts"]],
                         ["ABORTED", "SUCCESS", "UNKNOWN", "UNFINISHED", "ERROR"])
        self.assertIn("finished.json is missing", snapshot["errors"][0]["error"])
        result = analyze(snapshot)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["statistics"]["unfinished_attempts"], 1)
        self.assertEqual(result["statistics"]["failed_attempts"], 0)
        self.assertEqual(result["statistics"]["aborted_attempts"], 1)

    def test_partial_listing_keeps_known_runs(self):
        class PartialProw(FakeProw):
            def metadata_paths(self, prefix):
                yield from super().metadata_paths(prefix)
                raise collector.CollectionError("list_history", prefix, "second page failed")

        prow = PartialProw()
        for build in (10, 11):
            prow.add(1, "unit", build, "FAILURE")
        with tempfile.TemporaryDirectory() as tmp:
            result = analyze(collector.load_snapshot(self.collect(tmp, prow, [pr()])))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["repeated_jobs"][0]["failure_count"], 2)

    def test_pr_discovery_failure_is_unavailable(self):
        failed = subprocess.CompletedProcess([], 1, stdout="", stderr="GitHub unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = collector.collect("lvm-operator", tmp, CUTOFF, client=FakeProw(),
                                         gh_runner=lambda *a, **kw: failed)
            result = analyze(collector.load_snapshot(snapshot))
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["failed_runs"], [])


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = json.loads(FIXTURE.read_text())

    def test_every_failed_run_is_reported(self):
        result = analyze(self.snapshot)
        self.assertEqual([run["build_id"] for run in result["failed_runs"]],
                         ["100", "102", "104", "105", "106"])
        self.assertEqual(result["statistics"]["failed_runs"], 5)
        self.assertEqual(result["statistics"]["unattributed_failures"], 0)

    def test_repeated_jobs_remain_a_recurrence_indicator(self):
        result = analyze(self.snapshot)
        repeated, = result["repeated_jobs"]
        self.assertEqual((repeated["pr"], repeated["job"], repeated["failure_count"]),
                         (101, "release-bootc", 2))
        self.assertEqual([run["build_id"] for run in repeated["failed_runs"]], ["100", "102"])

    def test_sort_repeated_jobs_by_failure_count(self):
        self.snapshot["attempts"] += [
            {"pr": 102, "job": "release-bootc", "build_id": build, "result": "FAILURE",
             "commit": "1" * 40} for build in ("108", "109")
        ]
        self.assertEqual([s["pr"] for s in analyze(self.snapshot)["repeated_jobs"]], [102, 101])

    def test_duplicate_and_conflicting_builds(self):
        failure = self.snapshot["attempts"][0]
        self.snapshot["attempts"] = [failure, failure]
        result = analyze(self.snapshot)
        self.assertEqual(result["repeated_jobs"], [])
        self.assertEqual(len(result["failed_runs"]), 1, "a duplicated build counts once")
        self.snapshot["attempts"] += [
            {**failure, "build_id": "200"},
            {**failure, "build_id": "200", "result": "SUCCESS"},
        ]
        result = analyze(self.snapshot)
        self.assertEqual(result["repeated_jobs"], [])
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["statistics"]["presubmit_attempts"], 2)
        self.assertEqual(result["statistics"]["unknown_attempts"], 1)
        # The conflicting build cannot count as a failed run.
        self.assertEqual({run["build_id"] for run in result["failed_runs"]}, {"100"})

    def test_shuffled_inputs_serialize_identically(self):
        before = report.canonical_json(analyze(self.snapshot))
        rng = random.Random(12)
        rng.shuffle(self.snapshot["attempts"])
        rng.shuffle(self.snapshot["prs"])
        self.assertEqual(report.canonical_json(analyze(self.snapshot)), before)

    def test_cli_replay_prints_progress_on_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "flakes.json"
            result = subprocess.run(
                [sys.executable, str(SCRIPTS / "flake-hunter.py"), "--replay", str(FIXTURE.parent),
                 "--output", str(output)], capture_output=True, text=True, check=True)
            self.assertEqual(output.read_text(), report.canonical_json(analyze(self.snapshot)))
            summary = output.with_name("summary.txt")
            self.assertIn("Failed presubmit runs: 5", summary.read_text())
            self.assertIn("Repeated job failures: 1", summary.read_text())
            self.assertEqual(result.stdout.splitlines(), [f"Report: {output}", f"Summary: {summary}"])
        self.assertIn("Analyzing 8 saved presubmit attempts", result.stderr)

    def test_legacy_snapshot_requires_fresh_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "meta.json").write_text("{}")
            with self.assertRaisesRegex(ValueError, "run a fresh scan"):
                collector.load_snapshot(tmp)

    def test_scan_report_and_summary_must_not_be_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            flakes = root / "flakes.json"
            flakes.write_text("previous report")
            (root / "summary.txt").symlink_to(flakes)
            with self.assertRaisesRegex(ValueError, "must be different files"):
                report.write_outputs(root, analyze(self.snapshot))
            self.assertEqual(flakes.read_text(), "previous report")

    def test_replay_refuses_to_overwrite_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "history.json"
            original = FIXTURE.read_bytes()
            snapshot.write_bytes(original)
            symlink = Path(tmp) / "linked-output.json"
            symlink.symlink_to(snapshot)
            hardlink = Path(tmp) / "hardlinked-output.json"
            os.link(snapshot, hardlink)
            summary = Path(tmp) / "summary.txt"
            summary.symlink_to(snapshot)
            for output in (snapshot, symlink, hardlink, Path(tmp) / "results.json"):
                with self.subTest(output=output):
                    result = subprocess.run(
                        [sys.executable, str(SCRIPTS / "flake-hunter.py"), "--replay", tmp,
                         "--output", str(output)], capture_output=True, text=True, check=False)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("overwrite the history snapshot", result.stderr)
                    self.assertEqual(snapshot.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
