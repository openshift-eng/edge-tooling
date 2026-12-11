"""Tests for load_policy.py — the innovation-labeling policy loader.

The policy markdown is fetched straight from GitHub via the ``gh`` CLI (no
local checkout); an injected command runner keeps these tests hermetic (no
subprocess, no network). The reviewed policy text is NEVER copied into the
code — these tests use a minimal structural stub, and the loader rejects any
document missing the reviewed sections.
"""

import base64
import json
import subprocess
import sys
import unittest

sys.path.insert(0, __file__.rsplit("/", 2)[0])

import load_policy  # noqa: E402

POLICY_STUB = """# Labeling Innovation Work

## Scope

One label per project: OCPEDGE:Innovation and USHIFT:Innovation.

## What qualifies

Innovation means doing something fundamentally different.

## What does not qualify

## Evidence

## Examples
"""


def contents_payload(text: str, sha: str = "a" * 40) -> str:
    return json.dumps({
        "content": base64.b64encode(text.encode()).decode(),
        "encoding": "base64",
        "sha": sha,
        "path": load_policy.DEFAULT_POLICY_PATH,
    })


class FakeRunner:
    def __init__(self, stdout="", fail=False):
        self.stdout = stdout
        self.fail = fail
        self.commands = []

    def __call__(self, command):
        self.commands.append(command)
        if self.fail:
            raise subprocess.CalledProcessError(1, "gh", stderr=b"HTTP 404: Not Found")
        return self.stdout


class LoadPolicyTests(unittest.TestCase):
    def test_happy_path(self):
        runner = FakeRunner(stdout=contents_payload(POLICY_STUB, sha="b" * 40))
        policy = load_policy.load_policy(command_runner=runner)
        self.assertEqual(policy.text, POLICY_STUB)
        self.assertEqual(policy.sha, "b" * 40)
        self.assertIn("innovation-labeling.md", policy.version)
        self.assertIn("blob bbbbbbbbbbbb", policy.version)

    def test_pins_ref_in_gh_call(self):
        runner = FakeRunner(stdout=contents_payload(POLICY_STUB))
        load_policy.load_policy(ref="policies/v1", command_runner=runner)
        self.assertIn("ref=policies/v1", runner.commands[0])
        self.assertIn("-f", runner.commands[0])
        self.assertIn("repos/openshift-eng/edge-context/contents/procedures/innovation-labeling.md",
                      runner.commands[0])

    def test_gh_failure_raises(self):
        runner = FakeRunner(fail=True)
        with self.assertRaises(load_policy.PolicyFetchError) as ctx:
            load_policy.load_policy(command_runner=runner)
        self.assertIn("check gh auth", str(ctx.exception))

    def test_wrong_document_rejected(self):
        runner = FakeRunner(stdout=contents_payload("# Sound and fury\n\nNo sections here."))
        with self.assertRaises(load_policy.PolicyFetchError) as ctx:
            load_policy.load_policy(command_runner=runner)
        self.assertIn("missing the", str(ctx.exception))
        self.assertIn("not the reviewed innovation-labeling document", str(ctx.exception))

    def test_empty_document_rejected(self):
        runner = FakeRunner(stdout=contents_payload("  \n"))
        with self.assertRaises(load_policy.PolicyFetchError):
            load_policy.load_policy(command_runner=runner)

    def test_non_json_output_rejected(self):
        runner = FakeRunner(stdout="not json at all")
        with self.assertRaises(load_policy.PolicyFetchError):
            load_policy.load_policy(command_runner=runner)

    def test_bad_encoding_rejected(self):
        runner = FakeRunner(stdout=json.dumps({"content": "!!!not-base64!!!",
                                               "encoding": "base64"}))
        with self.assertRaises(load_policy.PolicyFetchError):
            load_policy.load_policy(command_runner=runner)


if __name__ == "__main__":
    unittest.main()
