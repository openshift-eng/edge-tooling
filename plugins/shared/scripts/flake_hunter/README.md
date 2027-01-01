# Flake Hunter

Flake Hunter scans the Prow history of merged MicroShift and LVMS pull requests
across all target branches and reports every failed presubmit run: the
individual tests that failed, and the CI steps, image builds, and known
infrastructure reasons that prevented testing. A failure is investigation
evidence, not a confirmed flake.

Every failed Prow presubmit run on a merged PR is inspected, including
failures that occurred only once. Jobs that failed at least twice on the same
PR and tested commit are counted separately as a recurrence indicator.

Repeated failures are not sufficient evidence of a flake. The failed-run
inventory counts explicit Prow `FAILURE` results, not `ERROR` results, pending
runs, aborts, or passes. Successful runs are only used as comparison evidence.

## Run or replay

From the repository root, with `gh` authenticated:

```bash
python3 plugins/shared/scripts/flake-hunter.py \
  --component microshift \
  --workdir "$(mktemp -d /tmp/microshift-flakes.XXXXXX)"
```

Use `--component lvm-operator` for LVMS. The rolling window is seven days by
default and selects PRs by `merged_at` in UTC. Use `--days` or `--cutoff` to
change it. For selected PRs, the scan does not restrict runs to the merge window
or to the final commit.

Each scan writes `flakes.json`, `summary.txt`, and `deep-dive.json` to a fresh
workdir. It also saves job history in `snapshot/` and artifacts in `deep-dive/`.
Progress goes to stderr and the output paths go to stdout. The reports are
saved to disk, not printed.

Replay just the saved job history without network access:

```bash
python3 plugins/shared/scripts/flake-hunter.py --replay /path/to/workdir/snapshot
```

Older snapshots need a fresh scan because they omitted some presubmit jobs.
Replaying the same history yields byte-identical report JSON. The report is
`partial` if any history is incomplete, and `unavailable` if merged PR
discovery fails.

## Failure investigation

The deep dive inspects every failed run the scan recorded. It extracts
MicroShift Robot Framework and conformance failures from JUnit, standard
`go test` failures, LVMS Ginkgo test failures from both JSON result logs and
standard Ginkgo console output, failed CI steps and image builds, and job
initialization failures from `junit_job.xml`. It checks ci-operator logs and
pod status for infrastructure reasons that may not appear in JUnit. Other test
formats are not yet parsed. Build or setup failures can explain why a run has
no test results; missing test data is never a pass.

`deep-dive.json` contains findings ranked by distinct affected PR count and
failed run count, with Prow and artifact links. Each run also lists gaps in
its evidence. A broken report in one scenario does not discard the findings
from other scenarios. The source `flakes.json` is never changed.

The deep dive checks targeted artifacts from successful runs of the same
job on the failing or final PR revision. It also checks explicit passes in
the artifacts from failed jobs. A **flake candidate** needs a failed and
passed result from separate runs for the same testcase (or CI step), PR, job, and
revision, with both the PR head and base commit known and matching. Test suite, scenario,
and artifact target must match. A green job alone, a skipped test, or a missing
artifact is not a pass. Positive evidence comes from JUnit, LVMS JSON result
logs, and named passes in Ginkgo and Go test console output. A successful CI graph
step in operator JUnit also establishes that the graph initialized, even when
there is no job-level JUnit. Failures without matching evidence stay in the
JSON history.

Run-level infrastructure failures that prevent or interrupt test execution,
such as a runner pod eviction, exclude test results from both sides of a
comparison. A failure known to be isolated to CI cleanup does not invalidate
the completed tests.

An applied Prow override after a failed run is another **flake candidate**
signal, not a pass. The scanner matches the OpenShift CI bot's status history
to the same PR, job context, and failed revision. A build-linked override
must name the failed build. A comment-linked override uses the companion
build status or a preceding failure status, not a prior failure superseded
by a retry. Requests in comments alone and cancelled overrides do not count.
The HTML links to the job override
without adding a category.

The JSON also distinguishes **likely WIP** (earlier failure with an explicit
pass and no observed failure on the final revision), **repeated failure**,
and **undetermined**. Robot and Ginkgo test and suite setup or teardown appear under Test
Failures, with the phase recorded in the evidence. Shared suite failures are
grouped instead of repeated for every affected test. Robot scenario
orchestration, such as VM creation or log collection, remains under CI
Failures, as does a Go version mismatch that prevents Ginkgo from starting.

To reanalyze the saved artifact snapshot without contacting Prow:

```bash
python3 plugins/shared/scripts/flake-hunter.py \
  --replay-deep-dive /path/to/workdir/deep-dive
```

Replay writes `deep-dive-replay.json` by default. Use `--output` to choose a
different report path. Both modes refuse to overwrite existing reports or
artifact snapshots.

Version 1 artifact snapshots can be replayed, but they only contain
repeated-job failures. Version 1 and 2 snapshots lack successful-job
comparison artifacts but can still supply explicit passes recorded in
failed runs. CI Doctor can also render historical counts from older saved
JSON reports that don't contain candidate evidence. Run a fresh scan for
full coverage.

Architecture refers to the intended test target, not the Prow runner.
Known AWS test variants without an ARM suffix use the `amd64` default;
unknown targets, such as build-only jobs, appear as **Not recorded**.

## CI Doctor integration

The **Presubmit Flakes** tab is available in both Doctor HTML reports. Its
**Presubmit Summary** uses compact, always-visible tiles; findings sections
and evidence rows are collapsed by default. The tab shows evidence-backed
flake candidates only; complete failure history remains in JSON. It does not
affect the health verdict.
Test Failures groups MicroShift by scenario family and LVMS by functional
area. Open a group to see its tests, then open a test for the original
scenario, failure message, and links to the pass or job override evidence.
CI Failures groups phase wrappers and linked
downstream errors under the more specific failure when the artifacts support
that relationship. Expand a run to see the related errors.
Use the report-wide search to filter findings, or the section's checkbox to
show only findings recurring across multiple PRs.

To preview the tab or regenerate a report offline, put the saved `flakes.json`
and `deep-dive.json` in the Doctor workdir's `flakes/` directory and regenerate
the HTML using the normal Doctor finalization or `create-report.py`. A scan
report alone still provides window and coverage information.

To collect fresh results automatically, add `--presubmit-flakes` to the
`run-doctor.py` command. Collection runs alongside the existing stages only
when finalization is requested, and is limited to 300 seconds by default.
Use `--presubmit-flakes-days DAYS` to change the seven-day merge window.
Use `--presubmit-flakes-timeout SECONDS` to change that limit. A timeout or
collection failure does not fail Doctor and retains any completed scan.
Doctor saves only the JSON reports in `flakes/` and progress in
`logs/presubmit-flakes.log`; the raw artifact snapshot is temporary.
