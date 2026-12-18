# Proposal: Autonomous MicroShift z-stream release pipeline

**Status:** Draft — part 2 implemented, see [Implementation notes](#implementation-notes-2026-12-03)  
**Author:** Kasturi Narra  
**Date:** 2026-11-30 (revised 2026-12-01, 2026-12-03)

## Summary

A scheduled, deterministic orchestrator that chains the existing
`microshift-release` scripts into a single autonomous z-stream release
workflow: detect that a release is required (Friday), get a chai-bot
verdict on the evidence, request builds from ART, run release testing
from Monday morning with reattempts through the week (each stream's
deadline is its own release day), publish results, and ask for the
errata promotion — notifying the notifications channel on success (with
the errata and docs asks), on pending-version summaries, and on
failures. Humans keep control at the points that need judgment: cases
the step 0a rules flag for review, chai vetoes, and every test failure.

## Goals and non-goals

- **Goals:**
  - Run the full z-stream release lifecycle (steps 0a–4 of the
    `microshift-release` plugin) without manual invocation of each script.
  - Be fully autonomous in the common case: an unambiguous `ASK ART` from
    step 0a, confirmed by chai-bot, proceeds to build requests and testing
    with no human in the loop.
  - Keep every externally-visible write action (ART request, Slack posts,
    errata promotion) gated and auditable.
  - Survive multi-day waits (brew builds, bootc MR) with no long-running
    job and no lost state.
  - Retry transient *infrastructure* failures (VPN, credentials, budget)
    on the next scheduled run; surface test failures immediately instead
    of retrying them autonomously.
- **Non-goals:**
  - Let an LLM originate a release the rules did not recommend (chai's
    authority over the release decision is one-directional; see below).
  - Replace the judgment calls in step 0a (`NEEDS REVIEW` / `BLOCKED`
    outcomes still go to a human; the script's rules stay the decision
    engine).
  - Apply the docs `docs_approved` label autonomously — docs owns that
    label; the pipeline only asks.
  - Change how releases are requested from ART or how errata entry criteria
    work; the pipeline calls the same APIs a human would.
  - Cover nightly, EC and RC release types in the first iteration
    (z-stream only; others can reuse the reconciler later).

## Architecture

A scheduled job checks out `edge-tooling` and runs a new orchestrator,
`zstream_pipeline.py`. The orchestrator is a **level-triggered
reconciler**, modeled on `run-doctor.py`: every invocation derives the
current state of each tracked version from the source-of-truth systems
(USHIFT/ART Jira tickets, Brew, the release-testing draft PR, Prow job
status, advisory status), decides the next action, performs it, and exits.
Nothing long-running is held in memory; a crashed run loses nothing
because the next run re-derives everything.

**Hosting is phased** (see Rollout): the reconciler first runs on the
existing VPN-connected automation host (where these scripts already run
manually today) on a systemd timer, and migrates to a Prow periodic job in
`openshift/release` — mirroring the `microshift-ci-doctor` /
`lvms-ci-doctor` pattern — once build-farm reachability is confirmed. The
reconciler design makes the host a swappable detail.

### Schedule

| Run (IST) | Purpose |
|---|---|
| Friday 09:00 | Part 1: step 0a analysis, review, then `request_release-to-art.sh` raises ART tickets if a release is required |
| Sunday | Build-cache jobs refresh the S3 RPM cache |
| Monday 09:00 | Part 2 main run: available versions go to testing; pending ones are reported in a run summary (triggered / pending + reason / reattempted next run) |
| Mon–Thu 15:00 | Second daily run: reattempts transient failures the same day (an S3 hiccup or a 09:00 cache refresh is picked up at 15:00 instead of waiting for the next morning) |
| Tue–Thu 09:00 | Reattempts. Each stream's artifact deadline is **its own release day** (5.0/4.22/4.21 → Tuesday, 4.20/4.19 → Wednesday, 4.18/4.16 → Thursday) — still missing at the deadline → handover |

Friday is the day the gate opens, not the day everything must finish.
The three weekend/morning artifact runs are deliberately few: they match
the day-granularity of the deadlines, and each run both checks for builds
and advances anything already in flight (testing retries, publishing).

### State

State is split by ownership:

- **What exists** (tickets, builds, PRs, jobs, advisory status) is always
  re-derived from the source systems — never cached as authority.
- **What the pipeline has done and said** (retry attempt counts,
  notification-sent flags, chai verdicts) lives in a small **per-version
  JSON record in S3** (the pipeline already holds AWS credentials for the
  results bucket). This record is also the pipeline's audit log. A Jira
  comment on the tracking ticket is an acceptable alternative if we would
  rather keep everything in Jira.

Pure derivation is not enough on its own: "did the Monday notification
already go out?" and "how many retry attempts have run?" are not answerable
from external systems, and re-notifying every run would be spam.

### State machine

```text
IDLE
  └─ Thursday run, step 0a analysis
ASK ART
  ├─ chai confirms (verdict + cited evidence) → step 0b, AWAITING_BUILDS
  └─ chai vetoes or escalates → HUMAN_REVIEW
NEEDS REVIEW / BLOCKED
  └─ HUMAN_REVIEW (chai drafts the question for #edge; a human answers;
     chai cannot upgrade these outcomes to a release)
AWAITING_BUILDS                     (ART tickets raised, builds requested)
  ├─ Sat/Sun/Mon run: artifacts not found yet → stay quiet
  ├─ any run: artifacts found, validation failed → ARTIFACTS_FAILED
  │    (notify #edge-notifications immediately, with failing checks)
  ├─ any run: RPMs and bootc images pass validation → TESTING
  └─ Monday run: still not found → DEADLINE_BREACH
       (notify #edge with the why-diagnosis; NEEDS HUMAN; reconciler stops)
TESTING                              (step 2: preflight → create-pr → trigger)
  └─ jobs and scenarios pass → PUBLISHING
       └─ any failure → FAILED (terminal): notify the notifications
          channel with links for the team to debug — no retries
PUBLISHING
  ├─ download artifacts, upload to S3
  └─ notify the notifications channel: everything passed (summary + S3 +
     PR links), ask to move the RPM advisory to REL_PREP, cc docs team
     for the `docs_approved` label → DONE
```

### The chai verdict gate

Prow jobs and timers cannot prompt interactively, so the Thursday approval
is a chai-bot verdict over the step 0a evidence — a single synchronous
`ask_persona` call (the `CHAI_MCP_URL` / `CHAI_MCP_TOKEN` pattern from
`edge-ocp-ci-monitor`; a 45-minute request budget is ample for a decision).

The LLM's authority is **one-directional — it can narrow autonomy, never
widen it**:

- Step 0a says `ASK ART` and chai agrees (justification required, drawn
  from the evidence) → **auto-proceed**: raise ART tickets. This is the
  common case, so the pipeline is fully autonomous most weeks.
- Step 0a says `ASK ART` and chai sees a problem the rules missed → chai
  **vetoes** and escalates to `#edge`.
- Step 0a says `NEEDS REVIEW` or `BLOCKED` → chai **cannot** upgrade that
  to a release. It drafts the summary and the question for `#edge`; a human
  answers via the `art-request-approved` label on the USHIFT tracking
  ticket (label timestamp anchors nothing here — the human path is outside
  the weekend schedule and handled on sight).
- Every verdict — confirm, veto, escalate — is posted as a comment on the
  USHIFT/ART ticket with the evidence cited. That comment is the audit
  trail and the accountability record.

The property this buys: autonomous in the boring weeks, human-gated in the
interesting ones — and the interesting ones are exactly where a human
would have overridden any automated answer anyway.

### Artifact runs and per-stream deadlines

Each Monday–Thursday run validates artifacts (`check_artifacts.sh`) for
every version in `AWAITING_BUILDS` and treats the result as one of three
outcomes:

1. **Build not found** → the version is reported as pending in the run
   summary (with the why-diagnosis) and reattempted on the next run.
2. **Build found, validation failed** → notify the notifications channel
   immediately with the failing checks; keep polling for a fixed rebuild.
3. **RPMs and bootc images all pass** → trigger testing.

Each run that has pending versions posts a summary to the notifications
channel: what was triggered (with PR links), what is pending and why, and
that pending versions are reattempted on the next run.

**Each stream's artifact deadline is its own release day at 09:00 IST**
(z-streams ship 5.0/4.22/4.21 on Tuesday, 4.20/4.19 on Wednesday,
4.18/4.16 on Thursday). The deadline is judged on a fresh validation — a
deadline-day run whose artifacts landed overnight proceeds with testing.
If builds are still missing at the deadline, the handover reports *why* —
build not started / still building / build failed / RPMs fine but bootc
MR missing — plus the ART ticket link, since those point at different
people to chase. Then the version flips to `NEEDS HUMAN` and the
reconciler performs no further actions on it.

**Stale build cache.** The Sunday cache jobs only cache RPMs that exist
by Sunday. When a stream has more than one tag, the cached
`brew-rpms.tar` can predate the version under test — the executor then
creates the release-testing PR, runs `test/bin/manage_build_cache.sh
dellast` from the MicroShift repo for both architectures (deleting the
stale entry the `last` marker points at and repointing it to the
current build), and posts the `/test e2e-aws-tests-cache(-arm)`
comments — the same del-last-and-retrigger procedure a human performs —
so the next run's reattempt sees a fresh cache.

### Failure handling (no retries)

A first-attempt job failure is **not** terminal: the CI doctor
(rebase-bot) retries failed jobs on open PRs daily, so the pipeline
reports "will be reattempted" and waits. A failure that persists after
that retry — or a scenario mismatch, which is terminal at once — posts
to the notifications channel with the job links, the PR link and the
failure summary, and the version is marked `FAILED`.

`FAILED` is **sticky**: it is recorded as a marker comment on the
release PR, so later runs re-derive it and perform no further write
actions. A human who retriggers the jobs and gets them green must
therefore also clear that record (delete the
`[zstream-executor] TEST FAILED` comment) for the pipeline to resume
the version; otherwise the remaining steps — upload, PR completion,
the REL_PREP ask — are finished manually with the
`microshift-release` skills. Transient *infrastructure* failures
(VPN down, preflight credential problems, a CI wait outliving its budget,
download/upload errors) are different: they do not fail the version —
the run exits cleanly and the next scheduled run retries them — but each
posts an immediate "will retry, someone may want to take a look"
notification (deduplicated per failure point per version), so a Monday
S3 hiccup gets eyes the same morning instead of after Tuesday's retry.

### Publishing (all tests pass)

1. `download` + `upload` — CI artifacts to the existing S3 location.
2. Slack to `#edge`: version, test summary, S3 links, PR link.
3. Ask a human to move the RPM advisory to **REL_PREP** — the success
   notification carries that request; the pipeline does not perform the
   transition itself. (Errata enforces its own entry criteria — RPMDiff,
   cnv-todo and so on — so the move succeeds only when the advisory is
   actually clean, whoever makes it.)
4. Ask docs for the `docs_approved` label: Jira comment on the release
   ticket (or docs-channel Slack ping) with the shipped version and notes
   link. A human applies the label.

### chai-bot roles, summarized

Deterministic scripts own all orchestration and writes. chai-bot is used
in exactly two places, both read-only and best-effort:

1. **Thursday verdict** on the step 0a evidence (authority rules above).
2. **Failure triage** when testing fails: investigate the failing jobs
   and attach root-cause analysis and suggested next steps to the
   handover notification.

If chai is unavailable, the Thursday run **degrades to the human path**
(posts the question to `#edge`, waits for the Jira label) and the failure
notification ships without analysis (data-only fallback), same as the CI
monitor. A chai outage never blocks or silently advances a release.

### Diagram

```mermaid
flowchart TB
  subgraph sched [Scheduler - systemd timer first, Prow periodic later]
    C1[Thursday 10:00 UTC - entry run]
    C2[Sat / Sun / Mon 13:00 UTC - artifact runs]
    O[zstream_pipeline.py reconciler]
    C1 --> O
    C2 --> O
  end
  subgraph state [Derived state]
    J[(USHIFT / ART Jira tickets)]
    B[(Brew)]
    P[(Release-testing draft PR + Prow jobs)]
    A[(Advisory / Errata status)]
  end
  subgraph s3 [S3]
    SR[(Per-version state record - attempts, verdicts, sent flags)]
    RES[(CI results)]
  end
  CH[chai-bot persona, read-only] -->|Thursday verdict| O
  CH -.->|3x-failure triage| O
  O --> J
  O --> B
  O --> P
  O --> A
  O --> SR
  O -->|ASK ART confirmed| ART[ART tickets - step 0b]
  O -->|escalation / Monday handover| S[#edge]
  O -->|validation failed / 3x CI fail / run heartbeat| N[#edge-notifications]
  O -->|all pass| S2[#edge - success + S3 links]
  O --> RES
  O --> E[Errata - REL_PREP]
  O --> D[Docs - ask for docs_approved]
  H[Human - label or Slack reply] --> J
```

## Rollout

1. **Pilot (week one):** run the reconciler on the existing VPN-connected
   automation host — the machine where these scripts already run manually,
   with VPN, `kinit`, and all credentials in place — on a systemd timer.
   Delivers autonomous Thursdays immediately, with zero new approvals,
   and live-tests the state machine.
2. **Prow migration:** once the reconciler is proven and build-farm
   reachability (VPN, Kerberos keytab, RH CA in the image) is confirmed,
   move hosting to a Prow periodic job in `openshift/release`. The
   migration is a scheduling change, not a rewrite.
3. **If the build farm cannot reach Brew/Errata:** the pilot host remains
   the permanent home for the internal-network steps; only the
   public-facing steps (analysis, CI testing, S3, notifications) would
   move to Prow.

## Impact if unavailable

The pipeline degrades to today's manual process: a human runs the
`microshift-release` scripts step by step. Release quality is unaffected
(the same scripts and gates run either way); the loss is the time of
whoever runs them and the consistency of the Thursday cadence. Blast
radius of the pipeline itself is the edge team's z-stream releases only.

## Recovery when it goes down

- **Detection:** every run posts a heartbeat/error to
  `#edge-notifications` when the run itself fails (as opposed to a release
  step failing), so a dead job is visible the same day — important with
  only three artifact runs per weekend.
- **Response:** any team member can run the same scripts manually from the
  `microshift-release` plugin; the reconciler is idempotent ("create or
  reuse" tickets/PRs), so when the job returns it picks up the state the
  human left behind without duplicating anything.
- **Worst case:** external state is fully re-derivable from
  Jira/Brew/Prow/advisory; the only artifact to restore is the small S3
  state record, and losing it costs at most a duplicate notification or a
  restarted retry counter — never a duplicate external write.

## Cost to team or organization

- Eventually one PR to `openshift/release` (job definition + secrets)
  requiring test-platform review; the pilot phase needs none.
- Scheduler compute is negligible (a short job four times a week on the
  pilot host; comparable to the existing ci-doctor jobs once in Prow).
- Secrets: `JIRA_API_TOKEN`/`JIRA_USERNAME`, `GITLAB_API_TOKEN`, a
  Kerberos **keytab** (replacing interactive `kinit`), AWS credentials,
  `SLACK_WEBHOOK_URL`, `gh` token, chai MCP credentials
  (`CHAI_MCP_URL`/`CHAI_MCP_TOKEN`). The pilot host already has the human
  equivalents of all of these.
- No subscriptions or new services.

## Maintenance cost for the team

- The orchestrator is one Python file plus the existing, unit-tested
  scripts; the step logic already lives in `plugins/microshift-release` and
  is maintained there.
- Expected drift: ART/Jira/Brew/Errata API changes affect the existing
  scripts equally with or without this pipeline; the reconciler adds only
  the state-derivation queries, which mirror checks the scripts already
  make.
- The chai verdict prompt needs occasional review (evidence format,
  verdict schema); the one-directional authority rules cap the blast
  radius of prompt drift.
- Operational toil is the point of the proposal: it removes the weekly
  manual run of the same steps. On-call load is limited to reading the
  notifications.

## Alternatives considered

- **chai-bot as the orchestrator.** Rejected as the backbone: chai personas
  have no network path to Brew/Errata (VPN) or the credentials this
  workflow needs, interactions are request-scoped with a 45-minute hard
  timeout (this workflow spans days), and an autonomous LLM holding write
  access to Errata is not auditable the way a deterministic, gated script
  is. The team's own trajectory agrees: `run-doctor.py` replaced
  LLM-orchestrated fan-out, and `edge-ocp-ci-monitor` moved off Claude
  session continuation in CI. chai-bot is kept where an LLM adds value:
  the verdict and the failure triage.
- **Unconstrained chai yes/no.** Rejected: an LLM able to say yes when the
  rules said no would make the release decision nondeterministic and
  unauditable for an externally-visible action. The one-directional
  authority (confirm or escalate only) keeps the autonomy without the
  liability.
- **Slack interactive buttons for approval.** Rejected for now: requires a
  hosted request-URL endpoint (new infrastructure to run and secure). The
  chai verdict covers the common case; the Jira-label gate covers the
  human path. Buttons can be added later without changing the pipeline.
- **Twice-daily continuous polling.** Rejected in favor of the three
  weekend/morning runs: fewer runs match the day-granularity deadlines,
  and each run advances in-flight work anyway.
- **One long-running job for the whole flow.** Rejected: brew builds and
  bootc MRs take hours to days; schedulers run jobs for minutes. The
  reconciler makes duration irrelevant.
- **Per-version scheduled jobs.** Rejected: one job reconciling all
  tracked versions (4.21 and 4.22 will often be pending simultaneously)
  keeps the scheduling footprint to a single entry.

## Open questions

1. **Brew/Errata reachability from the Prow build farm** — still the main
   feasibility question for the Prow phase. The pilot-on-VM rollout means
   it is no longer a blocker for delivery, only for migration.
2. **chai verdict prompt and schema** — what evidence the persona receives
   (full step 0a output? CVE tracker details?) and the required verdict
   format (confirm / veto / escalate, with citations). Needs a review pass
   with a few historical weeks as test cases.
3. **Notification channel split** — this proposal sends the Monday
   handover and escalations to `#edge`, and validation failures, 3× CI
   failures and run heartbeats to `#edge-notifications`. Confirm the team
   wants two channels or would rather consolidate.
4. **Human-path label mechanics** — for `NEEDS REVIEW` escalations,
   confirm the `art-request-approved` label on the USHIFT tracking ticket
   is the right approval gesture, and who is allowed to apply it.

## Decision

Leave blank until review completes. Record the outcome and any conditions
(e.g., pilot on one version only, chai verdict deferred to a follow-up
with the human label gate in its place).

## Implementation notes (2026-12-03)

Part 2 is implemented as
`plugins/microshift-release/scripts/zstream_executor.py` (dry-run by
default; `--execute` for mutating actions), with unit tests. deltas from
the draft above, decided during implementation:

- **Part 1 runs Friday 09:00 IST** (step 0a → review → ticket creation),
  and the executor runs **Monday–Thursday at 09:00 and 15:00 IST**
  (`cron: 30 3,9 * * 1-4`; Monday morning is the main run, the later
  runs reattempt pending versions). Each stream's artifact deadline is
  **its own release day at 09:00 IST** (5.0/4.22/4.21 Tuesday,
  4.20/4.19 Wednesday, 4.18/4.16 Thursday), judged on a fresh
  validation: a deadline-day run whose artifacts landed overnight still
  proceeds with testing instead of handing over on stale information.
- **Only 4.21 and newer are handled.** Prow release testing exists for
  4.21+; older streams (4.20, 4.19, 4.18, 4.16) release-test on Jenkins
  and are skipped at discovery — they get no testing, no deadline
  handover and no notifications from this pipeline, and continue
  through the existing manual process. Their release days are listed
  above only because the deadline table is shared.
- **Stale build cache is handled programmatically**: on a preflight
  cache miss the executor creates the release-testing PR and runs a new
  `refresh-cache` action in `run_ci-testing.sh` — `manage_build_cache.sh
  dellast` for both arches with the current build's Brew ID, then the
  `/test` cache-job comments — so the next run's reattempt sees a fresh
  cache.
- Once artifacts validate, the executor drives the whole testing →
  publishing chain **serially within one run** (including waiting for CI
  jobs, resumable across runs), rather than one action per run.
  Independent versions advance concurrently (one worker per active
  version) so one version's CI wait does not delay the others.
- **No automatic retries (v1):** release testing runs once; a failure
  posts to the notifications channel for the team to debug and the
  version is marked FAILED. The draft's three-attempt mechanism was
  dropped for v1 simplicity — retriggering is a human decision.
- Notifications go to **#team-ocp-edge-notifications** (the Prow job's
  Slack reporter and the executor's webhooks use the same channel).
- **Prow v1 is stateless per run** (fresh pod): the durable records live
  outside the pod and are derived at the start of every run, each on the
  system that already owns the fact —
  - *terminal test failure*: a `[zstream-executor] TEST FAILED` comment
    on the release-testing PR, so a failed version is never retriggered
    or re-notified. A first-attempt failure is **not** terminal: the CI
    doctor (rebase-bot) retries failed jobs on open PRs daily, and the
    retry ledger is each job's build-attempt count in GCS — two or more
    attempts means the retry ran and failed too.
  - *results uploaded*: the S3 results object itself, so a completion
    retry never repeats the multi-GB download and upload.
  - *deadline handover*: a `[zstream-executor] DEADLINE HANDED OVER`
    marker comment on the Jira tracking ticket (no PR exists at that
    point). This is the one remaining Jira write, and it needs the
    pipeline's Jira account to hold comment permission on USHIFT; when
    the record cannot be written the handover is still delivered, so a
    breached deadline is never silently swallowed.
  - *completion*: the closed PR carrying the completion comment.

  Records read from PR comments count only when authored by release
  automation (a `[bot]` login, or the current user when run by a human),
  and an unreadable lookup is treated as unknown — never as "no record".
- Credentials in Prow reuse the existing secret groups:
  `redhat-et/microshift-dev-access-keys` (Jira + AWS build-cache keys),
  `redhat-et/create-pr-credentials` (GitHub App), `ocp-edge/slack-webhooks`.
- Known gaps for the Prow-hosted chain: brewweb reachability from the
  build farm is unproven (gitlab.cee.redhat.com is reachable; a
  `pj-rehearse` run will settle it). PR creation under the bot identity
  pushes branches directly to openshift/microshift (same-repo PRs, the
  auto-rebase pattern, same App credentials) since GitHub App bots
  cannot own forks — a rehearsal should confirm the push permission.

Part 1 (the Friday decision step with the chai verdict gate) is not yet
automated; today a human runs the `microshift-release` skills manually.
