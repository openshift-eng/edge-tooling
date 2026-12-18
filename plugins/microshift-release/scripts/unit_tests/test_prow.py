"""Unit tests for lib.prow module."""

import argparse
import io
import json
import os
import subprocess
import unittest
from unittest import mock

import requests

import prow_testing
from lib import prow

_AUTH_DIAGNOSTIC_SENTINELS = (
    "synthetic-token-do-not-use",
    "synthetic-api-key-do-not-use",
    "synthetic-user@example.invalid",
    "synthetic-host.example.invalid",
)
_AUTH_DIAGNOSTICS = "\n".join(_AUTH_DIAGNOSTIC_SENTINELS)
_AUTH_COMMANDS = {
    "gh": ["gh", "api", "/rate_limit", "-q", ".resources.core.limit"],
    "aws": ["aws", "sts", "get-caller-identity"],
    "gsutil": ["gsutil", "ls", "gs://test-platform-results-public/"],
}


class TestParseVersion(unittest.TestCase):

    def test_valid_xyz(self):
        result = prow.parse_version("4.21.3")
        self.assertEqual(result["version"], "4.21.3")
        self.assertEqual(result["minor"], "4.21")
        self.assertEqual(result["branch"], "release-4.21")
        self.assertEqual(result["pr_title"], "[release-4.21] Release Testing 4.21.3")

    def test_valid_rc(self):
        result = prow.parse_version("4.22.0-rc.1")
        self.assertEqual(result["version"], "4.22.0-rc.1")
        self.assertEqual(result["minor"], "4.22")
        self.assertEqual(result["branch"], "release-4.22")

    def test_valid_ec(self):
        result = prow.parse_version("4.22.0-ec.5")
        self.assertEqual(result["version"], "4.22.0-ec.5")

    def test_tilde_normalization(self):
        result = prow.parse_version("4.22.0~ec.5")
        self.assertEqual(result["version"], "4.22.0-ec.5")

    def test_rejects_old_version(self):
        with self.assertRaises(ValueError) as ctx:
            prow.parse_version("4.18.3")
        self.assertIn("Jenkins", str(ctx.exception))

    def test_rejects_nightly(self):
        with self.assertRaises(ValueError) as ctx:
            prow.parse_version("4.21.0-nightly-2025-01-01")
        self.assertIn("nightly", str(ctx.exception))

    def test_rejects_invalid_format(self):
        with self.assertRaises(ValueError) as ctx:
            prow.parse_version("4.21")
        self.assertIn("Invalid version format", str(ctx.exception))

    def test_rejects_bare_minor(self):
        with self.assertRaises(ValueError):
            prow.parse_version("4.21")

    def test_rejects_major_below_4(self):
        with self.assertRaises(ValueError):
            prow.parse_version("3.22.0")

    def test_valid_5x_xyz(self):
        result = prow.parse_version("5.0.0")
        self.assertEqual(result["version"], "5.0.0")
        self.assertEqual(result["minor"], "5.0")
        self.assertEqual(result["branch"], "release-5.0")
        self.assertEqual(result["pr_title"], "[release-5.0] Release Testing 5.0.0")

    def test_valid_5x_rc(self):
        result = prow.parse_version("5.0.0-rc.0")
        self.assertEqual(result["version"], "5.0.0-rc.0")
        self.assertEqual(result["minor"], "5.0")
        self.assertEqual(result["release_type"], "RC")

    def test_valid_5x_ec(self):
        result = prow.parse_version("5.1.0-ec.3")
        self.assertEqual(result["version"], "5.1.0-ec.3")
        self.assertEqual(result["minor"], "5.1")
        self.assertEqual(result["release_type"], "EC")


class TestCiJobs(unittest.TestCase):

    def test_421_jobs(self):
        jobs = prow.ci_jobs("4.21")
        self.assertEqual(len(jobs), 4)
        self.assertIn("e2e-aws-tests-bootc-release", jobs)
        self.assertIn("e2e-aws-tests-bootc-release-arm", jobs)
        self.assertIn("e2e-aws-tests-release", jobs)
        self.assertIn("e2e-aws-tests-release-arm", jobs)

    def test_422_jobs(self):
        jobs = prow.ci_jobs("4.22")
        self.assertEqual(len(jobs), 6)
        self.assertIn("e2e-aws-tests-bootc-release-el9", jobs)
        self.assertIn("e2e-aws-tests-bootc-release-el10", jobs)
        self.assertIn("e2e-aws-tests-bootc-release-arm-el9", jobs)
        self.assertIn("e2e-aws-tests-bootc-release-arm-el10", jobs)

    def test_future_version_uses_422_jobs(self):
        jobs = prow.ci_jobs("4.25")
        self.assertEqual(len(jobs), 6)

    def test_5x_uses_422_jobs(self):
        jobs = prow.ci_jobs("5.0")
        self.assertEqual(len(jobs), 6)
        self.assertIn("e2e-aws-tests-bootc-release-el9", jobs)


class TestMatchCiJobs(unittest.TestCase):

    def test_all_matched_422(self):
        gcs_jobs = [
            "pull-ci-openshift-microshift-release-4.22-e2e-aws-tests-release",
            "pull-ci-openshift-microshift-release-4.22-e2e-aws-tests-release-arm",
            "pull-ci-openshift-microshift-release-4.22-e2e-aws-tests-bootc-release-el9",
            "pull-ci-openshift-microshift-release-4.22-e2e-aws-tests-bootc-release-el10",
            "pull-ci-openshift-microshift-release-4.22-e2e-aws-tests-bootc-release-arm-el9",
            "pull-ci-openshift-microshift-release-4.22-e2e-aws-tests-bootc-release-arm-el10",
        ]
        matched = prow.match_ci_jobs(gcs_jobs, "4.22")
        for short in prow.ci_jobs("4.22"):
            self.assertIsNotNone(matched[short], f"{short} should be matched")

    def test_all_matched_421(self):
        gcs_jobs = [
            "pull-ci-openshift-microshift-release-4.21-e2e-aws-tests-bootc-release",
            "pull-ci-openshift-microshift-release-4.21-e2e-aws-tests-bootc-release-arm",
            "pull-ci-openshift-microshift-release-4.21-e2e-aws-tests-release",
            "pull-ci-openshift-microshift-release-4.21-e2e-aws-tests-release-arm",
        ]
        matched = prow.match_ci_jobs(gcs_jobs, "4.21")
        for short in prow.ci_jobs("4.21"):
            self.assertIsNotNone(matched[short], f"{short} should be matched")

    def test_partial_match(self):
        gcs_jobs = [
            "pull-ci-openshift-microshift-release-4.22-e2e-aws-tests-release",
        ]
        matched = prow.match_ci_jobs(gcs_jobs, "4.22")
        self.assertIsNotNone(matched["e2e-aws-tests-release"])
        self.assertIsNone(matched["e2e-aws-tests-release-arm"])

    def test_empty_list(self):
        matched = prow.match_ci_jobs([], "4.22")
        for short in prow.ci_jobs("4.22"):
            self.assertIsNone(matched[short])

    def test_no_false_positives(self):
        gcs_jobs = [
            "pull-ci-openshift-microshift-release-4.22-e2e-aws-tests-release-arm",
        ]
        matched = prow.match_ci_jobs(gcs_jobs, "4.22")
        self.assertIsNone(matched["e2e-aws-tests-release"])
        self.assertIsNotNone(matched["e2e-aws-tests-release-arm"])


class TestGetPrCheckStatuses(unittest.TestCase):

    @mock.patch("lib.prow.subprocess.run")
    def test_maps_check_names_to_short_names(self, mock_run):
        mock_run.return_value = mock.Mock(
            returncode=0,
            stdout='[{"name":"pull-ci-openshift-microshift-release-4.22-e2e-aws-tests-release","state":"IN_PROGRESS"},'
                   '{"name":"pull-ci-openshift-microshift-release-4.22-e2e-aws-tests-release-arm","state":"COMPLETED"}]',
        )
        result = prow.get_pr_check_statuses(1234, "4.22")
        self.assertEqual(result["e2e-aws-tests-release"], "IN_PROGRESS")
        self.assertEqual(result["e2e-aws-tests-release-arm"], "COMPLETED")

    @mock.patch("lib.prow.subprocess.run")
    def test_returns_empty_on_failure(self, mock_run):
        mock_run.return_value = mock.Mock(returncode=1, stderr="error")
        result = prow.get_pr_check_statuses(1234, "4.22")
        self.assertEqual(result, {})

    @mock.patch("lib.prow.subprocess.run")
    def test_ignores_unrelated_checks(self, mock_run):
        mock_run.return_value = mock.Mock(
            returncode=0,
            stdout='[{"name":"tide","state":"COMPLETED"},{"name":"some-other-check","state":"IN_PROGRESS"}]',
        )
        result = prow.get_pr_check_statuses(1234, "4.22")
        self.assertEqual(result, {})


class TestFetchAllJobStatusesOverride(unittest.TestCase):
    """Verify that GitHub check statuses override stale GCS results."""

    @mock.patch("lib.prow.count_build_attempts", return_value=1)
    @mock.patch("lib.prow.get_pr_check_statuses")
    @mock.patch("lib.prow.get_latest_build")
    def test_in_progress_overrides_stale_success(
            self, mock_build, mock_checks, mock_attempts):
        mock_build.return_value = {
            "job": "pull-ci-openshift-microshift-release-4.22-e2e-aws-tests-release",
            "status": "SUCCESS",
            "url": "https://old-url",
            "build_id": "100",
        }
        mock_checks.return_value = {
            "e2e-aws-tests-release": "IN_PROGRESS",
        }

        matched = {"e2e-aws-tests-release": "full-job-name"}
        for short in prow.ci_jobs("4.22"):
            if short not in matched:
                matched[short] = None

        statuses = prow.fetch_all_job_statuses(1234, matched, "4.22")
        release_status = next(s for s in statuses if s["short_name"] == "e2e-aws-tests-release")
        self.assertEqual(release_status["status"], "PENDING")

    @mock.patch("lib.prow.count_build_attempts", return_value=1)
    @mock.patch("lib.prow.get_pr_check_statuses")
    @mock.patch("lib.prow.get_latest_build")
    def test_completed_does_not_override(
            self, mock_build, mock_checks, mock_attempts):
        mock_build.return_value = {
            "job": "pull-ci-openshift-microshift-release-4.22-e2e-aws-tests-release",
            "status": "SUCCESS",
            "url": "https://url",
            "build_id": "100",
        }
        mock_checks.return_value = {
            "e2e-aws-tests-release": "COMPLETED",
        }

        matched = {"e2e-aws-tests-release": "full-job-name"}
        for short in prow.ci_jobs("4.22"):
            if short not in matched:
                matched[short] = None

        statuses = prow.fetch_all_job_statuses(1234, matched, "4.22")
        release_status = next(s for s in statuses if s["short_name"] == "e2e-aws-tests-release")
        self.assertEqual(release_status["status"], "SUCCESS")


class TestCountBuildAttempts(unittest.TestCase):
    @mock.patch.object(prow, "_http_get")
    def test_counts_build_prefixes(self, mock_get):
        resp = mock.Mock(status_code=200)
        resp.json.return_value = {"prefixes": ["b1/", "b2/", "b3/"]}
        mock_get.return_value = resp
        self.assertEqual(prow.count_build_attempts(7871, "some-job"), 3)
        mock_get.assert_called_once()

    @mock.patch.object(prow, "_http_get")
    def test_http_error_is_zero(self, mock_get):
        mock_get.return_value = mock.Mock(status_code=500)
        self.assertEqual(prow.count_build_attempts(7871, "some-job"), 0)

    @mock.patch.object(prow, "_http_get", side_effect=requests.RequestException)
    def test_request_error_is_zero(self, mock_get):
        self.assertEqual(prow.count_build_attempts(7871, "some-job"), 0)

    @mock.patch.object(prow, "_http_get")
    def test_non_json_is_zero(self, mock_get):
        resp = mock.Mock(status_code=200)
        resp.json.side_effect = ValueError
        mock_get.return_value = resp
        self.assertEqual(prow.count_build_attempts(7871, "some-job"), 0)


class TestCheckUpload(unittest.TestCase):
    @mock.patch.object(prow_testing.shutil, "which", return_value="/mock/aws")
    @mock.patch.object(prow_testing.subprocess, "run")
    def test_object_present(self, mock_run, _which):
        mock_run.return_value = mock.Mock(returncode=0)
        output = io.StringIO()
        with mock.patch("sys.stdout", output):
            prow_testing.cmd_check_upload(
                argparse.Namespace(version="4.21.8"))
        data = json.loads(output.getvalue())
        self.assertTrue(data["exists"])
        self.assertIn("4.21.8_prow_ci_release_testing_logs.tar.gz",
                      data["url"])
        cmd = mock_run.call_args[0][0]
        self.assertIn("head-object", cmd)

    @mock.patch.object(prow_testing.shutil, "which", return_value="/mock/aws")
    @mock.patch.object(prow_testing.subprocess, "run")
    def test_object_missing(self, mock_run, _which):
        # A confirmed 404 is a valid query result, not an error.
        mock_run.return_value = mock.Mock(
            returncode=254,
            stderr="An error occurred (404) when calling the HeadObject "
                   "operation: Not Found")
        output = io.StringIO()
        with mock.patch("sys.stdout", output):
            prow_testing.cmd_check_upload(
                argparse.Namespace(version="4.21.8"))
        self.assertFalse(json.loads(output.getvalue())["exists"])

    @mock.patch.object(prow_testing.shutil, "which", return_value="/mock/aws")
    @mock.patch.object(prow_testing.subprocess, "run")
    def test_lookup_failure_is_not_a_miss(self, mock_run, _which):
        # Access denied / expired credentials leave the question
        # unanswered: reporting exists=false would send the caller into
        # a redundant multi-GB re-upload.
        mock_run.return_value = mock.Mock(
            returncode=254,
            stderr="An error occurred (403) when calling the HeadObject "
                   "operation: Forbidden")
        output = io.StringIO()
        with mock.patch("sys.stdout", output):
            with self.assertRaises(SystemExit):
                prow_testing.cmd_check_upload(
                    argparse.Namespace(version="4.21.8"))
        data = json.loads(output.getvalue())
        self.assertEqual(data["status"], "error")
        self.assertNotIn("exists", data)

    @mock.patch.object(prow_testing.shutil, "which", return_value=None)
    @mock.patch.object(prow_testing.subprocess, "run")
    def test_missing_aws_cli_errors(self, mock_run, _which):
        with mock.patch("sys.stdout", io.StringIO()) as output:
            with self.assertRaises(SystemExit):
                prow_testing.cmd_check_upload(
                    argparse.Namespace(version="4.21.8"))
        self.assertIn("aws CLI not found", output.getvalue())
        mock_run.assert_not_called()


class TestPrComments(unittest.TestCase):
    """REST parsing feeding the completion and failure records."""

    def _run(self, returncode=0, stdout=""):
        with mock.patch.object(prow_testing.subprocess, "run",
                               return_value=mock.Mock(
                                   returncode=returncode, stdout=stdout)) as r:
            return prow_testing._pr_comments(7871), r

    def test_flattens_slurped_pages(self):
        # --slurp wraps each page in an outer array; a marker posted
        # last lands on the final page and must still be seen.
        stdout = json.dumps([
            [{"user": {"login": "someone"}, "body": "first"}],
            [{"user": {"login": "microshift-rebase-script[bot]"},
              "body": "Automated release testing for 5.0.3 completed."}],
        ])
        comments, run = self._run(stdout=stdout)
        self.assertEqual(len(comments), 2)
        self.assertEqual(comments[1]["author"]["login"],
                         "microshift-rebase-script[bot]")
        self.assertIn("--paginate", run.call_args[0][0])
        self.assertIn("--slurp", run.call_args[0][0])

    def test_trusted_completion_record_recognized(self):
        comments, _ = self._run(stdout=json.dumps([[
            {"user": {"login": "microshift-rebase-script[bot]"},
             "body": "Automated release testing for 5.0.3 completed."}]]))
        self.assertTrue(prow_testing._has_trusted_completion_record(
            comments, "5.0.3", None))

    def test_untrusted_completion_record_rejected(self):
        comments, _ = self._run(stdout=json.dumps([[
            {"user": {"login": "a-human"},
             "body": "Automated release testing for 5.0.3 completed."}]]))
        self.assertFalse(prow_testing._has_trusted_completion_record(
            comments, "5.0.3", None))

    def test_command_failure_is_unresolved(self):
        comments, _ = self._run(returncode=1)
        self.assertIsNone(comments)

    def test_invalid_json_is_unresolved(self):
        comments, _ = self._run(stdout="not json")
        self.assertIsNone(comments)

    def test_unexpected_shape_is_unresolved(self):
        for stdout in ('{"not": "a list"}', '["not-a-page"]'):
            with self.subTest(stdout=stdout):
                comments, _ = self._run(stdout=stdout)
                self.assertIsNone(comments)


class TestRequireJobListing(unittest.TestCase):
    def test_failed_listing_exits(self):
        # A failed GCS listing must not read as "no jobs have run" —
        # that would resubmit jobs that are already running.
        with mock.patch.object(prow, "list_pr_jobs", return_value=None), \
             mock.patch("sys.stdout", io.StringIO()) as out:
            with self.assertRaises(SystemExit):
                prow_testing._require_job_listing("trigger", 7871)
        self.assertEqual(json.loads(out.getvalue())["status"], "error")

    def test_empty_listing_is_returned(self):
        with mock.patch.object(prow, "list_pr_jobs", return_value=[]):
            self.assertEqual(
                prow_testing._require_job_listing("trigger", 7871), [])


class TestFailureRecordTrust(unittest.TestCase):
    """The failure record is only what release automation wrote."""

    def _has_record(self, comments):
        with mock.patch.object(prow_testing, "_pr_comments",
                               return_value=comments), \
             mock.patch.object(prow_testing.git_ops, "gh_identity",
                               return_value=("bot", None)):
            return prow_testing._pr_has_failure_record(7870)

    def _comment(self, login, body):
        return {"author": {"login": login}, "body": body}

    def test_bot_marker_counts(self):
        self.assertTrue(self._has_record([
            self._comment("microshift-rebase-script[bot]",
                          prow.FAILURE_MARKER + " — boom")]))

    def test_human_marker_does_not_count(self):
        # A human pasting the marker must not strand a release in a
        # terminal failed state.
        self.assertFalse(self._has_record([
            self._comment("some-user", prow.FAILURE_MARKER + " — boom")]))

    def test_no_marker(self):
        self.assertFalse(self._has_record([
            self._comment("microshift-rebase-script[bot]", "/test all")]))

    def test_unreadable_lookup_is_unknown(self):
        # None, not False: an unreadable comment list is not evidence
        # that no record exists.
        self.assertIsNone(self._has_record(None))


class TestRecordFailure(unittest.TestCase):
    def setUp(self):
        self.pr = {"number": 7870, "title": "t", "url": "u",
                   "headRefName": "h"}

    @mock.patch.object(prow_testing, "_pr_has_failure_record",
                       return_value=None)
    @mock.patch.object(prow_testing, "_require_pr")
    @mock.patch.object(prow_testing.subprocess, "run")
    def test_unreadable_record_errors_instead_of_duplicating(
            self, mock_run, mock_req, _has):
        mock_req.return_value = self.pr
        output = io.StringIO()
        with mock.patch("sys.stdout", output):
            with self.assertRaises(SystemExit):
                prow_testing.cmd_record_failure(argparse.Namespace(
                    version="4.21.8", execute=True, message="boom"))
        mock_run.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["status"], "error")

    @mock.patch.object(prow_testing, "_pr_has_failure_record",
                       return_value=False)
    @mock.patch.object(prow_testing, "_require_pr")
    @mock.patch.object(prow_testing.subprocess, "run")
    def test_posts_marker_comment(self, mock_run, mock_req, _has):
        mock_req.return_value = self.pr
        mock_run.return_value = mock.Mock(returncode=0)
        output = io.StringIO()
        with mock.patch("sys.stdout", output):
            prow_testing.cmd_record_failure(argparse.Namespace(
                version="4.21.8", execute=True, message="boom"))
        cmd = mock_run.call_args[0][0]
        self.assertEqual(cmd[0], "gh")
        body = cmd[cmd.index("--body") + 1]
        self.assertTrue(body.startswith(prow.FAILURE_MARKER))
        self.assertIn("boom", body)
        self.assertEqual(json.loads(output.getvalue())["status"],
                         "recorded")

    @mock.patch.object(prow_testing, "_pr_has_failure_record",
                       return_value=True)
    @mock.patch.object(prow_testing, "_require_pr")
    @mock.patch.object(prow_testing.subprocess, "run")
    def test_existing_marker_is_idempotent(self, mock_run, mock_req, _has):
        mock_req.return_value = self.pr
        output = io.StringIO()
        with mock.patch("sys.stdout", output):
            prow_testing.cmd_record_failure(argparse.Namespace(
                version="4.21.8", execute=True, message="boom"))
        mock_run.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["status"], "exists")

    @mock.patch.object(prow_testing, "_pr_has_failure_record",
                       return_value=False)
    @mock.patch.object(prow_testing, "_require_pr")
    @mock.patch.object(prow_testing.subprocess, "run")
    def test_plan_mode_does_not_post(self, mock_run, mock_req, _has):
        mock_req.return_value = self.pr
        output = io.StringIO()
        with mock.patch("sys.stdout", output):
            prow_testing.cmd_record_failure(argparse.Namespace(
                version="4.21.8", execute=False, message="boom"))
        mock_run.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["status"], "plan")


class TestAuthChecks(unittest.TestCase):
    def _auth(self, binary, env=None, missing=False, returncode=0, timeout=False):
        credentials = {"AWS_PROFILE": "mock-profile"} if env is None else env
        with mock.patch.dict(os.environ, credentials, clear=True), \
             mock.patch.object(prow_testing.shutil, "which",
                               return_value=None if missing else "/mock/bin/tool") as lookup, \
             mock.patch.object(prow_testing.subprocess, "run", return_value=mock.Mock(
                 returncode=returncode, stdout=_AUTH_DIAGNOSTICS, stderr=_AUTH_DIAGNOSTICS,
             )) as run:
            if timeout:
                run.side_effect = subprocess.TimeoutExpired(
                    _AUTH_COMMANDS[binary], 30, output=_AUTH_DIAGNOSTICS,
                    stderr=_AUTH_DIAGNOSTICS,
                )
            result = getattr(prow_testing, f"_check_{binary}_auth")()
        self.assertEqual(result["check"], f"{binary}_auth")
        if run.called:
            run.assert_called_once_with(
                _AUTH_COMMANDS[binary], capture_output=True, text=True, timeout=30,
            )
        return result, lookup, run

    def _preflight(self, binary, timeout):
        def run(command, **kwargs):
            if command[0] == binary and timeout:
                raise subprocess.TimeoutExpired(
                    command, 30, output=_AUTH_DIAGNOSTICS, stderr=_AUTH_DIAGNOSTICS,
                )
            return mock.Mock(returncode=1 if command[0] == binary else 0,
                             stdout=_AUTH_DIAGNOSTICS, stderr=_AUTH_DIAGNOSTICS)

        output = io.StringIO()
        exit_code = 0
        with mock.patch.dict(os.environ, {"AWS_PROFILE": "mock-profile"}, clear=True), \
             mock.patch.object(prow_testing.shutil, "which", return_value="/mock/bin/tool"), \
             mock.patch.object(prow_testing.subprocess, "run", side_effect=run), \
             mock.patch.object(prow_testing, "_check_s3_rpms", return_value={
                 "check": "s3_rpms", "status": "PASS", "reason": "mock RPMs present",
             }) as cache_check, \
             mock.patch("sys.stdout", output):
            try:
                prow_testing.cmd_preflight(argparse.Namespace(version="4.22.1"))
            except SystemExit as error:
                exit_code = error.code
        result = json.loads(output.getvalue())
        self.assertEqual((result["action"], result["version"]), ("preflight", "4.22.1"))
        self.assertEqual(result["status"], "warn" if binary == "gsutil" else "fail")
        self.assertEqual(exit_code, 0 if binary == "gsutil" else 1)
        expected = {f"{name}_auth": "PASS" for name in _AUTH_COMMANDS}
        expected.update(s3_rpms="PASS")
        expected[f"{binary}_auth"] = "WARN" if binary == "gsutil" else "FAIL"
        if binary == "aws":
            expected["s3_rpms"] = "SKIP"
            cache_check.assert_not_called()
        else:
            cache_check.assert_called_once()
        self.assertEqual({check["check"]: check["status"] for check in result["checks"]}, expected)
        return output.getvalue()

    def test_auth_successes(self):
        cases = [(binary, None) for binary in _AUTH_COMMANDS]
        cases.append(("aws", {"AWS_ACCESS_KEY_ID": "mock-access-key",
                              "AWS_SECRET_ACCESS_KEY": "mock-secret-key"}))
        for binary, env in cases:
            with self.subTest(binary=binary, credentials=env):
                result, lookup, run = self._auth(binary, env=env)
                self.assertEqual(result["status"], "PASS")
                lookup.assert_called_once_with(binary)
                run.assert_called_once()

    def test_aws_uses_cli_provider_chain_without_environment_credentials(self):
        for env in ({}, {"AWS_SHARED_CREDENTIALS_FILE": "/example/credentials"},
                    {"AWS_CONFIG_FILE": "/example/config"}):
            with self.subTest(environment=env):
                result, lookup, run = self._auth("aws", env=env)
                self.assertEqual(result["status"], "PASS")
                lookup.assert_called_once_with("aws")
                run.assert_called_once()

    def test_aws_cli_reports_missing_or_invalid_credentials(self):
        result, _, run = self._auth("aws", env={}, returncode=255)
        self.assertEqual(result["status"], "FAIL")
        self.assertIn("AWS authentication check failed", result["reason"])
        run.assert_called_once()

    def test_missing_binaries(self):
        for binary in _AUTH_COMMANDS:
            with self.subTest(binary=binary):
                result, lookup, run = self._auth(binary, missing=True)
                self.assertEqual(result["status"], "WARN" if binary == "gsutil" else "FAIL")
                self.assertIn("not found", result["reason"])
                lookup.assert_called_once_with(binary)
                run.assert_not_called()

    def test_profile_with_access_key_without_secret_fails(self):
        result, _, run = self._auth("aws", env={
            "AWS_PROFILE": "mock-profile", "AWS_ACCESS_KEY_ID": "mock-access-key",
        }, returncode=255)
        self.assertEqual(result["status"], "FAIL")
        run.assert_called_once()

    def test_profile_with_secret_without_access_key_passes(self):
        result, _, run = self._auth("aws", env={
            "AWS_PROFILE": "mock-profile", "AWS_SECRET_ACCESS_KEY": "mock-secret-key",
        })
        self.assertEqual(result["status"], "PASS")
        run.assert_called_once()

    def test_auth_failures_do_not_expose_diagnostics(self):
        for binary in _AUTH_COMMANDS:
            for timeout in (False, True):
                with self.subTest(binary=binary, timeout=timeout):
                    result, _, run = self._auth(binary, returncode=1, timeout=timeout)
                    self.assertEqual(result["status"], "WARN" if binary == "gsutil" else "FAIL")
                    self.assertEqual(set(result), {"check", "status", "reason"})
                    self.assertIn("timed out after 30 seconds" if timeout else
                                  ("cannot authenticate" if binary == "gh" else
                                   "authentication check failed"), result["reason"])
                    run.assert_called_once()
                    emitted = json.dumps(result) + self._preflight(binary, timeout)
                    for sentinel in _AUTH_DIAGNOSTIC_SENTINELS:
                        self.assertNotIn(sentinel, emitted)


if __name__ == "__main__":
    unittest.main()
