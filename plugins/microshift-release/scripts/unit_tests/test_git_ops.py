"""Unit tests for git_ops pure helpers (bot vs fork PR-head selection)."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib.git_ops import _sanitize, pr_head_arg  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
