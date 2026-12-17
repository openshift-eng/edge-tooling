# edge-ocp-ci

Run Edge OCP CI Monitor from Claude Code to generate an HTML dashboard for OpenShift nightly payloads across SNO, TNA, and TNF. The dashboard includes Sippy job health, Component Readiness comparisons, and optional timing insights. With Chai configured, the monitor adds investigations and Jira drafts.

## Installation

```text
/plugin marketplace add openshift-eng/edge-tooling
/plugin install edge-ocp-ci
```

## Skills

| Skill | Description |
|---|---|
| `/edge-ocp-ci:generate-dashboard` | Generate a dashboard with optional Chai investigations of blocking failures and up to five Sippy findings |

## Usage

```text
# Run with defaults (all configured versions)
/edge-ocp-ci:generate-dashboard

# Override versions
/edge-ocp-ci:generate-dashboard --versions 4.19,4.20

# Skip slow collectors
/edge-ocp-ci:generate-dashboard --skip-prow --skip-sippy

# Include timing insights
/edge-ocp-ci:generate-dashboard --with-timing
```

## Requirements

- An `edge-tooling` checkout and Python 3.11 or newer
- Google Cloud CLI (or standalone `gsutil`) for local Prow artifact collection. Use `--skip-prow` to skip this step.
- `CHAI_MCP_URL` and `CHAI_MCP_TOKEN` in the environment for Chai investigations. The monitor still generates the dashboard with collected CI data when Chai is unavailable.

## Documentation

For setup, command-line options, and report details, see [Edge OCP CI Monitor](../../edge-ocp-ci-monitor/README.md). For a compact Component Readiness triage report, see [Readiness Report](../../ci-tooling/readiness-report/README.md).

## Author

vimauro
