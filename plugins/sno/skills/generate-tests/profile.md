# SNO Profile (draft)

Target-specific facts for the generate-tests pipeline — the third
instance. Wired 2026-12-03 as `plugins/sno/skills/generate-tests/`
(not yet pushed/PR'd). **Structure note**: this is the third copy of
the pipeline SKILL.md (the two-node pattern), not a true stub — a
literal stub requires the shared-pipeline promotion (phase 2d in the
encode-qe-reviewer roadmap), which will absorb this instance. When the
promotion lands, this SKILL.md collapses to a stub and only profile.md
remains.

Sources: the two-node instance's conventions (validated 2026-12-01), the
toolbox's SNO deploy (`config_sno.sh`, and SNO as the `from` end of
`sno-to-3node`), local SNO deployment material (`agent-based-install`,
`ai-powered-edge-deployments`). Items marked **unverified** need
confirmation before first real use.

## Framework

- **Ginkgo e2e in Go** — openshift-tests / origin `test/extended/` and
  openshift-tests-private, same as the TNF workload/API domain
- **Traceability convention (ADR 0025 draft)**: `Label("<ticket>",
  "ac-<n>")` on specs — a consolidated scenario covering several ACs
  lists them all: `Label("ocpedge-3272", "ac-1", "ac-2")`; titles
  BDD-style; the checker's Ginkgo extractor applies unchanged
- **Deployment** (re-confirmed 2026-12-10): `config_sno.sh` is real,
  present in two-node-toolbox at `config/config_sno.sh` and copied into
  `deploy/openshift-clusters/roles/{install-dev,dev-scripts/install-dev}/files/`
  — it is a config template, not a script you invoke directly; deployment
  itself runs through the toolbox's `deploy/Makefile` (`make init`, `make
  create`/`make deploy`, `make inventory`); clusterbot with a SNO topology
  for CI (**unverified**: current clusterbot SNO provisioning path)
- **GitHub repositories** (for the Step 1 PR-search fallback and
  coverage deep-reads): `openshift/origin` for public extended tests,
  `openshift/openshift-tests-private` for private ones — search the
  repo matching where the feature's tests would land per the Framework
  section above

## Topology

| Topology | Description | Notes |
|---|---|---|
| **SNO** | single node: full control plane + workloads on one host | quorum-of-one (single etcd member) |
| (transitions) | SNO → 3-node via `mutable-topology/sno-to-3node` | see the two-node profile's transitions contract — applies here |

A scenario must name the topology; **SNO scenarios must not assert HA
behaviors** — that is the defining testability constraint of this
profile (below).

## Constraints KB

### Harness facts (shared with the Ginkgo/TNF domain)

- Tests require a provisioned cluster; fast-loop options are a
  long-lived shared SNO cluster, clusterbot, or the toolbox flow
- Results land in CI junit artifacts; triage junit, not job color

### Domain facts: single-node semantics

- **No quorum tolerance**: etcd is a single member — node loss is
  cluster loss, with no fencing or recovery path. Untestable by design:
  *continued service during node loss*, and *recovery without
  restarting the node*. Testable and correct: stop the node, restart
  it, and assert clean recovery (time-to-ready after reboot)
- **Reboot = full outage and full recovery cycle**: the apiserver is
  unavailable for the whole reboot; recovery time (to serving traffic)
  is itself the well-known SNO concern — timing scenarios measure
  time-to-ready after reboot, with the same statistics fields as any
  measurement scenario (C9)
- **Drain/evacuation semantics**: draining the only node drains the
  cluster. A normal eviction-based drain of a single-replica workload
  (`minAvailable: 1`) is **blocked by the PDB** — that protection works
  and is a valid test scenario. Only bypassing eviction (e.g. forced
  deletion) overrides the PDB. Zero-disruption maintenance of the whole
  node is not achievable — never assert it
- **Resource contention is real**: control plane and workloads
  co-locate; performance/scenario timeouts tuned for multi-node
  clusters may be too tight on SNO (**unverified**: current SNO CI
  timeout defaults)

## Runtime Cost Model

- Cluster provisioning dominates, as TNF — but the SNO node is
  cheaper to provision than HA (one node, no fence cycles)
- **Reboot cycles** are the SNO cost unit: each reboot costs the full
  outage window plus time-to-ready; a scenario's estimate prices every
  reboot it induces
- CI: same Prow/release-CI shape as the Ginkgo domain

## Validation Commands

Same as the two-node Ginkgo domain (**unverified against current
repos**): `go build ./test/extended/...`, `make update-bindata`,
`make verify` — plus `check_tests.py` for the criteria, unchanged.

**No dry-run exists in this domain**: Go compilation is the
keyword/argument resolution check — Step 5.3's dry-run item is
satisfied by a successful `go build`. Behavioral verification is the
logic smoke (focused `go test` with synthetic inputs) and the real run.

## What SNO does NOT need from the pipeline

No Pacemaker/fencing KB (that is TNF-only), no multi-node topology
table beyond SNO itself and the outbound transition, no arbiter
semantics. The profile is deliberately smaller than TNF's — the
pipeline/profile split working as intended.
