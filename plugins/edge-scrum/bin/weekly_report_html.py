#!/usr/bin/env python3
"""The weekly report, and the sprint-end check-in, as one HTML file each: chai-bot attaches it in
the post's thread.

Built from the same data as the Slack report (:func:`chai_report.build_report`), so the two
always agree. It carries everyone's items (the Slack replies show the first owners only):
summary cards for whatever stage the week is in, the team actions, and one table of every
finding (person, linked issue, summary, type, section, problem, what to do) with a person
filter, a section filter, a search box and sortable columns. One self-contained file: no
outside scripts or fonts, light and dark. Standard library only.
"""

import html
import json

import chai_report as cr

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
PREFIX_ACTIONS = (("blocked by", "Resolve or re-plan the blocker"), ("no QA Contact", "Set the QA Contact"),
                  ("behind schedule", "Re-plan or re-scope the feature"), ("empty epic", "Add the epic's stories"),
                  ("epic ", "Assign the epic"), ("feature ", "Check the parent feature"))


def action(label):
    if label in ACTIONS:
        return ACTIONS[label]
    return next((text for prefix, text in PREFIX_ACTIONS if label.startswith(prefix)), "Fix it in Jira")


def _card(label, big, note="", warn=False):
    return {"label": label, "big": big, "note": note, "warn": warn}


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
    for sec in sections:
        if sec.get("kind") == cr.REFINEMENT:
            out.append(_card(cr.section_name(sec), f"{sec['clean']} of {sec['checked']}", "features ready",
                             sec["clean"] < sec["checked"]))
        else:
            scope = f"{sec['scope_sp']} SP" + (f" / {sec['capacity_sp']} SP" if sec.get("capacity_sp") is not None else "")
            note = "scope / capacity" if sec.get("capacity_sp") is not None else "scope · capacity not available"
            if sec.get("checked") is not None and "schedule" not in (sec.get("not_checked") or []):
                note += f" · {sec['clean']} of {sec['checked']} features on track"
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
        row = out.setdefault((f["owner"] or "No owner set", f["section"], f["key"]), {
            "person": f["owner"] or "No owner set", "key": f["key"], "summary": info.get("summary", ""),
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

SCRIPT = """
const $ = id => document.getElementById(id);
let sortKey = "person", asc = true;
function esc(s) { return String(s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"})[c]); }
function render() {
  const p = $("person").value, s = $("section").value, q = $("q").value.toLowerCase();
  const shown = ROWS.filter(r => (!p || r.person === p) && (!s || r.section === s) &&
    (!q || (r.person + " " + r.key + " " + r.summary + " " + r.problem + " " + r.action).toLowerCase().includes(q)))
    .sort((a, b) => (a[sortKey] > b[sortKey] ? 1 : a[sortKey] < b[sortKey] ? -1 : 0) * (asc ? 1 : -1));
  $("rows").innerHTML = shown.map(r => `<tr><td>${esc(r.person)}</td><td class="key"><a href="${JIRA}${esc(r.key)}">${esc(r.key)}</a></td>` +
    `<td class="summary">${esc(r.summary)}</td><td>${esc(r.type)}</td><td><span class="pill">${esc(r.section)}</span></td>` +
    `<td>${esc(r.problem)}</td><td>${esc(r.action)}</td></tr>`).join("");
  $("count").textContent = `${new Set(shown.map(r => r.key)).size} issue(s), ${new Set(shown.map(r => r.person)).size} people`;
}
document.querySelectorAll("th button").forEach(b => b.addEventListener("click", () => {
  const k = b.dataset.k; asc = sortKey === k ? !asc : true; sortKey = k;
  document.querySelectorAll("th").forEach(th => th.removeAttribute("aria-sort"));
  b.parentElement.setAttribute("aria-sort", asc ? "ascending" : "descending"); render(); }));
["person", "section", "q"].forEach(id => $(id).addEventListener("input", render));
render();
"""


def _esc(text):
    return html.escape(str(text), quote=True)


def _json(value):
    # Inside <script>: no "<" at all, so neither "</script" nor "<!--" can change how it is parsed.
    return json.dumps(value, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")


COLUMNS = (("person", "Person"), ("key", "Issue"), ("summary", "Summary"), ("type", "Type"),
           ("section", "Section"), ("problem", "Problem"), ("action", "What to do"))


def _headers():
    """Sortable headers: a native button in each, so the keyboard sorts too."""
    return "".join(f'<th scope="col"><button type="button" data-k="{k}">{label}</button></th>' for k, label in COLUMNS)


def _link(key):
    return '<a href="' + cr.JIRA_BROWSE + _esc(key) + '">' + _esc(key) + "</a>"


def _team_item(t):
    text = '<li><span class="pill">' + _esc(t["section"]) + "</span> <b>" + _esc(t["text"]) + "</b>"
    if t.get("owner"):
        text += " · " + _esc(t["owner"])
    if t.get("keys"):
        text += '<div class="keys">' + ", ".join(_link(k) for k in t["keys"]) + "</div>"
    return text + "</li>"


def render(report, sprint, sections, epic_gaps, issues, today):
    """The HTML report. ``report`` is :func:`chai_report.build_report` output; ``issues`` maps a
    key to ``{"summary", "type"}`` (what the run fetched); ``today`` is the report date."""
    table = rows(report, issues)
    people = sorted({r["person"] for r in table}, key=str.casefold)
    section_names = list(dict.fromkeys(r["section"] for r in table))
    where = []
    if sprint and not sprint.get("skipped"):
        where.append(f"{sprint['sprint']}, {cr._sprint_when(sprint)}")
    where += [cr.section_name(s) for s in sections]
    card_html = "".join(
        f'<div class="card"><div class="label">{_esc(c["label"])}</div>'
        f'<div class="big{" warn" if c["warn"] else ""}">{_esc(c["big"])}</div>{_esc(c["note"])}</div>'
        for c in cards(sprint, sections, epic_gaps))
    team_html = "".join(_team_item(t) for t in report["team_actions"])
    left_out = "; ".join(f"{x['what']}: {x['why']}" for x in report.get("left_out") or [])
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Edge weekly health · {_esc(today)}</title><style>{STYLE}</style></head><body><main>
<h1>Edge weekly health · {_esc(" · ".join(where) or "sprint data not available")}</h1>
<p class="sub">Report of {_esc(today)} · Pick your name to see your items.</p>
<div class="cards">{card_html}</div>
{f'<h2>Team actions</h2><ul class="team">{team_html}</ul>' if team_html else ""}
<h2>Everyone's items</h2>
<div class="controls">
<select id="person" aria-label="Person"><option value="">Everyone</option>{"".join(f"<option>{_esc(p)}</option>" for p in people)}</select>
<select id="section" aria-label="Section"><option value="">All sections</option>{"".join(f"<option>{_esc(s)}</option>" for s in section_names)}</select>
<input id="q" type="search" placeholder="Search a name, issue or problem" aria-label="Search">
<span class="count" id="count"></span></div>
<div class="tablewrap"><table><thead><tr>{_headers()}</tr></thead><tbody id="rows"></tbody></table></div>
{f'<p class="leftout">Left out: {_esc(left_out)}</p>' if left_out else ""}
</main><script>const ROWS = {_json(table)}; const JIRA = {_json(cr.JIRA_BROWSE)};{SCRIPT}</script></body></html>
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
