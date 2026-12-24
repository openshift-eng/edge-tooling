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

Playbooks under [`chai/`](chai/) are for the chai-bot coordinator, not Claude Code. Register them with chai-bot from `plugins/edge-scrum/chai/`. They are read-only (except `weekly-report` in triage mode with `writes: true`, which makes the triage task's Jira writes), ask no questions and use no sub-agents.

| Skill | What it does |
|-------|--------------|
| [`scrum-context`](chai/scrum-context/SKILL.md) | Current sprint and week, release phases, ceremonies, team availability per sprint |
| [`weekly-report`](chai/weekly-report/SKILL.md) | The weekly report of edge-context decision 0018 (top post with the sprint health and release lines, bug lines and owner-mentioned actions in the thread, Sprint, Features and Bugs sections on its page), the sprint-end check-in (top message, CC line, and check-in page with story point suggestions) and bug triage (decision 0026) |

`weekly-report` runs [`bin/weekly_report_files.py`](bin/weekly_report_files.py) in the code sandbox. The script decides every Jira query, its paging and its retries; chai-bot fetches one round of requests at a time, passes the results by reference (`query_jira` pages by `result_id`, keyed by request ID, the rest with `compact`; nothing retyped), and the script returns the next round or the finished report, which chai-bot posts exactly as returned. A search that fails, comes back cut off or without its request's fields (every issue of a sprint page must carry `project`, which the sprint fetch requests for this check), or has no usable `result_id`, is sent again on its own in the next round, once; the searches that worked are not sent again. A required search that still fails stops the report; an optional one leaves only its list out. A shortened Sprint value on a velocity page is not read again: chai-bot keeps a long value's newest sprints, so when a closed sprint is among them the ticket is credited to its latest sprint as kept; otherwise it is credited by its resolution date. Repeated fetch problems are summarised as one line (two tickets named and how many more). A round that cannot be filed at all (a call left out, results that do not match the requests) is asked for again, at most twice, then the report is not posted; a round with a Jira write is never asked for again. A wrong figure is never posted. Calls made at once can answer in any order, so an answer that names what it was asked for (an issue read, a pull request's state, a person's mention) is filed under that request; the rest are filed by call order. An issue or person lookup chai-bot added (asked twice, or never asked) is dropped unread when every request still has exactly one answer naming it, instead of the whole round being asked for again. A failed answer, which names nothing, still has its round asked for again; a round with a Jira write drops nothing and is never retried. One that names another request, and cannot be filed by name, is asked for once more and otherwise never used: the mention stays a plain name, the issue is listed as not checked. The steps are the weekly report's shared fetch plan (each Jira list fetched once for all sections, in waves), with [`bin/chai_jira_adapter.py`](bin/chai_jira_adapter.py) parsing `query_jira` pages and the other [`bin/`](bin/) scripts computing the report. [`bin/tests/test_weekly_report_files.py`](bin/tests/test_weekly_report_files.py) runs the chain test's scenarios through the script and requires the same output. It leaves out the optional velocity store and a world that changes mid-run, which the script does not model. The sandbox has no network, so chai-bot fetches every `bin/*.py` that GitHub's contents API lists for `bin/` and loads them as stored results. The sandbox checks each file against the listing's git blob SHA and runs nothing when one is missing or different. [`bin/tests/test_weekly_report_skill.py`](bin/tests/test_weekly_report_skill.py) runs the skill's own code blocks.

The weekly report posts a short top message (status, the sprint health line, one line per release in progress, how many people have items) and, in its thread, a CC line mentioning everyone with items. [`bin/weekly_report_html.py`](bin/weekly_report_html.py) builds the **HTML report**, where each section's detail lives, from the same data: the team actions, then one part each, in its own colour, for Sprint health (the top post's sprint line, the stage's cards with the team velocity (the average of the last 3 closed sprints, the usual pace rather than this sprint's), this sprint's availability and how many people have more work left than fits in the days left, or at planning more committed than their sprint target (a count only: decision 0018 shows no per-person load; on the sprint's last day that day is what is left), plus the next sprint's availability in the final week, where a holiday week shows; a short "Why": tickets still To Do past the first week that are too big for the days left at their assignee's pace (a 3 SP story with two weeks left still fits; not in the final week, where the sprint-end check-in lists every open ticket), blocked and parked counts; then the tickets to act on now), Features (the release cards, each release's features with a progress bar, those with a problem first, then every feature and epic item by person), Bugs (the lists with bugs in them; the empty ones on one line) and CVEs. Pick a name and only that person's items stay, in every part (a release keeps its header; its team-wide lines are hidden). chai-bot attaches it after the CC line. "No epic" is checked only for Stories and Tasks: never for bugs (Vulnerability and Weakness count as bugs) or spikes (often standalone on purpose, law 02). The sprint-end check-in posts the same way: a top message with one line per kind of ticket (tickets that look finished, never started, still in progress, in progress but in no sprint, with no component, not checked, with no owner), each naming the tickets first and what their owners do, plus counts of tickets with no story points in this sprint and the next; a CC line tagging everyone with tickets; and the **check-in page** (`render_checkin`), one section per kind with what it means, what to do, a Jira link opening its tickets for bulk edits and a suggested component where one fits, filterable by name. It offers no buttons and changes nothing in Jira: each owner updates their own tickets. The page also suggests story points for up to 25 of the next sprint's unpointed tickets (the rest are counted, and a ticket whose description could not be read gets no suggestion, so its assignee sizes it alone), in a Suggested points column next to each ticket (chai-bot judges them; the assignee accepts or changes each value in Jira).

**Release colour and top post.** The rules are shared with the Claude Code skills in [`bin/_scrum_rules.py`](bin/_scrum_rules.py).

- Red when the open story points are more than the team can do in the development sprints left, or when a third or more of the active features (rounded up: 7 of 19) have a red finding. Fewer red features make it yellow.
- Five lines: the title (short sprint name, week, release and phase); the sprint ("Sprint 299: 118 SP committed, capacity 51 SP (67 over) · 27 tickets need points"); the release ("5.2: 19 active features (22 more inactive) · 5 sprints left · open work fits") with, indented under it, the counts out of the active features ("4 serious (red at 7) · 1 blocked · 2 no SME"), or in refinement how many are refinement-ready; how many people have items. The page's Features tab gives the why.
- The thread starts with the bug lines (counts and who acts). "Assign SMEs" lists only active features.

**Features in development.**

- Progress label: "N development sprints left, X% done (Y% expected by now): on track / slightly behind / behind schedule". Expected % is the share of development sprints finished before pencils down. When behind, or 0% done late or at risk, it adds "close finished or no longer needed issues if the % is below the real progress".
- Percent done counts each open unpointed issue at the pointed issues' average size. A story closed as Duplicate, Won't Do or Obsolete is no progress.
- A feature whose open story points can't fit in the sprints left, even if its assignees did nothing else, is flagged.
- An epic is flagged "not sized" only from To Do on: a New or Planning epic is still being refined.
- A missing Doc Contact is flagged (ℹ️) but never makes a feature not ready.

**Refinement.**

- Refined in practice: a feature with an epic that has stories or tasks (not OSDOCS or a docs epic; a testing epic counts). Its open refinement spike becomes a ⚠️ "close refinement spike" to-do, in both reports, and the feature stays green.
- The checklist shows an open refinement spike in its progress colour (yellow, then red in the final week), not a ✗. A spike outside the refinement sprint keeps its ✓, with a separate ✗ "not in the refinement sprint" item.
- The release line counts features in groups that add up: refinement-ready, only the spike still open, items to do. Refinement coverage is shown only in the refinement report.

**Test plans** (QE rule: a comment on the test plan spike with the reason, in any wording, never a label).

- Checked in the refinement sprint from its second week. A test plan PR in openshift-eng/edge-context, linked to the spike or named in a comment or the description, is accepted as it is.
- Only a spike with no PR and a comment that reads like "not needed" goes to chai-bot, which judges whether it explains why no test plan is needed.
- With a PR or such a comment: ⚠️ "close test plan spike", and the feature stays green. With neither: "no test plan PR yet", yellow, as is a missing test plan spike. A spike that couldn't be read or judged shows as not checked.
- A blank or `unassigned_jira` QA Contact doesn't skip the check. In development, a refined feature whose test plan spike is still open gets ⚠️ "refined: finish test plan spike" for its QA Contact.

**Initiatives.** Checked like Features once refined: in the refinement sprint when their status is Refinement, later also when a refinement spike blocks them (one small query per In Progress Initiative). The others are only listed, New ones under "Not started" and ongoing ones (Z-stream, CI, tech debt) under "Initiatives not refined", and never set the colour or the scope.

**The page.**

- Sprint, Features, Bugs and CVEs are tabs (large glowing pills, so they read as buttons): one shown at a time and kept in the link (`#features`), with the team actions above them. Picking a name keeps only the tabs with that person's items, with their counts.
- Each feature is a sortable table row: status and priority, SME, progress bar (the expected point marked) or, in refinement, the checklist, items to fix, to-dos. It opens to its items grouped by epic, its to-dos, the full checklist and its epics table (each epic's own %).
- Bugs: triaged this week (always shown, folded), couldn't triage, ON_QA not verified, no person assigned, New for over 6 months, possibly ours, SNO to check, Blocker or Critical with no assignee, and one folded CVE line per workstream, each with "Open all N in Jira". Every bug query is optional and runs in a wave the report already makes, so a failed one leaves only its list out.

**Bug triage** (`mode: "triage"`, decision 0026, rules in [`bin/_bug_rules.py`](bin/_bug_rules.py)): the weekday task fills only empty step 1 fields of the team's new bugs (customer cases first, up to 10 a run; the rest wait for the next run), asks chai-bot to judge Severity, Priority, Affects Version and Story Points from a short brief of each bug, comments once per bug and adds the `chai-bot-edge-triaged` label. Two Jira queries find the bugs: the team's OCPBUGS components in New and USHIFT bugs in To Do, filed in the last 6 months, without that label; a third finds those of them that already have chai-bot's triage comment. Just before writing, each bug is read again: one no longer in New / To Do is left alone, and only fields still empty are written. A bug whose update fails gets no comment and no label, so the next run tries it again; the label is added only after the comment is posted, and a bug whose comment was posted without its label gets only the label next run (found by the third query), never a second comment. SNO bugs only listed for the team lead get no label and are counted in the post. Its calls are made at once and filed by the issue or person each answer names (6 rounds and one judgement for 10 bugs); each comment is the script's stored text, placed with `embeds`; writes start only in the first 40 minutes of the run. A write round is never sent twice: if its results cannot be matched, the run stops and says some writes may have been made, so a team lead checks those bugs in Jira. A bug whose update went through but whose comment failed is named in the post with the error; when that update set its last empty field it is not picked again, so a team lead checks the bug in Jira first: if chai-bot's triage comment is there (the reply may have been lost after Jira stored it), they add only the label; if not, they post the triage comment by hand, then add the label (never the label alone). A read after the update that does not show a field is named in the post too ("not shown"). The test task (`writes` left out) writes nothing and posts what it would set.

#### `scrum-context`

Read-only. Answers "where are we in the sprint and release cycle?" for other chai-bot skills: current sprint and week, a release's refinement / development / pencils-down / branch-cut sprints and phase, next ceremony dates, and next sprint's team availability. Sources: board 11479 sprints, Product Pages, and the OpenShift Edge calendar; date logic runs in [`bin/scrum_context.py`](bin/scrum_context.py). Availability requires the `ROSTER_SOURCE` setting described in [`chai/scrum-context/SKILL.md`](chai/scrum-context/SKILL.md).
