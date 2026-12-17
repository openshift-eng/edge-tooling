---
name: edge-ocp-ci:generate-dashboard
description: "Generate an Edge OCP CI Monitor dashboard for OpenShift nightly payloads, with optional Chai investigations."
argument-hint: "[--versions X.Y,X.Y] [--payloads N] [--skip-prow] [--skip-sippy] [--with-timing]"
allowed-tools: Bash
user-invocable: true
---

# Generate an Edge OCP CI Monitor dashboard

Use this skill to collect nightly payload health, Sippy job health, and Component Readiness for SNO, TNA, and TNF.

## Workflow

### Locate the monitor

Find the `edge-ocp-ci-monitor/` directory in an `edge-tooling` checkout. Use the checkout containing the skill if it has `edge-ocp-ci-monitor/requirements.txt`. For a cached plugin installation, use the workspace's `edge-tooling` checkout. Set `TOOL_DIR` to the absolute path of the monitor directory.

Use Python 3.11 or newer. If the virtual environment is missing or the monitor fails its `--help` check because dependencies are missing, install them from the monitor directory.

```bash
cd "$TOOL_DIR" &&
  { test -x .venv/bin/python || python3 -m venv .venv; } &&
  .venv/bin/python -m pip install -r requirements.txt
```

Local Prow artifact collection requires the Google Cloud CLI or standalone `gsutil`. The user can pass `--skip-prow` to skip this step. Chai uses `CHAI_MCP_URL` and `CHAI_MCP_TOKEN` from the process environment. Keep the token out of command arguments and logs. If Chai is unavailable, the monitor generates a dashboard with the collected CI data and reports why analysis was unavailable.

### Usage

```bash
cd "$TOOL_DIR" &&
  .venv/bin/python -m edge_ocp_ci_monitor
```

Use the command as shown when `$ARGUMENTS` is empty. Otherwise, parse the provided options and append them as individual shell arguments.

- `--versions X.Y,X.Y` selects releases.
- `--payloads N` fetches 1–10 payloads per stream. The default is 5.
- `--skip-prow` skips local Prow artifact collection.
- `--skip-sippy` skips Sippy job health and Component Readiness.
- `--with-timing` collects install and upgrade timing.

Run the Bash command in the background when needed and wait for it to finish. Chai investigations can take up to about 90 minutes plus data collection and report writes. The monitor writes an initial dashboard before analysis finishes.

### Report the result

Check the exit status and the final `Report:` and `Chai analysis:` log lines. Link to the actual HTML path printed by the monitor, since it may have a timestamp to avoid overwriting an earlier dashboard. Include the analysis status and any reported reason for partial or unavailable analysis. If the command fails, report the error and mention a partial dashboard only if the emitted file exists.

See the [Edge OCP CI Monitor README](../../../../edge-ocp-ci-monitor/README.md) for dashboard details and troubleshooting.
