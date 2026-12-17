#!/usr/bin/env bash
# Run a Prow release-testing action (release step 2).
set -euo pipefail

SCRIPTDIR="$(dirname "${BASH_SOURCE[0]}")"
REPOROOT="$(git rev-parse --show-toplevel)"
OUTPUT_DIR="${REPOROOT}/_output"
ENVDIR="${OUTPUT_DIR}/release_testing"

# Refresh the GitHub App installation token per invocation when the App
# credentials are mounted (Prow pods). The mint lives in
# lib/gh_app_token.sh — the single implementation, also sourced by the
# openshift/release zstream-executor step — with the rationale for
# per-invocation refresh documented there.
# The lib is linted on its own; SC1091's follow would need a path
# relative to the lint invocation's cwd, which we do not control.
# shellcheck source=/dev/null
source "${SCRIPTDIR}/lib/gh_app_token.sh"
if [[ -n "${GITHUB_APP_ID_PATH:-}" && -f "${GITHUB_APP_ID_PATH}" \
        && -n "${GITHUB_KEY_PATH:-}" && -f "${GITHUB_KEY_PATH}" ]] \
        && command -v gh-token >/dev/null 2>&1; then
    refresh_gh_app_token \
        || echo "WARNING: GitHub App token refresh failed; continuing with existing credentials" >&2
fi

if [[ ! -d "${ENVDIR}" ]]; then
    echo "Setting up required tools..." >&2
    mkdir -p "${OUTPUT_DIR}"
    python3 -m venv "${ENVDIR}"
fi

MARKER="${ENVDIR}/.deps-installed"
if [[ ! -f "${MARKER}" ]] || [[ "${SCRIPTDIR}/requirements.txt" -nt "${MARKER}" ]]; then
    "${ENVDIR}/bin/python3" -m pip install -q -r "${SCRIPTDIR}/requirements.txt" >&2
    touch "${MARKER}"
fi

"${ENVDIR}/bin/python3" "${SCRIPTDIR}/prow_testing.py" "$@"
