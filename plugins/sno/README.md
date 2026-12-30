# sno

Single-node OpenShift (SNO) workflow automation for OpenShift edge
deployments. Currently holds the `generate-tests` skill — the SNO
instance of the edge test-generation pipeline (third target after
microshift and two-node).

**Status (2026-12-03): local only — not pushed, no PR opened.**

Structure note: the pipeline SKILL.md is currently the third instance
copy (two-node pattern), not a shared stub — the shared-pipeline
promotion (see the encode-qe-reviewer roadmap, phase 2d) will absorb
this into a stub + profile when it lands.

## Skills

### `/sno:generate-tests <jira-ticket-id>`

Generate Ginkgo e2e test cases for an SNO feature ticket. SNO's
defining testability constraint is quorum-of-one: single etcd member,
no recovery from node loss — scenarios assert clean recovery on restart
and time-to-ready, never continued service during loss. See the skill's
`profile.md` for the full constraints KB, topology facts, and cost
model (reboot cycles).
