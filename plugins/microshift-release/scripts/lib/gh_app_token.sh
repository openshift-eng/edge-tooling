#!/usr/bin/env bash
# GitHub App installation-token mint — the single implementation,
# shared by every consumer of GH_TOKEN in this pipeline.
#
# Consumers:
#   - run_ci-testing.sh sources this file and re-mints on each
#     invocation (the executor polls for hours and installation tokens
#     expire after one hour — the token minted at job start goes stale
#     mid-run and every gh call fails as "Bad credentials").
#   - The openshift/release zstream-executor step
#     (openshift-edge-tooling-microshift-release-zstream-executor-commands.sh)
#     sources this file from the installed edge-tooling repo and mints
#     once at job start as a fail-fast validation of the mounted
#     credentials, since without a token preflight blocks every
#     version. The mint logic itself lives only here.
#
# The pilot path is unaffected: without the mounted credentials (or
# without gh-token in PATH) the ambient gh authentication is used
# as-is. Every request is bounded — this runs on each invocation,
# including the executor's 20-minute status polls, so an unbounded curl
# would stall the whole pipeline on a hung connection. Call sites
# suppress errexit around this function ("|| warn" or "if ! ..."), so
# each step reports failure explicitly and GH_TOKEN is exported only
# after all of them succeed.
#
# Not executed on source: safe to source under `set -euo pipefail`.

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
