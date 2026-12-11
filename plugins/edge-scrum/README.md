# Edge Scrum Plugin

Agents, skills, and workflows for scrum process management on the OpenShift Edge team.

## Reference Documents

**[`Edge-Scrum-Laws.md`](references/Edge-Scrum-Laws.md)** — A condensed, agent-oriented copy of the team's rules; [openshift-eng/edge-context](https://github.com/openshift-eng/edge-context) is authoritative (see its Source of Truth section). Skills and agents load specific law files from [`references/laws/`](references/laws/) at runtime. It defines:

- **Team roster** — 18 team members with Jira usernames and per-sprint SP targets, which are used **only as a roster fallback** when the team's velocity can't be measured (capacity is otherwise planned against measured velocity — decision 0015)
- **Jira projects** — OCPEDGE, OCPBUGS, OCPSTRAT, USHIFT and their roles
- **Issue types and sizing** — Story/Spike/Task/Bug (fibonacci SP), Epic/Feature/Initiative (T-shirt sizes)
- **Workflow states** — per issue type, including the OCPBUGS bug lifecycle
- **Sprint policies** — team-velocity planning (~8 SP/person soft guideline), bug handling
- **Bug triage process** — severity, priority, target versions, PR title format
- **Epic and feature refinement** — required fields, description template, SME responsibilities
- **Key roles** — SME, Epic Assignee, Scrum Master, Team Lead, Payload Manager

## Components

### MCP Servers

**`mcp-atlassian`** — Jira integration via the `mcp-atlassian` container server.

Connects Claude to the Red Hat Jira instance (`redhat.atlassian.net`) so skills and agents can query issues, sprints, epics, and project metadata without leaving the CLI.

**Required environment variables:**

*Note:* There are likely multiple locations that these need to be set (ex: `.bashrc`, `.zshrc`, `.profile`)

| Variable | Description |
|----------|-------------|
| `JIRA_USERNAME` | Your Red Hat Jira username (email) |
| `JIRA_API_TOKEN` | Jira API token |

The server runs via Podman (`ghcr.io/sooperset/mcp-atlassian:latest`) and is configured in [`.mcp.json`](.mcp.json).

---

### Skills

#### `release-health`

Analyzes the health of an OCP release cycle. Traverses the full Jira hierarchy — Features/Initiatives (OCPSTRAT) → Epics (OCPEDGE) → Stories/Tasks/Bugs — and produces a structured report with risk assessment, refinement gaps, sprint forecasting, and prioritized actions.

**Usage:**

```shell
/release-health [version] [sprint-range] [bc:branch-cut-sprint]
```

| Example | Description |
|---------|-------------|
| `/release-health` | Interactive mode — prompts for all parameters |
| `/release-health 4.19 281-285 bc:285` | Analyze OCP 4.19, sprints 281–285, branch cut at sprint 285 |
| `/release-health 4.20` | Prompts for sprint range |

**What it produces:**

1. **Executive Summary** — overall release health at a glance
2. **Release Dashboard** — one-line status per Feature/Initiative
3. **Feature/Initiative Detail** — per-feature breakdown with Epic rollups and action items
4. **Epic Detail** — issue-level view for active or at-risk epics
5. **Risk Register** — all risks sorted by severity (schedule, staffing, refinement, blocked work)
6. **Refinement Backlog** — issues needing grooming
7. **Sprint Forecast** — velocity-based projection through branch cut
8. **Recommended Actions** — prioritized, owner-assigned

Output is saved to `.reports/release_health_{version}_{YYYY-MM-DD}.md`.

See [`skills/release-health/README.md`](skills/release-health/README.md) for full usage details.

#### `innovation-label-check`

Checks whether OCPEDGE tickets missing the `OCPEDGE:Innovation` label qualify for it — evaluated against the **reviewed policy** [`procedures/innovation-labeling.md`](https://github.com/openshift-eng/edge-context/blob/main/procedures/innovation-labeling.md) in edge-context ([PR #123](https://github.com/openshift-eng/edge-context/pull/123)), fetched at runtime by [`bin/load_policy.py`](bin/load_policy.py) via `gh`. The criteria live only in that document — never in the code. Scope per the policy: only Epic/Spike/Story/Task (Bugs never qualify), one project and one label per run (USHIFT uses `USHIFT:Innovation` via `--label`), the **single most senior issue** is labeled exactly once, and Product-type eligibility needs an explicit not-on-the-PM-roadmap note — link structure alone is never proof. Each ticket gets a verdict (`eligible` / `not-eligible` / `insufficient-evidence`); eligible verdicts must name the matched category and quote supporting ticket text, which [`bin/innovation_scan.py`](bin/innovation_scan.py) verifies, along with scope and parent-dedup invariants. Batches are bounded (pilot: 25/run) but cover the whole backlog over time in a stable oldest-first order — tickets with no labels at all and tickets with other labels are both in scope, and changed tickets or changed policy versions are automatically re-evaluated. Label writes are **dry by default** (`--write` to enable), capped at 5 per run, with a mandatory pre-write re-read of each ticket (still in scope, evidence unchanged, label not yet present) and an explicit add-label operation that preserves existing labels; state is committed only after write outcomes are known, so a dry run or a failed write leaves the ticket retryable instead of skipped. Independent of sprint membership; done-ish statuses are excluded per law 07.

**Usage:**

```shell
/innovation-label-check [--write] [batch-size:25] [cap:5]
```

See [`skills/innovation-label-check/SKILL.md`](skills/innovation-label-check/SKILL.md) for the full procedure.

#### `release-planning`

Assesses whether the team can deliver planned scope within remaining time. Classifies targeted features as active or dormant on evidence, filters out-of-release work, then runs a data-quality gate and deterministic checks — capacity, timeline, assignment, bug load, sizing, composite — and draws a cut line through the PM-ranked feature list. The report leads with decisions and shows the formula behind every figure.

**Usage:**

```shell
/release-planning [version] [sprint-range] [bc:branch-cut-sprint] [pd:pencils-down-sprint] [--component <component>]
```

| Example | Description |
|---------|-------------|
| `/release-planning` | Interactive mode — prompts for all parameters |
| `/release-planning 5.0 287-292 bc:292` | Analyze OCP 5.0, sprints 287–292, branch cut at 292 |
| `/release-planning 5.0 287-292 bc:292 pd:291` | Same, with pencils down at sprint 291 |
| `/release-planning 5.0 287-292 bc:292 --component TNA` | Filtered to TNA features only |

**Pencils down** is when all feature code must be merged. **Branch cut** is when the release branch is created. Feature timeline risk is measured against pencils down. If `pd:` is omitted, it defaults to the branch cut sprint.

**What it produces** (`.reports/release_planning_{version}_{date}.md`):

1. **Verdict** — overall risk, pointed scope vs capacity, hidden (unpointed) scope as a range, gap
2. **Decisions needed this week** — up to five rows with what it frees, an owner role and a deadline
3. **Where the cut line falls** — active features in PM rank order with cumulative SP against capacity
4. **People far above the soft guideline** — assigned vs capacity, unpointed work shown separately, roster drift flagged
5. **Not started (focus priorities)** — Blocker/Critical/Major features still in New with no evidence of work; lower priorities are listed in the appendix only
6. **Process gaps** — roster drift, just-in-time pointing, missing SMEs, sizing, excluded epics
7. **How the numbers are computed** — formula, inputs and result for every headline figure
8. **Appendix** (collapsible) — full composite, timeline, capacity, data-quality, assignment, bug-load and sizing tables

The method, thresholds and known limitations are documented in [`references/release-planning-method.md`](references/release-planning-method.md).

Output is saved to `.reports/release_planning_{version}_{YYYY-MM-DD}.md`.

---

### chai-bot Skills

Playbooks under [`chai/`](chai/) are for the chai-bot coordinator, not Claude Code. Register them with chai-bot from `plugins/edge-scrum/chai/`. They are read-only, ask no questions and use no sub-agents.

| Skill | What it does |
|-------|--------------|
| [`scrum-context`](chai/scrum-context/SKILL.md) | Current sprint and week, release phases, ceremonies, team availability per sprint |
| [`weekly-report`](chai/weekly-report/SKILL.md) | The weekly report of edge-context decision 0018 (3-line post, details and owner-mentioned actions in the thread), and the sprint-end check-in (top message, CC line and check-in page) |

`weekly-report` runs [`bin/weekly_report_files.py`](bin/weekly_report_files.py) in the code sandbox. The script decides every Jira query, its paging and its retries; chai-bot fetches one round of requests at a time, passes the results by reference (`query_jira` pages by `result_id`, keyed by request ID, the rest with `compact`; nothing retyped), and the script returns the next round or the finished report, which chai-bot posts exactly as returned. A round whose results do not match its requests (a call left out, or a page without its request's fields: every issue of a sprint page must carry `project`, which the sprint fetch requests for this check, and of a velocity page its Sprint field naming that sprint) is asked for again, at most twice, then the report is not posted; a wrong figure is never posted. Results are matched to calls by order, so an answer that must name its request (an issue read, a pull request's state, a person's mention, a release schedule) and names another, as when a call was made out of order, is asked for once more and otherwise never used: the mention stays a plain name, the issue is listed as not checked. The steps are the weekly report's shared fetch plan (each Jira list fetched once for all sections, in waves), with [`bin/chai_jira_adapter.py`](bin/chai_jira_adapter.py) parsing `query_jira` pages and the other [`bin/`](bin/) scripts computing the report. [`bin/tests/test_weekly_report_files.py`](bin/tests/test_weekly_report_files.py) runs the chain test's scenarios through the script and requires the same output. It leaves out the optional velocity store and a world that changes mid-run, which the script does not model. The sandbox has no network, so chai-bot fetches every `bin/*.py` that GitHub's contents API lists for `bin/` and loads them as stored results. The sandbox checks each file against the listing's git blob SHA and runs nothing when one is missing or different. [`bin/tests/test_weekly_report_skill.py`](bin/tests/test_weekly_report_skill.py) runs the skill's own code blocks.

The weekly report posts a short top message (status, biggest risk, how many people have items) and, in its thread, a CC line mentioning everyone with items. [`bin/weekly_report_html.py`](bin/weekly_report_html.py) builds the **HTML report**, where each section's detail lives, from the same data: cards for the week's stage, the team actions and every finding for everyone in one table (person, issue, summary, type, section, problem, what to do), filterable by person and section. chai-bot attaches it after the CC line. "No epic" is checked only for Stories and Tasks: never for bugs (Vulnerability and Weakness count as bugs) or spikes (often standalone on purpose, law 02). The sprint-end check-in posts the same way: a top message with one line per kind of ticket (tickets that look finished, never started, still in progress, in progress but in no sprint, with no component, not checked, with no owner), each naming the tickets first and what their owners do; a CC line tagging everyone with tickets; and the **check-in page** (`render_checkin`), one section per kind with what it means, what to do, a Jira link opening its tickets for bulk edits and a suggested component where one fits, filterable by name. It offers no buttons and changes nothing in Jira: each owner updates their own tickets.

#### `scrum-context`

Read-only. Answers "where are we in the sprint and release cycle?" for other chai-bot skills: current sprint and week, a release's refinement / development / pencils-down / branch-cut sprints and phase, next ceremony dates, and next sprint's team availability. Sources: board 11479 sprints, Product Pages, and the OpenShift Edge calendar; date logic runs in [`bin/scrum_context.py`](bin/scrum_context.py). Availability requires the `ROSTER_SOURCE` setting described in [`chai/scrum-context/SKILL.md`](chai/scrum-context/SKILL.md).
