# Candidate Records

Curated RC/EC validation records for OpenShift edge topologies, one JSON
object per **release × topology × suite**. These are the team's *recorded
judgment* of a candidate payload's validation state — distinct from Prow
artifacts, which are raw job evidence. The Edge CI Monitor
(`openshift/edge-tooling/ci-monitor` step, [OCPEDGE-3357](https://redhat.atlassian.net/browse/OCPEDGE-3357))
reads these to report candidate status; it must not infer status from Prow
`finished.json` alone, because job state does not distinguish infra failures
from test failures and carries no triage.

**Scope: EC/RC payloads only.** Nightly payload health is *not* recorded
here — the monitor's existing dashboard flow already covers nightlies via
Prow and Sippy aggregation, and nightlies need no per-payload verdict.
Records exist because candidates are ship/no-ship decision points that
require a curated, stable, addressable judgment; nightly streams are not.
This keeps volume human-scale (a few dozen records per release cycle),
which is what makes PR-reviewed storage viable. A missing record for a
nightly payload means nothing; a missing record for a candidate means
"not yet validated."

## Path convention

```text
candidate-records/<release>/<topology>-<suite>.json
```

Example: `candidate-records/5.1.0-rc.2/tnf-degraded.json`

## Schema

| Field | Meaning |
|-------|---------|
| `schema_version` | Always `1` |
| `record_type` | `rc-validation` (EC types may follow) |
| `candidate.release` | e.g. `5.1.0-rc.2` |
| `candidate.payload` | The pinned release image the run tested |
| `candidate.architecture` | e.g. `x86_64` |
| `topology` | `sno`, `tna`, `tnf` |
| `suite` | The ci-operator target (Prow job suffix) |
| `outcome` | `passed`, `failed`, `no_result` (infra-only failure; zero tests executed) |
| `outcome_detail` | One-line human summary |
| `failures` | Failing test names, when `outcome` is `failed` |
| `triage` | `{status, tickets}` — `untracked` until linked |
| `blocking` | Whether this blocks the candidate: `yes`, `no`, `unknown` |
| `attempts[]` | Per-run evidence: build ID, launcher, timestamps, Prow URL |
| `related` | Cross-links (verification ticket, sibling runs) |
| `recorded_by` / `recorded_at` | Minting provenance |

A record that describes an *incomplete* validation (`failed` with untracked
failures, or `no_result`) is a valid record. The record's job is to carry the
honest state — including "not yet validated" — not to pretend completion.

## Monitor read contract

The `ci-monitor` step already generates a GitHub token
(`gh-token generate`) with access to this repository. Read a record with:

```bash
gh api "repos/openshift-eng/edge-tooling/contents/candidate-records/<release>/<record>.json" \
    --jq .content | base64 -d
```

Rules:

- Report **pass/fail plus record identity only** (release, topology, suite,
  outcome). Do not print or upload the record body to job logs or
  `ARTIFACT_DIR` — Prow artifacts are public.
- A missing record means "not yet validated" — report that; do not fall back
  to inferring status from Prow.

## Update flow — self-maintaining

Record maintenance is automated; human input narrows to the judgment fields.

**Machine-written (evidence).** The daily ci-monitor job reconciles records
against Prow: for each candidate × topology, it looks for pinned-RC runs
newer than the record's latest attempt and, when found, updates `attempts[]`
and the evidence fields via a bot pull request. The credentials already
exist — the step generates a GitHub token today, and chai-bot already holds
merge rights in team repos. Evidence-only diffs can auto-merge once branch
protection allowlists the bot; a landed attempt marks `triage` and
`blocking` stale.

**Human-approved (judgment).** Outcome classification, triage tickets, and
blocking status are QE-owned. The monitor surfaces records with stale or
`untracked` triage as "needs triage" rather than guessing.

The loop: RC run completes → monitor reconciles → bot PR lands → the
monitor's RC view reads the merged record. The only manual step is triage.

