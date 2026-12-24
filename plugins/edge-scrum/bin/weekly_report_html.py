#!/usr/bin/env python3
"""The weekly report, and the sprint-end check-in, as one HTML file each: chai-bot attaches it in
the post's thread.

Built from the same data as the Slack report (:func:`chai_report.build_report`), so the two
always agree. The weekly page carries everyone's items (the Slack replies show the first owners
only): the team actions, then one part each, in its own colour, for Sprint health, Features,
Bugs and CVEs. One name picker filters every part: only that person's items stay, and a part
with none of them is hidden. One self-contained file: no outside scripts or fonts, light and
dark. Standard library only.
"""

import html
import json
import re

import _bug_rules as br
import chai_report as cr

NO_OWNER = "No owner"  # the name picker's entry for items nobody owns (a feature with no SME, a bug with no lead)

# What to do about a finding, by its label (exact, then by prefix); else "Fix it in Jira".
ACTIONS = {
    "unpointed": "Add story points", "no epic": "Set the parent epic", "unsized": "Set the T-shirt size",
    "no SME": "Set the SME", "no QA Contact": "Set the QA Contact", "no Doc Contact": "Set the Doc Contact",
    "no epics": "Create the feature's epics", "no refinement spike": "Create the refinement spike",
    "spike not in the refinement sprint": "Move the spike into the refinement sprint",
    "refinement overdue": "Finish refinement", "test plan spike missing": "Create the test plan spike",
    "Blocked label": "Unblock it or re-plan", "Parked": "Re-plan or move it out of the sprint",
    "below the cut line": "Re-scope or re-plan", "carry-over": "Re-point the remaining work and comment why",
    "no Target Version": "Set the Target Version", cr.DRIFT_LABEL: "Retarget, split or keep",
    "feature closed or in backlog": "Check the parent feature", "no assignee": "Assign the epic",
}
PREFIX_ACTIONS = (("still in refinement", "Finish refinement: close the spike, create the epics and stories"),
                  ("refined: finish test plan", "Finish the test plan and close its spike"),
                  ("refined (", "Close the refinement spike"), ("test plan PR ", "Close the test plan spike"),
                  ("test plan not needed", "Close the test plan spike"),
                  ("test plan spike ", "Write the test plan and link its PR to the spike, or comment on the spike "
                                       "why none is needed"),
                  ("refinement spike ", "Move the spike into the refinement sprint"),
                  ("blocked by", "Resolve or re-plan the blocker"), ("no QA Contact", "Set the QA Contact"),
                  ("behind schedule", "Re-plan or re-scope the feature"), ("empty epic", "Add the epic's stories"),
                  ("epic ", "Assign the epic"), ("feature ", "Check the parent feature"))


def action(label):
    if label in ACTIONS:
        return ACTIONS[label]
    if re.search(r": (behind schedule|slightly behind|late)\b", label):  # "N sprints left, X% done: behind ..."
        return "Close finished issues, then re-plan or re-scope the feature"
    return next((text for prefix, text in PREFIX_ACTIONS if label.startswith(prefix)), "Fix it in Jira")


def _card(label, big, note="", warn=False):
    return {"label": label, "big": big, "note": note, "warn": warn}


def _short_sprint(name):
    """"Sprint 299" from "OpenShift Edge Sprint 299"; another name as it is ("Next sprint" with none)."""
    found = re.search(r"\bSprint\s+\d+\s*$", str(name or ""))
    return found.group(0).strip() if found else (str(name) if name else "Next sprint")


def _team_cards(sprint, absences):
    """Velocity and team availability (absences: PTO, holidays) when known: this sprint's, over all
    its working days."""
    out = []
    if sprint.get("velocity") is not None:
        # The usual pace, not this sprint's (2026-12-20: "average per sprint" read as this sprint's).
        how = ("\u00d7 availability gives this sprint's capacity" if sprint.get("mode") == "capacity"
               else "the team's usual pace, not this sprint's (the burndown shows this sprint)")
        out.append(_card("Team velocity", f"{sprint['velocity']:g} SP",
                         f"story points finished per sprint, averaged over the last 3 closed sprints; {how}"))
    if sprint.get("availability") is not None:
        label = f"{_short_sprint(sprint['sprint'])} availability" if sprint.get("sprint") else "Team availability"
        out.append(_card(label, f"{sprint['availability'] * 100:.0f}%",
                         f"this sprint's working days, after absences; {absences}"))
    return out


def cards(sprint, sections, epic_gaps):
    """Summary cards for the stage the week is in: the sprint (capacity, mid-sprint or final
    week), each release section (refinement or release health), and epic fields."""
    out = []
    if sprint and not sprint.get("skipped"):
        name = sprint["sprint"]
        if sprint["mode"] == "capacity":
            cap = (sprint.get("capacity") or {}).get("capacity_sp")
            over = cap is not None and sprint["committed_sp"] > cap
            out.append(_card(f"{name} capacity",
                             f"{sprint['committed_sp']:g} SP / {cap:g} SP" if cap is not None
                             else f"{sprint['committed_sp']:g} SP committed",
                             (f"{round(sprint['committed_sp'] - cap, 1):g} SP over · " if over else "")
                             + ((sprint.get("capacity") or {}).get("label") or "capacity not available"), over))
            out.append(_card("Sprint issues ready", f"{sprint.get('ready', 0)} of {sprint['issues']}",
                             "the rest need points or an epic"))
            out += _team_cards(sprint, "lowers this sprint's capacity")
            over = sprint.get("overloaded")
            if over is not None:
                out.append(_card("Over their sprint load", cr.plural(over, "person") if over == 1 else f"{over} people",
                                 "more to-do and in-progress story points committed than their sprint target "
                                 "(8 SP for most)", over > 0))
        else:
            b = sprint.get("burndown", {})
            if "expected_done_sp" in b:
                out.append(_card(f"{name} burndown", f"{b['done_sp']:g} of {b['total_sp']:g} SP done",
                                 f"{b['expected_done_sp']:g} expected · {b['status']}",
                                 b.get("status") not in ("On Track", None)))
            end = sprint.get("still_open")
            if end:
                out.append(_card("Still open" + (" in the final week" if sprint.get("final_week") else ""),
                                 f"{end['open_issues']} ({end['open_sp']:g} SP)",
                                 f"{end['review_issues']} in review or testing · {end['work_issues']} in progress or to do"))
            elif b.get("projected_finish"):
                out.append(_card("Projected finish", b["projected_finish"], "at the pace so far"))
            out += _team_cards(sprint, "mid-sprint, the burndown is not adjusted")
            over = sprint.get("overloaded")
            if over is not None:
                out.append(_card("Over their sprint load", cr.plural(over, "person") if over == 1 else f"{over} people",
                                 "more to-do and in-progress story points than fit in the days left (at about "
                                 "their sprint target each, 8 SP for most)", over > 0))
            nxt = sprint.get("next_sprint")
            if nxt:
                out.append(_card(f"{_short_sprint(nxt.get('name'))} availability",
                                 f"{nxt['availability'] * 100:.0f}%", "the next sprint, after absences (PTO, holidays)",
                                 nxt["availability"] < 0.8))
    for sec in sections:
        focus = sec.get("focus") or {}
        if sec.get("kind") == cr.REFINEMENT:
            if focus:
                out.append(_card(cr.section_name(sec), f"{focus['clean']} of {focus['checked']}",
                                 "features ready (Critical, Major or in Refinement)", focus["clean"] < focus["checked"]))
                out.append(_card("Refined", f"{focus['refined']} of {focus['checked']}",
                                 "of them with the refinement spike closed (or refined epics)",
                                 focus["refined"] < focus["checked"]))
            else:
                out.append(_card(cr.section_name(sec), f"{sec['clean']} of {sec['checked']}", "features ready",
                                 sec["clean"] < sec["checked"]))
        else:
            scope = f"{sec['scope_sp']} SP" + (f" / {sec['capacity_sp']} SP" if sec.get("capacity_sp") is not None else "")
            note = "scope / capacity" if sec.get("capacity_sp") is not None else "scope · capacity not available"
            if sec.get("checked") is not None and "schedule" not in (sec.get("not_checked") or []):
                n, of = (focus["clean"], focus["checked"]) if focus else (sec["clean"], sec["checked"])
                note += f" · {n} of {of} features on track" + (" (Critical, Major or in Refinement)" if focus else "")
            out.append(_card(cr.section_name(sec), scope, note))
    if epic_gaps and epic_gaps.get("kind") == cr.EPIC_FIELDS and epic_gaps.get("epics_checked"):
        n = epic_gaps.get("flagged") or 0
        out.append(_card("Epic fields", f"{n} of {epic_gaps['epics_checked']}" if n else "All complete",
                         "epics need fixes" if n else f"{epic_gaps['epics_checked']} active epics", bool(n)))
    return out


def rows(report, issues):
    """One row per person, section and issue, its problems together."""
    out = {}
    for f in report["findings"]:
        info = issues.get(f["key"]) or {}
        row = out.setdefault((f["owner"] or NO_OWNER, f["section"], f["key"]), {
            "person": f["owner"] or NO_OWNER, "key": f["key"], "summary": info.get("summary", ""),
            "type": info.get("type", ""), "section": f["section"], "problems": [], "actions": []})
        for label in f["labels"]:
            if label not in row["problems"]:
                row["problems"].append(label)
                row["actions"].append(action(label))
    table = []
    for row in out.values():
        table.append(dict(row, problem="; ".join(row.pop("problems")),
                          action="; ".join(dict.fromkeys(row.pop("actions")))))
    order = {s: n for n, s in enumerate(dict.fromkeys(f["section"] for f in report["findings"]))}
    return sorted(table, key=lambda r: (r["person"].casefold(), order.get(r["section"], 99), cr._key_number(r["key"])))


STYLE = """
:root { --bg:#fff; --fg:#1d1f23; --muted:#5f6670; --line:#e3e6ea; --card:#f6f7f9; --accent:#1264a3; --warn:#c0362c; --pill:#e8eef6; }
@media (prefers-color-scheme: dark) { :root { --bg:#1a1d21; --fg:#e8e9ea; --muted:#a3a8ad; --line:#33373c; --card:#22262b; --accent:#5aa9e6; --warn:#ff7b72; --pill:#2a3340; } }
* { box-sizing:border-box; }
body { margin:0; font:14px/1.45 -apple-system, system-ui, "Segoe UI", Roboto, sans-serif; background:var(--bg); color:var(--fg); }
main { max-width:1100px; margin:0 auto; padding:24px 16px 48px; }
h1 { font-size:22px; margin:0 0 4px; } h2 { font-size:16px; margin:28px 0 10px; }
.sub { color:var(--muted); margin:0 0 18px; }
.cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(220px,1fr)); gap:12px; }
.card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:12px 14px; }
.card .label { color:var(--muted); font-size:12px; text-transform:uppercase; letter-spacing:.04em; }
.card .big { font-size:20px; font-weight:650; margin-top:2px; } .warn { color:var(--warn); }
ul.team { list-style:none; padding:0; margin:0; display:grid; gap:8px; }
ul.team li { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:10px 14px; }
.keys { margin-top:4px; color:var(--muted); font-size:13px; }
.pill { display:inline-block; background:var(--pill); border-radius:999px; padding:1px 8px; font-size:12px; white-space:nowrap; }
.controls { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin:8px 0 12px; }
select, input { font:inherit; color:var(--fg); background:var(--bg); border:1px solid var(--line); border-radius:8px; padding:6px 10px; }
input { flex:1; min-width:180px; } .count { color:var(--muted); margin-left:auto; }
.tablewrap { overflow-x:auto; border:1px solid var(--line); border-radius:10px; }
table { border-collapse:collapse; width:100%; min-width:760px; }
th, td { text-align:left; padding:8px 10px; border-bottom:1px solid var(--line); vertical-align:top; }
th { background:var(--card); padding:0; }
th button { all:unset; box-sizing:border-box; display:block; width:100%; padding:8px 10px; cursor:pointer; font-size:12px; text-transform:uppercase; letter-spacing:.04em; color:var(--muted); }
th button:focus-visible { outline:2px solid var(--accent); outline-offset:-2px; }
tr:last-child td { border-bottom:none; } a { color:var(--accent); text-decoration:none; } a:hover { text-decoration:underline; }
td.key { white-space:nowrap; } td.summary { color:var(--muted); max-width:340px; }
.leftout { color:var(--muted); margin-top:20px; }
"""

def _esc(text):
    return html.escape(str(text), quote=True)


def _json(value):
    # Inside <script>: no "<" at all, so neither "</script" nor "<!--" can change how it is parsed.
    return json.dumps(value, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")


def _link(key):
    return '<a href="' + cr.JIRA_BROWSE + _esc(key) + '">' + _esc(key) + "</a>"


# ---------------------------------------------------------------- the weekly page

# Jira's issue search, before its JQL (same site as the browse links).
JIRA_SEARCH = cr.JIRA_BROWSE.replace("/browse/", "/issues/?jql=")
DOTS = {"red": "🔴", "yellow": "🟡", "green": "🟢", "grey": "⚪"}
NO_SME, TEAM_LEAD = "no SME", "team lead"
LOWER_PRIORITY, NOT_STARTED = "Lower priority (listed, not rated)", "Not started (for PM: scope decision)"
NOT_REFINED = "Initiatives not refined (listed, not checked)"
BUG_COLUMNS = ("Bug", "Summary", "Workstream", "Owner", "Note", "Comment")
EPIC_COLUMNS = ("Epic", "Summary", "Status", "Done", "Unpointed", "Blocked", "Unassigned", "Tags")
SPRINT_COLUMNS = (("person", "Person"), ("key", "Ticket"), ("summary", "Summary"), ("type", "Type"),
                  ("problem", "Problem"), ("action", "What to do"))
ITEM_COLUMNS = (*SPRINT_COLUMNS[:4], ("section", "Where"), *SPRINT_COLUMNS[4:])
BIG_LIST = 10  # a bug list longer than this is folded until someone picks a name

# The page's parts, each with its own colour, so a person's items show which part they are in.
PARTS = (("sprint", "Sprint", "s-sprint"), ("features", "Features", "s-feature"), ("bugs", "Bugs", "s-bug"),
         ("cves", "CVEs", "s-cve"))

# Why Sprint health lists so few tickets (2026-12-17 DM test): the full list is the check-in's.
SPRINT_ROWS_NOTE = ("Sprint health lists only the tickets to act on now: in a sprint's first week, open tickets with "
                    "no story points or no epic; later, blocked or parked tickets. Every open ticket to update before "
                    "planning (never started, still in progress, looks finished) is in the sprint-end check-in, "
                    "posted the weekday before Sprint Planning.")

WEEKLY_STYLE = """
:root { --red:#c0362c; --yellow:#b8860b; --green:#2e8540; --grey:#9aa0a6; --track:#e3e6ea; --mark:#1d1f23;
  --c-sprint:#1f6fb2; --c-feature:#7a4fc0; --c-bug:#b4436c; --c-cve:#13827b; }
@media (prefers-color-scheme: dark) { :root { --red:#ff7b72; --yellow:#e3b341; --green:#3fb950; --grey:#6e7681;
  --track:#33373c; --mark:#e8e9ea; --c-sprint:#5aa9e6; --c-feature:#b392f0; --c-bug:#f0739d; --c-cve:#3cc4b9; } }
[hidden] { display:none !important; }
.s-sprint { --sec:var(--c-sprint); } .s-feature { --sec:var(--c-feature); } .s-bug { --sec:var(--c-bug); }
.s-cve { --sec:var(--c-cve); }
.picker { position:sticky; top:0; z-index:2; background:var(--bg); display:flex; flex-wrap:wrap; gap:8px;
  align-items:center; padding:10px 0; border-bottom:1px solid var(--line); }
.picker label { font-weight:650; } #mine { color:var(--muted); }
nav.secnav { display:flex; flex-wrap:wrap; gap:12px; margin:18px 0 0; padding-bottom:14px; border-bottom:1px solid var(--line); }
/* Tabs that read as buttons (2026-12-21: "so people know to click on it"): each in its part's colour, glowing. */
nav.secnav a { font-size:16px; font-weight:700; padding:9px 22px; border-radius:999px; border:2px solid var(--sec);
  color:var(--sec); background:transparent; cursor:pointer;
  box-shadow:0 0 8px color-mix(in srgb, var(--sec) 40%, transparent); transition:box-shadow .15s, background .15s; }
nav.secnav a:hover { text-decoration:none; box-shadow:0 0 16px color-mix(in srgb, var(--sec) 75%, transparent); }
nav.secnav a:focus-visible { outline:2px solid var(--fg); outline-offset:2px; }
nav.secnav a.on { background:var(--sec); color:var(--bg); box-shadow:0 0 20px color-mix(in srgb, var(--sec) 85%, transparent); }
section.part { margin-top:16px; border-left:4px solid var(--sec); padding:2px 0 4px 14px; }
section.part[data-off] { display:none; } section.part { scroll-margin-top:72px; }
.ftable { border:1px solid var(--line); border-radius:10px; margin:8px 0; overflow:hidden; }
.ftable .fhead, .frow > summary { display:grid; align-items:center; gap:8px; padding:8px 12px;
  grid-template-columns:2.6em minmax(0,3fr) minmax(0,1.3fr) minmax(0,1.2fr) minmax(0,1.8fr) 3.6em 3.6em; }
.ftable .fhead { background:var(--card); font-size:12px; text-transform:uppercase; letter-spacing:.04em; color:var(--muted); }
.fhead button { all:unset; cursor:pointer; } .fhead button:focus-visible { outline:2px solid var(--accent); }
details.frow { margin:0; border-top:1px solid var(--line); }
.frow > summary { cursor:pointer; color:var(--fg); list-style:none; }
.frow > summary::-webkit-details-marker { display:none; }
.frow > summary:hover, .frow[open] > summary { background:var(--card); }
.c-feat { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; } .c-status, .c-sme { font-size:13px; }
.c-n { text-align:center; font-weight:650; font-variant-numeric:tabular-nums; } .c-n.zero { color:var(--muted); font-weight:400; }
.c-prog { font-size:13px; min-width:0; } .ftable.ref .c-prog { display:flex; flex-wrap:wrap; gap:2px 10px; }
.ftable.ref .fhead, .ftable.ref .frow > summary {
  grid-template-columns:2.6em minmax(0,2.6fr) minmax(0,1.2fr) minmax(0,1.1fr) minmax(0,2.4fr) 3.6em 3.6em; }
.c-dot { white-space:nowrap; } .chev { display:inline-block; color:var(--muted); font-size:11px; width:1em; transition:transform .15s; }
.frow[open] > summary .chev { transform:rotate(90deg); }
.ck { white-space:nowrap; } .ck.no { color:var(--warn); }
.ck.unknown { color:var(--muted); }
.fbody { padding:6px 12px 12px 2.6em; font-size:13px; border-top:1px dashed var(--line); }
dl.fgroups { display:grid; grid-template-columns:max-content 1fr; gap:4px 14px; margin:6px 0; }
dl.fgroups dt { font-weight:600; } dl.fgroups dd { margin:0; }
dl.fgroups dd .fi { display:inline-block; margin-right:14px; } dl.fgroups dd .fi.todo { display:block; }
@media (max-width:760px) {
  .ftable .fhead { display:none; }
  .frow > summary, .ftable.ref .frow > summary { grid-template-columns:2.6em minmax(0,1fr); gap:2px 8px; }
  .c-status, .c-sme, .c-prog, .c-n { grid-column:2; color:var(--muted); text-align:left; }
  .c-n.zero { display:none; } .c-fix::after { content:" to fix"; } .c-todo::after { content:" to do"; }
  .fbody { padding-left:12px; }
}
section.part > h2 { margin-top:4px; color:var(--sec); }
.health { font-size:15px; font-weight:600; margin:0 0 12px; }
ul.team { list-style:none; padding:0; margin:0; display:grid; gap:8px; }
ul.team li { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:10px 14px; }
.keys { margin-top:4px; color:var(--muted); font-size:13px; }
h3 { font-size:15px; margin:20px 0 4px; } .note, .who { color:var(--muted); font-size:13px; }
.who { margin:0 0 6px; }
.relsub { margin:0 0 6px; } ul.notes { list-style:none; padding:0; margin:4px 0 8px; font-size:13px; }
.feats { display:grid; gap:8px; margin:8px 0; }
.feat { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:10px 14px; }
.feat .fsum { color:var(--muted); } .fmeta { margin-top:4px; font-size:13px; }
.prog { display:flex; flex-wrap:wrap; align-items:center; gap:8px; margin-top:6px; }
.bar { position:relative; display:inline-block; width:160px; height:10px; background:var(--track); border-radius:5px; flex:none; }
.bar .fill { display:block; height:100%; border-radius:5px; background:var(--accent); }
.bar .fill.red { background:var(--red); } .bar .fill.yellow { background:var(--yellow); }
.bar .fill.green { background:var(--green); } .bar .fill.grey { background:var(--grey); }
.bar .mark { position:absolute; top:-3px; bottom:-3px; width:2px; margin-left:-1px; background:var(--mark); }
.bar.small { width:90px; height:8px; }
ul.finds, ul.checklist { list-style:none; padding:0; margin:4px 0 0; font-size:13px; }
ul.checklist .no { color:var(--warn); }
ul.checklist .unknown { color:var(--muted); }
details { margin-top:6px; } summary { cursor:pointer; color:var(--accent); }
details.group, details.blk, details.items { margin:12px 0; } details.group > summary, details.blk > summary,
details.items > summary { font-weight:600; }
table.epics { min-width:720px; font-size:13px; } table.bugs { min-width:720px; }
th .h { display:block; padding:8px 10px; font-size:12px; text-transform:uppercase; letter-spacing:.04em; color:var(--muted); }
.tag { display:inline-block; background:var(--pill); border-radius:999px; padding:1px 8px; font-size:12px; margin:0 4px 2px 0; white-space:nowrap; }
.bulk { margin:0 0 8px; }
"""

# Pick a name: only that person's items stay, in every part; a block or part with none of them is
# hidden, and so is what is the whole team's (data-all: health lines, cards, CVEs, empty lists).
WEEKLY_SCRIPT = """
const $ = id => document.getElementById(id);
// data-person holds one name; a bug with two team leads lists both in data-people (JSON).
const namesOf = el => el.dataset.people ? JSON.parse(el.dataset.people) : [el.dataset.person];
function apply() {
  const p = $("person").value;
  document.querySelectorAll("[data-person]").forEach(el => { el.hidden = !!p && !namesOf(el).includes(p); });
  document.querySelectorAll("[data-all]").forEach(el => { el.hidden = !!p; });
  document.querySelectorAll("[data-block]").forEach(el => {
    el.hidden = !!p && !el.querySelector("[data-person]:not([hidden])");
    if (el.tagName === "DETAILS") el.open = (!!p && !el.hidden) || el.hasAttribute("data-open");
  });
  const found = [], nothing = [];
  document.querySelectorAll("section.part").forEach(sec => {
    const keys = new Set([...sec.querySelectorAll("[data-person]:not([hidden])")].map(el => el.dataset.key));
    sec.hidden = !!p && keys.size === 0;
    const chip = document.querySelector(`nav.secnav a[href="#${sec.id}"]`);
    if (chip) { chip.hidden = sec.hidden; chip.querySelector(".n").textContent = p && keys.size ? ` (${keys.size})` : ""; }
    if (p) (keys.size ? found : nothing).push(keys.size ? `${keys.size} in ${sec.dataset.name}` : sec.dataset.name);
  });
  // Team actions sit outside the parts: an owned one counts too.
  const team = [...document.querySelectorAll("ul.team [data-person]:not([hidden])")].length;
  if (p && team) found.unshift(`${team} team action${team === 1 ? "" : "s"}`);
  $("mine").textContent = p ? (found.length ? found.join(" · ") : "nothing to do this week")
    + (nothing.length ? ` · nothing in ${nothing.join(", ")}` : "") : "";
  if (typeof show === "function") show(current);
}
// Tabs: one part shown at a time, kept in the link (#features); a part with none of the picked
// person's items has no tab, and its tab moves to the first part left.
const parts = [...document.querySelectorAll("section.part")];
let current = location.hash.slice(1);
function show(id) {
  const open = parts.filter(s => !s.hidden);
  const target = open.find(s => s.id === id) || open[0];
  current = target ? target.id : id;
  parts.forEach(s => s.toggleAttribute("data-off", s !== target));
  document.querySelectorAll("nav.secnav a").forEach(a => {
    const on = !!target && a.getAttribute("href") === "#" + target.id;
    a.classList.toggle("on", on); a.setAttribute("aria-selected", on ? "true" : "false");
  });
}
document.querySelectorAll("nav.secnav a").forEach(a => a.addEventListener("click", e => {
  e.preventDefault();
  const id = a.getAttribute("href").slice(1);
  history.replaceState(null, "", "#" + id);
  show(id);
}));
window.addEventListener("hashchange", () => show(location.hash.slice(1)));
// Feature tables: a header sorts its rows (again: the other way).
document.querySelectorAll(".ftable .fhead button").forEach(b => b.addEventListener("click", () => {
  const t = b.closest(".ftable"), k = b.dataset.sort, dir = b.dataset.dir === "asc" ? -1 : 1;
  b.dataset.dir = dir === 1 ? "asc" : "desc";
  const rows = [...t.querySelectorAll(":scope > details.frow")];
  rows.sort((x, y) => {
    const a = x.dataset[k] || "", c = y.dataset[k] || "", na = parseFloat(a), nc = parseFloat(c);
    return (isNaN(na) || isNaN(nc) ? a.localeCompare(c) : na - nc) * dir;
  });
  rows.forEach(r => t.appendChild(r));
}));
$("person").addEventListener("input", apply);
apply();
"""


def _owner_attrs(names, key):
    """``data-person`` (first name) and, for several, ``data-people`` (JSON), plus ``data-key``."""
    people = f' data-people="{_esc(json.dumps(names))}"' if len(names) > 1 else ""
    return f' data-person="{_esc(names[0])}"{people} data-key="{_esc(key)}"'


def _dot(colour):
    if colour == "todo":  # a to-do that keeps a refined feature green (close a spike, the test plan)
        return "\u26a0\ufe0f"
    return "\u2139\ufe0f" if colour == "info" else DOTS.get(colour, "")  # info: flagged, not a gap (no Doc Contact)


def _open_all(keys):
    """"Open all N in Jira" for these keys, or nothing when there are none."""
    keys = list(dict.fromkeys(keys))
    if not keys:
        return ""
    return f'<a href="{_esc(_jql_link(JIRA_SEARCH, keys))}">Open all {len(keys)} in Jira</a>'


def _jql_url(jql):
    from urllib.parse import quote
    return JIRA_SEARCH + quote(jql, safe="")


def _pct(value):
    return f"{value:.0f}%"


def _head(columns):
    return "".join(f'<th scope="col"><span class="h">{_esc(label)}</span></th>' for label in columns)


def _items_table(rows, columns, cls=""):
    """A table of finding rows (:func:`rows`), each carrying its person for the name picker."""
    body = "".join(f"<tr{_owner_attrs([r['person']], r['key'])}>" + "".join(
        f'<td class="key">{_link(r["key"])}</td>' if k == "key" else
        f'<td class="summary">{_esc(r[k])}</td>' if k == "summary" else
        f'<td><span class="pill">{_esc(r[k])}</span></td>' if k == "section" else f"<td>{_esc(r[k])}</td>"
        for k, _ in columns) + "</tr>" for r in rows)
    return (f'<div class="tablewrap"><table{f" class={cls!r}" if cls else ""}><thead><tr>'
            f'{_head(label for _, label in columns)}</tr></thead><tbody>{body}</tbody></table></div>')


def _team_item(t):
    who = f'{_owner_attrs([t["owner"]], "team:" + t["text"])}' if t.get("owner") else " data-all"
    text = f'<li{who}><span class="pill">' + _esc(t["section"]) + "</span> <b>" + _esc(t["text"]) + "</b>"
    if t.get("owner"):
        text += " · " + _esc(t["owner"])
    if t.get("keys"):
        text += '<div class="keys">' + ", ".join(_link(k) for k in t["keys"]) + "</div>"
    return text + "</li>"


def _bar(done, colour="", expected=None, small=False):
    """A progress bar filled to ``done`` percent, with a marker at ``expected`` percent."""
    def clamp(x):
        return max(0.0, min(100.0, float(x)))
    label = f"{_pct(done)} done" + (f", {_pct(expected)} expected" if expected is not None else "")
    mark = f'<span class="mark" style="left:{clamp(expected):g}%"></span>' if expected is not None else ""
    return (f'<span class="bar{" small" if small else ""}" role="img" aria-label="{_esc(label)}">'
            f'<span class="{_esc(("fill " + colour) if colour else "fill")}" style="width:{clamp(done):g}%"></span>{mark}</span>')


def _feature_progress(f, expected):
    epics = [e for e in f.get("epics") or [] if not e.get("excluded")]
    if f.get("issues") == 0 and epics and all(e.get("empty") for e in epics):
        return _bar(0, f.get("colour"), expected) + " <span>0% done (no stories)</span>"
    if f.get("done_pct") is None:
        return "<span>no issues</span>"
    text = f"{_pct(f['done_pct'])} done ({f.get('unpointed') or 0} of {f.get('issues') or 0} unpointed)"
    return _bar(f["done_pct"], f.get("colour"), expected) + f" <span>{_esc(text)}</span>"


def _tag(text):
    return '<span class="tag">' + _esc(text) + "</span>"


def _epic_row(e, bars):
    tags = [t for t, on in (("empty epic", e.get("empty")), ("closed with open stories", e.get("closed_with_open")),
                            ("excluded", e.get("excluded"))) if on]
    if e.get("done_pct") is None:
        done = "no issues"
    else:
        done = (_bar(e["done_pct"], small=True) + " " if bars else "") + _esc(
            f"{_pct(e['done_pct'])} ({e.get('open') or 0} of {e.get('issues') or 0} open)")
    return (f'<tr><td class="key">{_link(e.get("key", ""))}</td><td class="summary">{_esc(e.get("summary") or "")}</td>'
            f'<td>{_esc(e.get("status") or "")}</td><td>{done}</td><td>{_esc(e.get("unpointed") or 0)}</td>'
            f'<td>{_esc(e.get("blocked") or 0)}</td><td>{_esc(e.get("unassigned") or 0)}</td>'
            f'<td>{"".join(_tag(t) for t in tags)}</td></tr>')


_SEVERITY = {"red": 0, "yellow": 1, "grey": 2, "green": 3}
SMALLER = "🟡 Smaller fixes (fields to set, slightly behind, spikes to close)"
CALM = "No action needed (on track, early or finished)"


def _worst(f):
    """A feature's dot: the worst of its schedule colour and its problems' colours (a feature
    early in development with no epics is red, not grey)."""
    found = [f.get("colour")] + [x.get("colour") for x in f.get("findings") or []]
    found = [c for c in found if c in _SEVERITY]
    return min(found, key=_SEVERITY.get) if found else ""


# Short names of the refinement checklist items, for the feature row (the full list is in its details).
_CHECK_SHORT = {"SME": "SME", "Refinement spike": "Spike", "Test plan spike": "Test plan", "Epics": "Epics",
                "Size": "Size", "QA Contact": "QA", "Refinement spike in the refinement sprint": "In sprint"}
_EPIC_LABEL = re.compile(r"^epic ([A-Z][A-Z0-9]*-\d+)(?::\s*|\s+)(.*)$")  # "epic KEY has no owner"
_GAP_COLOURS = ("red", "yellow")
DASH = "\u2013"  # an en dash: nothing to count


def _grouped(findings):
    """A feature's findings for its details (2026-12-21, "more human friendly"): the feature's own,
    then each epic's under the epic (its key said once, not in every line), then the to-dos."""
    own, by_epic, todo = [], {}, []
    for x in findings or []:
        label = x.get("label") or ""
        if x.get("colour") == "todo":
            todo.append((x.get("colour"), label))
            continue
        m = _EPIC_LABEL.match(label)
        epic = x.get("epic") or (m.group(1) if m else None)
        text = m.group(2) if m and m.group(1) == epic else label
        (by_epic.setdefault(epic, []) if epic else own).append((x.get("colour"), text))
    return own, by_epic, todo


def _items(found):
    return "".join(f'<span class="fi">{_dot(c)} {_esc(t)}</span>' for c, t in found)


def _feature_details(f, rel, refinement):
    out = []
    if not refinement and not f.get("listed"):
        out.append('<div class="prog">' + _feature_progress(f, rel.get("expected_pct")) + "</div>")
    if f.get("label") and f["label"] not in {x.get("label") for x in f.get("findings") or []}:  # said once
        out.append(f'<div class="flabel">{_esc(f["label"])}</div>')
    if f.get("dormant") and f.get("dormant_reason"):
        out.append(f'<div class="note">{"" if f.get("listed") else "Not started: "}{_esc(f["dormant_reason"])}</div>')
    if f.get("color_status"):
        out.append(f'<div class="note">Color status: {_esc(f["color_status"])}</div>')
    own, by_epic, todo = _grouped(f.get("findings"))
    groups = ([("Feature", _items(own))] if own else []) + [(_link(k), _items(v)) for k, v in by_epic.items()]
    if todo:
        groups.append(("To do", "".join(f'<span class="fi todo">{_dot(c)} {_esc(t)}</span>' for c, t in todo)))
    if groups:
        out.append('<dl class="fgroups">' + "".join(
            f"<dt>{name if name.startswith('<a') else _esc(name)}</dt><dd>{items}</dd>" for name, items in groups) + "</dl>")
    if refinement and f.get("checklist"):
        out.append('<ul class="checklist">' + "".join(
            (f'<li>{_dot(c["colour"])} {_esc(c.get("item") or "")}' if c.get("colour") else
             f'<li class="{_CHECK[c.get("ok")][0]}">{_CHECK[c.get("ok")][1]} {_esc(c.get("item") or "")}')
            + (f' <span class="note">{_esc(c["note"])}</span>' if c.get("note") else "") + "</li>"
            for c in f["checklist"]) + "</ul>")
    if f.get("excluded"):
        out.append('<div class="note">Excluded: ' + "; ".join(
            f'{_link(x.get("key", ""))} ({_esc(x.get("why") or "")})' for x in f["excluded"]) + "</div>")
    epics = f.get("epics") or []
    if epics:
        out.append(f'<details class="epics"><summary>{len(epics)} epic{"" if len(epics) == 1 else "s"}</summary>'
                   f'<div class="tablewrap"><table class="epics"><thead><tr>{_head(EPIC_COLUMNS)}</tr></thead><tbody>'
                   + "".join(_epic_row(e, not refinement) for e in epics) + "</tbody></table></div></details>")
    return "".join(out)


def _short_checklist(f):
    return "".join(
        f'<span class="ck {"" if c.get("colour") else _CHECK[c.get("ok")][0]}" title="{_esc(c.get("item") or "")}">'
        f'{_esc(_CHECK_SHORT.get(c.get("item"), c.get("item") or ""))} '
        f'{_dot(c["colour"]) if c.get("colour") else _CHECK[c.get("ok")][1]}</span>' for c in f.get("checklist") or [])


def _feature_row(f, rel):
    """One feature as a table row (dot, key and title, status and priority, SME, progress or the
    refinement checklist, items to fix, to-dos) that opens to its details: findings grouped by
    epic, to-dos, checklist, epics table."""
    refinement = rel.get("phase") == "refinement"
    findings = f.get("findings") or []
    fix = sum(x.get("colour") in _GAP_COLOURS for x in findings)
    todo = sum(x.get("colour") == "todo" for x in findings)
    worst = _worst(f)
    status = " · ".join(_esc(v) for v in (f.get("status"), f.get("priority")) if v)
    if refinement:
        progress = _short_checklist(f)
    elif f.get("done_pct") is not None and not f.get("listed"):
        progress = _bar(f["done_pct"], f.get("colour"), rel.get("expected_pct"), small=True) + f" {_pct(f['done_pct'])}"
    else:
        progress = '<span class="note">no issues</span>' if not f.get("listed") else ""
    key = f.get("key", "")
    sort = {"sev": _SEVERITY.get(worst, 4), "num": cr._key_number(key)[-1],
            "status": f.get("status") or "", "sme": f.get("owner") or "", "pct": f.get("done_pct") or 0,
            "fix": fix, "todo": todo}
    attrs = "".join(f' data-{k}="{_esc(v)}"' for k, v in sort.items())
    return (f'<details class="frow"{_owner_attrs([f.get("owner") or NO_OWNER], key)}{attrs}><summary>'
            f'<span class="c-dot"><span class="chev" aria-hidden="true">▸</span>{_dot(worst)}</span>'
            f'<span class="c-feat" title="{_esc(f.get("summary") or "")}">{_link(key)} '
            f'<span class="fsum">{_esc(f.get("summary") or "")}</span></span>'
            f'<span class="c-status">{status}</span>'
            f'<span class="c-sme">{_esc(f["owner"]) if f.get("owner") else NO_SME}</span>'
            f'<span class="c-prog">{progress}</span>'
            f'<span class="c-n c-fix{" zero" if not fix else ""}" title="items to fix">{fix or DASH}</span>'
            f'<span class="c-n c-todo{" zero" if not todo else ""}" title="to-dos (spikes to close)">{todo or DASH}</span>'
            f'</summary><div class="fbody">{_feature_details(f, rel, refinement)}</div></details>')


FEATURE_COLUMNS = (("sev", ""), ("num", "Feature"), ("status", "Status"), ("sme", "SME"), ("pct", "Progress"),
                   ("fix", "To fix"), ("todo", "To do"))


def _feature_table(group, rel):
    cols = [(k, "Refinement" if k == "pct" and rel.get("phase") == "refinement" else label)
            for k, label in FEATURE_COLUMNS]
    head = "".join(f'<button type="button" data-sort="{k}">{_esc(label)}</button>' if label else "<span></span>"
                   for k, label in cols)
    ref = " ref" if rel.get("phase") == "refinement" else ""
    return (f'<div class="ftable{ref}"><div class="fhead">{head}</div>'
            + "".join(_feature_row(f, rel) for f in group) + "</div>")


def _release(rel):
    feats = rel.get("features") or []
    focus = [f for f in feats if f.get("in_focus") and not f.get("dormant")]
    # Features with a problem first (red, then yellow); the rest folded below them.
    # A green feature with a spike to close (a ⚠️ to-do) is listed open with the smaller fixes.
    todo = [f for f in focus if _worst(f) not in ("red", "yellow")
            and any(x.get("colour") == "todo" for x in f.get("findings") or [])]
    calm = [f for f in focus if _worst(f) not in ("red", "yellow") and f not in todo]
    smaller = [f for f in focus if _worst(f) == "yellow"] + todo
    focus = [f for f in focus if _worst(f) == "red"]
    lower = [f for f in feats if not f.get("in_focus") and not f.get("dormant")]
    dormant = [f for f in feats if f.get("dormant") and not f.get("listed")]
    listed = [f for f in feats if f.get("listed")]
    sub = [_esc(rel.get("reason") or "")]
    if rel.get("dev_left") is not None:
        left = rel["dev_left"]
        total = f" of {rel['dev_total']}" if rel.get("dev_total") is not None else ""
        sub.append(_esc(f"{left}{total} development sprint{'' if left == 1 and not total else 's'} left"))
    if rel.get("expected_pct") is not None and rel.get("phase") != "refinement":
        sub.append(_esc(f"{_pct(rel['expected_pct'])} expected by now"))
    sub.append(_open_all(f.get("key") for f in feats))
    notes = []
    if rel.get("capacity_line"):
        notes.append(f'<li class="note">{_esc(rel["capacity_line"])}</li>')
    notes += [f"<li>{_dot(c[0])} {_esc(c[1])}</li>" for c in rel.get("release_checks") or []]
    if rel.get("left_out"):
        notes.append(f'<li class="note">Left out: {_esc("; ".join(rel["left_out"]))}</li>')
    out = [f'<div class="rel" data-block><h3>{_dot(rel.get("colour"))} {_esc(rel.get("release", ""))} release · '
           f'{_esc(rel.get("phase", ""))}</h3>',
           # The release-wide lines are the whole team's: a picked name keeps only the header.
           '<p class="relsub" data-all>' + " · ".join(s for s in sub if s) + "</p>",
           f'<p class="relsub" data-all>{"<br>".join(map(_esc, rel["why"].splitlines()))}</p>' if rel.get("why") else "",
           f'<ul class="notes" data-all>{"".join(notes)}</ul>' if notes else "",
           _feature_table(focus, rel) if focus else ""]
    for title, group in ((SMALLER, smaller), (CALM, calm), (LOWER_PRIORITY, lower), (NOT_STARTED, dormant),
                         (NOT_REFINED, listed)):
        if group:
            # Smaller fixes are open: they are features in play too (folded, they looked missing).
            shown = " open data-open" if title == SMALLER else ""
            advice = (f'<p class="note">Not planned for {_esc(rel.get("release", ""))}? Move the Target Version to a '
                      'later release (or clear it), so the feature leaves this report.</p>'
                      if title in (LOWER_PRIORITY, NOT_STARTED, NOT_REFINED) else "")
            out.append(f'<details class="group"{shown} data-block><summary>{_esc(title)} ({len(group)})</summary>'
                       f'{advice}<p class="bulk">{_open_all(f.get("key") for f in group)}</p>'
                       + _feature_table(group, rel) + "</details>")
    if not feats:
        out.append('<p class="note" data-all>No features.</p>')
    return "".join(out) + "</div>"


def _part(pid, inner):
    name, cls = next((n, c) for p, n, c in PARTS if p == pid)
    return f'<section class="part {cls}" id="{pid}" role="tabpanel" data-name="{_esc(name)}">{inner}</section>\n'


def _cards_html(found):
    return "".join(f'<div class="card"><div class="label">{_esc(c["label"])}</div>'
                   f'<div class="big{" warn" if c["warn"] else ""}">{_esc(c["big"])}</div>{_esc(c["note"])}</div>'
                   for c in found)


def _features_section(features, items, card_html=""):
    """The release and epic fields cards, each release in progress (header, bars or checklist,
    groups), then every feature and epic item by person (release findings and epic fields),
    folded until a name is picked."""
    body = f'<div class="cards" data-all>{card_html}</div>' if card_html else ""
    body += "".join(_release(rel) for rel in features or []) if features is not None else ""
    if features is not None and not features:
        body += '<p class="note" data-all>No release in progress.</p>'
    if items:
        body += (f'<details class="items" data-block><summary>Every feature and epic item to fix, by person '
                 f'({len({r["key"] for r in items})})</summary>{_items_table(items, ITEM_COLUMNS)}</details>')
    return _part("features", "<h2>Features</h2>" + body)


def _safe_url(url):
    return url if isinstance(url, str) and url.startswith(("https://", "http://")) else ""


# checklist item: done, to do, not checked (an item in progress has a "colour" and shows its dot)
_CHECK = {True: ("ok", "✓"), False: ("no", "✗"), None: ("unknown", "?"), "close": ("close", "\u26a0\ufe0f")}


def _owners(item):
    """The people a bug row is for: its owner, or each of its team leads ("A, B" when the bug's
    workstreams have different leads); :data:`NO_OWNER` when no team lead was found."""
    return [n.strip() for n in str(item.get("owner") or "").split(", ") if n.strip()] or [NO_OWNER]


def _bug_row(item):
    url = _safe_url(item.get("comment_url"))
    comment = f'<a href="{_esc(url)}">chai-bot comment</a>' if url else ""
    return (f'<tr{_owner_attrs(_owners(item), item.get("key", ""))}>'
            f'<td class="key">{_link(item.get("key", ""))}</td><td class="summary">{_esc(item.get("summary") or "")}</td>'
            f'<td>{_esc(item.get("workstream") or "")}</td><td>{_esc(item.get("owner") or TEAM_LEAD)}</td>'
            f'<td>{_esc(item.get("note") or "")}</td><td>{comment}</td></tr>')


def _bug_list(lst):
    """A bug list with rows: its title, who acts, the not-read note of a query that failed (the rows
    read are still shown), and the table; folded when long."""
    items = lst.get("items") or []
    title = f'{_esc(lst.get("title") or "")} <span class="n">({len(items)})</span>'
    who = f'<p class="who">→ {_esc(lst["who"])}</p>' if lst.get("who") else ""
    unread = f'<p class="note">not read: {_esc(lst["not_read"])}</p>' if lst.get("not_read") else ""
    body = (f'{unread}<p class="bulk">{_open_all(i.get("key") for i in items)}</p>'
            f'<div class="tablewrap"><table class="bugs"><thead><tr>{_head(BUG_COLUMNS)}</tr></thead><tbody>'
            + "".join(_bug_row(i) for i in items) + "</tbody></table></div>")
    lid = _esc(lst.get("id") or "")
    if lst.get("id") == "triaged":  # always its own folded section, even empty: what chai-bot triaged
        if not items and not lst.get("not_read"):
            body = '<p class="note">No bug was triaged by chai-bot this week.</p>'
        return (f'<details class="blk" id="bugs-{lid}" data-block><summary>{title}</summary>'
                f'{who}{body}</details>')
    if len(items) > BIG_LIST:
        return (f'<details class="blk" id="bugs-{lid}" data-block><summary>{title}</summary>'
                f'{who}{body}</details>')
    return f'<div class="blk" id="bugs-{lid}" data-block><h3>{title}</h3>{who}{body}</div>'


# Each bug list, as it reads after "No bugs this week" (the empty lists, in one sentence).
_EMPTY_LIST_PHRASES = {
    "untriaged": "that chai-bot couldn't triage",
    "on_qa": f"left in ON_QA for over {br.ON_QA_DAYS} days without being verified",
    "no_person": "that were triaged but have no owner",
    "old": "still New after 6 months",
    "maybe_ours": "that are new and may be ours",
    "sno": "on SNO with nobody from the team assigned",
    "urgent": "that are Blocker or Critical with no assignee",
}


def _empty_lists_sentence(lists):
    """One plain sentence for the bug lists with nothing this week: "No bugs this week that
    chai-bot couldn't triage, ..., or on SNO with nobody from the team assigned." A list with no
    phrase is named by its title."""
    phrases = [_EMPTY_LIST_PHRASES.get(lst.get("id")) or f"in “{lst.get('title') or ''}”" for lst in lists]
    joined = phrases[0] if len(phrases) == 1 else f"{', '.join(phrases[:-1])}, or {phrases[-1]}"
    return f"No bugs this week {joined}."


def _bugs_section(bugs):
    """The bug lists with rows; the empty ones in one line, the ones not read with their reason."""
    lists = bugs.get("lists") or []
    triaged = [lst for lst in lists if lst.get("id") == "triaged"]
    lists = [lst for lst in lists if lst.get("id") != "triaged"]
    out = (["<h2>Bugs</h2>"] + [_bug_list(lst) for lst in triaged]
           + [_bug_list(lst) for lst in lists if lst.get("items")])
    empty = [lst for lst in lists if not lst.get("items") and not lst.get("not_read")]
    unread = [lst for lst in lists if not lst.get("items") and lst.get("not_read")]
    if not any(lst.get("items") for lst in lists) and not any(lst.get("not_read") for lst in lists + triaged):
        out.append('<p class="note" data-all>No bug needs anyone this week.</p>')
    if empty and (any(lst.get("items") for lst in lists) or unread):
        out.append(f'<p class="note" data-all>{_esc(_empty_lists_sentence(empty))}</p>')
    out += [f'<p class="note" data-all>{_esc(lst.get("title") or "")}: not read: {_esc(lst["not_read"])}</p>'
            for lst in unread]
    if bugs.get("left_out"):
        out.append(f'<p class="leftout" data-all>Left out: {_esc("; ".join(bugs["left_out"]))}</p>')
    return _part("bugs", "".join(out))


def _cve_line(c):
    text = f"{c.get('workstream', '')}: {c.get('overdue') or 0} overdue, {c.get('due_soon') or 0} due within 14 days"
    links = [f'<a href="{_esc(_jql_url(c[k]))}">{label}</a>'
             for k, label in (("jql_open", "Open in Jira"), ("jql_due", "Overdue and due soon")) if c.get(k)]
    return f'<details class="cve"><summary>{_esc(text)}</summary><p>{" · ".join(links)}</p></details>'


def _cve_section(bugs):
    out = ["<h2>CVE trackers</h2>",
           '<p class="note">Open Vulnerability trackers of each workstream, by due date.</p>']
    if bugs.get("cve_not_read"):  # the workstreams that failed; the ones read are still shown
        out.append(f'<p class="note">not read: {_esc(bugs["cve_not_read"])}</p>')
    out += [_cve_line(c) for c in bugs.get("cve") or []]
    if not bugs.get("cve") and not bugs.get("cve_not_read"):
        out.append('<p class="note">none</p>')
    return _part("cves", "".join(out))


def _sprint_why(sprint):
    """Why the sprint is where it is, in a few lines: To Do tickets too big for the days left, blocked and
    parked counts, and the people with more work left than fits in the days left."""
    lines = []
    waiting = sprint.get("not_started") or {}
    if waiting.get("issues"):
        lines.append(f'<li data-all>{_esc(cr.plural(waiting["issues"], "ticket"))} ({waiting["sp"]:g} SP) still To Do '
                     f'or New and too big for the days left: start them now or move them out. '
                     f'{_open_all(waiting.get("keys") or [])}</li>')
    held = [cr.plural(n, word) for n, word in ((sprint.get("blocked") or 0, "blocked ticket"),
                                               (sprint.get("parked") or 0, "parked ticket")) if n]
    if held:
        lines.append(f'<li data-all>{_esc(" and ".join(held))}: in the table below</li>')
    over = sprint.get("overloaded") or 0
    if over:
        people = "1 person has" if over == 1 else f"{over} people have"
        lines.append(f'<li data-all>{people} more to-do and in-progress work than fits in the days left: move '
                     f'what won\'t finish to the next sprint (the sprint-end check-in lists everyone\'s tickets)</li>')
    if not lines:
        return ""
    return f'<div data-block><h3>Why</h3><ul class="notes">{"".join(lines)}</ul></div>'


def _sprint_section(sprint, card_html, sprint_rows):
    """The sprint's colour and why (the top post's line), its figures, then its tickets to act on."""
    out = ["<h2>Sprint health</h2>"]
    if sprint and not sprint.get("skipped"):
        out.append(f'<p class="health" data-all>{_esc(cr.sprint_line(sprint))}</p>')
    if card_html:
        out.append(f'<div class="cards" data-all>{card_html}</div>')
    if sprint and not sprint.get("skipped"):
        out.append(_sprint_why(sprint))
    out.append(f'<div data-block><h3>Tickets to act on now ({len({r["key"] for r in sprint_rows})})</h3>'
               f'<p class="note">{_esc(SPRINT_ROWS_NOTE)}</p>'
               + (_items_table(sprint_rows, SPRINT_COLUMNS) if sprint_rows else '<p class="note">none</p>')
               + "</div>")
    return _part("sprint", "".join(out))


def _people(*groups):
    """Everyone with an item, by name; :data:`NO_OWNER` last."""
    names = {n for g in groups for n in g if n}
    return sorted(names - {NO_OWNER}, key=str.casefold) + ([NO_OWNER] if NO_OWNER in names else [])


def render(report, sprint, sections, epic_gaps, issues, today, features=None, bugs=None):
    """The HTML report. ``report`` is :func:`chai_report.build_report` output; ``issues`` maps a
    key to ``{"summary", "type"}`` (what the run fetched); ``today`` is the report date.
    ``features`` (one entry per release in progress) and ``bugs`` add the Features, Bugs and CVEs
    parts. One name picker filters every part: only that person's items stay."""
    table = rows(report, issues)
    sprint_rows = [r for r in table if r["section"] == cr.SPRINT_HEALTH]
    items = [r for r in table if r["section"] != cr.SPRINT_HEALTH]
    feature_owners = [f.get("owner") or NO_OWNER for rel in features or [] for f in rel.get("features") or []]
    bug_owners = [n for lst in (bugs or {}).get("lists") or [] for i in lst.get("items") or [] for n in _owners(i)]
    team = report["team_actions"]
    people = _people([r["person"] for r in table], feature_owners, bug_owners, [t.get("owner") for t in team])
    where = []
    if sprint and not sprint.get("skipped"):
        where.append(f"{sprint['sprint']}, {cr._sprint_when(sprint)}")
    where += [cr.section_name(s) for s in sections]
    sprint_cards, release_cards = _cards_html(cards(sprint, [], None)), _cards_html(cards(None, sections, epic_gaps))
    parts = [_sprint_section(sprint, sprint_cards, sprint_rows)]
    if features is not None or items or release_cards:
        parts.append(_features_section(features, items, release_cards))
    if bugs is not None:
        parts += [_bugs_section(bugs), _cve_section(bugs)]
    shown = {p for p in ("sprint", "features", "bugs", "cves") if f'id="{p}"' in "".join(parts)}
    nav = " ".join(f'<a class="{c}" href="#{p}" role="tab" aria-controls="{p}">{_esc(n)}<span class="n"></span></a>'
                   for p, n, c in PARTS if p in shown)
    team_html = "".join(_team_item(t) for t in team)
    left_out = "; ".join(f"{x['what']}: {x['why']}" for x in report.get("left_out") or [])
    options = "".join(f'<option value="{_esc(p)}">{_esc(p)}</option>' for p in people)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Edge weekly health · {_esc(today)}</title><style>{STYLE}{WEEKLY_STYLE}</style></head><body><main>
<h1>Edge weekly health · {_esc(" · ".join(where) or "sprint data not available")}</h1>
<p class="sub">Report of {_esc(today)}</p>
<div class="picker"><label for="person">Show items for</label><select id="person"><option value="">Everyone</option>{options}</select>
<span id="mine" aria-live="polite"></span></div>
{f'<div data-block><h2>Team actions</h2><ul class="team">{team_html}</ul></div>' if team_html else ""}
<nav class="secnav" role="tablist" aria-label="Parts">{nav}</nav>
{"".join(parts)}{f'<p class="leftout" data-all>Left out: {_esc(left_out)}</p>' if left_out else ""}
</main><script>{WEEKLY_SCRIPT}</script></body></html>
"""


# ---------------------------------------------------------------- the sprint-end check-in page

CHECKIN_STYLE = """
.chips { display:flex; flex-wrap:wrap; gap:8px; list-style:none; padding:0; margin:0 0 16px; }
.chiplabel { align-self:center; font-weight:650; }
.chips a { display:inline-block; background:var(--card); border:1px solid var(--line); border-radius:999px; padding:4px 12px; color:var(--fg); }
.picker { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:12px 14px; }
.picker label { font-weight:650; margin-right:8px; }
.mine { margin-top:8px; }
section.sec { margin-top:30px; } section.sec h2 { margin:0 0 2px; }
.act { margin:0 0 8px; font-weight:600; }
dl.explain { display:grid; grid-template-columns:max-content 1fr; gap:4px 12px; margin:0 0 8px; color:var(--muted); }
dl.explain dt { font-weight:650; color:var(--fg); } dl.explain dd { margin:0; }
.bulk { margin:0 0 8px; } .note { color:var(--muted); font-size:13px; }
table.checkin { min-width:640px; }
th .h { display:block; padding:8px 10px; font-size:12px; text-transform:uppercase; letter-spacing:.04em; color:var(--muted); }
"""

CHECKIN_SCRIPT = """
const $ = id => document.getElementById(id);
const jql = keys => SEARCH + encodeURIComponent("key in (" + keys.join(", ") + ") ORDER BY key");
const plural = (n, one, many) => n === 1 ? one : many;
function apply() {
  const p = $("person").value, mine = new Set(), parts = [];
  document.querySelectorAll("section.sec").forEach(sec => {
    const keys = [];
    sec.querySelectorAll("tbody tr").forEach(tr => {
      const show = !p || tr.dataset.person === p;
      tr.hidden = !show;
      if (show) { keys.push(tr.dataset.key); mine.add(tr.dataset.key); }
    });
    sec.hidden = keys.length === 0;
    sec.querySelector(".n").textContent = "(" + keys.length + ")";
    const a = sec.querySelector(".bulk a");
    a.href = jql(keys);
    a.textContent = "Open " + plural(keys.length, "this ticket", "these " + keys.length + " tickets") + " in Jira";
    if (p && keys.length) parts.push(keys.length + " " + sec.dataset.short);
  });
  $("mine").hidden = !p;
  if (!p) return;
  $("mine-text").textContent = "Your tickets: " + mine.size + (parts.length ? " · " + parts.join(" · ") : "") + " ";
  const a = $("mine-link");
  a.href = jql([...mine]);
  a.textContent = "Open my " + plural(mine.size, "ticket", mine.size + " tickets") + " in Jira";
}
$("person").addEventListener("change", apply);
apply();
"""


def _jql_link(search, keys):
    from urllib.parse import quote
    return search + quote("key in (" + ", ".join(keys) + ") ORDER BY key", safe="")


def _checkin_cell(field, row):
    value = row.get(field) or ""
    if field == "key":
        return f'<td class="key">{_link(value)}</td>'
    if field == "summary":
        return f'<td class="summary">{_esc(value)}</td>'
    return f"<td>{_esc(value) if value else '—'}</td>"


def _checkin_section(sec, search):
    n, keys = len(sec["rows"]), [r["key"] for r in sec["rows"]]
    head = "".join(f'<th scope="col"><span class="h">{_esc(label)}</span></th>' for _, label in sec["columns"])
    body = "".join(
        f'<tr data-person="{_esc(r["person"])}" data-key="{_esc(r["key"])}">'
        + "".join(_checkin_cell(field, r) for field, _ in sec["columns"]) + "</tr>"
        for r in sec["rows"])
    many = "this ticket" if n == 1 else f"these {n} tickets"
    return (f'<section class="sec" id="{_esc(sec["id"])}" data-short="{_esc(sec["short"])}">'
            f'<h2>{_esc(sec["emoji"])} {_esc(sec["title"])} <span class="n">({n})</span></h2>'
            f'<p class="act">→ {_esc(sec["action"])}</p>'
            f'<dl class="explain"><dt>What it means</dt><dd>{_esc(sec["means"])}</dd>'
            f'<dt>What to do</dt><dd>{_esc(sec["todo"])}</dd></dl>'
            f'<p class="bulk"><a href="{_esc(_jql_link(search, keys))}">Open {many} in Jira</a> '
            '<span class="note">(bulk-edit them there)</span></p>'
            f'<div class="tablewrap"><table class="checkin"><thead><tr>{head}</tr></thead><tbody>{body}</tbody>'
            "</table></div></section>")


def render_checkin(title, lead, sections, today, search):
    """The sprint-end check-in page: one section per kind of ticket (only those with tickets), each
    with what it means, what to do, a Jira link opening its tickets, and a table. "Pick your name"
    shows one person's tickets, their count and a Jira link opening them all. ``sections`` are
    dicts with ``id``, ``emoji``, ``title``, ``short``, ``action``, ``means``, ``todo``, ``columns``
    (``(field, label)`` pairs) and ``rows`` (each with ``person`` and ``key``); ``search`` is
    Jira's issue search URL, before its JQL. The rows are in the page itself, so it reads
    without scripts too."""
    people = sorted({r["person"] for sec in sections for r in sec["rows"]}, key=str.casefold)
    chips = "".join(f'<li><a href="#{_esc(sec["id"])}">{_esc(sec["emoji"])} {len(sec["rows"])} {_esc(sec["short"])}'
                    "</a></li>" for sec in sections)
    lead_html = "".join(f'<p class="sub">{_esc(text)}</p>' for text in lead)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(title)} · {_esc(today)}</title><style>{STYLE}{CHECKIN_STYLE}</style></head><body><main>
<h1>{_esc(title)}</h1>
{lead_html}
<ul class="chips" aria-label="Tickets by section"><li class="chiplabel">Tickets:</li>{chips}</ul>
<div class="picker"><label for="person">Pick your name</label><select id="person"><option value="">Everyone</option>{"".join(f'<option value="{_esc(p)}">{_esc(p)}</option>' for p in people)}</select>
<div class="mine" id="mine" hidden><span id="mine-text"></span><a id="mine-link" href="#"></a></div></div>
{"".join(_checkin_section(sec, search) for sec in sections) or '<p class="sub">No tickets need their owner.</p>'}
</main><script>const SEARCH = {_json(search)};{CHECKIN_SCRIPT}</script></body></html>
"""
