---
name: innovation-label-check
description: Use when checking whether unlabeled OCPEDGE tickets qualify for the OCPEDGE:Innovation label — evaluates a bounded batch against the reviewed edge-context innovation-labeling policy, caps label writes per run, and spot-checks matches and misses
allowed-tools: Agent, AskUserQuestion, Write, Read, Bash, mcp__plugin_mcp-atlassian_mcp-atlassian__jira_search, mcp__plugin_mcp-atlassian_mcp-atlassian__jira_get_issue, mcp__plugin_mcp-atlassian_mcp-atlassian__jira_update_issue
user-invocable: true
argument-hint: "[--write] [batch-size:25] [cap:5]"
---

# Innovation Label Eligibility Check

You are running the `OCPEDGE:Innovation` eligibility check for the OCPEDGE team.
The goal is to evaluate **every in-scope ticket** over time — one bounded batch per
run. The batch size controls how much work happens per run, **not** which tickets
qualify.

**The eligibility criteria are NOT in this skill.** They live in the reviewed
policy document `procedures/innovation-labeling.md` in the
[openshift-eng/edge-context](https://github.com/openshift-eng/edge-context/pull/123)
repo. Load it at runtime:

```bash
python3 plugins/edge-scrum/bin/load_policy.py --ref <reviewed-ref>
```

`load_policy.py` fetches the document via the authenticated `gh` CLI and prints a
version stamp (`repo@ref path (blob …)`) followed by the policy text. If it fails,
**stop** — do not decide eligibility from memory or guesses. When the wording of
the policy changes, re-scan affected tickets.

## Configuration

```yaml
label: "OCPEDGE:Innovation"   # per project (policy "Scope"): USHIFT uses
                              # USHIFT:Innovation; scan ONE project per run
issue_types: ["Epic", "Spike", "Story", "Task"]  # policy scope; Bugs never qualify
project: OCPEDGE
batch_size: 25        # pilot size per run; raise only if a full read-only scan
                      # fits the run's runtime and API budget
label_cap: 5          # MAX label additions per run (production guard against a
                      # bad classification rule mislabeling the whole backlog)
state_file: .reports/innovation_scan_state.json
reports_dir: .reports
# Done-ish statuses excluded from scope (Edge Scrum Law 07):
# Closed, Dev Complete, Testing, Release Pending
```

To scan MicroShift instead, run the same flow with project `USHIFT`, the label
`USHIFT:Innovation`, the pool/JQL adjusted accordingly, and `--label
USHIFT:Innovation` passed to every `innovation_scan.py` command. One project
per run: an idea counts toward the KR exactly once.

### Rollout and operations

- **Trigger**: this is a separate on-demand job (`/innovation-label-check`) — it
  is NOT part of the weekly report, which stays read-only; weekly-report
  integration is optional, not an acceptance criterion of this skill.
- **Cadence**: weekly until the initial pass reports `complete: true`; after
  that, changed tickets and policy revisions surface automatically via the
  revision/policy tracking in the state file. Any restart frequency is safe:
  the cursor and retryable state make a missed run harmless.
- **Authorized Jira identity**: writes use the same authenticated identity as
  the rest of the plugin (`JIRA_USERNAME` via `mcp-atlassian`). Only the write
  step (below) is authorized to mutate issues, only via an explicit add-label
  operation, and only for tickets in `to_label`.

## Procedure

### 1. Load the policy

Run `load_policy.py` and read the policy text carefully — including the
non-qualifying list, the evidence rules, and every example. The tests only
validate the document's shape; **you** apply the criteria. Record the version
stamp in the report.

### 2. Fetch the candidate pool

Use MCP `jira_search` (page through however many results the search returns —
this is a read, batch sizing happens in the next step):

```text
project = OCPEDGE AND (labels IS EMPTY OR labels NOT IN ("OCPEDGE:Innovation")) AND issuetype in (Epic, Spike, Story, Task) AND status not in (Closed, "Dev Complete", Testing, "Release Pending") ORDER BY created ASC
```

Both tickets with no Labels at all and tickets with other labels are in scope —
only the missing `OCPEDGE:Innovation` label matters, and the query does not
depend on sprint membership. (The `labels IS EMPTY OR` form exists because a
bare `labels != "OCPEDGE:Innovation"` clause silently drops tickets whose
Labels field is empty.) Save the raw issues JSON to `.reports/innovation_pool.json`.

### 3. Select the batch

```bash
python3 plugins/edge-scrum/bin/innovation_scan.py select \
  --tickets .reports/innovation_pool.json \
  --state .reports/innovation_scan_state.json \
  --batch-size <batch-size> --policy-version "<stamp from step 1>" \
  --output .reports/innovation_batch.json
```

The batch is oldest-first, stable, and skips tickets already evaluated **at the
same revision and policy version** — older tickets are never starved by newer
ones, and changed tickets or a changed policy are automatically re-evaluated.
Tickets awaiting recheck (carried past the cap, or with a previously failed
write) are always re-selected first; `recheck_due` lists them. The output
reports `remaining_after_batch` and `complete` so you can tell the user how much
of the backlog is left. Do not hand a bigger batch to the next step than was
selected.

### 4. Evaluate each ticket against the policy

For every ticket in the batch, apply the policy text to the ticket's own content
(summary, description, type, parent chain). The policy's scope rules:

- **Issue types**: only Epic, Spike, Story, and Task. Bugs never qualify.
- **Evidence**: a Product Innovation requires an **explicit note that the work is
  not on the PM roadmap**. A missing Jira parent or Feature/Initiative link is
  **not** proof of that — Stories and epic Spikes legitimately link to their
  Epic, and unrefined Epics lack links; link structure alone must never produce
  an `eligible` verdict.
- **Deduplication**: an idea is labeled **exactly once, in exactly one project**.
  Label the single most senior issue that carries the innovation — the Epic if
  the whole effort is innovative, otherwise the Spike/Story/Task that
  introduces it. Before finalizing an `eligible` verdict, use MCP
  `jira_get_issue` on the ticket's **parent chain** and verify no senior issue
  already carries either project's Innovation label; if the idea clearly
  belongs to the other project (USHIFT vs OCPEDGE), it is labeled there only —
  never in both.

Verdicts:

| Verdict | When |
|---------|------|
| `eligible` | The ticket's own content is sufficient to decide and matches a qualifying category (Product or Engineering Innovation) |
| `not-eligible` | The content clearly falls in the non-qualifying list (bug fix, tech-debt refactor, routine CI, docs, optimization without a change of approach) |
| `insufficient-evidence` | Evidence is missing or ambiguous — **leave the ticket unchanged**; a missed candidate can be labeled later, a wrong label is noise in the KR measurement |

For each `eligible` verdict you MUST record:

- `key`
- `criterion` — the matched category as named in the policy
- `evidence_quote` — an exact quote from the ticket summary/description supporting the verdict (the script verifies the quote appears in the ticket)
- `rationale` — why this is innovation, not improvement of what exists

Write all verdicts to `.reports/innovation_verdicts.json` as a JSON list.

### 5. Spot-check

Before applying, spot-check a mix of **matches and misses** against the criteria:
pick at least 2 eligible and at least 2 non-eligible/insufficient verdicts and
re-read those tickets against the policy, including the borderline framing ("does
this change what the team or product can do, or only improve what exists?").
Correct any verdicts before proceeding.

### 6. Produce the write plan (always a dry run)

```bash
python3 plugins/edge-scrum/bin/innovation_scan.py apply \
  --tickets .reports/innovation_pool.json \
  --state .reports/innovation_scan_state.json \
  --verdicts .reports/innovation_verdicts.json \
  --label-cap <cap> --output .reports/innovation_write_plan.json
```

`apply` validates every verdict (enums, required criterion + quote for eligible,
quote present in ticket text, issue type in scope, parent not already labeled
within the pool) and splits eligible results into `to_label` (at most `cap`,
replenished eldest-first; if a parent and child are both eligible, the parent
wins and the child is demoted) and `carried_forward` (eligible beyond the cap).
**`apply` never touches the state file** — progress is recorded only at step 8,
after the write outcome is known, so a dry run or a failed write can never make
a later scan skip a ticket that never received the label.

### 7. Write labels (skipped in dry-run mode — the default for pilots)

Only if `--write` was passed (without it this whole step is skipped — the run is a dry run): for each ticket in `to_label`, **right before the
write**, re-read the ticket with MCP `jira_get_issue` and confirm ALL of:

1. It is still in scope (not done-ish, still missing `OCPEDGE:Innovation`)
2. Its evidence-relevant content is unchanged from what was evaluated
   (compare the summary/description against the evidence quote; if the
   `updated` timestamp advanced past evaluation, re-verdict instead of writing)
3. The label is not already present (someone may have labeled it meanwhile)

If any check fails, do not write that ticket — record it as failed and move on.
Otherwise add the label with an **explicit add-label operation**
(`jira_add_label` if available; otherwise `jira_update_issue` appending to the
list of existing labels read in the re-check above — never a labels overwrite).
Record the actual outcomes in `.reports/innovation_outcomes.json`:

```json
{"labeled": ["OCPEDGE-1"], "failed": [{"key": "OCPEDGE-3", "why": "out of scope on re-read"}]}
```

Carried-forward matches are intentionally not written this run; `select` will
re-select them next run (`recheck_required`), where they must be re-verified
before writing.

### 8. Commit progress with the known outcomes

```bash
python3 plugins/edge-scrum/bin/innovation_scan.py commit \
  --tickets .reports/innovation_pool.json \
  --state .reports/innovation_scan_state.json \
  --verdicts .reports/innovation_verdicts.json \
  --outcomes .reports/innovation_outcomes.json \
  --label-cap <cap> --policy-version "<stamp from step 1>"
```

`commit` records progress only for tickets whose outcome is known: resolved
verdicts (not-eligible, insufficient-evidence, eligible + labeled) are marked
evaluated at their current revision and cleared from every carry list; eligible
tickets whose write failed or was never attempted stay retryable and are
re-selected next run. In a pure dry run, `outcomes` is `{"labeled": [], "failed": []}`
— and eligible tickets still wait for their write later.

Run it even for dry runs: commit also records non-eligible verdicts so progress
isn't re-done. A `commit` error leaves the state file untouched.

### 9. Report

Write `.reports/innovation_check_<YYYY-MM-DD>.md`:

1. **Summary** — batch size, verdict counts, labels written, carried forward, backlog progress (`remaining_after_batch`/`complete`)
2. **Policy version** — the stamp from step 1
3. **Eligible** — per ticket: key, matched criterion, evidence quote, rationale
4. **Not eligible** — per ticket: key + rationale
5. **Insufficient evidence** — per ticket: key + what evidence is missing
6. **Spot-check notes** — what was re-read and what (if anything) changed
7. **Next run** — remaining backlog size, carried-forward tickets to recheck

## Rules

- Never decide eligibility from anything other than the loaded policy text plus the ticket's own content.
- Never write the label outside the `to_label` list, and never exceed the cap.
- Never overwrite labels — always an explicit add operation, after the pre-write re-read.
- Never persist state before write outcomes are known; `apply` is always a dry run, `commit` runs last.
- Never take "the newest N" — always continue the stable oldest-first pass.
- Dry-run is the default: labeling requires the explicit `--write` argument. Until a pilot batch has been spot-checked and its verdicts look sound, run without `--write`.

### Stage verification (before production writes)

Verify against a Stage/rest Jira project that:

1. An eligible ticket receives the label; its existing labels are preserved
2. Non-qualifying tickets are left untouched
3. A rerun with no verdict changes makes no edit (idempotent)
4. A failed write is retried and succeeds on the next run (retryable state)
5. `apply` alone never modifies the state file
