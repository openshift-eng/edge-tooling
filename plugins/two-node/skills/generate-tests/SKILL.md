---
name: two-node:generate-tests
argument-hint: <jira-ticket-id>
description: Generate Ginkgo e2e test cases for a TNF/TNA (two-node/OpenShift edge) Jira ticket
user-invocable: true
allowed-tools: Bash, Read, Write, Glob, Grep, WebFetch, mcp__jira__jira_get_issue, mcp__jira__jira_search
---

# two-node:generate-tests

## Synopsis

```bash
/two-node:generate-tests JIRA-TICKET-ID
```

## Description

Generate comprehensive Ginkgo e2e test coverage for TNF/TNA (two-node and HA OpenShift edge) features based on Jira tickets.

**NOTE**: For other projects or to customize this workflow, see the generic template in the microshift-dev instance (`plugins/microshift-dev/skills/generate-tests/TEMPLATE.md` in the edge-tooling checkout).

**Target profile**: This skill defines the target-agnostic generation
pipeline. Target-specific facts — test-tree layout, keyword/resource
discovery rules, validation commands, harness constraints — live in
`profile.md` alongside this skill and must be read before generating tests.

## Prerequisites

**Jira Access**: This command requires access to Red Hat Jira (https://redhat.atlassian.net).

- Ensure you're logged into Red Hat Jira in your browser before running this command
- Login at: https://redhat.atlassian.net

**Fallback**: If Jira access fails, you'll be prompted to manually provide:

- Ticket description and acceptance criteria
- Links to GitHub PRs
- Feature documentation

## Implementation Steps

### Step 1: Analyze the Ticket

Walk the ticket's context **top-down**, not just its direct links:

- Fetch the Jira ticket (OCPSTRAT feature or OCPEDGE story) from `https://redhat.atlassian.net/browse/<JIRA-TICKET-ID>`
- Extract feature description, acceptance criteria, and technical details
- **Walk the hierarchy generically — don't assume the analyzed ticket is a
  story or that its parent is an epic.** Identify the analyzed ticket's
  parent, whatever type it is (epic, feature, initiative), and list
  everything at the analyzed ticket's own level under that parent
  (siblings) — plus everything one level below the analyzed ticket itself
  (its children), not only tickets directly linked from it. For each item
  found, capture: summary, status, assignee, and any implementing PR
- Check the parent and one level of siblings for interacting behavior
  (e.g., a CA-consolidation feature that changes what a renewal test should
  assert)
- **Scope-boundedness gate**: if the analyzed ticket is an Initiative/
  OCPSTRAT-level ticket (or anything whose child tree spans many unrelated
  epics), do not attempt full generation across that whole tree — it is
  not a coherent unit of work for one branch/PR/traceability table. Read
  its own description for requirements (the substantive requirements
  often live at this level even when child tickets are thin), but stop
  and ask the user to point at a specific epic or story within it before
  proceeding to Step 2
- Identify all linked implementation tickets (look in "Issue Links" section)
- Find GitHub PR links from linked tickets or the analyzed ticket
- **If no PR links were found in Jira**, search GitHub as a fallback (the
  Jira development panel is often empty):
  `gh pr list --repo <target-repo-per-profile> --state all --search "<ticket-key>"` (open PRs only is the default and misses merged implementations), and also
  search PR titles/bodies for the feature name. Record which PRs were found
  by which method
- **Re-read the analyzed ticket's acceptance criteria after the walk**: ACs
  added after the initial design (late customer feedback) are a common source
  of missed requirements
- **Freshness check**: before investing in generation, check whether the
  feature is alive. Jira statuses go stale — a ticket can say "Code Review"
  for a year. Check the last commit date on the implementing PR(s) and the
  last meaningful Jira transition — **including PRs on linked issues**:
  an epic can be unassigned pre-work while a linked bug already carries
  the live implementation (distinguish "dormant" — stale, rotting PRs —
  from "pre-work" — no stories yet, implementation just starting). If the
  code hasn't moved in months and the only PR activity is CI stale-markers
  and rebase bots, surface that to the user ("this feature appears dormant
  — last code pushed `<date>`") and ask whether to proceed before generating
  test cases for it
- **Check `openshift-eng/edge-context`**: search it (local clone or `gh`
  search) for the ticket key and feature name; read any test plans, decision
  records, or review checklists found and treat them as input requirements

**VALIDATION - Check for sufficient information**:
After the **full walk above** (not just the analyzed ticket's own fields —
the parent's description, a sibling's description, or the ticket's own
free-text "as a developer/user I would like" bullets all count), verify:

1. **Description Quality**: Is there a detailed description, concrete
   acceptance criteria, or technical implementation details **anywhere in
   the walked chain**? A formal AC field containing only procedural
   boilerplate ("PR drafted, reviewed, merged"; "docs updated") does NOT
   satisfy this — that is not a testable requirement, and the real
   requirements are often in the ticket's own narrative description or
   the parent's, not the AC field (observed: a ticket's formal ACs were
   process-only while its "I would like" bullets held the actual
   requirements)
2. **PR Links**: Are there any useful GitHub PR links in the analyzed ticket or its linked/child tickets?

**If BOTH conditions fail** (no real requirement substance found anywhere
in the walk, AND no PR links):

- Ask user for additional information:
  "The ticket lacks detailed information for test generation. It's missing:
  - Detailed feature description or acceptance criteria
  - Linked implementation tickets with GitHub PRs

  Please provide ONE of the following to continue:
  1. A link to documentation (PR description, GitHub .md files, design docs)
  2. A brief description of the feature functionality and expected behavior
  3. Additional context about what this feature does

  Or type 'skip' to proceed with limited information (may result in generic tests)."

- **Wait for user response**:
  - If user provides documentation link: Fetch and analyze it
  - If user provides description: Use it as supplementary context
  - If user types 'skip': Proceed with warning that tests may be generic

**If at least ONE condition passes**, proceed to Step 2.

### Step 2: Analyze Existing Test Coverage

Coverage comes from two sources — open PRs **and** the repository's test tree:

- For each GitHub PR found, check if it contains test files for the target
  framework (per the profile)
- Note the test file names and their location in the PR
- **Grep the repository's test tree** (per the profile's layout, **on the
  default branch** — a feature branch's own tests are not "existing coverage")
  for the feature's keywords, commands, and config keys. Candidate suites
  must be **read in full — test bodies and [Documentation], not just test
  names**: a name like "Configured Lifetimes Can Be Prepared While Running"
  does not reveal that it asserts midnight-aligned notAfter windows. Map each
  acceptance criterion to the *specific existing tests* that verify it, and
  treat found tests as existing coverage — a run with no coverage
  document at hand must still not propose tests that duplicate merged tests
- Identify functionality already covered by existing tests

**Ground in the implementation source**: before authoring test cases (Step 3),
read the feature's implementation — the PRs found in Step 1 and the relevant
code in the target repo. Acceptance criteria and design docs describe
*intent*; the code defines *behavior*, and tests must assert behavior.
Discrepancies between ACs/docs and code are recorded as findings in the
test-case document (and reported upstream) — never encoded as test
assumptions. Expected results always derive from the requirement: if
the code implements behavior other than an AC requires, that criterion
stays a gap (marked unimplemented or blocked) — never write a test that
passes for the current behavior while the requirement is unmet. Grounding is what catches: inventory undercounts (doc claims 10
client certs, code issues 11 via two `.WithClientCertificates()` calls),
undocumented policies that change what an assertion should expect (per-cert
rotation thresholds that make status colors predictable), and ACs whose
implementation differs from their wording.

### Step 3: Identify the Missing Test Scenarios

**Merge into an existing coverage document when one exists.** Before writing,
search the current directory and the project workspace for an existing
test-case or coverage document (glob for `test-cases*.md`,
`test_cases*.md`, `test_plan*.md`, `COVERAGE.md`,
`coverage*.md`). If one exists, **verify it actually covers this feature/ticket first** —
check its title, ticket references, or coverage scope; an unrelated
`COVERAGE.md` anywhere in the workspace must not capture this run's
output. Then, **before writing to it**, check the document: (a) is it
**untracked** (never committed)? Its content is unprotected by any
staged/unstaged guard — stop and ask how to handle it; (b) does it have
**unstaged edits or staged changes**? Stop and ask;
the run must never sweep pre-existing document edits into its changes.
(This check runs here, before the run's own edits exist, which is why
the Step 5.1 guard excludes the coverage document.) Only then: **append
new test cases to it** using its existing ID scheme and status
vocabulary, and update its coverage summary — do not create a parallel
document. Only create
a new document (named `test_cases_<TICKET-ID>.md` in the current working
directory) when none exists.

Generate the scenarios the gap analysis finds **missing** — there is no
quota. A small number is often the correct answer: the count emerges from
the difference between what the ticket requires and what the deep-read
found covered, filtered by the testability check. Never pad the list to
look productive; a padded test is a review round and CI minutes spent on
nothing.

**Dedupe rule**: if an existing test (open PR or merged) already verifies a
scenario, record it as covered in the test-case document; do not generate a
parallel test for it.

**Gap lenses** — where missing scenarios hide (heuristics for the search,
not a checklist to fill): core functionality not yet tested; configuration
edge cases; dynamic behavior (runtime changes, reloads); component
interactions; multi-tenant/namespace behavior; error and failure modes;
upgrade/compatibility; performance and scale; security and isolation; real
customer scenarios from the RFE. Scan all lenses, report what the
difference shows — including nothing.

For each test, provide:

- **Test ID**: derive the ID scheme from the existing test-case/coverage
  document when one is found (Step 2) and follow it exactly. Only if no
  existing document or scheme is available, use `<TICKET-PROJECT>-XXX-TC-YYY`
  based on the linked implementation ticket's project key
- **Priority**: Critical/High/Medium
- **Coverage Gap**: What existing tests don't cover
- **Test Description**: Clear objective
- **Why it matters**: the failure mode or customer impact if this behavior
  breaks (one sentence, no document references)
- **Test type**: black-box / grey-box / negative / white-box
- **Steps to Reproduce**: Concrete test steps with actual config/commands
- **Expected Results**: Expected outcome for each step

**Every field must be filled without referencing another document.** Pointers
may be added *in addition*, never *instead* — each test case must be
understandable standing alone.

**Testability check**: before accepting a scenario, check it against the
profile's testability-constraints knowledge base (harness facts that make
some scenarios untestable by design). A scenario that fights the constraints
(e.g., requires manipulating something the harness controls) must be
redesigned or rejected at generation time — not discovered untestable after
an on-host iteration.

**Consolidation rule**: group acceptance criteria that exercise the same
physical operations into one test scenario with one keyword per AC — each
keyword named for its criterion and failing with its own message. Emit a
runtime cost estimate per scenario using the profile's cost units, and warn
when a suite approaches the profile's CI scenario window. One scenario per
AC by default produces too many tests and too much runtime.

**Emit traceability markers with the tests** (convention per the profile):
Ginkgo specs get `Label("<TICKET>", "ac-<n>")`; shell verification scripts
get a sibling `.trace.json` manifest; Robot tests get `Fulfills` lines in
`[Documentation]`. The checker computes the AC map from these.

**Traceability table**: build an acceptance-criterion → test case(s) → owner
map (owner = existing PR test, generated test, or none) — citing **specific
test names**, not suite-level generalities: "AC #6 →
`Renewal Messages Match The Real Impact On External Kubeconfigs`
(networking/hpp.go)" is verifiable; "AC #6 → networking tests" is
not, and hides duplication. **Every AC must appear.** Any AC with no test is flagged as a gap in the Step 6 summary
regardless of how many tests were generated. An AC can be implemented by a
story under a *different* epic than the one walked — before declaring an AC
a gap, search Jira for the AC's topic (e.g. its metric, command, or config
key) to find cross-epic implementing stories and PRs.

**No-scenarios completion**: two distinct outcomes both skip Steps 4
and 5 (no branch, no test files, no validation) and complete the Step 6
summary with the coverage map —

- **coverage complete**: the gap analysis found no missing scenarios —
  the run is a clean success
- **all gaps untestable or blocked**: gaps exist, but every candidate
  scenario was rejected by the testability check or blocked — the run
  completes, and the summary must say so explicitly: the untestable
  gaps are findings to report (harness limitations, upstream blockers),
  not silence
Zero generated tests is a correct outcome in both cases, not a failure;
only "files that should have parsed didn't" is a failure.

### Step 4: Create Test Files (framework and conventions per the profile)

**BEFORE writing any tests:**

1. Read the target profile (`profile.md` alongside this skill) — it defines
   the framework, the repo's test-tree layout, reusable-helper locations and
   discovery rules, and the framework conventions (setup/teardown patterns,
   reuse rules, naming)
2. Search for existing reusable helpers in the codebase using the profile's
   discovery rules
3. Identify reusable helpers for common operations
4. Check for existing fixtures/utilities/resource files
5. Use Grep/Glob to find similar test patterns

Do not hardcode helper or resource locations — the profile's discovery rules
are authoritative for where they live and how tests import them.

**When creating tests:**

- REUSE existing helpers whenever possible
- DON'T create duplicates of helpers that already exist
- EXTEND existing helper files if new helpers are truly needed
- DON'T reinvent common operations (oc commands, pod management, etc.)

**Test documentation requirements**: every generated test documents, via the
framework's documentation mechanism (per the profile), at least: one "Verify
that..." sentence, one line of *why* where the reason is not obvious, and the
test-case ID for traceability. The test-case document remains the authority;
the in-code documentation is the pointer back to it.

**Test File Creation Process:**

- Generate or update the test-case document per Step 3's merge rule (append
  to an existing coverage document when one exists)
- Test files are created in the target repository AFTER the git branch is
  created in Step 5
- Follow the target repo's naming convention (per the profile)
- If tests exist in PRs, create files with matching names
- **Place tests in the suite that owns the helpers they need**: grep for the
  helpers the new tests use, find the existing suites that import them, and
  add the tests to one of those suites. Create a new suite only when no
  existing suite has the needed setup/teardown machinery
- When creating a new suite is unavoidable: determine its directory by finding
  where tests with similar setup/helpers live (per the profile's placement
  rule), never from a fixed category map; and import only genuine
  helper/resource files — **never a file containing test cases**
- Implement the missing scenarios the gap analysis found — all of
  them, no count cap (a small number is often correct; see Step 3's
  no-padding constraint)
- Follow existing patterns from similar test files in the target codebase
- Include proper setup, teardown, and error handling, per the profile's
  framework conventions

### Step 5: Create Git Branch and Test Files in the Target Repository

**IMPORTANT**: Before creating git branch, **WAIT for user confirmation**.

Ask user for confirmation:

**Prompt user**: "Would you like me to create a new git branch in the target repository? The branch will be named `test-<TICKET-ID>-YYYYMMDD`. (yes/no)"

**If user confirms (yes)**:

#### 5.1: Create Git Branch

1. Ask user for the target repository path on their system
2. Navigate to the target repository
3. Check current git status — including which branch is checked out:
   the new branch is created from the **current HEAD**, so if the
   repository is on an unrelated feature branch, confirm the base with
   the user first (switch to the default branch, or name the intended
   base) before creating the test branch. Then stop and ask the user
   before proceeding
   if any condition holds. The guard covers test files, the helper and
   resource files Step 4 may extend, and any other file the run will
   modify — **except the coverage document, which Step 3 checks before
   the run first writes it** (see Step 3's merge rule):
   - a file the run will modify already has **unstaged edits** — a
     later `git add` would sweep them into the commit
   - a helper or resource file the run will extend already exists as
     **untracked** (created but never committed) — staging it would
     sweep the user's uncommitted work into the generated commit
   - the **index contains staged changes** (`git diff --cached` is
     non-empty) — any commit made from the index would include them
     alongside the generated work; the user must decide whether to
     commit, stash, or unstage them first
4. Create new branch: `test-<TICKET-ID>-$(date +%Y%m%d)`
5. Confirm branch creation and provide branch name

**Prompt user**: "Please provide the full path to your target repository (the profile names the repo if known):"

**Commands** (use the path provided by user):

```bash
# Quote the path; if cd fails (wrong path, spaces), STOP — never run git
# commands in the previous directory. Treat user-provided paths as data,
# not shell syntax: double quotes do NOT stop $(...) or backticks — if a
# path contains substitution syntax, stop and ask the user for a clean one
cd "<user-provided-target-repo-path>" || exit 1
git status
# checkout -b fails if the branch already exists — stop rather than
# writing test files on whatever branch happens to be checked out
git checkout -b "test-<TICKET-ID>-$(date +%Y%m%d)" || exit 1
[ "$(git branch --show-current)" = "test-<TICKET-ID>-$(date +%Y%m%d)" ] || exit 1
```

#### 5.2: Create Test Files in the New Branch

After branch is created, create the test file(s) directly in the target repository:

1. Determine the suite directory by finding where tests with similar
   setup/keywords live (per the profile's placement rule), not from a fixed
   category map

2. Create the test file(s) with the target repo's naming convention (per
   the profile)

3. Implement the scenarios Step 3 identified — all of them; if Step 3
   found none, this step and the rest of Step 5 do not apply (see the
   no-scenarios completion path)

Files are **not staged yet** — staging happens only after Step 5.3
validation passes, so the index never holds a pre-fix version of a file
that validation then corrects.

**Output to user**:

- Branch created: `test-<TICKET-ID>-YYYYMMDD`
- Repository: `<user-provided-target-repo-path>`
- Current branch: \[branch name\]
- Test file(s) created (paths, with test count)
- Files written; validation (Step 5.3) next, staging after it passes

#### 5.3: Validate Generated Tests (mandatory)

The skill is **not done** when the files are written — it is done when they
pass mechanical validation. Run the profile's validation commands (lint
check, format check, dry-run) over every touched suite and fix all errors
before reporting completion.

- A dry-run proves keywords and arguments resolve only — it does **not**
  evaluate `Evaluate` expressions or keyword logic (see the behavioral smoke
  check)
- A lint-clean file can still fail the format check — run both
- Doc-convention lint (per the profile's traceability convention — e.g.
  sig/feature tags in test titles for Ginkgo): exactly one traceability
  marker block per scenario, which may claim multiple ACs when the
  scenario covers them (e.g. Label("ticket", "ac-1", "ac-2"), as
  consolidation produces), and no duplicated marker blocks
- **Criteria check**: run the criteria checker over the touched files —
  resolve its path from the edge-tooling checkout *before* changing into
  the target repository (the relative path
  `plugins/shared/scripts/check_tests.py` only resolves there, e.g.
  `~/Projects/edge-tooling/plugins/shared/scripts/check_tests.py`), then
  invoke it by that resolved path — it mechanically checks intent, traceability markers,
  topology naming, and duplicate suspects (criteria C1/C2/C3/C7 of the edge
  test criteria), and prints the AC->test map. **The check only counts as
  passed when the report shows the expected files were parsed and every
  test carries a traceability marker** — when scenarios were generated,
  "0 tests checked" or a run of missing-marker warnings is a failure
  (wrong paths or unmarked tests), not a green result. (When the gap
  analysis found no scenarios, validation is skipped entirely per the
  no-scenarios completion path — that zero is a success.)
- **Logic smoke**: execute any non-trivial generated logic with
  representative inputs before finishing — a focused `go test` / Ginkgo
  run with synthetic data, no cluster. For **shell verification
  scripts**: `bash -n` (syntax) plus executing any new non-trivial
  function or check with synthetic inputs locally, no cluster.
  Compilation and lint cannot catch logic errors — confirm the logic
  behaves and the assertions catch their violations. Ten seconds locally
  versus a cluster run (or a CI round) to find a logic error
- If validation cannot run (no toolchain available), say so explicitly in the
  summary instead of implying the output is verified

**After validation passes**, stage every touched file — validation fixes
must land in the index, not just on disk:

```bash
cd "<user-provided-target-repo-path>" || exit 1
# stage every modified file — helper/resource files extended in Step 4
# must land with the tests that use them. If git add fails (file ignored
# by Git, index locked), STOP — do not report ready-to-commit.
git add <every-modified-file-including-helpers-and-resources> || exit 1
git status
```

### Step 6: Summary Report

Provide:

- List of tickets and PRs analyzed (epic, child stories, linked tickets)
- Existing test files found (with coverage summary)
- Test case document (test cases, per Step 3's merge rule) - filename and path
- Test file(s) created (with test count) - filename and path
- Git branch created (branch name and repository path) - if created
- Coverage gaps addressed
- Remaining gaps (if any)
- **Traceability table** (AC → test case(s) → owner), with every acceptance
  criterion that has no test explicitly flagged as a gap
- **Runtime cost estimate** per generated scenario, with a warning if the
  suite approaches the CI scenario window

**Write results back into the coverage document**: update each generated test
case's status there (e.g., "Written (not run)") and record, per test: file,
line, verification done (dry-run/lint/format check/behavioral repro), and
verification still needed (real-host run). The coverage document is the
single authority — the summary report must not be the only place the state
lives. **Restage it** (`git add <coverage-document>`) only when the
document lives **inside the target repository** *and* Step 5 ran and its
validation passed — the Step 5.3 staging happened before these writes,
so the index would otherwise hold the pre-update version. A document
elsewhere in the workspace is not staged by this flow; note its
location in the summary instead. When validation could not run or did
not pass, or on the no-scenarios path (Step 5 skipped entirely), leave
the document unstaged and say so — never stage a document the run's
guards did not cover.

**Emit knowledge candidates**: for every manual fix, validation surprise, or
harness constraint discovered during the run, emit a candidate entry for the
profile's knowledge intake (harness fact / domain fact / criteria candidate,
with the date and the run that taught it). The run's findings are the
profile's next facts — they must not evaporate with the session.
