---
name: innovation-label-check
description: Use when checking whether unlabeled OCPEDGE tickets qualify for the OCPEDGE:Innovation label — evaluates a bounded batch against the reviewed edge-context innovation-labeling policy, caps label writes per run, and spot-checks matches and misses
allowed-tools: Agent, AskUserQuestion, Write, Read, Bash, mcp__plugin_mcp-atlassian_mcp-atlassian__jira_search, mcp__plugin_mcp-atlassian_mcp-atlassian__jira_update_issue
user-invocable: true
argument-hint: "[batch-size:25] [cap:5] [--dry-run]"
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
label: "OCPEDGE:Innovation"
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

## Procedure

### 1. Load the policy

Run `load_policy.py` and read the policy text carefully — including the
non-qualifying list, the evidence rules, and every example. The tests only
validate the document's shape; **you** apply the criteria. Record the version
stamp in the report.

### 2. Fetch the candidate pool

Use MCP `jira_search` with (page through however many results the search returns —
this is a read, batch sizing happens in the next step):

```text
project = OCPEDGE AND labels != "OCPEDGE:Innovation" AND status not in (Closed, "Dev Complete", Testing, "Release Pending") ORDER BY created ASC
```

Tickets with other labels are in scope — only the missing `OCPEDGE:Innovation`
label matters, and the JQL above does not depend on sprint membership. Save the
raw issues JSON to `.reports/innovation_pool.json`.

### 3. Select the batch

```bash
python3 plugins/edge-scrum/bin/innovation_scan.py select \
  --tickets .reports/innovation_pool.json \
  --state .reports/innovation_scan_state.json \
  --batch-size <batch-size> --output .reports/innovation_batch.json
```

The batch is oldest-first, stable, and skips tickets already evaluated in earlier
passes (cursor in the state file) — older tickets are never starved by newer ones.
The output reports `remaining_after_batch` and `complete` so you can tell the user
how much of the backlog is left. Do not hand a bigger batch to the next step than
was selected.

### 4. Evaluate each ticket against the policy

For every ticket in the batch, apply the policy text to the ticket's own content
(summary, description, type, linked roadmap items). Verdicts:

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

### 6. Apply the cap and persist state

```bash
python3 plugins/edge-scrum/bin/innovation_scan.py apply \
  --tickets .reports/innovation_pool.json \
  --state .reports/innovation_scan_state.json \
  --verdicts .reports/innovation_verdicts.json \
  --label-cap <cap> --output .reports/innovation_write_plan.json --write-state
```

`apply` validates every verdict (enums, required criterion + quote for eligible,
quote present in ticket text) and splits eligible results into `to_label` (at most
`cap`, replenished eldest-first) and `carried_forward` (eligible beyond the cap).

### 7. Write labels (dry run first)

Unless `--dry-run` was requested, add the `OCPEDGE:Innovation` label **only to the
tickets in `to_label`** from the write plan — nothing else. Use MCP
`jira_update_issue` and add the label, preserving existing labels.

Carried-forward matches are intentionally not labeled this run. On the next run,
they are re-checked before writing (`recheck_required` in the state file): re-verify
each ticket still qualifies, then include the re-verdicts in that run's batch.

### 8. Report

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
- Never take "the newest N" — always continue the stable oldest-first pass.
- Keep the run read-only for the pilot: until a pilot batch has been spot-checked and its verdicts look sound, pass `--dry-run` (or simply skip step 7).
