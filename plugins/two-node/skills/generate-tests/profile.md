# TNF/TNA Profile (draft)

Target-specific facts for the generate-tests pipeline — the second profile,
proving the pipeline/profile contract ports beyond MicroShift. Drafted
2026-12-01 in the project workspace; the eventual home is a new skill
directory (e.g. `plugins/two-node/skills/generate-tests/`) with the shared
pipeline, **not** the microshift command.

Sources: `ci:test-porter` agent knowledge (Ginkgo/origin conventions),
`two-node/references/cluster-knowledge-base.md` (TNF architecture facts,
validated on HPE ProLiant e920t, OCP 4.22.0-rc.3), TNA project experience
(arbiter backup work, TNFNodeOffline timing). Items marked **unverified**
need confirmation against the current repos before use.

## Framework (per feature domain — corrected 2026-12-01, first run)

The test vehicle depends on the feature domain within TNF/TNA:

- **Cluster-behavior features** (fencing, recovery, Pacemaker, shutdown):
  **shell verification scripts in `openshift-eng/two-node-toolbox`**
  (the `deploy/verify_prNNNN.sh` pattern — SSH via hypervisor jump host,
  scored PASS/FAIL report, PR guide + results committed alongside) plus
  **CI suites defined in `openshift/release`** (e.g. "Two-Node Fencing
  recovery, 2 shards", built from repo-backed RHCOS images)
- **Workload/API features**: Ginkgo e2e in Go — `openshift/origin`
  (`test/extended/`) or `openshift-tests-private`; `exutil`
  (`github.com/openshift/origin/test/extended/util`) for CLI fixtures
- **Test naming**: sig/feature/severity/variant tags in the title
  (e.g. `[sig-network] [Feature:...]`); no `Author:` prefixes in origin;
  `[OTP]` tag marks ported tests. The tag set is the traceability
  mechanism this profile uses where MicroShift uses `Fulfills` lines
- **Helpers/fixtures**: prefer `exutil` equivalents; copy small helpers
  (<50 lines) when no equivalent exists; fixtures (YAML/JSON) go to the
  package's `testdata/` and are compiled in via bindata
  (`make update-bindata`)

## Test Tree Layout / Suite Placement

Sig tag maps to the destination package under `test/extended/`:
`[sig-network]` → `networking/`, `[sig-storage]` → `storage/`,
`[sig-auth]` → `authentication|authorization/`,
`[sig-api-machinery]` → `apiserver/`, `[sig-node]` → `node/`, etc. If no
matching package exists, create one and register it in
`test/extended/include.go` (blank import). TNF/TNA-specific deployment
and cluster-bring-up automation lives in
`openshift-eng/two-node-toolbox` (`deploy/openshift-clusters/`), not in
the test repos.

## Topologies (first-class — see the topology-explicit criteria)

| Topology | Description | Notes |
|---|---|---|
| SNO | single-node OpenShift | cheapest smoke target |
| **TNA** | two-node: worker + arbiter (non-voting) | the two-node plugin's domain |
| **TNF** | full HA (3+) with Pacemaker-managed etcd/kubelet | cluster-KB facts below |
| Compact | three-node | — |

A scenario (or AC) must name the topology it exercises; transitions are a
scenario *class*, not a topology — see "Topology Transitions" below.

## Topology Transitions

Transitions are implemented in two-node-toolbox, not in the test repos:

- **SNO → 3-node HA**: `deploy/openshift-clusters/sno-to-3node.sh` + the
  `mutable-topology/sno-to-3node` Ansible role — creates 2 new VMs and
  updates the cluster topology in place; interactive confirmation prompt
  (disable via `interactive_mode=false`); verification timeout via
  `sno_transition_verify_timeout_minutes` (validated positive integer;
  verification compares against *current* status output, not the initial
  one)
- Standard HA targets for the post-transition state: `ha-ipi`, `ha-agent`
- Related Jira: OCPEDGE-2904/2905/2906 (baremetal platform transitions),
  OCPSTRAT-3604 (infrastructure-topology-transition)

**Transition-scenario rules** (testability and cost):

- A transition scenario must name **from → to** (e.g. SNO → 3-node), and
  the assertion target is the post-transition state's invariants (quorum,
  workload continuity, node roles) — not "transition command exited 0"
- Transitions **mutate the cluster in place** — inherently serial (never
  parallelize), and a failed transition leaves a half-transitioned
  cluster whose only clean teardown is full reprovisioning. The cost
  estimate must include VM creation, topology update, verification
  window, **and full reprovision on failure**
- Where a rollback path exists, assert it; where none exists, that
  absence is itself a finding to record — "no rollback" is a support
  boundary, not just a test limitation

## Validation Commands (emit-time, **unverified against current repos**)

```bash
go build ./test/extended/...   # compile = the keyword/argument resolution check
make update-bindata            # after adding fixtures
make verify                    # lint + formatting + generated-file checks
```

No dry-run equivalent — Ginkgo compilation is the resolution check;
behavioral smoke for non-trivial logic means a `go test` run of the
package with a focused `-ginkgo.focus` filter, **unverified** as the
standard practice.

## Runtime Cost Model

- **Cluster provisioning dominates** — bare metal boot ~3 min per cycle,
  fence cycle ~3 min, EC2/dev-scripts cluster bring-up tens of minutes
- **CI**: Prow, 15–20 jobs per origin PR, up to **5 hours**; scenario
  timeouts are per-job, junit results in job artifacts (GCS) — a failed
  job does not mean the ported test failed (triage junit, not job color)
- Cost estimate per scenario must include: topology provisioning (or
  reuse of a long-lived cluster), any fencing/reboot cycles, and
  observation windows

## Constraints KB

### Harness facts (all TNF/TNA features)

- Tests require a **provisioned cluster** — no local/single-box loop; the
  fast smoke options are a long-lived shared cluster, clusterbot, or the
  two-node-toolbox EC2 flow (`make inventory`, `./configure`, pull secret
  at `deploy/openshift-clusters/roles/dev-scripts/install-dev-files/`)
- API access via `oc` with the cluster's kubeconfig; test results land in
  Prow junit artifacts, not local logs
- **Topology is a parameter** — a scenario must state which topology it
  needs; not every job runs every topology

### Domain facts: TNF Pacemaker topology (validated 2026, HPE ProLiant e920t)

- **TNF is not standard OpenShift**: Pacemaker manages etcd and kubelet as
  cluster resources; stopping Pacemaker resources stops etcd and kills the
  API in ~5s — standard shutdown/drain procedures are invalid
- **Pacemaker standby persists across reboots** (CIB on disk): a cold-booted
  cluster does NOT self-recover; `pcs node unstandby --all` is the only
  recovery path
- **Fencing semantics**: graceful shutdown (Corosync leave) → no fencing;
  hard loss (token timeout ~10s) → STONITH fence + survivor restarts etcd
  with `--force-new-cluster`; double-fence ~90s after network partition is
  known behavior, not a failure
- **BMC nondeterminism**: HPE iLO ForceOff may or may not allow a Corosync
  leave (~4s ACPI window), and can silently fail (HTTP 200, no power-off) —
  always verify PowerState via Redfish
- **Timing**: fencing typically recovers nodes before the 2-minute
  node-offline alert threshold — alerts rarely fire in these scenarios
  (TNFNodeOffline observation); do not use alert-firing as a completion
  signal — use the observable behavior (e.g. successful authenticated
  API write)
- **Failure induction must be deterministic** (learned 2026-12-01,
  OCPEDGE-3272 run): network partition (corosync blackhole) and OS-level
  crash are deterministic; BMC ForceOff is NOT (iLO's ~4s ACPI window may
  or may not allow a Corosync leave), silently switching between two
  recovery paths with different timings — never use it for timing or
  path-sensitive scenarios

## Open questions (fill before first real run)

1. Where do TNF/TNA feature tests actually land today — origin
   (`test/extended/`) vs openshift-tests-private? The two-node RHEL
   verification flow creates OCPEDGE stories, but the e2e home for
   Pacemaker/fencing behavior needs confirming
2. Correct emit-time behavioral smoke for Ginkgo (focused `go test`? a
   dedicated smoke env?)
3. Cluster reuse policy for the fast loop — shared long-lived TNA cluster
   vs per-run provisioning
4. Whether `[Serial]`-style scheduling tags are required for
   fencing/reboot scenarios (they mutate cluster state)
