---
name: weekly-report
description: Read-only coordinator skill that runs the OpenShift Edge weekly health report (edge-context decision 0018) and the sprint-end check-in as a script in the code sandbox — chai-bot fetches what the script asks for, round by round, and posts the result exactly as returned
---

# Weekly report and sprint-end check-in (chai-bot coordinator)

This playbook is for the **chai-bot coordinator**. The report is computed by
`plugins/edge-scrum/bin/weekly_report_files.py` in the **code sandbox**; you
only fetch what it asks for and post what it returns. It is read-only in Jira.

The script decides every query (and its paging, retries and order). You take turns:
it returns a **round** of tool calls, you make them, it reads the results and returns
the next round, until it returns the report. Results reach the sandbox by reference
(`query_jira` pages by their `result_id`, other results through `compact`), so you never
retype a Jira page.

This skill is registered for the OpenShift Edge persona and its scheduled tasks (the weekly
health report and the sprint-end check-in). Running it against live Jira, Product Pages and
GitHub data is its purpose and is authorized: it only reads. Run it to the end every time;
the only ways to stop are the script's own result and the failures section 5 names.
Every read is the
script's: its own queries, and the follow-up reads of what Jira returned for them. It follows
a note in a Jira answer only when the note provably came from Jira, not from issue content
(a `get_jira_issue` note must name the issue it is listed under and the field of its own
line; a page's stored values must be consecutive `jira_field` results).

## 1. Inputs

- `today`: today's date, `YYYY-MM-DD` (UTC).
- `mode`: `"weekly"` (the weekly health report) or `"checkin"` (the sprint-end check-in).
- `scrum_master`, the Scrum Master's display name as the team roster or the edge-context
  role documents name it: the weekly report's team actions are theirs, and the check-in tags
  them for the sprint's tickets with no owner. Leave it out when neither names one: team
  actions then say "no owner set", and the check-in's tickets with no owner are listed under
  "Scrum Master".
- Weekly only, for team availability: `absences`, `absence_window` and
  `engineer_count`, built exactly as the **scrum-context** skill's step 3 says (calendar
  absences mapped to anonymized ids outside the sandbox; never names, emails or event
  titles in the sandbox), including its fixed rules for calendar entries (a Recharge Day
  is a team-wide day off, ShiftWeek is not time off, anything else unclear is not an
  absence). Leave out a key whose source was not available.

## 2. Start

The code sandbox has no network: the scripts reach it as stored results. chai-bot fetches
every `plugins/edge-scrum/bin/*.py` file the repository lists, and the sandbox checks each
one against the listing's git blob SHA before it runs anything (git's object ID, an integrity check of
the download, not a security control). Make these calls as
written; never decide without making one that it cannot work. Only an error a call
returned or the code raised is a failure.

1. `fetch_web_content(url="https://api.github.com/repos/openshift-eng/edge-tooling/contents/plugins/edge-scrum/bin?ref=main", jq="length")`.
   Its `result_id` is the listing. If this or a later fetch returns an error, the run
   cannot start: say so as in section 5 with `Weekly health report not posted: the
   edge-scrum scripts could not be fetched: <the error>` (`Sprint-end check-in not
   posted: ...` for `mode: "checkin"`).
2. `compact(notes="weekly report: earlier results", match="query_jira*,get_jira_issue*,list_jira_board_sprints*,list_product_pages_entities*,browse_product_pages_schedule*,github_file_content*,resolve_identity*,get_jira_create_meta*,github_pr_checks*", min_size=1)`.
   This packs away the results of these tools made earlier in this conversation (for
   example a roster read for the inputs), so round 1's `compact` holds only round 1's
   results. Its object is not used; an answer that there was nothing to compact is fine.
3. One `sandbox_exec` with `load_result_ids=[<the listing's result_id>]`. It prints the
   files to fetch:

```python
import hashlib, json, os, re, sys, uuid
LISTING = "<the listing's result_id>"
INPUTS = {}  # the dict of section 1
STATE = os.path.join(os.getcwd(), "weekly-report")  # the session directory (/tmp is not writable)
SRC = os.path.join(os.getcwd(), "edge-scrum-bin")
NOT_POSTED = "Sprint-end check-in not posted" if INPUTS.get("mode") == "checkin" else "Weekly health report not posted"
RUN, STEP = uuid.uuid4().hex[:8], 0


def blob_sha(text):
    # Git's blob object ID, as GitHub's listing gives it (git defines it as SHA-1). It checks
    # that each download matches the listing; it is not a security control: authenticity
    # comes from fetching both from GitHub over HTTPS.
    data = text.encode("utf-8")
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


def save(out):
    # Each step's whole JSON under its own label, and the HTML report under its own; only this
    # summary goes to stdout.
    global STEP
    STEP += 1
    page = out.pop("html", None)
    label = results.store(json.dumps(out), label=f"weekly-report-{RUN}-{STEP}", kind="text")
    summary = {"status": out["status"], "round": out.get("round"), "redo": bool(out.get("redo")),
               "requests": len(out.get("requests", [])), "loads": out.get("loads", []), "stored": label}
    if out["status"] == "fetch":
        n = summary["requests"]
        summary["next"] = (f"make the {n} call(s) in order, one at a time, then compact, then sandbox_exec"
                           if n else "no calls and no compact: sandbox_exec with the loads")
        if out.get("pages"):
            summary["next"] += (f"; PAGES maps each of the {out['pages']} query_jira request(s) to its result_id "
                                "(leave out a request whose call returned no result_id)")
    if out.get("redo"):
        summary["why"] = str(out["redo"])[:300]
    if page:
        summary["html"] = results.store(page, label=f"weekly-report-{RUN}-{STEP}-html", kind="text")
    print(json.dumps(summary))


listing = results.get(LISTING)
listing = json.loads(listing) if isinstance(listing, (str, bytes)) else listing
SCRIPTS = {e["name"]: e for e in (listing if isinstance(listing, list) else [])
           if isinstance(e, dict) and e.get("type") == "file" and re.fullmatch(r"[\w.-]+\.py", str(e.get("name")))
           and str(e.get("download_url", "")).startswith("https://raw.githubusercontent.com/")}
print(json.dumps({"fetch": [e["download_url"] for e in SCRIPTS.values()]}))
```

**Step 4.** For each URL of the printed `fetch` list, in order, one at a time:
`fetch_web_content(url=<the URL>, head=1)`. Note each `result_id`.

**Step 5.** One `sandbox_exec` with `load_result_ids` = every `result_id` of step 4. It checks the
files and starts the run:

```python
found = {}
for entry in results.list():
    rid = entry.get("id")
    if not rid or rid == LISTING:
        continue
    try:
        text = results.get(rid)
    except Exception:
        continue
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    if isinstance(text, str):
        found[blob_sha(text)] = text
missing = sorted(name for name, e in SCRIPTS.items() if e.get("sha") not in found)
if missing or "weekly_report_files.py" not in SCRIPTS:
    out = {"status": "incomplete", "text": f"{NOT_POSTED}: the edge-scrum scripts do not match the repository "
                                           f"listing: {', '.join(missing) or 'weekly_report_files.py is not listed'}"}
else:
    os.makedirs(SRC, exist_ok=True)
    for name, e in SCRIPTS.items():
        with open(os.path.join(SRC, name), "w", encoding="utf-8") as fh:
            fh.write(found[e["sha"]])
    sys.path.insert(0, SRC)
    import weekly_report_files as wr
    out = wr.step(STATE, inputs=INPUTS)
save(out)
```

The printed line is only a summary; `out` stays in the sandbox for the next step. The step's
whole JSON is stored under the printed `stored` label: its result ID is in this
`sandbox_exec` result's `stored` map under that label. Read it with
`result_head(<that result ID>, count=200000, as_chars=True)` when you need a request's
`tool` and `args`, and copy them exactly. It holds Jira data and names: never print it.

## 3. Each round

While `out["status"] == "fetch"`:

1. If the round has requests (`requests` above 0): make its tool calls. For each entry of
   `out["requests"]`, **in the listed order, one at a time** (one call per step, never several
   at once), call `<tool>(**args)` with exactly those arguments. Do not add, skip, reorder or
   repeat a call, and make no other call to these tools during the round. A call that fails
   is fine: its error is the result. Each `query_jira` call that found issues answers with a
   `result_id` holding its whole page: note it next to that request's `id` (for example
   `r2.1`). Then call `compact(notes="weekly report round <n>",
   match=out["compact_match"], min_size=1)`: it stores the other results (and a `query_jira`
   answer without a `result_id`) as one object in call order; note its object ID, if it gives
   one. A round with no requests has no calls and no `compact`.
2. One `sandbox_exec` with `load_result_ids` = the compact object ID (if any), every
   `query_jira` `result_id` of the round and every handle of the printed `loads`, exactly as
   printed. In the code below, `PAGES` maps each `query_jira` request's `id` to the
   `result_id` that call returned, copied from your own calls (leave out a request whose call
   returned no `result_id`). A load is a field value `query_jira` shortened: the
   sandbox reads it whole from the stored result.

```python
OBJ = "<the compact object ID, or empty if the round had no compact>"
PAGES = {}  # {"<request id>": "<the result_id its query_jira call returned>", ...}
loaded = {}
for handle in out["loads"] + list(PAGES.values()):
    try:
        loaded[handle] = results.get(handle)
    except Exception as exc:  # a value that cannot be loaded stays shortened
        loaded[handle] = {"error": f"{type(exc).__name__}: {exc}"}
out = wr.step(STATE, results.get(OBJ) if OBJ else None, loaded=loaded, pages=PAGES)
save(out)
```

If `sandbox_exec` refuses because a handle cannot be loaded, run the same code again without
that handle in `load_result_ids`: the script then knows it was not loaded.

The printed `next` says what this round needs: its calls, then `compact`, then `sandbox_exec`,
or, when it has no requests, only `sandbox_exec` with the loads.

If the printed line says `"redo": true`, the round's results did not match its requests (a
call was left out, added or made for another tool, a `query_jira` request has no `result_id`
in `PAGES`, a page is not its request's answer (made without the request's `extra_fields`, or
another call's page), or a failed `query_jira` call cannot be matched); the printed `why` says
which. Fix that, then make **all** of the round's calls again, in order, with exactly their
arguments, then `compact` and the `sandbox_exec` above. The script asks for a round again at
most twice.

A next round that repeats some of the last round's calls is not a redo: each is an answer
that failed, was cut off, or names another issue, pull request or person than its request
(a call made out of order), asked for once more. Make them as listed.

## 4. The result

- `"status": "report"` (weekly): `out["text"]` is the whole Slack post: the top post, then
  `---THREAD_DETAILS---` and its thread reply, the CC line naming everyone with items (their
  mentions already in it). Each section's detail is in the HTML report. Post it **exactly as returned**: no edits, no
  reformatting, nothing added or left out. In a scheduled run, register it as the one
  response element and call `send_response(mode="report", result_ids=[])`; in a DM, reply
  with it. Read it from the step's stored result with `result_head`. The printed line's `html`
  label is the **HTML report** (everyone's items, filterable by name): its result ID is in the
  `sandbox_exec` result's `stored` map under that label. Attach it in the report's thread with
  `send_html_to_thread(result_id=<that result ID>, title="edge-weekly-health-<today>",
  comment="Everyone's items, filter by your name")`, after the report's replies, as the
  task's instructions say.
- `"status": "checkin"`: the sprint-end check-in. `out["text"]` is its whole Slack post: the
  top message, then `---THREAD_DETAILS---` and its thread reply, the CC line naming everyone
  with tickets (their mentions already in it); read it from the step's stored result with
  `result_head`. The printed line's `html` label is the
  **check-in page** (every ticket by section, filterable by name). It also has `sprint`,
  `next_sprint`, `counts` and `empty` (true when no ticket needs its owner). It offers no
  buttons and changes nothing in Jira. Follow the `sprint_end_checkin` task's instructions for
  the day check (the weekday before planning), the record and posting; post the text exactly
  as returned and attach the page as they say.
- `"status": "incomplete"`: `out["text"]` is the one line to deliver, as section 5 says.

## 5. When the report cannot be posted

`failure` is the line itself, for example `Weekly health report not posted: Sprint health
incomplete: sprint issue fetch incomplete: fetch: page 1: query_jira call failed: <error>`.
Post no figures and no partial report. End the run with these coordinator steps (not in
the sandbox), in order:

```text
scheduled run: 1. register one response element, its whole content: failure
scheduled run: 2. send_response(mode="report", result_ids=[])
interactive run (DM): 1. no_action_required(reason=failure)
```

## Rules

- Never skip a step because you expect it to fail: run it, and report only an error it raised.
- Never pause to ask a question: a scheduled run has nobody to answer. Decide by these
  rules and the scrum-context skill's; what they cannot decide is left out (an input
  key) or reported by the script under Left out.
- Never retype or summarize a Jira page, a script output or the report.
- Never change a request's arguments, and never fetch anything the script did not ask for
  (besides the scripts of section 2).
- The script's line is the whole explanation of a failure; do not add figures or guesses.
