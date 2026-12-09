#!/usr/bin/env bash
# Run a Prow release-testing action (release step 2).
set -euo pipefail

SCRIPTDIR="$(dirname "${BASH_SOURCE[0]}")"
REPOROOT="$(git rev-parse --show-toplevel)"
OUTPUT_DIR="${REPOROOT}/_output"
ENVDIR="${OUTPUT_DIR}/release_testing"

# Refresh the GitHub App installation token per invocation when the App
# credentials are mounted (Prow pods). Installation tokens expire after
# one hour, and the executor polls for hours — the token minted at job
# start goes stale mid-run and every gh call fails as "Bad credentials".
# Minting per invocation keeps the token fresh. The pilot path is
# unaffected: without the mounted credentials (or without gh-token) the
# ambient gh authentication is used as-is.
# Every request is bounded: this runs on each invocation, including the
# executor's 20-minute status polls, so an unbounded curl would stall
# the whole pipeline on a hung connection. The call site's "|| warn"
# suppresses errexit inside this function, so each step reports failure
# explicitly and GH_TOKEN is exported only after all of them succeed.
_GH_CURL=(curl -sS --fail --connect-timeout 10 --max-time 30)

refresh_gh_app_token() {
    local app_id jwt install_id token
    app_id="$(<"${GITHUB_APP_ID_PATH}")" || return 1
    [[ -n "${app_id}" ]] || return 1
    jwt="$(gh-token generate --app-id "${app_id}" \
        --key "${GITHUB_KEY_PATH}" --jwt --token-only)" || return 1
    [[ -n "${jwt}" ]] || return 1
    install_id="$("${_GH_CURL[@]}" \
        -H "Authorization: Bearer ${jwt}" \
        -H "Accept: application/vnd.github+json" \
        "https://api.github.com/repos/openshift/microshift/installation" \
        | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')" \
        || return 1
    [[ -n "${install_id}" ]] || return 1
    token="$("${_GH_CURL[@]}" -X POST \
        -H "Authorization: Bearer ${jwt}" \
        -H "Accept: application/vnd.github+json" \
        "https://api.github.com/app/installations/${install_id}/access_tokens" \
        | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')" \
        || return 1
    if [[ -z "${token}" || "${token}" == "None" ]]; then
        return 1
    fi
    export GH_TOKEN="${token}"
}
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
