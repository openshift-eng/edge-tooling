#!/usr/bin/env python3
"""Load the innovation-labeling policy from the edge-context repository.

The reviewed policy lives in ``openshift-eng/edge-context`` at
``procedures/innovation-labeling.md`` — the source opened by edge-context PR
#123. This module never hardcodes the eligibility definition: it fetches the
document straight from GitHub via the ``gh`` CLI (no local checkout) and hands
the markdown to the caller, together with the exact version (ref + sha + path)
so every scan run can record which policy revision produced its verdicts.

The ``gh`` command runner is injected, so loading is unit-tested against
canned GitHub contents payloads with no subprocess or network (see
``tests/test_load_policy.py``).

Run standalone to print the policy with a version header:

    python3 load_policy.py [--repo owner/name] [--ref <branch|tag|sha>] [--path <path>]
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import subprocess
import sys
from dataclasses import dataclass
from typing import Callable, List, Optional

DEFAULT_POLICY_REPO = "openshift-eng/edge-context"
# Default branch; pin --ref to the PR #123 branch when reviewing unmerged changes.
DEFAULT_POLICY_REF = "main"
DEFAULT_POLICY_PATH = "procedures/innovation-labeling.md"

# Minimal structural validation — the policy is prose for the agent to apply,
# but a wildly wrong document must fail loudly, not silently redefine the rules.
_REQUIRED_SECTIONS = ("Scope", "What qualifies", "Evidence", "Examples")


class PolicyFetchError(Exception):
    """Raised when the policy cannot be read or looks like the wrong document."""


@dataclass(frozen=True)
class Policy:
    """The innovation-labeling policy and the exact version it was read from."""

    text: str
    repo: str
    ref: str
    path: str
    sha: str  # git blob sha of the fetched file (from the GitHub contents payload)

    @property
    def version(self) -> str:
        """Human-readable version stamp for scan reports."""
        return f"{self.repo}@{self.ref} {self.path} (blob {self.sha[:12]})"


def _build_default_runner() -> Callable[[List[str]], str]:
    def run(command: List[str]) -> str:
        completed = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True
        )
        return completed.stdout.decode("utf-8", errors="replace")

    return run


def validate_policy_text(text: str) -> None:
    """Reject documents that are clearly not the innovation-labeling policy.

    Only structural markers are checked — the criteria themselves come from
    the document, never from this module.
    """
    for section in _REQUIRED_SECTIONS:
        if section not in text:
            raise PolicyFetchError(
                f"Fetched policy is missing the '{section}' section — "
                f"not the reviewed innovation-labeling document "
                f"({DEFAULT_POLICY_PATH} in {DEFAULT_POLICY_REPO}, edge-context PR #123)."
            )


def load_policy(
    repo: str = DEFAULT_POLICY_REPO,
    ref: str = DEFAULT_POLICY_REF,
    path: str = DEFAULT_POLICY_PATH,
    command_runner: Optional[Callable[[List[str]], str]] = None,
) -> Policy:
    """Fetch and validate the innovation-labeling policy.

    Any ``gh`` failure — missing auth, no read access, a 404, a network error —
    surfaces as :class:`PolicyFetchError`; the caller must stop, not fall back
    to a guessed eligibility definition.
    """
    run = command_runner or _build_default_runner()
    api_path = f"repos/{repo}/contents/{path}"
    command = ["gh", "api", "--method", "GET", api_path]
    if ref:
        command += ["-f", f"ref={ref}"]
    try:
        payload = json.loads(run(command))
    except subprocess.CalledProcessError as exc:
        raise PolicyFetchError(
            f"gh api failed for {api_path} (ref {ref!r}) — check gh auth, "
            f"read access to {repo}, and the ref: "
            f"{getattr(exc, 'stderr', b'').decode('utf-8', errors='replace').strip() or exc}"
        ) from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise PolicyFetchError(f"gh api returned non-JSON output for {api_path}: {exc}") from exc

    if payload.get("encoding") != "base64" or "content" not in payload:
        raise PolicyFetchError(
            f"Unexpected GitHub contents payload for {api_path}: "
            f"encoding={payload.get('encoding')!r}"
        )
    try:
        text = base64.b64decode(payload["content"]).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise PolicyFetchError(f"Policy content is not valid base64/UTF-8: {exc}") from exc

    if not text.strip():
        raise PolicyFetchError(f"Policy document {path} in {repo}@{ref} is empty")

    validate_policy_text(text)
    return Policy(
        text=text,
        repo=repo,
        ref=ref,
        path=path,
        sha=str(payload.get("sha", "unknown")),
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=DEFAULT_POLICY_REPO)
    parser.add_argument("--ref", default=DEFAULT_POLICY_REF,
                        help="Pin to a reviewed branch/tag/sha (e.g. the edge-context PR #123 branch)")
    parser.add_argument("--path", default=DEFAULT_POLICY_PATH)
    args = parser.parse_args(argv)

    try:
        policy = load_policy(args.repo, args.ref, args.path)
    except PolicyFetchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"# policy version: {policy.version}")
    print(policy.text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
