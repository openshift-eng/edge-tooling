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

## Traceability Convention (corrected 2026-12-10 — real-adoption check)

**Two conventions coexist; `check_tests.py` recognizes both.**

- **The real convention, in use today**: openshift-tests-private embeds a
  numeric test-case ID in the title — `Author:name-tags-Severity-NNNNN-Description`
  (e.g. `Author:dpunia-ConnectedOnly-Medium-10969-Create clusterip service`).
  Confirmed by grep against the repo at HEAD: **1,783 of 3,248** `It()`
  titles (55%) use it. It is a test-case ID, not a Jira ticket + AC pair —
  `check_tests.py` recognizes it and reports it as `test-id #NNNNN`, which
  satisfies C2 (not a traceability gap) without pretending it is an AC
  claim. `test-porter`'s own instructions **strip this ID** when porting to
  origin and substitute only an `[OTP]` tag — a ported test with no other
  marker is correctly reported as a C2 gap; that gap is real, not a
  checker bug, and is a candidate for a follow-up porting-convention fix,
  not a profile fix
- **`Label("<TICKET>", "ac-<n>")`** on the `It()` spec is a **forward-looking
  recommendation with zero current adoption** — confirmed by grep: `Label()`
  appears nowhere in `test/extended/` in origin or openshift-tests-private
  (both Ginkgo v2.28, so it is available, just unused). `check_tests.py`
  parses it (`g.It("should recover API after peer fencing [sig-node]",
  Label("ocpedge-3272", "ac-1"), func() {...})`; a consolidated scenario
  lists every AC it covers: `Label("ocpedge-3272", "ac-1", "ac-2")`) so
  that adopting it needs no further checker work — but do not present it
  as the current practice. Land it in one suite first, the same rule
  applied to the certificates domain's clock-sleep fact
- Titles carry intent BDD-style ("should ...") or "Verify that ..."
- **Shell verification scripts**: checks are the quoted names passed to
  `pass`/`fail`; each script gets a sibling manifest
  `<script>.trace.json` (`{"checks": {"<name>": {"ticket": ..., "ac": ...}}}`)
  validated bidirectionally by `check_tests.py` — a manifest entry with no
  script check fails, a script check with no manifest entry warns. The
  script's leading comment block states what the script verifies (C1)
- **Robot** (for reference): `Fulfills <TICKET> AC #n` in `[Documentation]`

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

Sig tag maps to the destination package under `test/extended/` (mapping
confirmed 2026-12-10 against origin at HEAD — `networking/`, `storage/`,
`authentication/`, `authorization/`, `apiserver/`, `node/` all exist as
named):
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
| **TNA** | two control-plane nodes + a lightweight arbiter that participates in etcd quorum but runs no workloads | the two-node plugin's domain |
| **TNF** | two control-plane nodes with Pacemaker-managed etcd/kubelet and fencing (Two Node Fencing) | cluster-KB facts below |
| Full HA | three or more control-plane nodes | `ha-ipi` / `ha-agent` toolbox targets |
| Compact | three-node | — |

A scenario (or AC) must name the topology it exercises; transitions are a
scenario *class*, not a topology — see "Topology Transitions" below.

## Topology Transitions

Transitions are a **growing family** — SNO→3-node is the first
implementation, not the set. Treat this section as a contract plus a
registry; never assume the registry is complete.

**Discovery rule**: transition implementations live in two-node-toolbox as
`deploy/openshift-clusters/roles/mutable-topology/<name>/` roles driven by
matching `<name>.yml` playbooks and `<name>.sh` entry scripts. **List the
role directory** to discover what transitions exist — do not rely on this
registry, which goes stale. `clean-mutable-topology.yml` is the cleanup
path for transition-mutated clusters.

**Transition-scenario contract** (applies to every transition, known or
new):

- Name **from → to**; the assertion target is the post-transition state's
  invariants (quorum, workload continuity, node roles) — not "transition
  command exited 0"
- Transitions **mutate the cluster in place** — inherently serial (never
  parallelize), and a failed or half-completed transition requires the
  cleanup path or full reprovisioning. The cost estimate must include VM
  creation, topology update, verification window, **and cleanup/reprovision
  on failure**
- Verification uses the transition's own timeout variable (validated
  positive integer) and must compare against *current* status output, not
  a stale snapshot
- Where a rollback path exists, assert it; where none exists, that absence
  is itself a finding to record — "no rollback" is a support boundary, not
  just a test limitation

**Registry of known transitions** (re-verified 2026-12-10 — the registry
was already one role stale after 9 days, proving its own warning: the
discovery rule found `infra-to-ha` on this check that was not in the
2026-12-01 snapshot. **Re-run the discovery rule; do not trust this
table's completeness.**):

| Transition | Mechanism | Notes |
|---|---|---|
| SNO → 3-node HA | `sno-to-3node.sh` + `mutable-topology/sno-to-3node` role | creates 2 VMs, in-place update; interactive prompt (`interactive_mode=false` to automate); verify timeout `sno_transition_verify_timeout_minutes` |
| **Infra → HA** (found 2026-12-10) | `mutable-topology/infra-to-ha` role, phased (precheck → optional SingleReplica-simulation setup → preflight → enable `MutableTopology` FeatureGate → ...) | likely the implementation vehicle for OCPEDGE-2904/2905/2906 / OCPSTRAT-3604 (baremetal platform transitions) — confirm the Jira link before citing it as such |
| (future) | new `mutable-topology/` roles as they land | the discovery rule, not this table, is the source of truth |

## Validation Commands (emit-time — verified 2026-12-10 against origin at HEAD)

```bash
go build ./test/extended/...   # compile = the keyword/argument resolution check
make update-bindata            # confirmed real target (vendored build-machinery-go)
make verify                    # confirmed: runs verify-origin + verify-apm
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

## Knowledge Intake (how this profile stays true)

Every surprise observed during validation, CI, review, or a host run gets
triaged into exactly one of: **harness fact** (constrains all features),
**domain fact** (constrains this target's feature area), **criteria
candidate** (a rule other targets also need), or **neither** (one-off
noise). Facts are added with the date and the run that taught them, and
removed or corrected the same way — a fact with no recent provenance is a
stale-fact suspect (this profile's cert-suite location went stale within
30 days of being written; the dry-run that caught it is the provenance for
that rule).

When a generated test needed a manual fix, the fix is not done until the
reason it was needed is recorded here. The test-case document records the
fix; this profile records the lesson.

## Constraints KB

### Harness facts (all TNF/TNA features)

- Tests require a **provisioned cluster** — no local/single-box loop; the
  fast smoke options are a long-lived shared cluster, clusterbot, or the
  two-node-toolbox EC2 flow (`make inventory` confirmed real against
  `deploy/Makefile` 2026-12-10; real flow is `make init` → `make create`/
  `make deploy` — `./configure` does not exist anywhere in the repo and
  was an unverified guess; pull secret at
  `deploy/openshift-clusters/roles/dev-scripts/install-dev-files/`)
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
