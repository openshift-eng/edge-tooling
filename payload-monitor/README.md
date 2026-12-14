# Edge OCP Payload Monitor

Automated monitoring tool for OpenShift nightly payload health across edge topologies (SNO, TNA, TNF). Fetches data from the amd64 release controller, Sippy Component Readiness, and Prow CI to produce an interactive HTML dashboard with suggested JIRA bug links for untracked failures.

## Quick Start

```bash
# Install dependencies
pip install -r requirements.txt

# Run with defaults (monitors versions 4.18 through 5.1)
python -m payload_monitor

# Run and open report in browser
python -m payload_monitor --open

# Override versions
python -m payload_monitor --versions 4.18,4.19,4.20,4.21,4.22,4.23

# Analyze last 2 payloads per stream (faster)
python -m payload_monitor --payloads 2

# Patch AI analysis into an existing HTML report (the HTML file must already exist)
python -m payload_monitor --merge-analysis reports/analysis-2026-03-25.json --output reports/report-2026-03-25.html
```

## What It Does

1. **Fetches nightly payloads** from the [amd64 release controller](https://amd64.ocp.releases.ci.openshift.org) for OCP nightly streams (4.18 through 5.1 by default, overridable with `--versions`)
2. **Filters for edge topology jobs** (SNO, TNA, TNF) in blocking and informing job results
3. **Analyzes failures** by fetching Prow job logs and extracting failing test names and error signatures
4. **Queries Sippy** for job-level regressions (pass rate drops) across edge topologies
5. **Queries Component Readiness** for statistically significant regressions on edge topologies (SNO, TNF) vs HA
6. **Collects timing insights** (opt-in via `--with-timing`) for install/upgrade durations across SNO/TNA/TNF topologies
7. **Generates an HTML dashboard** with health summaries, failure details, regressions, timing insights, and suggested JIRA bug links

For a focused Component Readiness triage dump (counts, JIRA-linked triages, optional untriaged tests) without payload/Prow collection, use [ci-tooling/readiness-report](../ci-tooling/readiness-report/).

## Architecture

```text
                       +-------------------+
                       |   CLI / Skill     |
                       +--------+----------+
                                |
     +----------+----------+----+-----+----------+
     |          |          |          |          |
+----v-----+ +-v------+ +-v------+ +-v--------+ +v--------+
| Release  | | Sippy  | | Comp.  | | Timing   | | Prow    |
| Ctrl     | | Jobs   | | Ready. | | (opt-in) | | Collect.|
+----+-----+ +--------+ +--------+ +----+-----+ +----+----+
     |                                   |            |
     +---------------+------------------+-------------+
                      |
             +--------v----------+
             |    Analyzer       |
             | (recurring fails, |
             |  unstable jobs,   |
             |  cross-topology,  |
             |  bug suggestions) |
             +--------+----------+
                      |
             +--------v----------+
             |  HTML Dashboard   |
             +-------------------+
```

### Usage

**Standalone CLI**: Run `python -m payload_monitor` to collect data and generate an HTML dashboard.

**Claude Code skill**: Run `/edge-ocp-ci:generate-dashboard` to also get AI-powered root cause analysis for blocking job failures and the worst five Sippy job-health findings, using marketplace CI skills from [ai-helpers](https://github.com/openshift-eng/ai-helpers).

### Performance and Token Efficiency

- **Parallel data collection**: All data sources are queried concurrently using `ThreadPoolExecutor`:
  - Release Controller, Sippy, and Component Readiness APIs run in parallel (`__main__.py`)
  - Per-stream payload tag detail fetches run concurrently within each stream (`collectors/release_controller.py`)
  - Prow artifact enrichment (junit XML downloads) runs across failing jobs in parallel (`collectors/prow.py`)
- **Shared HTTP sessions**: All collectors reuse persistent `requests.Session` instances with automatic retry (3 attempts) and exponential backoff for transient failures (429, 5xx).
- **No JSON round-trip for AI analysis**: AI analysis is patched directly into the existing HTML report instead of serializing/deserializing the full report data through JSON. The `--json` export preserves all enrichment data (failure counts, escalation risks, cross-topology correlations, thresholds) for external consumption.
- **Minimal AI input**: Blocking job data is emitted to stdout via structured markers (`BLOCKING_JOBS_START`/`BLOCKING_JOBS_END`) — Claude reads only job names and Prow URLs, never the full report data. The exact five Sippy findings and known failing runs are exported to `<report-stem>.ai-targets.json`. AI analyzes blocking failures and every selected Sippy job, reusing overlapping Prow investigations; other informing jobs retain a lightweight Claude suggestion.
- **Multi-agent parallelism**: Blocking investigations run in parallel, followed by independent Sippy job-health analyses that reuse their evidence.

## Configuration

Configuration is hardcoded in `payload_monitor/config.py`. The defaults are:

| Setting | Default | Override |
|---------|---------|----------|
| Versions | 4.18, 4.19, 4.20, 4.21, 4.22, 4.23, 5.0, 5.1 | `--versions` CLI flag |
| Payloads per stream | 5 | `--payloads` CLI flag (1-10) |
| JIRA project | OCPBUGS | — |
| Report directory | `./reports` | `--output` CLI flag |
| Recurring threshold | 2 payloads | — |
| Persistent threshold | 3 payloads | — |
| Escalation threshold | 3 consecutive | — |

## CLI Reference

```text
Usage: python -m payload_monitor [OPTIONS]

Options:
  --versions TEXT      Override versions, comma-separated (e.g., "4.18,4.19")
  --payloads N         Number of payloads per stream (1-10, default 5)
  --output PATH        Output HTML file path (default: reports/report-YYYY-MM-DD.html)
  --from-json PATH     Regenerate HTML from a JSON file (skips data collection)
  --json               Also export full report data as JSON
  --merge-analysis PATH  Patch analysis JSON into an existing HTML report (or into --from-json data)
  --open               Open report in browser after generation
  --skip-prow          Skip Prow artifact fetching (faster, less detail)
  --skip-sippy         Skip Sippy regression check
  --with-timing        Include install/upgrade timing insights (disabled by default)
  --verbose            Enable verbose logging
  --help               Show this message and exit
```

## Data Sources

| Source | API | Auth | Purpose |
|--------|-----|------|---------|
| [Release Controller](https://amd64.ocp.releases.ci.openshift.org) | `/api/v1/releasestream/*/tags` | None | Payload status, blocking/informing job results |
| [Sippy](https://sippy.dptools.openshift.org) | `/api/jobs` | None | Job pass rates, regressions |
| [Sippy Component Readiness](https://sippy.dptools.openshift.org/sippy-ng/component_readiness/main) | `/api/component_readiness` | None | HA vs edge topology (SNO, TNF) regression detection |
| [Prow](https://prow.ci.openshift.org) | GCS artifacts via `gsutil` | Google Cloud SDK | Job logs, junit XMLs, failing test details |

## Topology Job Patterns

Jobs are classified by topology based on name patterns (case-insensitive matching):

- **SNO** (Single Node OpenShift): `sno`, `single-node`, `metal-single-node`
- **TNA** (Two Node with Arbiter): `tna`, `arbiter`
- **TNF** (Two Node Fencing): `tnf`, `fencing`

Jobs containing `telco` in the name are excluded from all topologies to avoid false matches.

These patterns are defined in `payload_monitor/config.py`.

## Dashboard Features

The generated HTML report is a single self-contained file (no external dependencies) with:

- **Health overview**: Per-version status badges, blocking/informing counts, topology badges, trend indicators, and payload acceptance timeline
- **Findings summary**: Blocking and informing payload failures stay separate from historical Sippy job health. Shows the worst five qualifying job/release pairs: relative pass-rate drop greater than 50% or current pass rate below 50%, even if flat or improving, with at least three current runs. Ranked by lowest current rate, then largest relative drop. Selection badges, a legend, and cross-references to overlapping blocking jobs explain each finding.
- **Failing edge jobs**: Blocking and informing job failures across SNO/TNA/TNF topologies with a sortable, filterable grid
- **Failure analysis**: Error messages, failing tests, and AI root cause analysis (when enriched via Claude skill), including AI analysis inside the matching Sippy Job Health Status row even when no blocking jobs fail
- **Sippy job health**: Edge jobs with negative net improvement or current pass rate below 50%, with links and copyable `/ci:ask-sippy` commands. **Relative change** is `(current - previous) / previous * 100`, and is unavailable when the previous rate is zero. Summary cards share the nightly payload failure style; AI-analyzed Sippy jobs expand directly inside their Job Health Status row, using the same layout as nightly payload failures. Jobs without AI analysis remain non-expandable.
- **Component Readiness**: HA vs edge topology (SNO, TNF) regressions detected by Fisher's exact test, with comparison filter and **Action** column for triage commands
- **Timing insights** (opt-in): Install/upgrade duration stats, variant breakdowns, and phase duration trends per topology
- **Suggested bugs**: Pre-filled JIRA bug-creation links for failing edge jobs, deduplicated by job name across payloads and versions

Each collection run also writes `<report-stem>.sippy-summary.json` beside the HTML
report. The release repository passes this compact file to its Slack step to show
the count of distinct jobs with a relative pass-rate drop greater than 50% for
each release (at least three current runs). These counts include all qualifying
jobs, not just the five displayed in Findings Summary. Zero means no severe drops;
`null` means Sippy was unavailable or skipped. Flat or improving low-pass-rate jobs
appear in the dashboard but do not count as severe drops in Slack.

### Release Controller coverage gaps

A payload whose job results cannot be fetched, for example after repeated server
errors, is kept with its Accepted or Rejected status but is not counted as passing.
Fresh runs list the gap under **Data collection errors**. Every dashboard, including
one regenerated with `--from-json`, shows a coverage warning in place of the
all-passing message and marks the release **Unavailable** when no payloads or no
job results were collected. A release where some payloads lack job results shows
**Incomplete** unless the collected results contain edge failures, which keep the
**Critical** or **Warning** status. A payload whose results contain no matching
edge jobs is complete data and stays **Healthy**. With `--json`, each payload
records `job_data_available`; files without that field load as available.
Unstable-job streaks skip payloads without job results.

When coverage is incomplete, fresh runs also print a section after the job
sections on stdout, one line per payload without job results. An empty payload
tag means no payload data was collected for that release. The section is omitted
when coverage is complete, so existing consumers of the `BLOCKING` and `INFORMING`
lines are unaffected.

```text
UNAVAILABLE_PAYLOADS_START
UNAVAILABLE|<version>|<payload_tag>
UNAVAILABLE_PAYLOADS_END
```

### Failure Intelligence

The analyzer automatically detects patterns across payloads to surface high-priority issues:

- **Recurring failures** (2+ payloads): Jobs that fail in multiple payloads are badged as "Recurring (Nx)" — likely not flakes
- **Persistent failures** (3+ payloads): Jobs failing across 3 or more payloads are badged as "Persistent (Nx)" and highlighted in the findings summary
- **Unstable jobs**: Informing jobs with 3+ **consecutive** recent failures are flagged as "Unstable" — these are consistently failing and need attention
- **Cross-topology correlation**: When the same base job fails across multiple topologies (e.g., SNO and TNA), each failure shows an "Also in: [topology]" hint to surface shared platform issues
- **Inline bug suggestions**: Failing jobs worth filing — blocking, persistent, or flagged as escalation risks — show a "Create Bug in JIRA" button in their detail section with a pre-filled title and description
- **Non-fatal analysis**: If the analyzer or any enrichment step fails, the report is still generated with the data collected so far — errors are logged and surfaced in the dashboard rather than aborting the entire run
- **No dead ends**: Every finding in the dashboard has a clear next step — a JIRA link, a copyable Claude command, a triage URL, or a bug creation button

## Development

```bash
# Install dependencies
pip install -r requirements.txt

# Run with verbose output
python -m payload_monitor --verbose
```

### Running Tests

Tests use [pytest](https://docs.pytest.org/) and live in the `tests/` directory. All external HTTP calls are mocked, so no network access or credentials are needed.

```bash
# Install test dependencies
pip install pytest

# Run all tests
python -m pytest tests/

# Run with verbose output
python -m pytest tests/ -v

# Run a specific test file
python -m pytest tests/test_models.py
```
