# microshift-ci

Analyze MicroShift CI failures, produce HTML reports, and draft JIRA bug suggestions.

## Installation

```text
/plugin marketplace add openshift-eng/edge-tooling
/plugin install microshift-ci
```

## CI Doctor Pipeline

The full CI doctor pipeline is driven by `run-doctor.py` — a deterministic Python
script that orchestrates all stages (prepare, graphs, analyze, bugs, finalize).
LLM agents are used only for per-job root cause analysis.

Periodic jobs matched by a rule in `plugins/shared/scripts/hidden_jobs.py` are
hidden in every release. Each rule names a literal job name prefix and the reason
for skipping analysis; for example, jobs whose names start with
`periodic-ci-openshift-operator-framework-olm` are defined in the
`openshift/operator-framework-olm` CI configuration, not MicroShift's. Hidden
jobs are not downloaded or analyzed, and they are not counted in job totals,
pass rates or health checks. The prepare stage keeps each one's job name, latest
Prow status, finish time and run link in `jobs/release-<release>-hidden.json`.
When a report has hidden jobs, it shows a **Show hidden jobs** checkbox,
unchecked by default, with its own hidden job count. Checking it lists the
hidden jobs and the reason for each, and changes no other figure in the report.

When the report is generated in a Prow job, its header shows an **Open full
report** link to that run's report artifact, `report-microshift-ci-doctor.html`,
in the CI artifact browser (gcsweb). Spyglass shows the report inline in a
sandboxed frame; the link opens the same report as a page of its own in a new
tab. To keep a local copy, right-click the link and choose **Save Link As**, or
save the opened page; the saved file opens directly in a browser. Browsers may
keep the Spyglass sandbox for tabs opened from it, which blocks the report's
JSON and CSV export there; to export, use the saved copy or paste the link
address into a new tab. Reports generated outside Prow have no link.

The `analyze` stage runs through an AI harness selected with `--harness`:
`claude` (Claude Code CLI) or `opencode` (OpenCode CLI). `--model`
names the model in the harness's own format. Both flags are required only when
running `analyze`; deterministic-only stages need neither. Analyzer output is
validated in Python against the RCA schema; invalid output is corrected by
resuming the same session with the validation errors (up to 3 retries within
the stage timeout) and only validated output is saved.

The Claude harness requires Claude Code **2.1.277 or newer** (CI-verified with
2.1.330). The runner checks the installed version before launching analyzers;
session initialization events are checked too. Supported versions report
cumulative session cost estimates, including resumed correction attempts.
Reused results remain visible as jobs but are excluded from analyzer cost
coverage and averages. OpenCode transcripts record invocation boundaries so
recovered session durations exclude gaps between corrections.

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
python3 plugins/microshift-ci/scripts/run-doctor.py \
    --harness claude --model claude-opus-4-6 \
    --releases 4.19,4.20,4.21,4.22 --workdir /tmp/workdir

# Include pull request analysis
python3 plugins/microshift-ci/scripts/run-doctor.py \
    --harness claude --model claude-opus-4-6 \
    --releases 4.19,4.20,4.21,4.22 --workdir /tmp/workdir \
    --pull-requests --repo openshift/microshift

# Run specific stages only
python3 plugins/microshift-ci/scripts/run-doctor.py \
    --harness claude --model claude-opus-4-6 \
    --releases 4.22 --workdir /tmp/workdir --stages analyze,finalize
```

When using the `opencode` harness, pass a `provider/model` id (for example
`anthropic/claude-opus-4-6`) and prefer a lower `--parallel` value (for example
4–8): each analyzer session starts its own standalone OpenCode server. Sessions
run against a generated per-workdir agent definition under
`<WORKDIR>/opencode-project/`; no user or repository OpenCode configuration is
modified.

## Skills

| Skill | Description |
|---|---|
| `/microshift-ci:prow-job` | Root cause analysis of a single Prow job |
| `/microshift-ci:test-job` | Comprehensive job metadata and scenario results |
| `/microshift-ci:test-scenario` | Analyze individual test scenario results |
| `/microshift-ci:close-stale-bugs` | Close stale, unlinked, unassigned AI-generated bugs (dry-run by default) |
| `/microshift-ci:continue-session` | Download CI Doctor artifacts from a completed prow job |
| `/microshift-ci:fix-test-bugs` | Attempt to fix CI bugs by opening PRs in openshift/microshift (dry-run by default) |

## Usage

### Full pipeline

```bash
python3 plugins/microshift-ci/scripts/run-doctor.py \
    --harness claude --model claude-opus-4-6 \
    --releases 4.19,4.20,4.21,4.22 --workdir /tmp/workdir
```

### Single job analysis

```text
/microshift-ci:prow-job https://prow.ci.openshift.org/view/gs/test-platform-results/logs/<job-name>/<job-id>
```

Searches JIRA for pre-existing bugs matching CI failures and drafts ticket
suggestions for unmatched ones. The suggest/linked/skip decisions are written
to `<WORKDIR>/bugs/bug-search-<release>.txt` when one release is analyzed, or
to `<WORKDIR>/report-bug-search.txt` when several releases are analyzed. Bugs
are filed manually via the prefilled "Create Bug in JIRA" buttons in the HTML
report. Every failure has a button, even when bugs were matched or the failure
was categorized as `linked` or `skip`, so another bug can still be filed;
those failures also show their decision. A closed bug is listed only when its
summary or description names the failure's distinctive terms (version numbers
do not count); it is shown as possibly related, with the matched terms, and the
failure stays `suggest` because Jira cannot show whether the fix was in the
tested build. Closed bugs read from bug-matches files written before this check
(for example, artifacts from an earlier run) were not context-verified; they
show "match evidence unavailable" and must not be treated as verified matches.

## Requirements

- `gsutil` CLI (uses anonymous access on public GCS buckets)
- `gh` CLI (authenticated with access to openshift/microshift)
- Claude Code or OpenCode CLI (for the `analyze` stage, per `--harness`)
- `JIRA_USERNAME` and `JIRA_API_TOKEN` environment variables (Jira REST API credentials for bug correlation)
- Jira MCP server configured (only for `/microshift-ci:close-stale-bugs` `--close` mode)
- Python 3
- `pcp-export-pcp2json` (for PCP performance graphs)
- `matplotlib` Python package (for PCP graph plotting)
- **Category:** ci-cd

## Author

ggiguash
