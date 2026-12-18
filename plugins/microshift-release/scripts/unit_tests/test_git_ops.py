"""Unit tests for git_ops pure helpers (bot vs fork PR-head selection)."""

import base64
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib.git_ops import (  # noqa: E402
    MICROSHIFT_REMOTE, _bot_push_env, _sanitize, gh_identity, pr_head_arg,
)
from lib.brew import _internal_proxies as _brew_proxies  # noqa: E402
from lib.artifacts import _internal_proxies as _artifacts_proxies  # noqa: E402


class TestInternalProxies(unittest.TestCase):
    """The squid-proxy pattern for reaching internal services from the
    build farm (brewweb, gitlab.cee) — opt-in via INTERNAL_HTTP_PROXY."""

    def test_no_env_means_no_proxy(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(_brew_proxies())
            self.assertIsNone(_artifacts_proxies())

    def test_empty_env_means_no_proxy(self):
        with patch.dict(os.environ, {"INTERNAL_HTTP_PROXY": "  "}):
            self.assertIsNone(_brew_proxies())

    def test_proxy_env_builds_proxy_dict(self):
        with patch.dict(os.environ,
                        {"INTERNAL_HTTP_PROXY":
                         "http://squid.corp.redhat.com:3128"}):
            expected = {"http": "http://squid.corp.redhat.com:3128",
                        "https": "http://squid.corp.redhat.com:3128"}
            self.assertEqual(_brew_proxies(), expected)
            self.assertEqual(_artifacts_proxies(), expected)


class TestGhIdentity(unittest.TestCase):
    @patch("lib.git_ops.subprocess.run")
    def test_user_token(self, mock_run):
        mock_run.return_value = MagicMock(returncode=0, stdout="knarra\n")
        self.assertEqual(gh_identity(), ("user", "knarra"))

    @patch("lib.git_ops.subprocess.run")
    def test_app_installation_is_bot(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=1,
            stderr="gh: Resource not accessible by integration (HTTP 403)\n")
        self.assertEqual(gh_identity(), ("bot", None))

    @patch("lib.git_ops.subprocess.run")
    def test_transient_failure_is_unknown_not_bot(self, mock_run):
        mock_run.return_value = MagicMock(
            returncode=1, stderr="gh: Connection refused\n")
        identity, detail = gh_identity()
        self.assertEqual(identity, "unknown")
        self.assertIn("Connection refused", detail)


class TestPushTargetIsCredentialFree(unittest.TestCase):
    def test_remote_url_has_no_userinfo(self):
        # The bot push target must stay a clean URL: the credential
        # travels in the GIT_CONFIG environment, never in the URL that
        # appears in process arguments, .git/config, or exceptions.
        self.assertTrue(MICROSHIFT_REMOTE.startswith("https://github.com/"))
        self.assertNotIn("@", MICROSHIFT_REMOTE)
        self.assertNotIn(":", MICROSHIFT_REMOTE.removeprefix("https://"))


class TestPrHeadArg(unittest.TestCase):
    def test_human_uses_fork(self):
        self.assertEqual(pr_head_arg("knarra", "release-testing-4.21.9"),
                         "knarra:release-testing-4.21.9")

    def test_bot_uses_same_repo_branch(self):
        # GitHub App installations have no user identity: the branch is
        # pushed to the repository itself, so --head is just the branch.
        self.assertEqual(pr_head_arg(None, "release-testing-4.21.9"),
                         "release-testing-4.21.9")


class TestSanitize(unittest.TestCase):
    def test_strips_embedded_token(self):
        out = _sanitize(
            "fatal: unable to access "
            "'https://x-access-token:SECRET@github.com/openshift/microshift.git/'",
            "SECRET",
        )
        self.assertNotIn("SECRET", out)
        self.assertIn("***", out)

    def test_no_token_present(self):
        self.assertEqual(_sanitize("plain output", "SECRET"), "plain output")

    def test_empty_token(self):
        self.assertEqual(_sanitize("https://x-access-token:X@github.com", ""),
                         "https://x-access-token:X@github.com")


class TestBotPushEnv(unittest.TestCase):
    def test_header_encodes_the_x_access_token_scheme(self):
        env = _bot_push_env("SECRET")
        self.assertEqual(env["GIT_CONFIG_COUNT"], "1")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "http.extraheader")
        decoded = base64.b64decode(
            env["GIT_CONFIG_VALUE_0"].split("basic ", 1)[1]).decode()
        self.assertEqual(decoded, "x-access-token:SECRET")

    def test_inherits_the_current_environment(self):
        env = _bot_push_env("SECRET")
        for key in ("PATH", "HOME"):
            self.assertEqual(env.get(key), os.environ.get(key))


if __name__ == "__main__":
    unittest.main()
