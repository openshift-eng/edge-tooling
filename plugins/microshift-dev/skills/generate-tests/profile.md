# MicroShift Profile

Target-specific facts for the generate-tests pipeline. `SKILL.md` defines the
target-agnostic flow; this file defines what that flow means for MicroShift.
Read this file before generating tests.

## Test Tree Layout

- Test suites: `test/suites/<category>/<feature-name>.robot`
  (kebab-case, lowercase; categories include `network`, `storage`, `backup`,
  `certificates`, `configuration*`, etc. — list the directory rather than
  assuming a fixed set)
- Keywords and resources: `test/resources/*.resource`
  (e.g. `common.resource`, `kubeconfig.resource`, `certificates.resource`)

## Framework Conventions (Robot Framework)

**Teardown rules**:

- DO: Write clean teardowns without `Run Keyword And Ignore Error`
- DON'T: Use `Run Keyword And Ignore Error` in ANY teardown section
- Robot Framework teardowns automatically continue execution even if
  keywords fail — this applies to `[Teardown]`, `Suite Teardown`,
  `Test Teardown`, and keyword teardowns
- Only use `Run Keyword And Ignore Error` in test cases/setup when you need
  conditional logic

```robot
# GOOD teardown
Suite Teardown    Cleanup Test Resources

Cleanup Test Resources
    [Documentation]    Clean up all test resources
    Oc Delete    pod --all -n ${NAMESPACE}
    Remove Test Files
    Restart MicroShift

# BAD teardown - DON'T DO THIS
Suite Teardown    Run Keyword And Ignore Error    Cleanup Test Resources
```

**Keyword reuse** — reuse existing keywords; never hand-roll a duplicate:

```robot
# GOOD - Reusing existing keywords
Test CoreDNS Hosts File
    [Documentation]    Test hosts file resolution
    Setup MicroShift Config    dns.hostsFile=/etc/custom-hosts
    Restart MicroShift
    Wait For MicroShift Ready

# BAD - Creating duplicate keywords
My Custom MicroShift Restart
    Run Process    systemctl    restart    microshift
    Sleep    10s
```

## Keyword/Resource Discovery Rule

Do not rely on hardcoded keyword directories (the historical
`test/extended/util/*.robot` layout no longer exists). Instead:

1. Grep `test/resources/*.resource` for the keywords you need
2. Grep existing suites in the feature's `test/suites/<category>/` for usage
   patterns and importing conventions
3. Follow the import style already used by neighboring suites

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

## Testability-Constraints Knowledge Base

Facts the generator must respect or check against — scenarios that fight
these are untestable by design and must be redesigned or rejected at
generation time. Split into **harness facts** (apply to every MicroShift
feature) and **domain facts** (per feature area; each domain grows its own
section from its first painful lesson — add new facts with the date and the
run that taught them, so staleness is visible).

### Harness facts (all features)

- **Runtime environment**: Robot runs on the CI runner and reaches the
  host VM over SSH — not on the VM itself (corrected 2026-12-10,
  Kasturi's review; the on-host flow in "On-Host Smoke" below is the
  exception, not the CI mode). The kubeadmin kubeconfig verifies only
  against its issuing address; kubeconfigs live in per-host directories
- **Logs**: the repo's pre-merge secrets scan removes artifacts that
  contain secret material — assertion detail must be recoverable from
  junit messages and the host journal (the certificate-material case is
  in the domain facts below)
- **CI**: `TEST_EXECUTION_TIMEOUT` defaults to 30m per scenario (overridable);
  scenarios run in parallel, one VM each
- **Topology**: the scenario framework provides a single VM **by
  default**, not as an absolute — multi-VM scenarios are possible but
  rare: `launch_vm` is callable repeatedly, and
  `test/scenarios/periodics/el98-src@cncf-conformance.sh` shows the
  in-tree pattern (corrected 2026-12-10, Kasturi's review — "not
  expressible" would point at infrastructure that already exists)

### Domain facts: certificates/renewal (learned 2026-10 → 11, OCPSTRAT-2899 / PR #7695)

- **Clock manipulation**: Robot `Sleep` and Robot timeouts are wall-clock —
  a backward clock step mid-sleep hangs them. sysconfwatch restarts
  MicroShift on >10s clock drift, which blocks clock-jump scenarios
  (basis of the TC-27 retirement). (No remedy is prescribed here yet:
  the monotonic `Evaluate time.sleep` pattern is unadopted repo-wide as
  of 2026-12-10 — land it in a suite before recommending it; Kasturi's
  review)
- **Logs (certificate material)**: the pre-merge secrets scan removes
  `output.xml` and `rf-debug.log` when certificate material appears in
  them — keyword-level detail must be recoverable from junit messages
  and the VM journal
- **Certificate issuance**: notAfter is anchored to the following midnight;
  short validities can put rotation-watcher deadlines in the past (basis of
  the midnight-alignment assertion windows in `cert-renew.robot`)

## Suite Placement Rule

Suites are organized in category directories under `test/suites/`, and the
category set changes over time (e.g. the cert suites moved into a dedicated
`test/suites/certificates/` directory in late 2026) — never assume a fixed
map. To place new tests:

1. Grep the keywords the new tests need; note which suites import them
2. Add the tests to the existing suite that owns those keywords and their
   setup/teardown machinery (e.g. clock-change keywords live in
   `validate-certificate-rotation.robot`, custom-cert keywords in
   `validate-custom-certificates.robot`)
3. Only create a new suite when no existing suite fits — then place it next
   to the most similar suites and import only `test/resources/*.resource`
   files (resource files must not contain test cases)

## On-Host Smoke

Before opening the PR, the generated scenarios can be run once against a
real host: make-built binaries with version ldflags + `CGO_ENABLED=0`,
stage-and-move deploy, Robot run from the workstation targeting the host
via SSHLibrary (`USHIFT_HOST`/`USHIFT_USER`/`SSH_PRIV_KEY`; `Setup
Kubeconfig` handles the hostname-based kubeconfig). **The runbook with verified commands and timings is not yet in this
repo** — reconstructing it is recorded as follow-up work for this
pipeline's maintainers (tracked in the skill-improvement effort behind
this PR); until it lands here, the paragraph above is the available
procedure and is known incomplete. This catches what only a real run can — the
emit-time validation above remains the mandatory bar.

## Runtime Cost Model

Cost units for estimating a scenario's runtime:

- Service restart (e.g. MicroShift): ~40-60s
- Mandated sleeps and observation windows (sum them explicitly)
- Full setup/teardown per scenario when scenarios run on separate VMs

CI runs scenarios in parallel, one VM each, with `TEST_EXECUTION_TIMEOUT`
defaulting to 30m per scenario. Warn when a scenario's estimate approaches
the window or a suite's total strains the parallel budget.

## Validation Commands

**Lead with `make verify-rf`** (Kasturi's review, 2026-12-10): the repo
provides it as a single target — it builds the venv via `fetch_tools.sh`
when absent, then runs `robocop check` and `robocop format --check
--diff --no-overwrite` over the whole tree (2.8s for all 142 files,
measured). It is wired into `verify-fast` → `verify` → `verify-ci`, so
it is the CI path rather than an approximation, it catches collateral
damage in shared `test/resources/*.resource` files, and it cannot be
invoked wrongly.

```bash
make verify-rf
```

For a targeted dry-run of the touched suites only (the whole-tree run
above does not execute keywords):

```bash
<venv>/bin/robot --dryrun --outputdir /tmp/rf-out suites/<category>/<file>.robot
```

All of `verify-rf` must pass: a lint-clean file can still fail
formatting (observed 2026-11-12: a `Catenate SEPARATOR=\n` line over the
formatter's line length failed `ci/prow/verify` while `check` was clean).
