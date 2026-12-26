# LVMS CI Plugin

Claude Code plugin for LVMS (Logical Volume Manager Storage) CI triage and automation.

## CI Doctor Pipeline

The full CI doctor pipeline is driven by `run-doctor.py`, which runs the
`prepare → analyze → bugs → finalize` stages for the `lvm-operator` component.
The `analyze` stage requires an AI harness and model: `--harness`
selects `claude` (Claude Code CLI) or `opencode` (OpenCode CLI), and
`--model` names the model in the harness's own format. Both flags are required
only when running `analyze`; deterministic-only stages need neither. Analyzer
output is validated in Python against the RCA schema; invalid output is corrected by
resuming the same session with the validation errors (up to 3 retries within
the stage timeout) and only validated output is saved.

When the report is generated in a Prow job, its header shows an **Open full
report** link to that run's report artifact, `report-lvm-operator-ci-doctor.html`,
in the CI artifact browser (gcsweb). Spyglass shows the report inline in a
sandboxed frame; the link opens the same report as a page of its own in a new
tab. To keep a local copy, right-click the link and choose **Save Link As**, or
save the opened page; the saved file opens directly in a browser. Browsers may
keep the Spyglass sandbox for tabs opened from it, which blocks the report's
JSON and CSV export there; to export, use the saved copy or paste the link
address into a new tab. Reports generated outside Prow have no link.

The Claude harness requires Claude Code **2.1.277 or newer** (CI-verified with
2.1.330). The runner checks the installed version before launching analyzers;
session initialization events are checked too. Supported versions report
cumulative session cost estimates, including resumed correction attempts.
Reused results are excluded from analyzer cost coverage and averages.

Analyzer tool permissions are not an OS sandbox: shell commands run with the
host user's authority in both harnesses. Denying editing tools alone does not
make the filesystem read-only.

Cost estimates appear as `N/A (cost unavailable)` when pricing or usage is
missing; a zero provider estimate with nonzero token usage is not assumed free.
Mixed priced/unpriced runs show a partial known subtotal, and session durations
are retained regardless of cost availability.
In `cost-summary.json`, unavailable estimates are `null`; `cost_status` is
`reported`, `unavailable`, or `partial`. Partial amounts are known subtotals,
not complete totals.

```bash
python3 plugins/lvms-ci/scripts/run-doctor.py \
    --harness claude --model claude-opus-4-6 \
    --releases main --workdir /tmp/workdir
```

When using the `opencode` harness, pass a `provider/model` id (for example
`anthropic/claude-opus-4-6`) and prefer a lower `--parallel` value (for example
4–8): each analyzer session starts its own standalone OpenCode server.

### Bug correlation

The `bugs` stage runs `search-bugs.py --component lvm-operator --pipeline`
(deterministic Jira search + categorization — no LLM). It searches OCPBUGS under
the "Logical Volume Manager Storage" component for existing duplicates and closed
bugs that share the failure context, then populates the HTML report's Bugs tab.
A closed match must name the failure's distinctive terms in its summary or
description (version numbers do not count) and is reported as possibly related
with the matched terms, because Jira cannot show whether its fix was in the
tested build. Closed bugs read from bug-matches files written before this check
(for example, artifacts from an earlier run) were not context-verified; they
show "match evidence unavailable" and must not be treated as verified matches.
Bugs are filed manually via the prefilled "Create Bug in JIRA" buttons in the
report (label `lvms-ci-ai-generated`).

Requires `JIRA_USERNAME` and `JIRA_API_TOKEN` environment variables (Jira REST
API credentials); without them the `bugs` stage fails.

## Skills

| Skill | Description |
|-------|-------------|
| `lvms-ci:prow-job` | Analyze a single Prow job and produce a structured error report |

## Usage

```bash
# Analyze a single job
/lvms-ci:prow-job <prow-job-url-or-artifacts-dir>
```

## Architecture

This plugin reuses shared CI doctor scripts from `plugins/shared/scripts/` via
symlinks. The shared scripts are parameterized with `--component lvm-operator`
to filter for LVMS-specific Prow jobs.

## Prerequisites

- `gsutil` CLI for GCS access (uses anonymous access on public buckets)
- Internet access to fetch job data from Prow/GCS
- Bash shell, Python 3
- `JIRA_USERNAME` and `JIRA_API_TOKEN` environment variables (Jira REST API credentials for the `bugs` stage)
